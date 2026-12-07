"""製品品番の一覧から、構成と原価の Excel を1冊出す（画面を通さず、検討も作らない入口）。

使い方:
    python -m bomcost.sheet --db bom-cost.sqlite <品番の一覧> [--out <xlsx>] [--no-open]

品番の一覧は、1行に1品番のテキスト（.txt）か、1列目に品番を並べた .csv・.xlsx（1行目が見出しでもよい）。
部品表は画面の取り込みで入れた物を読むだけ。出す Excel のシート:
    構成と原価   ⑧の形（風船・品番（現行）・品番・名称…・単価・製品ごとの数量）。品番・単価を打ち替えると色が付く。
                 下の材料費小計は ERP の製品の材料費を正にし、単価 × 数量の縦の合計（積上げ）の打ち替えた分だけ足す。
                 そこから製造原価・現行との差・年間の影響までを式で出す
    構成・品目   全階層の構成と、出てくる品番（画面の［構成Excel］と同じ）
    計算条件     出力日時・取り込んだ日時・率・年間台数の出どころ
    確認         見つからない品番・単価の分からない部品・登録の無い費目など
"""

import argparse
import csv
import io
import os
import sqlite3
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from . import settings
from .formula import Head, breakdown, registered_own
from .importer import decode_csv_bytes, load_openpyxl, save_workbook
from .model import CostHead
from .study import PlanInfo, Prices, StudyStore, Workspace, annual_of, known_code
from .studyapi import BAD_FILL, GRID_LEFT, OWN_FILL, Formula, Sheet, SheetStyle, _rewrite_grid, imported_rows, whole_structure, write_sheets

PLAN = "A"
PERCENT = "0.0%"
# 構成と原価のシートで、左の列（風船〜状態）の後ろに足す列
PRICE_COLUMNS = ["単価（現行）", "単価", "単価の差"]
CODE = 2  # 格子の品番の列（0 から）。その左に品番（現行）の列を足す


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
    if products:
        sheets.append(_grid(ws, products, rates, checks))
        sheets += [("構成（全階層）" if name == "構成" else name, head, rows) for name, head, rows in whole_structure(ws, PLAN)]
    conditions = [["出力", None, "出力日時", datetime.now().replace(microsecond=0).isoformat(sep=" "), None],
                  ["出力", None, "品番の一覧", source or None, None],
                  *imported_rows(store.imported_at()),
                  ["率", None, "諸経費", rates.adjustment, None], ["率", None, "間接費", rates.indirect, None]]
    for p in products:
        annual = annual_of(ws, p)
        conditions.append(["年間台数", p, None, annual, "部品表" if annual is not None else "未登録"])
    sheets.append(("計算条件", ["種類", "対象", "項目", "値", "備考"], conditions))
    sheets.append(("確認", ["種類", "品番", "内容"], checks or [["なし", None, "確かめることはありません"]]))
    return sheets


def _grid(ws: Workspace, products: list[str], rates: settings.Rates, checks: list[list[Any]]) -> Sheet:
    """構成と原価のシート。上は⑧の形の格子（単価の列を足す）、下は製品ごとの費目を式で積む。"""
    head, grid = _rewrite_grid(ws, PLAN, products)
    prices = Prices(ws.bom)
    grid_left = len(GRID_LEFT)  # 格子の左の列（風船〜状態）の数
    left = grid_left + 1  # 品番（現行）の列を足した数
    first = left + len(PRICE_COLUMNS)  # 製品の列の始まり（0 から）
    code_now_col, code_col = _column(CODE + 1), _column(CODE + 2)  # 品番（現行）・品番の列の名前
    price_col, now_col = _column(left + 2), _column(left + 1)  # 単価・単価（現行）の列の名前
    top, bottom = 2, len(grid) + 1  # 格子の行（Excel の行番号）
    rows: list[list[Any]] = []
    marks: dict[tuple[int, int], tuple[str, str | None]] = {}
    unknown: dict[str, list[str]] = {}
    built_now = [Decimal(0)] * len(products)  # 打ち替える前の積上げ（単価 × 数量の縦の合計）
    for at, g in enumerate(grid):
        part = g.values[CODE]
        price = prices.of(part) if part in ws.bom.items else None
        value = None if price is None else price.value
        r = at + top
        diff = Formula(f'=IF(OR({now_col}{r}="",{price_col}{r}="",{now_col}{r}={price_col}{r}),"",{price_col}{r}-{now_col}{r})')
        rows.append([*g.values[:CODE + 1], *g.values[CODE:grid_left], value, value, diff, *g.values[grid_left:]])
        for i, q in enumerate(g.values[grid_left:]):
            if value is not None and q:
                built_now[i] += value * Decimal(str(q))
        for col, mark in g.marks.items():
            marks[(at, col if col < CODE else col + 1 if col < grid_left else col + 1 + len(PRICE_COLUMNS))] = mark
        if price is None or price.value is None or not price.full:
            note = "単価が分からない（0 として足す）" if value is None else "中に単価の分からない部品がある"
            for col in (left, left + 1):
                marks[(at, col)] = (BAD_FILL, note)
            users = [p for p, q in zip(products, g.values[grid_left:]) if q]
            unknown.setdefault(part, []).extend(users)
    # 品番・単価を打ち替えると、その行のセルに色が付く（Excel の条件付き書式）
    rules = [(f"{code_col}{top}:{code_col}{bottom}", f'AND(${code_now_col}{top}<>"",${code_col}{top}<>${code_now_col}{top})', OWN_FILL),
             (f"{price_col}{top}:{price_col}{bottom}", f'AND(${now_col}{top}<>"",${price_col}{top}<>${now_col}{top})', OWN_FILL)]
    for part, users in unknown.items():
        checks.append(["単価が分からない" if prices.of(part).value is None else "単価の一部が分からない", part,
                       "使う製品: " + "・".join(dict.fromkeys(users))])
    # 下の行: 1行あけて、名称の列に費目の名前、単価の列に率、製品の列に値か式
    foot = len(rows) + 1  # 見出しを除いた行の位置（0 から）で、1行あけた次
    # 材料費小計は ERP の製品の値を正にし、打ち替えた分だけ積上げの差を足す（積上げは製品自身にかかる分を含まないため）
    labels = ["積上げ", "積上げ（現行）", "製品の材料費（ERP）", "製品自身の分", "材料費小計", "加工費", "償却費", "諸経費", "材料費合計",
              "間接費", "直接費", "製造原価", "製造原価（現行）", "差", "年間台数", "年間の影響"]
    at_row = {name: foot + i + top for i, name in enumerate(labels)}  # Excel の行番号
    rows.append([None] * (first + len(products)))
    lines = {name: [None] * first for name in labels}
    for name, line in lines.items():
        line[CODE + 2] = settings.word(name)  # 名称の列（費目の名前は設定の語に読み替える。部品の名称の列なので、列ごとには読み替えない）
    lines["諸経費"][left], lines["諸経費"][left + 1] = "率", rates.adjustment
    lines["間接費"][left], lines["間接費"][left + 1] = "率", rates.indirect
    formats = {(foot + labels.index(n), left + 1): PERCENT for n in ("諸経費", "間接費")}
    for i, p in enumerate(products):
        c = _column(first + i + 1)
        own = registered_own(ws.bom, p)
        material = prices.of(p)
        now = None if material.value is None else breakdown(material.value, own, rates=rates).value(Head.MANUFACTURING)
        annual = annual_of(ws, p)
        cell = {name: f"{c}{at_row[name]}" for name in labels}
        erp = ws.bom.cost_value(p, CostHead.MATERIAL)
        values = {
            "積上げ": Formula(f"=SUMPRODUCT(${price_col}${top}:${price_col}${bottom},{c}{top}:{c}{bottom})"),
            "積上げ（現行）": built_now[i],
            "製品の材料費（ERP）": erp,
            "製品自身の分": Formula(f'=IF({cell["製品の材料費（ERP）"]}="","",{cell["製品の材料費（ERP）"]}-{cell["積上げ（現行）"]})'),
            "材料費小計": Formula(f'=IF({cell["製品の材料費（ERP）"]}="",{cell["積上げ"]},'
                             f'{cell["製品の材料費（ERP）"]}+{cell["積上げ"]}-{cell["積上げ（現行）"]})'),
            "加工費": own.processing, "償却費": own.amortization,
            "諸経費": Formula(f"=({cell['材料費小計']}+{cell['加工費']}+{cell['償却費']})*${price_col}${at_row['諸経費']}"),
            "材料費合計": Formula(f"={cell['材料費小計']}+{cell['加工費']}+{cell['償却費']}+{cell['諸経費']}"),
            "間接費": Formula(f"={cell['材料費合計']}*${price_col}${at_row['間接費']}"),
            "直接費": own.direct,
            "製造原価": Formula(f"={cell['材料費合計']}+{cell['間接費']}+{cell['直接費']}"),
            "製造原価（現行）": now,
            "差": Formula(f'=IF({cell["製造原価（現行）"]}="","",{cell["製造原価"]}-{cell["製造原価（現行）"]})'),
            "年間台数": annual,
            "年間の影響": Formula(f'=IF(OR({cell["差"]}="",{cell["年間台数"]}=""),"",{cell["差"]}*{cell["年間台数"]})'),
        }
        for name, line in lines.items():
            line.append(values[name])
        for name, why in (("償却費", "償却費が未登録（0 として計算）"), ("直接費", "直接費が未登録（0 として計算）"),
                          ("年間台数", "年間台数が未登録")):
            if values[name] is None:
                marks[(foot + labels.index(name), first + i)] = (BAD_FILL, why)
                checks.append([why.split("（")[0], p, why])
        if erp is None:
            marks[(foot + labels.index("製品の材料費（ERP）"), first + i)] = (BAD_FILL, "製品の材料費が未登録（積上げで計算）")
            checks.append(["製品の材料費が未登録", p, "原価の表に製品の材料費が無く、材料費小計は積上げで計算する"])
    rows += [lines[name] for name in labels]
    names = [*head[:CODE], "品番（現行）", *head[CODE:grid_left], *PRICE_COLUMNS, *head[grid_left:]]
    return "構成と原価", names, rows, SheetStyle(marks, f"{_column(first + 1)}2", formats, rules=rules)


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
