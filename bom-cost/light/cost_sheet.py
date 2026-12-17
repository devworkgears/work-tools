"""
使い方:
    python cost_sheet.py --items 部品マスタ.csv --lines 構成マスタ.csv --costs 原価.csv --volumes 年間台数.csv \
        --adjustment 10 --indirect 20 --out 構成原価.xlsx [--whole] PR1001-001 PR1002-001
"""

import argparse
import csv
import io
import re
import sys
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path

import openpyxl
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# 列名と表示名の設定 ==============================================================================
# CSV の列名（IN_*）と、シート名・見出し・集計行の名前。

IN_ITEMS = {"code": "品番", "name": "品名", "spec": None, "stuff": "材料", "state": "状態"}
IN_LINES = {"parent": "親品番", "balloon": "風船番号", "branch": None, "child": "子品番", "quantity": "員数"}
IN_COSTS = {"code": "原価の品番", "material": "材料費", "other": "その他", "paint": "表面処理費", "pack": "包装費",
            "processing": "加工費", "amortization": "償却費", "overhead": "諸経費", "indirect": "間接費",
            "direct": "直接費", "manufacturing": "製造原価", "quoted": "最終見積日"}
IN_VOLUMES = {"product": "製品品番", "annual": "年間生産台数"}

SHEETS = {"balloon": "構成と原価（風船番号あり）", "flat": "構成と原価（風船番号なし）",
          "products": "製品一覧", "parts": "部品一覧"}
HEAD = {"balloon": "風船番号", "branch": "サブ番号", "code_mass": "品番（量産）", "code": "品番", "name": "名称",
        "spec": "規格", "stuff": "材料", "state": "状態", "price_mass": "単価（量産）", "price": "単価",
        "price_diff": "単価の差", "mass": "量産", "trial": "試作", "rate": "率", "annual": "年間台数",
        "quoted": "最終見積日"}
FOOT = {"built": "積上合計", "other": "その他", "paint": "塗料費", "pack": "梱包費", "gap": "ずれ",
        "material": "材料費小計", "processing": "加工費", "amortization": "償却費", "overhead": "諸経費",
        "total": "材料費合計", "indirect": "間接費", "direct": "直接費", "manufacturing": "製造原価",
        "diff": "差", "diff_rate": "差（%）", "annual": "年間台数", "impact": "年間の影響"}  # この順に集計行を並べる

# 製品一覧に並べる原価の費目（FOOT のキー）
PRODUCT_COSTS = ["other", "paint", "pack", "material", "processing", "amortization", "overhead", "indirect",
                 "direct", "manufacturing"]


# ==== データ変換（1〜5） ==============================================================

# 1. 品番・構成・原価・年間台数を読み込む
#    文字コードは UTF-8、読めなければ Shift_JIS。空行を飛ばし、値の前後の空白を除く。
#    空欄は 0 にせず None のまま。

def read_rows(path: Path, sheet: str | None = None) -> list[list[str]]:
    if Path(path).suffix.lower() == ".xlsx":
        return read_xlsx(path, sheet)
    data = Path(path).read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp932")
    return list(csv.reader(io.StringIO(text, newline="")))


# 拡張子が .xlsx なら最初のシートを読み、1行目を見出しとする。
# セルの値は CSV と同じ文字にそろえる（空は ""、整数の小数は整数、日付は 年-月-日）。
# sheet を渡すと、そのシートを読む。

def read_xlsx(path: Path, sheet: str | None = None) -> list[list[str]]:
    def text(v) -> str:
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        if isinstance(v, datetime):
            return v.date().isoformat() if v.time() == time() else v.isoformat(sep=" ")
        return str(v)
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        rows = [[text(v) for v in r] for r in (book[sheet] if sheet else book.worksheets[0]).iter_rows(values_only=True)]
    finally:
        book.close()
    width = len(rows[0]) if rows else 0
    return [r + [""] * (width - len(r)) for r in rows]


def read_csv(path: Path, columns: dict, sheet: str | None = None) -> list[dict]:
    rows = read_rows(path, sheet)
    head = [h.strip() for h in rows[0]]
    missing = [name for name in columns.values() if name and name not in head]
    if missing:
        raise SystemExit(f"{path}: 見出しが見つからない: {'・'.join(missing)}")
    at = {key: head.index(name) if name else None for key, name in columns.items()}
    return [{key: r[i].strip() if i is not None else "" for key, i in at.items()}
            for r in rows[1:] if any(v.strip() for v in r)]


def num(text: str) -> Decimal | None:
    return Decimal(text) if text else None


# names を渡すと、表ごとの列名（IN_* と同じ形）をその中身に差し替えて読む。

def read_all(items: Path, lines: Path, costs: Path, volumes: Path, names: dict | None = None) -> dict:
    names = {"items": IN_ITEMS, "lines": IN_LINES, "costs": IN_COSTS, "volumes": IN_VOLUMES, **(names or {})}
    return {"items": {r["code"]: r for r in read_csv(items, names["items"])},
            "lines": read_csv(lines, names["lines"]),
            "costs": {r["code"]: r for r in read_csv(costs, names["costs"])},
            "annual": {r["product"]: num(r["annual"]) for r in read_csv(volumes, names["volumes"])}}


# 2. 選択した製品の品番をキーに，品番データの名称，原価データの各費目，年間台数データの年間台数を結合する
#    キーは製品の品番（左外部結合）。選択した順を保つ。

def product_values(data: dict, codes: list[str]) -> list[dict]:
    out = []
    for p in codes:
        cost = data["costs"].get(p, {})
        out.append({"code": p, "name": data["items"].get(p, {}).get("name") or None, "annual": data["annual"].get(p),
                    "quoted": cost.get("quoted") or None, **{k: num(cost.get(k, "")) for k in PRODUCT_COSTS}})
    return out


# 3. 構成データから選択した製品の直下の行を取り出し，横持ちの表に整形する
#    構成の行のうち、親品番が選択した製品の行だけを使う（WHERE）。
#    (balloon, branch, child) が同じ行を1行にまとめ、製品ごとの数量を横に並べる（ピボット）。
#    例: 構成が  親 A・風船 1・子 X・数量 2  と  親 B・風船 1・子 X・数量 3  なら、
#        明細は  風船 1・子 X ｜ A: 2 ｜ B: 3  の1行になる。その製品に無い行の数量は空。
#    balloon が空か 0 のみなら None（0 番として並べない）。

def place(line: dict) -> tuple:
    balloon = None if set(line["balloon"]) <= {"0"} else line["balloon"]
    return balloon, line["branch"], line["child"]


def pivot(data: dict, codes: list[str]) -> dict[tuple, dict]:
    grouped: dict[tuple, dict] = {}
    for line in data["lines"]:
        if line["parent"] in codes:
            grouped.setdefault(place(line), {})[line["parent"]] = num(line["quantity"])
    return grouped


# 4. 風船番号順に並べる
#    並べ替えのキー（上から優先）:
#      1. balloon … 数字のみは数値順、その後ろに文字を含む番号を文字順。balloon なしの行は最後
#      2. branch  … branch なしの行が先、その後ろは balloon と同じ順
#      3. child   … 文字順（balloon なしの行はこれだけで並ぶ）

def place_order(key: tuple) -> tuple:
    def order(text):
        return (0, int(text), "") if text.isdigit() else (1, 0, text)
    balloon, branch, child = key
    if balloon is None:
        return (1,), child
    return (0, order(balloon)), (0,) if not branch else (1, order(branch)), child


# 5. 横持ちの表の子品番をキーに，品番データの名称・規格・材料・状態と，原価データの材料費小計（単価）を結合する
#    キーは child（左外部結合）。原価の material を price にする。

def part_info(data: dict, code: str) -> dict:
    item, cost = data["items"].get(code, {}), data["costs"].get(code, {})
    return {"code": code, **{k: item.get(k) or None for k in ("name", "spec", "stuff", "state")},
            "quoted": cost.get("quoted") or None, "price": num(cost.get("material", ""))}


def detail(data: dict, codes: list[str]) -> list[dict]:
    grouped = pivot(data, codes)
    return [{"balloon": key[0], "branch": key[1] or None, **part_info(data, key[2]),
             "qty": [grouped[key].get(p) for p in codes]} for key in sorted(grouped, key=place_order)]


# ==== Excel 出力（6〜11） ============================================================

YELLOW, HEAD_FILL, MASS_FILL, LINE = "FFF2CC", "3B4A5A", "EDEDED", "BFBFBF"  # 書き替えたセル・見出し・mass 列・罫線の色
MONEY, PERCENT, COUNT = "#,##0.00", "0.0%", "#,##0"
STRONG = ("material", "total", "manufacturing")  # 太字にする集計行
ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")  # Excel に書けない制御文字
THIN = Border(*(Side(style="thin", color=LINE),) * 4)


class Formula(str):
    pass


# Formula 以外の文字列は、制御文字を除いて文字列として書く（「=」始まりも数式にしない）
def put(sheet, row: int, values: list) -> None:
    for col, v in enumerate(values, 1):
        cell = sheet.cell(row=row, column=col, value=v)
        if isinstance(v, str) and not isinstance(v, Formula):
            cell.value = ILLEGAL.sub("", v)
            cell.data_type = "s"


# 6. 集計行の値と数式を作る
#    製品ごとに mass・trial の2列分を、FOOT のキーごとに作る:
#      mass  … 原価の値をそのまま入れる。built は SUMPRODUCT、gap ＝ material − built − other − paint − pack
#      trial … other・paint・pack・gap などは mass のセルを参照し、material ＝ built ＋ other ＋ paint ＋ pack ＋ gap
#      共通  … overhead・total・indirect・manufacturing は costs() の数式
#      trial のみ … diff・diff_rate・annual・impact

def foot_cells(p: dict, m: str, t: str, at_row: dict, top: int, bottom: int, pm: str, pr: str) -> tuple[dict, dict]:
    x = {k: f"{m}{row}" for k, row in at_row.items()}  # mass 列のセル
    y = {k: f"{t}{row}" for k, row in at_row.items()}  # trial 列のセル

    def costs(c: dict) -> dict:  # mass・trial 共通の数式
        return {"overhead": Formula(f"=({c['material']}+{c['processing']}+{c['amortization']})*${pr}${at_row['overhead']}"),
                "total": Formula(f"={c['material']}+{c['processing']}+{c['amortization']}+{c['overhead']}"),
                "indirect": Formula(f"={c['total']}*${pr}${at_row['indirect']}"),
                "manufacturing": Formula(f"={c['total']}+{c['indirect']}+{c['direct']}")}
    mass = {"built": Formula(f"=SUMPRODUCT(${pm}${top}:${pm}${bottom},{m}{top}:{m}{bottom})"),
            **{k: p[k] for k in ("other", "paint", "pack", "material", "processing", "amortization", "direct")},
            "gap": Formula(f"={x['material']}-{x['built']}-{x['other']}-{x['paint']}-{x['pack']}"), **costs(x)}
    trial = {"built": Formula(f"=SUMPRODUCT(${pr}${top}:${pr}${bottom},{t}{top}:{t}{bottom})"),
             **{k: Formula(f"={x[k]}") for k in ("other", "paint", "pack", "gap", "processing", "amortization", "direct")},
             "material": Formula(f"={y['built']}+{y['other']}+{y['paint']}+{y['pack']}+{y['gap']}"), **costs(y),
             "diff": Formula(f"={y['manufacturing']}-{x['manufacturing']}"),
             "diff_rate": Formula(f'=IF({x["manufacturing"]}=0,"",{y["diff"]}/{x["manufacturing"]})'),
             "annual": p["annual"], "impact": Formula(f"={y['diff']}*{y['annual']}")}
    return mass, trial


# 7. 見出しと明細行を書き，条件付き書式を設定する
#    品番と単価を code_mass・price_mass にも写し、数量を mass・trial の両方に入れる。
#    条件付き書式: mass 側と値が違うセルを黄色にする。

def pair_columns(sheet, rows: list[dict], products: list[dict], balloon: bool) -> dict:
    left = (["balloon", "branch"] if balloon else []) + ["code_mass", "code", "name", "spec", "stuff", "state",
                                                          "price_mass", "price", "price_diff"]
    col = {k: get_column_letter(i + 1) for i, k in enumerate(left)}
    mass = [get_column_letter(len(left) + 1 + 2 * i) for i in range(len(products))]
    trial = [get_column_letter(len(left) + 2 + 2 * i) for i in range(len(products))]
    put(sheet, 1, [HEAD[k] for k in left] +
        [f"{HEAD[w]}\n{p['code']}\n{p['name'] or ''}" for p in products for w in ("mass", "trial")])
    top, bottom = 2, len(rows) + 1
    pm, pr = col["price_mass"], col["price"]
    for at, r in enumerate(rows, top):
        values = {**r, "code_mass": r["code"], "price_mass": r["price"],
                  "price_diff": Formula(f'=IF({pr}{at}={pm}{at},"",{pr}{at}-{pm}{at})')}
        put(sheet, at, [values[k] for k in left] + [q for q in r["qty"] for _ in range(2)])
    for changed, base in [(col["code"], col["code_mass"]), (pr, pm), *zip(trial, mass)]:
        sheet.conditional_formatting.add(f"{changed}{top}:{changed}{bottom}", FormulaRule(
            formula=[f"{changed}{top}<>{base}{top}"], fill=PatternFill("solid", start_color=YELLOW, end_color=YELLOW)))
    return {"left": left, "col": col, "mass": mass, "trial": trial, "top": top, "bottom": bottom}


# 8. 明細と集計のシートを書く（子部品がない製品は除く）
#    風船番号あり・なしの両方のシートをこの関数で書く。
#    構成データで親品番にならない製品は列を出さず、全部そうならこの2シートを作らない（build）。

def grid_sheet(book, title: str, rows: list[dict], products: list[dict], rates: tuple, balloon: bool):
    sheet = book.create_sheet(title)
    lay = pair_columns(sheet, rows, products, balloon)
    pm, pr = lay["col"]["price_mass"], lay["col"]["price"]
    lay["at_row"] = at_row = {k: lay["bottom"] + 2 + i for i, k in enumerate(FOOT)}
    for k, row in at_row.items():
        sheet[f"{lay['col']['name']}{row}"] = FOOT[k]
    for k, rate in (("overhead", rates[0]), ("indirect", rates[1])):
        sheet[f"{pm}{at_row[k]}"], sheet[f"{pr}{at_row[k]}"] = HEAD["rate"], rate
    for p, m, t in zip(products, lay["mass"], lay["trial"]):
        mass, trial = foot_cells(p, m, t, at_row, lay["top"], lay["bottom"], pm, pr)
        for k, row in at_row.items():
            sheet[f"{m}{row}"], sheet[f"{t}{row}"] = mass.get(k), trial.get(k)
    return sheet, lay


# 9. 風船番号なしのシート用に同じ品番を合算する
#    balloon・branch を外し、child でグループ化して数量を合計（GROUP BY・SUM）し、child 順に並べる。

def merged(rows: list[dict]) -> list[dict]:
    out: dict[str, dict] = {}
    for r in rows:
        m = out.setdefault(r["code"], {**r, "balloon": None, "branch": None, "qty": [None] * len(r["qty"])})
        m["qty"] = [a if b is None else b if a is None else a + b for a, b in zip(m["qty"], r["qty"])]
    return [out[code] for code in sorted(out)]


# 10. 製品一覧・部品一覧のシートを書く

def part_list(data: dict, rows: list[dict], whole: bool) -> list[dict]:
    children: dict[str, list[dict]] = {}
    for line in data["lines"]:
        children.setdefault(line["parent"], []).append(line)
    codes: dict[str, None] = {}

    def add(code: str) -> None:
        if code in codes:
            return
        codes[code] = None
        if whole:
            for line in sorted(children.get(code, []), key=lambda x: place_order(place(x))):
                add(line["child"])
    for r in rows:
        add(r["code"])
    return [part_info(data, code) for code in codes]


def table_sheet(book, title: str, keys: list[str], rows: list[dict]):
    sheet = book.create_sheet(title)
    put(sheet, 1, [HEAD.get(k) or FOOT[k] for k in keys])
    for at, r in enumerate(rows, 2):
        put(sheet, at, [r[k] for k in keys])
    return sheet


# 11. ウィンドウ枠の固定と書式設定をして保存する
#     ウィンドウ枠を見出し行と製品列より左で固定する。
#     見出しの塗りつぶし・罫線・表示形式・列の幅を設定する。

def finish(sheet, lay: dict | None = None) -> None:
    for cell in sheet[1]:
        cell.fill, cell.font = PatternFill("solid", fgColor=HEAD_FILL), Font(bold=True, color="FFFFFF")
        cell.alignment, cell.border = Alignment(wrap_text=True, vertical="center"), THIN
    sheet.row_dimensions[1].height = 45
    for i, cell in enumerate(sheet[1], 1):
        sheet.column_dimensions[get_column_letter(i)].width = 24 if cell.value == HEAD["name"] else 13
    if lay is None:  # 一覧シート
        keys = {v: k for k, v in {**FOOT, **HEAD}.items()}
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                key = keys.get(sheet.cell(row=1, column=cell.column).value)
                cell.border = THIN
                cell.number_format = COUNT if key == "annual" else MONEY if key in PRODUCT_COSTS else "General"
        sheet.freeze_panes = "B2"
        return
    col, top, bottom = lay["col"], lay["top"], lay["bottom"]
    sheet.freeze_panes = f"{get_column_letter(len(lay['left']) + 1)}2"
    gray = {col["code_mass"], col["price_mass"], *lay["mass"]}
    for row in sheet.iter_rows(min_row=top, max_row=bottom):
        for cell in row:
            cell.border = THIN
            if cell.column_letter in gray:
                cell.fill = PatternFill("solid", fgColor=MASS_FILL)
            if cell.column_letter in (col["price_mass"], col["price"], col["price_diff"]):
                cell.number_format = MONEY
    for k, row in lay["at_row"].items():
        for c in [col["name"], *lay["mass"], *lay["trial"]]:
            cell = sheet[f"{c}{row}"]
            cell.border, cell.font = THIN, Font(bold=k in STRONG)
            cell.number_format = {"diff_rate": PERCENT, "annual": COUNT}.get(k, MONEY)
    for k in ("overhead", "indirect"):
        sheet[f"{col['price']}{lay['at_row'][k]}"].number_format = PERCENT


# ブックの作成と実行 ==================================================================

def build(data: dict, codes: list[str], rates: tuple, whole: bool, out: Path) -> None:
    products = product_values(data, codes)
    parents = {line["parent"] for line in data["lines"]}
    grid_codes = [c for c in codes if c in parents]
    grid_products = [p for p in products if p["code"] in parents]
    rows = detail(data, grid_codes)
    book = openpyxl.Workbook()
    book.remove(book.active)
    grids = [grid_sheet(book, SHEETS["balloon"], rows, grid_products, rates, balloon=True),
             grid_sheet(book, SHEETS["flat"], merged(rows), grid_products, rates, balloon=False)] if grid_codes else []
    tables = [table_sheet(book, SHEETS["products"], ["code", "name", "annual", "quoted", *PRODUCT_COSTS], products),
              table_sheet(book, SHEETS["parts"], ["code", "name", "spec", "stuff", "quoted", "material"],
                          [{**r, "material": r["price"]} for r in part_list(data, rows, whole)])]
    for sheet, lay in grids:
        finish(sheet, lay)
    for sheet in tables:
        finish(sheet)
    book.save(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="品番・構成・原価・年間台数の CSV と製品品番から、構成と原価の Excel を出す")
    for name, label in (("items", "品番"), ("lines", "構成"), ("costs", "原価"), ("volumes", "年間台数")):
        parser.add_argument(f"--{name}", required=True, type=Path, help=f"{label}の CSV か Excel（.xlsx）")
    parser.add_argument("--adjustment", required=True, type=Decimal, help="諸経費の率（%%）")
    parser.add_argument("--indirect", required=True, type=Decimal, help="間接費の率（%%）")
    parser.add_argument("--whole", action="store_true", help="部品一覧に組立品の中の部品まで出す（既定は直下のみ）")
    parser.add_argument("--out", required=True, type=Path, help="出す Excel")
    parser.add_argument("codes", nargs="+", help="製品品番（左から並べる順）")
    args = parser.parse_args(argv)
    data = read_all(args.items, args.lines, args.costs, args.volumes)
    build(data, args.codes, (args.adjustment / 100, args.indirect / 100), args.whole, args.out)
    print(args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
