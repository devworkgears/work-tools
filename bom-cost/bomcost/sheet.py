"""製品品番の一覧から、構成と原価の Excel を1冊出す（画面を通さず、検討も作らない入口）。

使い方:
    python -m bomcost.sheet --db bom-cost.sqlite <品番の一覧> [--out <xlsx>] [--no-open]

品番の一覧は、1行に1品番のテキスト（.txt）か、1列目に品番を並べた .csv・.xlsx（1行目が見出しでもよい）。
部品表は画面の取り込みで入れた物を読むだけ。出す Excel のシート:
    構成と原価   ⑧の形（風船・品番（現行）・品番・名称…・単価・製品ごとの数量）。品番・単価を打ち替えると色が付く。
                 下の材料費小計は、単価 × 数量の縦の合計（積上げ）＋ 品番自身の費目（積上げ（現行）が 0 の製品だけ ERP ＋ 積上げ）。
                 材料費（ERP）は見比べるための行。そこから製造原価・現行との差・年間の影響までを式で出す。
                 数量を打ち替えると、隠したシート（現行）と比べて色が付く
    品目（製品） 製品の費目（式）と、ERP の材料費との見比べ（自身・自身以外・積上げ（現行）・ERP との差。合わない所に色）
    構成と原価（2列） 同じ中身で、製品ごとに現行と変更後の数量の2列を並べる（現行の列は灰色）
    構成と原価（風船なし） 風船・サブ番号を除き、同じ品番を1行にまとめて数量を足した形（比べ方は構成と原価と同じ）
    品目（部品） 全階層の構成に出てくる部品
    計算条件     出力日時・取り込んだ日時・率・年間台数の出どころ
    確認         見つからない品番・単価の分からない部品・登録の無い費目など
    現行・現行（風船なし） 構成と原価・構成と原価（風船なし）の格子の、出した時の写し（隠したシート）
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
from typing import Any, Callable, NamedTuple, Sequence

from . import settings
from .formula import Head, breakdown, registered_own
from .importer import decode_csv_bytes, load_openpyxl, save_workbook
from .model import CostHead, split_balloon
from .study import COST_TEXTS, SELF_HEADS, PlanInfo, Prices, StudyStore, Workspace, annual_of, known_code
from .studyapi import (BAD_FILL, GRID_LEFT, OWN_FILL, Formula, GridRow, Sheet, SheetStyle, _rewrite_grid, imported_rows, whole_structure,
                       write_sheets)

PLAN = "A"
PERCENT = "0.0%"
# 構成と原価のシートで、左の列（風船〜状態）の後ろに足す列
PRICE_COLUMNS = ["単価（現行）", "単価", "単価の差"]
OLD_QUOTE_DAYS = 365  # 品目の最終見積日がこれより前なら色を付ける
OLD_FILL = "FCE4D6"  # 古い見積の色
CODE = 2  # 格子の品番の列（0 から）。その左に品番（現行）の列を足す
GRID, GRID_PAIR = "構成と原価", "構成と原価（2列）"  # 数量の打ち替えを、隠したシートと比べて見せる形と、現行の列と並べて見せる形
GRID_FLAT = "構成と原価（風船なし）"  # 風船を除き、同じ品番を1行にまとめた形（比べ方は GRID と同じ）
GRID_DEEP = "構成と原価（全階層）"  # 組立品の下の段を差し込み、行のグループで畳んだ形（比べ方は GRID と同じ）
NOW_SHEET, NOW_FLAT, NOW_DEEP = "現行", "現行（風船なし）", "現行（全階層）"  # 格子の打ち替える前の写し（隠す）
# 見た目: 見出しは濃い色、比べる元（現行）は灰色、式で出す所は薄い青、合計の行は少し濃い青。打つ所は白
HEAD_FILL, HEAD_REF_FILL = "3B4A5A", "7F8C99"
REF_FILL, REF_FONT = "F2F2F2", "7F7F7F"
CALC_FILL, TOTAL_FILL = "EEF3F8", "DCE6F1"
LINE, SPLIT = "BFBFBF", "595959"
MONEY = "#,##0.00;[Red]-#,##0.00"
TOTALS = ("材料費小計", "材料費合計", "製造原価")  # 上に太い線を引いて濃くする行
RESULTS = ("差", "年間の影響")  # 太字にする行
ERP = "材料費（ERP）"  # 製品の材料費（原価の表の値）。見比べる元（積上げ（現行）が 0 の製品だけ材料費小計の土台）
OTHERS, OWN = "材料費（自身以外）", "材料費（自身）"  # 材料費のうち子から来る分と、品番自身の分（原価の表の見出しと同じ語）
CENT = Decimal("0.005")  # 合う・合わないを見る時の許し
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


def build(store: StudyStore, codes: Sequence[str], source: str = "") -> list[Sheet]:
    """品番の一覧から、出すシートの並び。部品表に無い品番と、構成の無い品番は確認のシートに回す。"""
    bom = store.load_bom()
    checks: list[list[Any]] = []
    products: list[str] = []
    if codes and codes[0] not in bom.items and not any(ch.isdigit() for ch in codes[0]):
        codes = codes[1:]  # 数字の無い1つ目は見出し（「品番」など）とみる
    for text in codes:
        try:
            code = known_code(text, bom.items)
        except (ValueError, TypeError):
            checks.append(["読めない", text, "品番として読めない"])
            continue
        if code not in bom.items:
            checks.append(["部品表に無い", text, "取り込んだ部品表に無い品番"])
        elif not bom.children(code):
            checks.append(["構成が無い", code, "子の無い品番（部品）なので、列に出さない"])
        elif code not in products:
            products.append(code)
    ws = Workspace(number="", version=None, header={}, targets=products, main_product=None, plans=[PlanInfo(PLAN)],
                   changes=[], conditions={}, bom=bom, attributes=store.load_attributes())
    rates = ws.use_rates()
    sheets: list[Sheet] = []
    now_sheet: list[Sheet] = []
    conditions = [["出力", None, "出力日時", datetime.now().replace(microsecond=0).isoformat(sep=" "), None],
                  ["出力", None, "品番の一覧", source or None, None],
                  *imported_rows(store.imported_at()),
                  ["率", None, "諸経費", rates.adjustment, None], ["率", None, "間接費", rates.indirect, None]]
    rate_cells = (f"'計算条件'!$D${len(conditions)}", f"'計算条件'!$D${len(conditions) + 1}")  # 見出しの1行を足した行番号
    if products:
        grid, grid_rows = _grid(ws, products, rates, checks, now_sheet=NOW_SHEET)
        flat, flat_rows = _grid(ws, products, rates, [], balloon=False, now_sheet=NOW_FLAT)
        deep, deep_rows = _grid(ws, products, rates, [], now_sheet=NOW_DEEP, levels=True)
        sheets += [grid, _grid(ws, products, rates, [], pair=True)[0], flat, deep]
        now_sheet = [(name, g[1], [[None if isinstance(v, Formula) else v for v in r] for r in found], SheetStyle(hidden=True))
                     for name, g, found in ((NOW_SHEET, grid, grid_rows), (NOW_FLAT, flat, flat_rows), (NOW_DEEP, deep, deep_rows))]
        items = next(rows for name, _, rows in whole_structure(ws, PLAN) if name == "品目")
        sheets += _item_sheets(ws, products, items, rate_cells, checks)
    for p in products:
        annual = annual_of(ws, p)
        conditions.append(["年間台数", p, None, annual, "部品表" if annual is not None else "未登録"])
    sheets.append(("計算条件", ["種類", "対象", "項目", "値", "備考"], conditions))
    sheets.append(("確認", ["種類", "品番", "内容"], checks or [["なし", None, "確かめることはありません"]]))
    return sheets + now_sheet


def _grid(ws: Workspace, products: list[str], rates: settings.Rates, checks: list[list[Any]],
          pair: bool = False, balloon: bool = True, now_sheet: str = "", levels: bool = False) -> tuple[Sheet, list[list[Any]]]:
    """構成と原価のシートと、格子の行（下の行を除く）。上は⑧の形の格子（単価の列を足す）、下は製品ごとの費目を式で積む。

    数量の打ち替えの見せ方は2通り。pair が偽なら製品ごとに1列で、隠したシート（現行）の同じ行と比べて色を付ける
    （行の位置は右端の畳んだ列が持つので、行を足しても並べ替えてもずれない。足した行は数量に色）。
    pair が真なら製品ごとに現行と変更後の2列を並べる（現行の列は灰色で、畳まない）。
    balloon が偽なら風船・サブ番号の列を除き、同じ品番の行を1行にまとめて数量を足す（品番の順）。
    now_sheet は pair が偽の時に比べる隠したシートの名前。
    levels が真なら、組立品の下の段を差し込んで行のグループで畳む（左に段の列、状態の右に親あたり数量の列。
    製品の数量は1段目だけ）。組立品の単価は、登録の単価に、すぐ下の段の 単価 × 親あたり数量 の合計の打ち替えた分だけを足す式
    （部品の内訳は入れ方がそろっていないので、内訳には頼らず差だけを上へ伝える）。
    """
    head, grid = _rewrite_grid(ws, PLAN, products)
    if not balloon:
        head, grid = _without_balloon(head, grid)
    code = CODE if balloon else CODE - 2  # 品番（現行）の列（0 から）
    head, grid = _with_stuff(ws, head, grid, code)
    prices = Prices(ws.bom)
    deep = _Deep()
    if levels:
        head, grid, deep = _with_levels(ws, prices, head, grid, code, len(products))
        code += 1
    grid_left = len(head) - len(products)  # 格子の左の列（風船〜状態）の数
    left = grid_left + 1  # 品番（現行）の列を足した数
    first = left + len(PRICE_COLUMNS)  # 製品の列の始まり（0 から）
    width = 2 if pair else 1  # 製品1つの列の数
    at_col = [first + i * width + width - 1 for i in range(len(products))]  # 製品ごとの、打つ列（0 から）
    key = first + len(products) * width  # pair が偽の時の、現行の行の番号の列（0 から）
    code_now_col, code_col = _column(code + 1), _column(code + 2)  # 品番（現行）・品番の列の名前
    price_col, now_col = _column(left + 2), _column(left + 1)  # 単価・単価（現行）の列の名前
    top, bottom = 2, len(grid) + 1  # 格子の行（Excel の行番号）
    rows: list[list[Any]] = []
    marks: dict[tuple[int, int], tuple[str, str | None]] = {}
    unknown: dict[str, list[str]] = {}
    built_now = [Decimal(0)] * len(products)  # 打ち替える前の積上げ（単価 × 数量の縦の合計）
    per = _column(grid_left + 1)  # levels の時の、親あたり数量の列の名前
    for at, g in enumerate(grid):
        part = g.values[code]
        r = at + top
        price = prices.of(part) if part in ws.bom.items else None
        now_value: Any = None if price is None else price.value
        value: Any = now_value
        if at in deep.blocks:
            # 組立品: 登録の単価 ＋（すぐ下の段の 単価 × 親あたり数量 の合計 − 打ち替える前のその合計）。中の内訳には頼らず、差だけを上へ
            lv, start, end, built = deep.blocks[at]
            new = (f"SUMPRODUCT(($A${start + top}:$A${end + top}={lv + 1})*{price_col}{start + top}:{price_col}{end + top}"
                   f"*{per}{start + top}:{per}{end + top})")
            value = Formula(f"={new}" if now_value is None else f"={now_col}{r}+{new}-{built}")
        diff = Formula(f'=IF(OR({now_col}{r}="",{price_col}{r}="",{now_col}{r}={price_col}{r}),"",{price_col}{r}-{now_col}{r})')
        quantities = g.values[grid_left:]
        cells = [q for q in quantities for _ in range(width)] + ([] if pair else [r])
        rows.append([*g.values[:code + 1], *g.values[code:grid_left], now_value, value, diff, *cells])
        for i, q in enumerate(quantities):
            if now_value is not None and q:
                built_now[i] += now_value * Decimal(str(q))
        for col, mark in g.marks.items():
            marks[(at, col if col < code else col + 1 if col < grid_left else at_col[col - grid_left])] = mark
        if price is None or price.value is None or not price.full:
            note = "単価が分からない（0 として足す）" if now_value is None else "中に単価の分からない部品がある"
            for col in (left, left + 1):
                marks[(at, col)] = (BAD_FILL, note)
            users = [p for p, q in zip(products, g.values[grid_left:]) if q]
            unknown.setdefault(part, []).extend(users)
    # 品番・単価を打ち替えると、その行のセルに色が付く（Excel の条件付き書式）
    rules = [(f"{code_col}{top}:{code_col}{bottom}", f'AND(${code_now_col}{top}<>"",${code_col}{top}<>${code_now_col}{top})', OWN_FILL),
             (f"{price_col}{top}:{price_col}{bottom}", f'AND(${now_col}{top}<>"",${price_col}{top}<>${now_col}{top})', OWN_FILL)]
    # 数量を打ち替えると色が付く
    if products and pair:
        for c in at_col:
            new, old = _column(c + 1), _column(c)
            rules.append((f"{new}{top}:{new}{bottom}", f"{new}{top}<>{old}{top}", OWN_FILL))
    elif products:
        p1, pn, k = _column(first + 1), _column(first + len(products)), _column(key + 1)
        for a, b in ((p1, pn), *([(per, per)] if levels else [])):
            rules += [(f"{a}{top}:{b}{bottom}", f"AND(${k}{top}<>\"\",{a}{top}<>INDEX('{now_sheet}'!{a}:{a},${k}{top}))", OWN_FILL),
                      (f"{a}{top}:{b}{bottom}", f'AND(${k}{top}="",{a}{top}<>"")', OWN_FILL)]
    for part, users in unknown.items():
        checks.append(["単価が分からない" if prices.of(part).value is None else "単価の一部が分からない", part,
                       "使う製品: " + "・".join(dict.fromkeys(users))])
    # 下の行: 1行あけて、名称の列に費目の名前、単価の列に率、製品の列に値か式
    foot = len(rows) + 1  # 見出しを除いた行の位置（0 から）で、1行あけた次
    # 材料費小計は 積上げ ＋ 品番自身の費目（積上げは製品自身にかかる分を含まないため）。積上げ（現行）が 0 の製品だけ、
    # ERP の材料費 ＋ 積上げ（足した部品の分だけ差になる）。ERP の材料費は見比べるための行で、ERP とのずれは品目（製品）で見る
    own_labels = [label for name, label in COST_TEXTS if name in SELF_HEADS]
    # pair の時は、現行の列にも同じ式で出し、差は 変更後 − 現行（どのセルを打ち替えても差に効く。製造原価（現行）の行は要らない）
    labels = ["積上げ", ERP, *own_labels, "材料費小計", "加工費", "償却費", "諸経費", "材料費合計", "間接費", "直接費", "製造原価",
              *([] if pair else ["製造原価（現行）"]), "差", "年間台数", "年間の影響"]
    at_row = {name: foot + i + top for i, name in enumerate(labels)}  # Excel の行番号
    grid_rows = list(rows)
    total = key + (0 if pair else 1)  # 列の数
    rows.append([None] * total)
    lines: dict[str, list[Any]] = {name: [None] * total for name in labels}
    for name, line in lines.items():
        line[code + 2] = settings.word(name)  # 名称の列（費目の名前は設定の語に読み替える。部品の名称の列なので、列ごとには読み替えない）
    lines["諸経費"][left], lines["諸経費"][left + 1] = "率", rates.adjustment
    lines["間接費"][left], lines["間接費"][left + 1] = "率", rates.indirect
    formats = {(foot + labels.index(n), left + 1): PERCENT for n in ("諸経費", "間接費")}
    def costs(c: str, price: str, given: dict[str, Any], on_erp: bool) -> tuple[dict[str, Any], dict[str, str]]:
        """1つの列（c）の積上げから製造原価まで。price は単価の列、given は原価の表から来る行の値か式。"""
        cell = {name: f"{c}{at_row[name]}" for name in labels}
        return {
            "積上げ": Formula(f"=SUMPRODUCT(${price}${top}:${price}${bottom},{c}{top}:{c}{bottom})"),
            **given,
            "材料費小計": Formula(f"={cell[ERP]}+{cell['積上げ']}" if on_erp else
                             "=" + "+".join(cell[x] for x in ("積上げ", *own_labels))),
            "諸経費": Formula(f"=({cell['材料費小計']}+{cell['加工費']}+{cell['償却費']})*${price_col}${at_row['諸経費']}"),
            "材料費合計": Formula(f"={cell['材料費小計']}+{cell['加工費']}+{cell['償却費']}+{cell['諸経費']}"),
            "間接費": Formula(f"={cell['材料費合計']}*${price_col}${at_row['間接費']}"),
            "製造原価": Formula(f"={cell['材料費合計']}+{cell['間接費']}+{cell['直接費']}"),
        }, cell

    for i, p in enumerate(products):
        c = _column(at_col[i] + 1)
        own = registered_own(ws.bom, p)
        annual = annual_of(ws, p)
        amounts = {name: _amount(ws, p, name, checks) for name in SELF_HEADS}
        erp = ws.bom.cost_value(p, CostHead.MATERIAL)
        on_erp = built_now[i] == 0 and erp is not None  # 積上げ（現行）が 0 の製品は ERP を土台にする
        given = {ERP: erp, **{label: amounts[name] for name, label in COST_TEXTS if name in SELF_HEADS},
                 "加工費": own.processing, "償却費": own.amortization, "直接費": own.direct}
        if pair:
            # 現行の列に原価の表の値と式、変更後の列は現行の列のセルを見る（変更後だけ打てば、その製品だけ変わる）
            now_values, now_cell = costs(_column(at_col[i]), now_col, given, on_erp)
            values, cell = costs(c, price_col, {k: None if v is None else Formula(f"={now_cell[k]}") for k, v in given.items()}, on_erp)
            values["差"] = Formula(f"={cell['製造原価']}-{now_cell['製造原価']}")
            for name, value in now_values.items():
                lines[name][at_col[i] - 1] = value
        else:
            material = erp if on_erp else built_now[i] + sum(amounts[n] or 0 for n in SELF_HEADS)
            values, cell = costs(c, price_col, given, on_erp)
            values["製造原価（現行）"] = breakdown(material, own, rates=rates).value(Head.MANUFACTURING)
            values["差"] = Formula(f'=IF({cell["製造原価（現行）"]}="","",{cell["製造原価"]}-{cell["製造原価（現行）"]})')
        values["年間台数"] = annual
        values["年間の影響"] = Formula(f'=IF(OR({cell["差"]}="",{cell["年間台数"]}=""),"",{cell["差"]}*{cell["年間台数"]})')
        for name, line in lines.items():
            line[at_col[i]] = values[name]
        for name, why in (("償却費", "償却費が未登録（0 として計算）"), ("直接費", "直接費が未登録（0 として計算）"),
                          ("年間台数", "年間台数が未登録")):
            if values[name] is None:
                marks[(foot + labels.index(name), at_col[i])] = (BAD_FILL, why)
                checks.append([why.split("（")[0], p, why])
        if on_erp:
            marks[(foot + labels.index("材料費小計"), at_col[i])] = (OLD_FILL, "積上げ（現行）が 0 なので ERP の材料費 ＋ 積上げ")
    rows += [lines[name] for name in labels]
    shown = head[grid_left:]
    if pair:
        shown = [h for name in shown for h in (f"現行\n{name}", name)]
        fold = []
    else:
        shown = [*shown, "現行の行"]
        fold = [_column(key + 1)]
    names = [*head[:code], "品番（現行）", *head[code:grid_left], *PRICE_COLUMNS, *shown]
    refs = {code, left, *([c - 1 for c in at_col] if pair else [key])}  # 比べる元（現行）の列
    splits = {left, first, *([c - 1 for c in at_col] if pair else [])}  # 左に太い線を引く列（まとまりの境）
    widths = WIDTHS if balloon else WIDTHS[2:]
    if levels:
        widths = [5, *widths[:8], 9, *widths[8:]]
    indent = {at + top: lv - 1 for at, lv in enumerate(deep.levels) if lv > 1}  # Excel の行 → 字下げ（畳む段）
    foot_cols = [*at_col, *([c - 1 for c in at_col] if pair else [])]  # 下の行に値を置く列
    paint = _painter(total, bottom, refs, splits, left, foot_cols, {at_row[n]: n for n in labels}, code + 2, widths, indent, code + 1)
    style = SheetStyle(marks, f"{_column(first + 1)}2", formats, rules=rules, fold=fold, paint=paint, row_fold=indent)
    title = GRID_DEEP if levels else GRID_PAIR if pair else GRID if balloon else GRID_FLAT
    return (title, names, rows, style), grid_rows


ITEM_HEAD = ["品番", "名称", "仕様", "材料", "最終見積日", "年間台数", "材料費", "製造原価"]
# 品目（製品）の列。材料費から製造原価までは式（率は計算条件のシートを見る）。右の4列は ERP の材料費との見比べ
ERP_GAP = "ERP との差"  # 材料費（ERP）− 積上げ（現行）− 品番自身の費目。構成と原価の材料費小計が ERP からずれる分
PRODUCT_HEAD = ["品番", "名称", "最終見積日", "年間台数", "材料費", "加工費", "償却費", "諸経費", "材料費合計", "間接費", "直接費", "製造原価",
                OWN, OTHERS, "積上げ（現行）", ERP_GAP]


def _item_sheets(ws: Workspace, products: list[str], parts: list[list[Any]], rate_cells: tuple[str, str],
                 checks: list[list[Any]]) -> list[Sheet]:
    """品目を製品と部品の2枚に分ける。parts は構成に出てくる品番の行（品番・名称・仕様・材料費・製造原価）。
    rate_cells は諸経費と間接費の率のセル（計算条件のシート）。未登録の費目は空（0 として計算）。
    製品は ERP の材料費と、材料費（自身）・材料費（自身以外）・積上げ（現行）を見比べ、合わない所に色を付けて確認に出す。"""
    def extra(code: str) -> list[Any]:
        return [ws.attribute(code, "stuff") or None, ws.attribute(code, "quoted") or None, annual_of(ws, code)]

    adjustment, indirect = rate_cells
    prices = Prices(ws.bom)
    made: list[list[Any]] = []
    marks: dict[tuple[int, int], tuple[str, str | None]] = {}
    col = {name: i for i, name in enumerate(PRODUCT_HEAD)}
    for at, p in enumerate(products):
        r = at + 2
        own = registered_own(ws.bom, p)
        erp = ws.bom.cost_value(p, CostHead.MATERIAL)
        others, self_part = (_amount(ws, p, n, checks) for n in ("others_material", "own_material"))
        heads = sum(_amount(ws, p, n, []) or 0 for n in SELF_HEADS)
        built = sum(((prices.of(line.child).value or 0) * line.quantity for line in ws.bom.children(p)), Decimal(0))
        gap = None if erp is None else erp - built - heads
        made.append([p, ws.bom.items[p].name, ws.attribute(p, "quoted") or None, annual_of(ws, p), prices.of(p).value,
                     own.processing, own.amortization, Formula(f"=(E{r}+F{r}+G{r})*{adjustment}"), Formula(f"=E{r}+F{r}+G{r}+H{r}"),
                     Formula(f"=I{r}*{indirect}"), own.direct, Formula(f"=I{r}+J{r}+K{r}"),
                     self_part, others, built, gap])

        def mark(name: str, kind: str, why: str, fill: str = BAD_FILL) -> None:
            marks[(at, col[name])] = (fill, why)
            checks.append([kind, p, why])

        if erp is None:
            mark("材料費", "製品の材料費が未登録", "原価の表に製品の材料費が無い（部品から積み上げた値。ERP と見比べられない）")
        # レベル1の確かめ: 自身以外は、構成の積上げ（現行）と合うはず。合わない製品は確認してから使う
        if others == 0 and built > 0:
            mark(OTHERS, "購入品の見立て", "購入品の見立て（子があるのに自身以外が 0）")
        elif others is not None and abs(others - built) > CENT:
            mark(OTHERS, "自身以外が積上げと合わない", f"自身以外 {others:,.2f} が構成の積上げ（現行）{built:,.2f} と合わない")
        if self_part is not None and others is not None and erp is not None and abs(self_part + others - erp) > CENT:
            mark(OWN, "自身＋自身以外が材料費と合わない", f"自身＋自身以外 {self_part + others:,.2f} が材料費 {erp:,.2f} と合わない")
        if gap is not None and abs(gap) > CENT:
            mark(ERP_GAP, "ERP との差がある", f"材料費小計（現行）が ERP の材料費と {gap:,.2f} 違う", OLD_FILL)
    bought = [[code, name, spec or None, *extra(code), material, now] for code, name, spec, material, now in parts]
    # 最終見積日が OLD_QUOTE_DAYS 日より前なら色（単価が目安でしかない印）
    today, old = date.today(), (OLD_FILL, f"見積から{OLD_QUOTE_DAYS}日より前")
    at_made, at_bought = PRODUCT_HEAD.index("最終見積日"), ITEM_HEAD.index("最終見積日")
    marks.update({(i, at_made): old for i, row in enumerate(made) if _is_old(row[at_made], today)})
    bought_marks = {(i, at_bought): old for i, row in enumerate(bought) if _is_old(row[at_bought], today)}
    return [("品目（製品）", PRODUCT_HEAD, made, SheetStyle(marks)), ("品目（部品）", ITEM_HEAD, bought, SheetStyle(bought_marks))]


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


class _Deep(NamedTuple):
    """全階層の行の控え。levels は行ごとの段、blocks は組立品の行 → (段, すぐ下の段の始まり, 終わり, 打ち替える前のすぐ下の段の積上げ)。行は 0 から。"""

    levels: list[int] = []
    blocks: dict[int, tuple[int, int, int, Decimal]] = {}


def _amount(ws: Workspace, code: str, name: str, checks: list[list[Any]]) -> Decimal | None:
    """原価の表から取り込んだ金額の項目。空は None、数字として読めない物も None にして確認に出す。"""
    text = (ws.attribute(code, name) or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        label = dict(COST_TEXTS)[name]
        checks.append(["数字として読めない", code, f"{label}「{text}」（空として計算）"])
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


def _with_levels(ws: Workspace, prices: Prices, head: list[str], grid: list[Any], code: int,
                 count: int) -> tuple[list[str], list[Any], _Deep]:
    """1段目の行の下に、組立品の中の段を差し込む（左に段の列、製品の列の前に親あたり数量の列）。count は製品の数。"""
    left = len(head) - count
    rows: list[Any] = []
    deep = _Deep([], {})

    def add(values: list[Any], marks: dict[int, Any], level: int) -> int:
        rows.append(GridRow(values, marks, False))
        deep.levels.append(level)
        return len(rows) - 1

    def expand(parent: str, at: int, level: int, path: frozenset[str]) -> None:
        lines = ws.bom.children(parent, by_balloon=True)
        if not lines or parent in path:
            return
        start = len(rows)
        built = Decimal(0)
        for line in lines:
            item = ws.bom.items.get(line.child)
            values = [level + 1, *split_balloon(line.balloon), line.child, item.name if item else "未登録",
                      item.specification or None if item else None, ws.attribute(line.child, "stuff") or None,
                      item.lifecycle or None if item else None, line.quantity, *([None] * count)]
            child = add(values, {}, level + 1)
            built += (prices.of(line.child).value or 0) * line.quantity
            expand(line.child, child, level + 1, path | {parent})
        deep.blocks[at] = (level, start, len(rows) - 1, built)

    for g in grid:
        values = [1, *g.values[:left], None, *g.values[left:]]
        at = add(values, {(c + 1 if c < left else c + 2): m for c, m in g.marks.items()}, 1)
        expand(g.values[code], at, 1, frozenset())
    return ["段", *head[:left], "親あたり数量", *head[left:]], rows, deep


def _painter(total: int, bottom: int, refs: set[int], splits: set[int], left: int, at_col: list[int],
             foot: dict[int, str], name: int, widths: list[int], indent: dict[int, int] | None = None,
             code: int = 0) -> Callable[[Any], None]:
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
                    cell.number_format = "#,##0" if label == "年間台数" else MONEY
        for r, depth in (indent or {}).items():
            sheet.cell(row=r, column=code + 1).alignment = Alignment(indent=depth)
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
            data = save_workbook(write_sheets(build(store, codes, args.codes.name)), {"計算条件": [1, 3]})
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
