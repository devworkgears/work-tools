"""製品品番の一覧から、構成と原価の Excel を1冊出す（画面を通さず、検討も作らない入口）。

使い方:
    python -m bomcost.sheet --db bom-cost.sqlite <品番の一覧> [--out <xlsx>] [--no-open]

品番の一覧は、1行に1品番のテキスト（.txt）か、1列目に品番を並べた .csv・.xlsx（1行目が見出しでもよい）。
部品表は画面の取り込みで入れた物を読むだけ。部品表に無い品番と、子部品の無い品番は出さない。出す Excel のシート:
    構成と原価（風船番号あり） ⑧の形（風船・品番（現行）・品番・名称…・単価・製品ごとの数量）。製品ごとに現行と変更後の数量の
                 2列を並べる（現行の列は灰色）。品番・単価・数量を打ち替えると色が付く。
                 下の材料費小計は、単価 × 数量の縦の合計（積上げ）＋ 品番自身の費目 ＋ ずれ（ERP の材料費 − 積上げ − 費目の式）。
                 そこから製造原価・現行との差（と %）・年間の影響までを、現行と変更後の両方の列に式で出す
    構成と原価（風船番号なし） 風船・サブ番号を除き、同じ品番を1行にまとめて数量を足した形
    製品一覧     製品の費目を原価の表（ERP）の値のまま（式は無い）
    部品一覧     製品の直下の部品（構成と原価の行の順。指定があれば組立品の中の部品をその後ろに）
"""

import argparse
import csv
import io
import os
import sqlite3
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Sequence

from . import settings
from .formula import registered_own
from .importer import decode_csv_bytes, load_openpyxl, save_workbook
from .model import CostHead
from .study import COST_TEXTS, SELF_HEADS, PlanInfo, Prices, StudyStore, Workspace, annual_of, known_code
from .studyapi import BAD_FILL, GRID_LEFT, OWN_FILL, Formula, Sheet, SheetStyle, _rewrite_grid, whole_structure, write_sheets

PLAN = "A"
PERCENT = "0.0%"
# 構成と原価のシートで、左の列（風船〜状態）の後ろに足す列
PRICE_COLUMNS = ["単価（現行）", "単価", "単価の差"]
OLD_QUOTE_DAYS = 365  # 品目の最終見積日がこれより前なら色を付ける
OLD_FILL = "FCE4D6"  # 古い見積の色
CODE = 2  # 格子の品番の列（0 から）。その左に品番（現行）の列を足す
GRID, GRID_FLAT = "構成と原価（風船番号あり）", "構成と原価（風船番号なし）"  # 風船の行のままの形と、同じ品番を1行にまとめた形
PRODUCTS, PARTS = "製品一覧", "部品一覧"
# 見た目: 見出しは濃い色、比べる元（現行）は灰色、式で出す所は薄い青、合計の行は少し濃い青。打つ所は白
HEAD_FILL, HEAD_REF_FILL = "3B4A5A", "7F8C99"
REF_FILL, REF_FONT = "F2F2F2", "7F7F7F"
CALC_FILL, TOTAL_FILL = "EEF3F8", "DCE6F1"
LINE, SPLIT = "BFBFBF", "595959"
MONEY = "#,##0.00;[Red]-#,##0.00"
TOTALS = ("材料費小計", "材料費合計", "製造原価")  # 上に太い線を引いて濃くする行
RESULTS = ("差", "差（%）", "年間の影響")  # 太字にする行
ADJUST = "ずれ"  # ERP の材料費 −（現行の積上げ ＋ 品番自身の費目）を出す式。積上げで説明できない分
OTHERS, OWN = "材料費（自身以外）", "材料費（自身）"  # 材料費のうち子から来る分と、品番自身の分（原価の表の見出しと同じ語）
WIDTHS = [6, 8, 14, 14, 26, 18, 12, 7, 11, 11, 11]  # 風船〜単価の差の列の幅


def read_codes(path: Path) -> list[str]:
    """品番の一覧のファイルから、1列目の値を上から順に（空と重なりを除く）。数字だけの品番も文字にそろえる。"""
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        book = load_openpyxl().load_workbook(path, read_only=True, data_only=True)
        try:
            values = [row[0] if row else None for row in book.worksheets[0].iter_rows(values_only=True)]
        finally:
            book.close()
    elif suffix == ".csv":
        values = [row[0] if row else None for row in csv.reader(io.StringIO(decode_csv_bytes(path.read_bytes()), newline=""))]
    else:  # テキスト: Excel から貼った行のように区切りがあれば、先頭の値だけ
        values = [line.split("\t")[0] for line in decode_csv_bytes(path.read_bytes()).splitlines()]
    out = []
    for v in values:
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        text = str(v).strip() if v is not None else ""
        if text:
            out.append(text)
    return list(dict.fromkeys(out))


def _column(n: int) -> str:
    """1 から数えた列の番号 → A・B・…・AA。"""
    name = ""
    while n:
        n, r = divmod(n - 1, 26)
        name = chr(ord("A") + r) + name
    return name


def build(store: StudyStore, codes: Sequence[str], all_parts: bool = False) -> list[Sheet]:
    """品番の一覧から、出すシートの並び。部品表に無い品番と、子部品の無い品番は構成と原価に出さない（どれも無ければ製品一覧・部品一覧だけ）。
    製品一覧には選択した品番を全部出す（部品表に無い品番は品番だけの行）。
    部品一覧は製品の直下の部品だけ。all_parts が真なら、組立品の中の部品まで出す。"""
    bom = store.load_bom()
    products: list[str] = []
    listed: list[str] = []
    if codes and codes[0] not in bom.items and not any(ch.isdigit() for ch in codes[0]):
        codes = codes[1:]  # 数字の無い1つ目は見出し（「品番」など）とみる
    for text in codes:
        try:
            code = known_code(text, bom.items)
        except (ValueError, TypeError):
            code = str(text).strip()
        if code and code not in listed:
            listed.append(code)
        if code in bom.items and bom.children(code) and code not in products:
            products.append(code)
    ws = Workspace(number="", version=None, header={}, targets=products, main_product=None, plans=[PlanInfo(PLAN)],
                   changes=[], conditions={}, bom=bom, attributes=store.load_attributes())
    rates = ws.use_rates()
    if not products:
        return _item_sheets(ws, listed, [])
    grid, grid_rows = _grid(ws, products, rates)
    items = next(rows for name, _, rows in whole_structure(ws, PLAN) if name == "品目")
    if not all_parts:
        direct = {line.child for p in products for line in bom.children(p)}
        items = [row for row in items if row[0] in direct]
    # 並びは構成と原価（風船番号あり）の格子で初めて出てきた順。組立品の中の部品は、その後ろに whole_structure の順で
    seen = {code: at for at, code in enumerate(dict.fromkeys(r[CODE + 1] for r in grid_rows))}
    items = sorted(items, key=lambda row: seen.get(row[0], len(seen)))
    return [grid, _grid(ws, products, rates, balloon=False)[0], *_item_sheets(ws, listed, items)]


def _grid(ws: Workspace, products: list[str], rates: settings.Rates, balloon: bool = True) -> tuple[Sheet, list[list[Any]]]:
    """構成と原価のシートと、格子の行（下の行を除く）。上は⑧の形の格子（単価の列を足す）、下は製品ごとの費目を式で積む。

    製品ごとに現行と変更後の2列を並べる（現行の列は灰色）。変更後の数量を打ち替えると色が付く。
    balloon が偽なら風船・サブ番号の列を除き、同じ品番の行を1行にまとめて数量を足す（品番の順）。
    """
    head, grid = _rewrite_grid(ws, PLAN, products)
    if not balloon:
        head, grid = _without_balloon(head, grid)
    code = CODE if balloon else CODE - 2  # 品番（現行）の列（0 から）
    head, grid = _with_stuff(ws, head, grid, code)
    prices = Prices(ws.bom)
    grid_left = len(head) - len(products)  # 格子の左の列（風船〜状態）の数
    left = grid_left + 1  # 品番（現行）の列を足した数
    first = left + len(PRICE_COLUMNS)  # 製品の列の始まり（0 から）
    at_col = [first + i * 2 + 1 for i in range(len(products))]  # 製品ごとの、打つ列（変更後。左隣が現行の列。0 から）
    total = first + len(products) * 2  # 列の数
    code_now_col, code_col = _column(code + 1), _column(code + 2)  # 品番（現行）・品番の列の名前
    price_col, now_col = _column(left + 2), _column(left + 1)  # 単価・単価（現行）の列の名前
    top, bottom = 2, len(grid) + 1  # 格子の行（Excel の行番号）
    rows: list[list[Any]] = []
    marks: dict[tuple[int, int], tuple[str, str | None]] = {}
    for at, g in enumerate(grid):
        part = g.values[code]
        r = at + top
        price = prices.of(part) if part in ws.bom.items else None
        now_value: Any = None if price is None else price.value
        diff = Formula(f'=IF(OR({now_col}{r}="",{price_col}{r}="",{now_col}{r}={price_col}{r}),"",{price_col}{r}-{now_col}{r})')
        cells = [q for q in g.values[grid_left:] for _ in range(2)]
        rows.append([*g.values[:code + 1], *g.values[code:grid_left], now_value, now_value, diff, *cells])
        for col, mark in g.marks.items():
            marks[(at, col if col < code else col + 1 if col < grid_left else at_col[col - grid_left])] = mark
        if price is None or price.value is None:
            note = "単価が分からない（0 として足す）"
            for col in (left, left + 1):
                marks[(at, col)] = (BAD_FILL, note)
    # 品番・単価・数量を打ち替えると、そのセルに色が付く（Excel の条件付き書式）
    rules = [(f"{code_col}{top}:{code_col}{bottom}", f'AND(${code_now_col}{top}<>"",${code_col}{top}<>${code_now_col}{top})', OWN_FILL),
             (f"{price_col}{top}:{price_col}{bottom}", f'AND(${now_col}{top}<>"",${price_col}{top}<>${now_col}{top})', OWN_FILL)]
    for c in at_col:
        new, old = _column(c + 1), _column(c)
        rules.append((f"{new}{top}:{new}{bottom}", f"{new}{top}<>{old}{top}", OWN_FILL))
    # 下の行: 1行あけて、名称の列に費目の名前、単価の列に率、製品の列に値か式
    foot = len(rows) + 1  # 見出しを除いた行の位置（0 から）で、1行あけた次
    # 現行の列の材料費小計は ERP の値で、ずれ ＝ 材料費小計 − 積上げ − 品番自身の費目 を式で出す（費目や現行の構成を
    # 打ち直すと、ずれも計算し直される）。変更後の材料費小計は 積上げ ＋ 品番自身の費目 ＋ ずれ で、打ち替えた分だけ動く。
    # ERP の材料費が無い製品は、ずれが空で、材料費小計は 積上げ ＋ 品番自身の費目。
    # 現行の列にも変更後と同じ式で出し、差は 変更後 − 現行（どのセルを打ち替えても差に効く）
    own_labels = OWN_LABELS
    labels = ["積上げ", *own_labels, ADJUST, "材料費小計", "加工費", "償却費", "諸経費", "材料費合計", "間接費", "直接費", "製造原価",
              "差", "差（%）", "年間台数", "年間の影響"]
    at_row = {name: foot + i + top for i, name in enumerate(labels)}  # Excel の行番号
    grid_rows = list(rows)
    rows.append([None] * total)
    lines: dict[str, list[Any]] = {name: [None] * total for name in labels}
    for name, line in lines.items():
        line[code + 2] = settings.word(name)  # 名称の列（費目の名前は設定の語に読み替える。部品の名称の列なので、列ごとには読み替えない）
    lines["諸経費"][left], lines["諸経費"][left + 1] = "率", rates.adjustment
    lines["間接費"][left], lines["間接費"][left + 1] = "率", rates.indirect
    formats = {(foot + labels.index(n), left + 1): PERCENT for n in ("諸経費", "間接費")}
    def costs(c: str, price: str, given: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        """1つの列（c）の積上げから製造原価まで。price は単価の列、given は原価の表から来る行の値か式。"""
        cell = {name: f"{c}{at_row[name]}" for name in labels}
        return {
            "積上げ": Formula(f"=SUMPRODUCT(${price}${top}:${price}${bottom},{c}{top}:{c}{bottom})"),
            **given,
            "材料費小計": Formula("=" + "+".join(cell[x] for x in ("積上げ", *own_labels, ADJUST))),
            "諸経費": Formula(f"=({cell['材料費小計']}+{cell['加工費']}+{cell['償却費']})*${price_col}${at_row['諸経費']}"),
            "材料費合計": Formula(f"={cell['材料費小計']}+{cell['加工費']}+{cell['償却費']}+{cell['諸経費']}"),
            "間接費": Formula(f"={cell['材料費合計']}*${price_col}${at_row['間接費']}"),
            "製造原価": Formula(f"={cell['材料費合計']}+{cell['間接費']}+{cell['直接費']}"),
        }, cell

    for i, p in enumerate(products):
        c, now_c = _column(at_col[i] + 1), _column(at_col[i])  # 変更後・現行の列の名前
        own = registered_own(ws.bom, p)
        annual = annual_of(ws, p)
        amounts = {name: _amount(ws, p, name) for name in SELF_HEADS}
        erp = ws.bom.cost_value(p, CostHead.MATERIAL)
        given = {**{label: amounts[name] for name, label in COST_TEXTS if name in SELF_HEADS},
                 "加工費": own.processing, "償却費": own.amortization, "直接費": own.direct}
        # ずれの式: 材料費小計（ERP）− 積上げ − 品番自身の費目。ERP が無ければ空
        gap = None if erp is None else Formula(f"={now_c}{at_row['材料費小計']}-{now_c}{at_row['積上げ']}"
                                               + "".join(f"-{now_c}{at_row[x]}" for x in own_labels))
        # 現行の列: 材料費小計は ERP の値、ずれはそこから積上げと費目を引く式（現行の数量や費目を打ち直すと補正される）。
        # 変更後の列は現行の列のセルを見る（変更後だけ打てば、その製品だけ変わる）
        now_values, now_cell = costs(now_c, now_col, {**given, ADJUST: gap})
        if erp is not None:
            now_values["材料費小計"] = erp
        values, cell = costs(c, price_col, {k: None if v is None else Formula(f"={now_cell[k]}")
                                            for k, v in {**given, ADJUST: now_values[ADJUST]}.items()})
        values["差"] = Formula(f"={cell['製造原価']}-{now_cell['製造原価']}")
        values["差（%）"] = Formula(f'=IF({now_cell["製造原価"]}=0,"",{cell["差"]}/{now_cell["製造原価"]})')
        for name, value in now_values.items():
            lines[name][at_col[i] - 1] = value
        values["年間台数"] = annual
        values["年間の影響"] = Formula(f'=IF(OR({cell["差"]}="",{cell["年間台数"]}=""),"",{cell["差"]}*{cell["年間台数"]})')
        for name, line in lines.items():
            line[at_col[i]] = values[name]
        for name, why in (("償却費", "償却費が未登録（0 として計算）"), ("直接費", "直接費が未登録（0 として計算）"),
                          ("年間台数", "年間台数が未登録")):
            if values[name] is None:
                marks[(foot + labels.index(name), at_col[i])] = (BAD_FILL, why)
    rows += [lines[name] for name in labels]
    shown = [h for name in head[grid_left:] for h in (f"現行\n{name}", name)]
    names = [*head[:code], "品番（現行）", *head[code:grid_left], *PRICE_COLUMNS, *shown]
    now_cols = [c - 1 for c in at_col]  # 製品ごとの現行の列（0 から）
    refs = {code, left, *now_cols}  # 比べる元（現行）の列
    splits = {left, first, *now_cols}  # 左に太い線を引く列（まとまりの境）
    widths = WIDTHS if balloon else WIDTHS[2:]
    foot_cols = [*at_col, *now_cols]  # 下の行に値を置く列
    paint = _painter(total, bottom, refs, splits, left, foot_cols, {at_row[n]: n for n in labels}, code + 2, widths)
    style = SheetStyle(marks, f"{_column(first + 1)}2", formats, rules=rules, paint=paint)
    return (GRID if balloon else GRID_FLAT, names, rows, style), grid_rows


ITEM_HEAD = ["品番", "名称", "仕様", "材料", "年間台数", "最終見積日", "材料費"]
# 製品一覧の列。どれも原価の表（ERP）の値をそのまま出す（式は無い）
OWN_LABELS = [label for name, label in COST_TEXTS if name in SELF_HEADS]
PRODUCT_HEAD = ["品番", "名称", "年間台数", "最終見積日", *OWN_LABELS, OWN, OTHERS, "材料費", "加工費", "償却費", "諸経費", "材料費合計",
                "間接費", "直接費", "製造原価"]


def _item_sheets(ws: Workspace, products: list[str], parts: list[list[Any]]) -> list[Sheet]:
    """製品一覧と部品一覧の2枚。parts は構成に出てくる品番の行（品番・名称・仕様・…）。値は原価の表のまま（未登録は空）。"""
    made = [[p, ws.bom.items[p].name, annual_of(ws, p), ws.attribute(p, "quoted") or None,
             *(_amount(ws, p, n) for n in (*SELF_HEADS, "own_material", "others_material")),
             ws.bom.cost_value(p, CostHead.MATERIAL),
             *(ws.bom.cost_value(p, h) for h in (CostHead.PROCESSING, CostHead.AMORTIZATION, CostHead.ADJUSTMENT)),
             _amount(ws, p, "material_total"),
             *(ws.bom.cost_value(p, h) for h in (CostHead.INDIRECT, CostHead.DIRECT, CostHead.MANUFACTURING))]
            if p in ws.bom.items else [p] + [None] * (len(PRODUCT_HEAD) - 1) for p in products]
    marks: dict[tuple[int, int], tuple[str, str | None]] = {}
    bought = [[code, name, spec or None, ws.attribute(code, "stuff") or None, annual_of(ws, code), ws.attribute(code, "quoted") or None,
               ws.bom.cost_value(code, CostHead.MATERIAL) if code in ws.bom.items else None]
              for code, name, spec, *_ in parts]
    # 最終見積日が OLD_QUOTE_DAYS 日より前なら色（単価が目安でしかない印）
    today, old = date.today(), (OLD_FILL, f"見積から{OLD_QUOTE_DAYS}日より前")
    at_made, at_bought = PRODUCT_HEAD.index("最終見積日"), ITEM_HEAD.index("最終見積日")
    marks.update({(i, at_made): old for i, row in enumerate(made) if _is_old(row[at_made], today)})
    bought_marks = {(i, at_bought): old for i, row in enumerate(bought) if _is_old(row[at_bought], today)}
    return [(PRODUCTS, PRODUCT_HEAD, made, SheetStyle(marks)), (PARTS, ITEM_HEAD, bought, SheetStyle(bought_marks))]


def _with_stuff(ws: Workspace, head: list[str], grid: list[Any], code: int) -> tuple[list[str], list[Any]]:
    """仕様の右に、品目の材料の列を足す（製品・組立品は空の見込み）。code は品番の列（0 から）。"""
    at = head.index("仕様") + 1
    rows = [g._replace(values=[*g.values[:at], ws.attribute(g.values[code], "stuff") or None, *g.values[at:]],
                       marks={(c + 1 if c >= at else c): m for c, m in g.marks.items()}) for g in grid]
    return [*head[:at], "材料", *head[at:]], rows


def _without_balloon(head: list[str], grid: list[Any]) -> tuple[list[str], list[Any]]:
    """風船・サブ番号の列を除き、同じ品番の行を1行にまとめて製品ごとの数量を足す。並びは品番の順。"""
    width = len(GRID_LEFT)
    merged: dict[str, Any] = {}
    for g in grid:
        values = g.values[2:]
        part = values[0]
        if part not in merged:
            merged[part] = g._replace(values=list(values), marks={c - 2: m for c, m in g.marks.items() if c >= 2})
            continue
        row = merged[part].values
        for i, q in enumerate(values[width - 2:], width - 2):
            if q is not None:
                row[i] = q if row[i] is None else row[i] + q
        for c, m in g.marks.items():
            if c >= 2:
                merged[part].marks.setdefault(c - 2, m)
    return head[2:], [merged[p] for p in sorted(merged, key=str)]


def _amount(ws: Workspace, code: str, name: str) -> Decimal | None:
    """原価の表から取り込んだ金額の項目。空と、数字として読めない物は None（空として計算）。"""
    text = (ws.attribute(code, name) or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        return None


def _is_old(quoted: str | None, today: date) -> bool:
    """最終見積日が OLD_QUOTE_DAYS 日より前か。日付として読めない物は古いとしない。"""
    if not quoted:
        return False
    try:
        day = datetime.strptime(str(quoted).strip()[:10].replace("/", "-"), "%Y-%m-%d").date()
    except ValueError:
        return False
    return (today - day).days > OLD_QUOTE_DAYS


def _painter(total: int, bottom: int, refs: set[int], splits: set[int], left: int, at_col: list[int],
             foot: dict[int, str], name: int, widths: list[int]) -> Callable[[Any], None]:
    """構成と原価のシートの色・罫線・数の書式・幅。列は 0 から、行は Excel の行番号。"""

    def paint(sheet: Any) -> None:
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

        def fill(color: str) -> Any:
            return PatternFill("solid", fgColor=color)

        thin, split = Side(style="thin", color=LINE), Side(style="medium", color=SPLIT)
        borders = {c: Border(left=split if c in splits else thin, right=thin, top=thin, bottom=thin) for c in range(total)}
        top_borders = {c: Border(left=split if c in splits else thin, right=thin, top=split, bottom=thin) for c in range(total)}
        head_font, ref_font, bold = Font(bold=True, color="FFFFFF"), Font(color=REF_FONT), Font(bold=True)
        head_fill, head_ref, ref_fill = fill(HEAD_FILL), fill(HEAD_REF_FILL), fill(REF_FILL)
        calc_fill, total_fill = fill(CALC_FILL), fill(TOTAL_FILL)
        money = {left, left + 1, left + 2}
        for c in range(total):
            cell = sheet.cell(row=1, column=c + 1)
            cell.fill, cell.font, cell.border = head_ref if c in refs else head_fill, head_font, borders[c]
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        sheet.row_dimensions[1].height = 45
        for r in range(2, bottom + 1):
            for c in range(total):
                cell = sheet.cell(row=r, column=c + 1)
                cell.border = borders[c]
                if c in refs:
                    cell.fill, cell.font = ref_fill, ref_font
                elif c == left + 2:
                    cell.fill = calc_fill
                if c in money:
                    cell.number_format = MONEY
        for r, label in foot.items():
            strong = label in TOTALS
            cells = [name, *at_col]
            for c in cells:
                cell = sheet.cell(row=r, column=c + 1)
                cell.border = top_borders[c] if strong else borders[c]
                cell.fill = total_fill if strong else calc_fill
                if strong or label in RESULTS or c == name:
                    cell.font = bold
                if c != name:
                    cell.number_format = {"年間台数": "#,##0", "差（%）": PERCENT}.get(label, MONEY)
        for c in range(total):
            sheet.column_dimensions[_column(c + 1)].width = widths[c] if c < len(widths) else 12

    return paint


def default_out(source: Path) -> Path:
    return source.with_name(f"構成原価_{datetime.now():%Y%m%d-%H%M%S}.xlsx")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bomcost.sheet", description="製品品番の一覧から、構成と原価の Excel を出す")
    parser.add_argument("--db", required=True, type=Path, help="画面で部品表を取り込んだ SQLite のファイル")
    parser.add_argument("codes", type=Path, help="製品品番の一覧（.txt・.csv・.xlsx。1列目を読む）")
    parser.add_argument("--out", type=Path, help="出す Excel（既定は一覧と同じフォルダに 構成原価_日時.xlsx）")
    parser.add_argument("--no-open", action="store_true", help="出した Excel を開かない")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print(f"部品表の DB がありません: {args.db}（先に画面を開いて部品表を取り込んでください）", file=sys.stderr)
        return 1
    try:
        settings.load(args.db)
        codes = read_codes(args.codes)
        conn = sqlite3.connect(str(args.db))
        try:
            store = StudyStore(conn)
            if store.drop_old_bom():
                print("設定が変わったので、取り込んだ部品表を消しました。画面で取り込み直してください", file=sys.stderr)
                return 1
            if not store.load_bom().items:
                print("部品表が入っていません。先に画面で部品表を取り込んでください", file=sys.stderr)
                return 1
            if not codes:
                print(f"品番の一覧が空です: {args.codes}", file=sys.stderr)
                return 1
            data = save_workbook(write_sheets(build(store, codes)))
        finally:
            conn.close()
        out = args.out or default_out(args.codes)
        out.write_bytes(data)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(out)
    if not args.no_open and hasattr(os, "startfile"):
        os.startfile(out)  # Windows だけ（Excel で開く）
    return 0


if __name__ == "__main__":
    sys.exit(main())
