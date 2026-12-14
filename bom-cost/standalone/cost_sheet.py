"""構成と原価の Excel を、品目・構成・原価・年間台数の CSV から出す単体の参照実装（外の部品は openpyxl だけ）。

使い方:
    python cost_sheet.py --items 部品マスタ.csv --lines 構成マスタ.csv --costs 原価.csv --volumes 年間台数.csv \
        --adjustment 10 --indirect 20 --out 構成原価.xlsx PR1001-001 PR1002-001

処理の流れ:
    1. 読む: 4つの CSV を見出しの名前で読み、品目・構成（親 → (風船番号, 子品番) → 員数）・原価・年間台数の辞書にする。
       品番と文字は前後の空白を落とし、金額と数量は Decimal（空は None ＝ 未登録で、0 とは分ける）。
    2. 製品をそろえる: 引数の品番のうち、品目に無い物・構成の無い物は「確認」に回し、残りを列に並べる製品とする。
    3. 上の格子: 製品ごとの直下の箇所（風船番号＋品番）を集め、同じ箇所は1行にまとめ、風船番号の順に並べる
       （風船番号の無い行は最後に品番の順）。単価は原価の表の材料費だけ（空は空のまま。子から足し上げない）。
    4. 下の行: 製品の列に 積上げ〜年間の影響 を Excel の式で置く。値で置くのは原価の表の値・率・年間台数と、
       1列の形の 積上げ（現行）・材料費小計（ERP）・製造原価（現行）。ずれ ＝ ERP − 積上げ（現行）− 品番自身の費目。
    5. 同じ格子から3枚: 1列の形（数量の打ち替えは隠したシート「現行」と比べて色）、2列の形（製品ごとに現行と変更後）、
       2列・風船なしの形（同じ品番の行の数量を足して1行に）。
    6. 品目（製品）・品目（部品）（原価の表の値のまま）・計算条件・確認・現行（隠す）のシートを作る。
    7. 書き出す: シートごとに値を書き、色・罫線・数の書式・条件付き書式・畳んだ列を付けて保存する。
"""

import argparse
import csv
import io
import re
import sys
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.comments import Comment
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

# 見た目
OWN_FILL, BAD_FILL, OLD_FILL = "FFF4D6", "FDECEA", "FCE4D6"  # 変えた所・確かめる所・古い見積
HEAD_FILL, HEAD_REF_FILL, REF_FILL, REF_FONT = "3B4A5A", "7F8C99", "F2F2F2", "7F7F7F"
CALC_FILL, TOTAL_FILL, LINE, SPLIT = "EEF3F8", "DCE6F1", "BFBFBF", "595959"
MONEY, PERCENT = "#,##0.00;[Red]-#,##0.00", "0.0%"
WIDTHS = [6, 8, 14, 14, 26, 18, 12, 7, 11, 11, 11]  # 風船〜単価の差の列の幅
OLD_QUOTE_DAYS = 365  # 最終見積日がこれより前なら色
ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")  # Excel に書けない制御文字

GRID, GRID_PAIR, GRID_FLAT, NOW_SHEET = "構成と原価", "構成と原価（2列）", "構成と原価（2列・風船なし）", "現行"
OWN_LABELS = ["その他", "表面処理費", "包装費"]  # 品番自身の費目（材料費（自身）の内訳）
TOTALS, RESULTS = ("材料費小計", "材料費合計", "製造原価"), ("差", "差（%）", "年間の影響")
ITEM_HEAD = ["品番", "名称", "仕様", "材料", "年間台数", "最終見積日", "材料費"]
PRODUCT_HEAD = ["品番", "名称", "年間台数", "最終見積日", *OWN_LABELS, "材料費（自身）", "材料費（自身以外）", "材料費", "加工費",
                "償却費", "諸経費", "材料費合計", "間接費", "直接費", "製造原価"]

# CSV の列: 項目 → 見出しの候補
ITEM_COLUMNS = {"code": ("品番", "品目番号", "部品番号"), "name": ("名称", "品名", "品目名", "部品名"), "spec": ("仕様",),
                "state": ("状態",), "stuff": ("材料",)}
LINE_COLUMNS = {"parent": ("親品番",), "balloon": ("風船番号", "風船"), "branch": ("サブ番号",), "child": ("子品番",),
                "quantity": ("数量", "員数", "個数")}
COST_NAMES = ["材料費", "加工費", "償却費", "直接費", "諸経費", "間接費", "製造原価", "最終見積日", *OWN_LABELS,
              "材料費（自身）", "材料費（自身以外）", "材料費合計"]
COST_COLUMNS = {"code": ("原価の品番",), **{n: (n,) for n in COST_NAMES}}
VOLUME_COLUMNS = {"product": ("製品の品番", "製品品番", "製品"), "annual": ("年間台数", "年間生産台数", "年間数量", "台数")}


class Formula(str):
    """Excel に式のまま書く文字。ただの文字は「=」で始まっても式にしない。"""


# 1. 読む -----------------------------------------------------------------------

def read_csv(path: Path, columns: dict[str, tuple[str, ...]]) -> list[dict[str, str]]:
    """見出しの候補で列を探し、行ごとに 項目 → 文字（前後の空白を落とす・無い列は ""）。UTF-8（BOM 可）か Shift_JIS。"""
    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp932")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    head = [h.strip() for h in rows[0]] if rows else []
    at = {k: next((head.index(n) for n in names if n in head), None) for k, names in columns.items()}
    return [{k: (r[i].strip() if i is not None and i < len(r) else "") for k, i in at.items()}
            for r in rows[1:] if any(v.strip() for v in r)]


def number(text: str) -> Decimal | None:
    """金額・数量の文字 → Decimal（桁区切りを落とす）。空は None。読めなければ ValueError。"""
    text = text.replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError(f"数として読めない: {text}") from None


def blank_zero(text: str) -> str | None:
    """風船番号・サブ番号: 空と 0 だけの物は「なし」。"""
    return None if not text or set(text) == {"0"} else text


def read_data(items: Path, lines: Path, costs: Path, volumes: Path) -> dict[str, Any]:
    read_at = datetime.now().replace(microsecond=0).isoformat(sep=" ")
    data: dict[str, Any] = {"items": {}, "lines": {}, "costs": {}, "annual": {}, "read_at": read_at}
    for r in read_csv(items, ITEM_COLUMNS):
        if r["code"]:
            data["items"][r["code"]] = r  # 同じ品番は後の行を採る
    for r in read_csv(lines, LINE_COLUMNS):
        try:
            quantity = number(r["quantity"])
        except ValueError:
            continue
        if not r["parent"] or not r["child"] or quantity is None or r["parent"] == r["child"]:
            continue  # 読めない行と、親と子が同じ行は使わない
        balloon, branch = blank_zero(r["balloon"]), blank_zero(r["branch"])
        key = (balloon if balloon is None or branch is None else f"{balloon}#{branch}", r["child"])
        data["lines"].setdefault(r["parent"], {}).setdefault(key, quantity)  # 同じ箇所が2行あれば先の行を採る
    for r in read_csv(costs, COST_COLUMNS):
        if r["code"]:
            data["costs"][r["code"]] = r
    for r in read_csv(volumes, VOLUME_COLUMNS):
        try:
            if r["product"] and number(r["annual"]) is not None:
                data["annual"][r["product"]] = number(r["annual"])
        except ValueError:
            continue
    return data


def cost(data: dict[str, Any], code: str, name: str) -> Decimal | None:
    """原価の表の費目（材料費・加工費・償却費・直接費・諸経費・間接費・製造原価）。読めない値は空とみる。"""
    try:
        return number(data["costs"].get(code, {}).get(name, ""))
    except ValueError:
        return None


def amount(data: dict[str, Any], code: str, name: str, checks: list[list[Any]] | None) -> Decimal | None:
    """原価の表の内訳の項目（その他・材料費（自身）など）。読めない値は空にして、checks があれば確認に出す。"""
    text = data["costs"].get(code, {}).get(name, "")
    try:
        return number(text)
    except ValueError:
        if checks is not None:
            checks.append(["数字として読めない", code, f"{name}「{text}」（空として計算）"])
        return None


# 3. 上の格子 ---------------------------------------------------------------------

def number_order(text: str) -> tuple[int, int, str]:
    return (0, int(text), "") if text.isascii() and text.isdigit() else (1, 0, text)


def balloon_order(balloon: str | None) -> tuple[Any, ...]:
    """風船番号の順（数字は数の順）、同じ風船番号の中はサブ番号の無い行が先。風船番号の無い行は最後。"""
    if balloon is None:
        return (1, (0, 0, ""), (0, 0, ""))
    head, _, branch = balloon.partition("#")
    return (0, number_order(head), number_order(branch) if branch else (-1, 0, ""))


def direct(data: dict[str, Any], code: str) -> dict[tuple[str | None, str], Decimal]:
    """直下の箇所（風船番号, 品番）→ 員数。員数 0 の箇所は除く。"""
    return {k: q for k, q in data["lines"].get(code, {}).items() if q}


def grid_rows(data: dict[str, Any], products: list[str], balloon: bool) -> list[dict[str, Any]]:
    """格子の行: left（風船・サブ番号・品番・名称・仕様・材料・状態。風船なしは風船・サブ番号を除く）・数量・印（列 → 色）。"""
    grouped: dict[tuple[str | None, str], dict[str, Any]] = {}
    for rank, p in enumerate(products):
        for (b, part), q in direct(data, p).items():
            grouped.setdefault((b, part), {"balloon": b, "part": part, "rank": rank, "q": {}})["q"][p] = q
    order = sorted(grouped.values(), key=lambda r: (balloon_order(r["balloon"]),
                                                     (r["rank"], 0, "") if r["balloon"] is not None else number_order(r["part"]),
                                                     r["part"]))
    rows = []
    for r in order:
        item = data["items"].get(r["part"])
        b, _, branch = (r["balloon"] or "").partition("#")
        left = [b or None, branch or None, r["part"], item["name"] if item else "未登録", item["spec"] if item else None,
                (item or {}).get("stuff") or None, item["state"] if item else None]
        rows.append({"left": left, "q": [r["q"].get(p) for p in products], "bad_name": item is None})
    if balloon:
        return rows
    merged: dict[str, dict[str, Any]] = {}  # 風船なし: 同じ品番の行の数量を足す
    for r in rows:
        part = r["left"][2]
        if part not in merged:
            merged[part] = {**r, "left": r["left"][2:], "q": list(r["q"])}
            continue
        q = merged[part]["q"]
        for i, x in enumerate(r["q"]):
            if x is not None:
                q[i] = x if q[i] is None else q[i] + x
    return [merged[p] for p in sorted(merged)]


def column(n: int) -> str:
    """1 から数えた列の番号 → A・B・…・AA。"""
    name = ""
    while n:
        n, r = divmod(n - 1, 26)
        name = chr(ord("A") + r) + name
    return name


def tidy(value: Decimal) -> Decimal:
    """値を変えずに末尾の 0 を落とす。"""
    value = value.normalize()
    return value.quantize(Decimal(1)) if value == value.to_integral_value() else value


def manufacturing(material: Decimal, processing: Decimal, amortization: Decimal, direct_cost: Decimal,
                  rates: tuple[Decimal, Decimal]) -> Decimal:
    """製造原価（現行）＝ 材料費合計 ＋ 間接費 ＋ 直接費（下の行の式と同じ計算を値で）。"""
    base = material + processing + amortization
    total = base + base * rates[0]
    return tidy(total + total * rates[1] + direct_cost)


# 4・5. 構成と原価のシート ------------------------------------------------------------

def grid_sheet(data: dict[str, Any], products: list[str], rates: tuple[Decimal, Decimal], checks: list[list[Any]],
               pair: bool = False, balloon: bool = True) -> tuple[tuple, list[list[Any]]]:
    """構成と原価のシート1枚（名前・見出し・行・見た目）と、格子の行（下の行を除く。「現行」のシートの元）。

    pair が偽なら製品ごとに1列（数量の打ち替えは隠したシート「現行」の同じ行と比べる。右端の畳んだ列が行の番号を持つ）、
    真なら製品ごとに現行と変更後の2列。balloon が偽なら風船・サブ番号を除き、同じ品番を1行にまとめる。
    """
    grid = grid_rows(data, products, balloon)
    left_names = ["風船", "サブ番号", "品番", "名称", "仕様", "材料", "状態"][0 if balloon else 2:]
    code = 2 if balloon else 0  # 品番（現行）の列（0 から）
    grid_left = len(left_names)
    left = grid_left + 1  # 品番（現行）の列を足した数 ＝ 単価（現行）の列
    first = left + 3  # 製品の列の始まり
    width = 2 if pair else 1
    at_col = [first + i * width + width - 1 for i in range(len(products))]  # 製品ごとの、打つ列
    key = first + len(products) * width  # 1列の形の、現行の行の番号の列
    code_now_col, code_col = column(code + 1), column(code + 2)
    price_col, now_col = column(left + 2), column(left + 1)
    top, bottom = 2, len(grid) + 1  # 格子の行（Excel の行番号）
    rows: list[list[Any]] = []
    marks: dict[tuple[int, int], tuple[str, str | None]] = {}  # (行, 列)（見出しを除いて 0 から）→ (色, メモ)
    unknown: dict[str, list[str]] = {}
    built_now = [Decimal(0)] * len(products)  # 打ち替える前の 単価 × 数量 の縦の合計
    for at, g in enumerate(grid):
        part, r = g["left"][code], at + top
        price = cost(data, part, "材料費") if part in data["items"] else None
        diff = Formula(f'=IF(OR({now_col}{r}="",{price_col}{r}="",{now_col}{r}={price_col}{r}),"",{price_col}{r}-{now_col}{r})')
        cells = [q for q in g["q"] for _ in range(width)] + ([] if pair else [r])
        rows.append([*g["left"][:code + 1], *g["left"][code:], price, price, diff, *cells])
        for i, q in enumerate(g["q"]):
            if price is not None and q:
                built_now[i] += price * q
        if g["bad_name"]:
            marks[(at, code + 2)] = (BAD_FILL, None)
        if price is None:
            for col in (left, left + 1):
                marks[(at, col)] = (BAD_FILL, "単価が分からない（0 として足す）")
            unknown.setdefault(part, []).extend(p for p, q in zip(products, g["q"]) if q)
    # 条件付き書式: 品番・単価・数量を打ち替えると色
    rules = [(f"{code_col}{top}:{code_col}{bottom}", f'AND(${code_now_col}{top}<>"",${code_col}{top}<>${code_now_col}{top})'),
             (f"{price_col}{top}:{price_col}{bottom}", f'AND(${now_col}{top}<>"",${price_col}{top}<>${now_col}{top})')]
    if products and pair:
        rules += [(f"{column(c + 1)}{top}:{column(c + 1)}{bottom}", f"{column(c + 1)}{top}<>{column(c)}{top}") for c in at_col]
    elif products:
        a, b, k = column(first + 1), column(first + len(products)), column(key + 1)
        rules += [(f"{a}{top}:{b}{bottom}", f"AND(${k}{top}<>\"\",{a}{top}<>INDEX('{NOW_SHEET}'!{a}:{a},${k}{top}))"),
                  (f"{a}{top}:{b}{bottom}", f'AND(${k}{top}="",{a}{top}<>"")')]
    for part, users in unknown.items():
        checks.append(["単価が分からない", part, "使う製品: " + "・".join(dict.fromkeys(users))])

    # 下の行: 1行あけて、名称の列に行の名前、単価の列に率、製品の列に値か式
    foot = len(rows) + 1
    labels = ["積上げ", *OWN_LABELS, *([] if pair else ["積上げ（現行）", "材料費小計（ERP）"]), "ずれ", "材料費小計", "加工費", "償却費",
              "諸経費", "材料費合計", "間接費", "直接費", "製造原価", *([] if pair else ["製造原価（現行）"]), "差", "差（%）", "年間台数",
              "年間の影響"]
    at_row = {name: foot + i + top for i, name in enumerate(labels)}  # Excel の行番号
    grid_part = list(rows)
    total = key + (0 if pair else 1)  # 列の数
    rows.append([None] * total)
    lines = {name: [None] * total for name in labels}
    for name, line in lines.items():
        line[code + 2] = name
    lines["諸経費"][left], lines["諸経費"][left + 1] = "率", rates[0]
    lines["間接費"][left], lines["間接費"][left + 1] = "率", rates[1]
    formats = {(foot + labels.index(n), left + 1): PERCENT for n in ("諸経費", "間接費")}

    def costs(c: str, price: str, given: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        """1つの列（c）の 積上げ〜製造原価。price は単価の列、given は原価の表から来る行の値か式。"""
        cell = {name: f"{c}{at_row[name]}" for name in labels}
        return {
            "積上げ": Formula(f"=SUMPRODUCT(${price}${top}:${price}${bottom},{c}{top}:{c}{bottom})"),
            **given,
            "材料費小計": Formula("=" + "+".join(cell[x] for x in ("積上げ", *OWN_LABELS, "ずれ"))),
            "諸経費": Formula(f"=({cell['材料費小計']}+{cell['加工費']}+{cell['償却費']})*${price_col}${at_row['諸経費']}"),
            "材料費合計": Formula(f"={cell['材料費小計']}+{cell['加工費']}+{cell['償却費']}+{cell['諸経費']}"),
            "間接費": Formula(f"={cell['材料費合計']}*${price_col}${at_row['間接費']}"),
            "製造原価": Formula(f"={cell['材料費合計']}+{cell['間接費']}+{cell['直接費']}"),
        }, cell

    for i, p in enumerate(products):
        c = column(at_col[i] + 1)
        processing = cost(data, p, "加工費")
        own = {n: amount(data, p, n, checks if not pair else None) for n in OWN_LABELS}
        erp = cost(data, p, "材料費")
        annual = data["annual"].get(p)
        given = {**own, "加工費": Decimal(0) if processing is None else processing,
                 "償却費": cost(data, p, "償却費"), "直接費": cost(data, p, "直接費")}

        def gap(col: str, base: str, built: str) -> Formula | None:
            """ずれの式: base（材料費小計（ERP））− built（積上げ（現行））− 品番自身の費目。ERP が無ければ空。"""
            if erp is None:
                return None
            return Formula(f"={col}{at_row[base]}-{col}{at_row[built]}" + "".join(f"-{col}{at_row[x]}" for x in OWN_LABELS))

        if pair:
            # 現行の列: 材料費小計は ERP の値。変更後の列は現行の列のセルを見る
            now_c = column(at_col[i])
            now_values, now_cell = costs(now_c, now_col, {**given, "ずれ": gap(now_c, "材料費小計", "積上げ")})
            if erp is not None:
                now_values["材料費小計"] = erp
            values, cell = costs(c, price_col, {k: None if v is None else Formula(f"={now_cell[k]}")
                                                for k, v in {**given, "ずれ": now_values["ずれ"]}.items()})
            values["差"] = Formula(f"={cell['製造原価']}-{now_cell['製造原価']}")
            values["差（%）"] = Formula(f'=IF({now_cell["製造原価"]}=0,"",{cell["差"]}/{now_cell["製造原価"]})')
            for name, value in now_values.items():
                lines[name][at_col[i] - 1] = value
        else:
            material = erp if erp is not None else built_now[i] + sum(v or 0 for v in own.values())
            values, cell = costs(c, price_col, {**given, "積上げ（現行）": built_now[i], "材料費小計（ERP）": erp,
                                                "ずれ": gap(c, "材料費小計（ERP）", "積上げ（現行）")})
            values["製造原価（現行）"] = manufacturing(material, given["加工費"], given["償却費"] or Decimal(0),
                                                 given["直接費"] or Decimal(0), rates)
            values["差"] = Formula(f'=IF({cell["製造原価（現行）"]}="","",{cell["製造原価"]}-{cell["製造原価（現行）"]})')
            values["差（%）"] = Formula(f'=IF(OR({cell["製造原価（現行）"]}="",{cell["製造原価（現行）"]}=0),"",'
                                       f'{cell["差"]}/{cell["製造原価（現行）"]})')
        values["年間台数"] = annual
        values["年間の影響"] = Formula(f'=IF(OR({cell["差"]}="",{cell["年間台数"]}=""),"",{cell["差"]}*{cell["年間台数"]})')
        for name, line in lines.items():
            line[at_col[i]] = values[name]
        for name, why in (("償却費", "償却費が未登録（0 として計算）"), ("直接費", "直接費が未登録（0 として計算）"),
                          ("年間台数", "年間台数が未登録")):
            if values[name] is None:
                marks[(foot + labels.index(name), at_col[i])] = (BAD_FILL, why)
                checks.append([why.split("（")[0], p, why])
    rows += [lines[name] for name in labels]

    shown = [f"{p}\n{data['items'][p]['name']}" for p in products]
    shown = [h for name in shown for h in (f"現行\n{name}", name)] if pair else [*shown, "現行の行"]
    names = [*left_names[:code], "品番（現行）", *left_names[code:], "単価（現行）", "単価", "単価の差", *shown]
    look = {
        "marks": marks, "freeze": f"{column(first + 1)}2", "formats": formats, "rules": rules,
        "fold": [] if pair else [column(key + 1)],
        "paint": dict(total=total, bottom=bottom, left=left, name=code + 2, widths=WIDTHS if balloon else WIDTHS[2:],
                      refs={code, left, *([c - 1 for c in at_col] if pair else [key])},  # 比べる元（現行）の列
                      splits={left, first, *([c - 1 for c in at_col] if pair else [])},  # 左に太い線を引く列
                      foot_cols=[*at_col, *([c - 1 for c in at_col] if pair else [])],
                      foot={at_row[n]: n for n in labels}),
    }
    title = (GRID_PAIR if balloon else GRID_FLAT) if pair else GRID
    return (title, names, rows, look), grid_part


# 6. 品目・計算条件・確認 ----------------------------------------------------------------

def first_seen(data: dict[str, Any], products: list[str]) -> list[str]:
    """構成に出てくる品番を、製品ごとに組立品の中まで深さ優先でたどった時に初めて出てきた順（品目（部品）の並び）。"""
    seen: dict[str, None] = {}

    def walk(code: str, path: frozenset[str]) -> None:
        for (_, part), _ in direct(data, code).items():
            seen.setdefault(part)
            if part not in path:
                walk(part, path | {part})

    for p in products:
        walk(p, frozenset({p}))
    return list(seen)


def is_old(quoted: str | None, today: date) -> bool:
    if not quoted:
        return False
    try:
        day = datetime.strptime(quoted[:10].replace("/", "-"), "%Y-%m-%d").date()
    except ValueError:
        return False
    return (today - day).days > OLD_QUOTE_DAYS


def item_sheets(data: dict[str, Any], products: list[str], checks: list[list[Any]]) -> list[tuple]:
    """品目（製品）と品目（部品）。値は原価の表のまま（式は無い・未登録は空）。最終見積日が古ければ色。"""
    made = [[p, data["items"][p]["name"], data["annual"].get(p), data["costs"].get(p, {}).get("最終見積日") or None,
             *(amount(data, p, n, None) for n in OWN_LABELS),
             *(amount(data, p, n, checks) for n in ("材料費（自身）", "材料費（自身以外）")),
             *(cost(data, p, n) for n in ("材料費", "加工費", "償却費", "諸経費")), amount(data, p, "材料費合計", checks),
             *(cost(data, p, n) for n in ("間接費", "直接費", "製造原価"))] for p in products]
    used = {part for p in products for _, part in direct(data, p)}
    bought = []
    for code in (c for c in first_seen(data, products) if c in used):
        item = data["items"].get(code)
        bought.append([code, item["name"] if item else None, item["spec"] or None if item else None,
                       (item or {}).get("stuff") or None, data["annual"].get(code),
                       data["costs"].get(code, {}).get("最終見積日") or None, cost(data, code, "材料費") if item else None])
    today, old = date.today(), (OLD_FILL, f"見積から{OLD_QUOTE_DAYS}日より前")
    made_at, bought_at = PRODUCT_HEAD.index("最終見積日"), ITEM_HEAD.index("最終見積日")
    return [("品目（製品）", PRODUCT_HEAD, made, {"marks": {(i, made_at): old for i, r in enumerate(made) if is_old(r[made_at], today)}}),
            ("品目（部品）", ITEM_HEAD, bought, {"marks": {(i, bought_at): old for i, r in enumerate(bought) if is_old(r[bought_at], today)}})]


def build(data: dict[str, Any], codes: list[str], rates: tuple[Decimal, Decimal], source: str = "") -> list[tuple]:
    """出すシートの並び（名前・見出し・行・見た目）。rates は諸経費と間接費の率（0.1 の形）。"""
    checks: list[list[Any]] = []
    products: list[str] = []
    for text in codes:
        code = text.strip()
        if code not in data["items"]:
            code = unicodedata.normalize("NFKC", code).replace("−", "-")  # 全角の品番は半角にそろえる
        if code not in data["items"]:
            checks.append(["部品表に無い", text, "取り込んだ部品表に無い品番"])
        elif not data["lines"].get(code):
            checks.append(["構成が無い", code, "子の無い品番（部品）なので、列に出さない"])
        elif code not in products:
            products.append(code)
    now = datetime.now().replace(microsecond=0).isoformat(sep=" ")
    conditions = [["出力", None, "出力日時", now, None], ["出力", None, "品番の一覧", source or None, None],
                  ["出力", None, "品目（部品）", "製品の直下だけ", None],
                  *(["取り込んだ日時", None, name, data["read_at"], None] for name in ("原価", "構成", "品目", "年間台数")),
                  ["率", None, "諸経費", rates[0], None], ["率", None, "間接費", rates[1], None]]
    sheets: list[tuple] = []
    now_sheet: list[tuple] = []
    if products:
        grid, grid_part = grid_sheet(data, products, rates, checks)
        sheets += [grid, grid_sheet(data, products, rates, [], pair=True)[0],
                   grid_sheet(data, products, rates, [], pair=True, balloon=False)[0]]
        now_sheet = [(NOW_SHEET, grid[1], [[None if isinstance(v, Formula) else v for v in r] for r in grid_part], {"hidden": True})]
        sheets += item_sheets(data, products, checks)
    for p in products:
        annual = data["annual"].get(p)
        conditions.append(["年間台数", p, None, annual, "部品表" if annual is not None else "未登録"])
    sheets.append(("計算条件", ["種類", "対象", "項目", "値", "備考"], conditions, {}))
    sheets.append(("確認", ["種類", "品番", "内容"], checks or [["なし", None, "確かめることはありません"]], {}))
    return sheets + now_sheet


# 7. 書き出す ---------------------------------------------------------------------

def fill(color: str) -> PatternFill:
    return PatternFill("solid", fgColor=color)


def paint(sheet: Any, total: int, bottom: int, left: int, name: int, widths: list[int], refs: set[int], splits: set[int],
          foot_cols: list[int], foot: dict[int, str]) -> None:
    """構成と原価のシートの色・罫線・数の書式・幅。列は 0 から、行は Excel の行番号。"""
    thin, split = Side(style="thin", color=LINE), Side(style="medium", color=SPLIT)
    borders = {c: Border(left=split if c in splits else thin, right=thin, top=thin, bottom=thin) for c in range(total)}
    top_borders = {c: Border(left=split if c in splits else thin, right=thin, top=split, bottom=thin) for c in range(total)}
    head_font, ref_font, bold = Font(bold=True, color="FFFFFF"), Font(color=REF_FONT), Font(bold=True)
    for c in range(total):  # 見出し
        cell = sheet.cell(row=1, column=c + 1)
        cell.fill, cell.font, cell.border = fill(HEAD_REF_FILL if c in refs else HEAD_FILL), head_font, borders[c]
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[1].height = 45
    for r in range(2, bottom + 1):  # 格子
        for c in range(total):
            cell = sheet.cell(row=r, column=c + 1)
            cell.border = borders[c]
            if c in refs:
                cell.fill, cell.font = fill(REF_FILL), ref_font
            elif c == left + 2:
                cell.fill = fill(CALC_FILL)
            if c in (left, left + 1, left + 2):
                cell.number_format = MONEY
    for r, label in foot.items():  # 下の行
        strong = label in TOTALS
        for c in [name, *foot_cols]:
            cell = sheet.cell(row=r, column=c + 1)
            cell.border = top_borders[c] if strong else borders[c]
            cell.fill = fill(TOTAL_FILL if strong else CALC_FILL)
            if strong or label in RESULTS or c == name:
                cell.font = bold
            if c != name:
                cell.number_format = {"年間台数": "#,##0", "差（%）": PERCENT}.get(label, MONEY)
    for c in range(total):
        sheet.column_dimensions[column(c + 1)].width = widths[c] if c < len(widths) else 12


def write(sheets: list[tuple], out: Path) -> None:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, header, rows, look in sheets:
        sheet = wb.create_sheet(title)
        for at, values in enumerate((header, *rows), 1):
            values = [v if isinstance(v, Formula) else ILLEGAL.sub("", v) if isinstance(v, str) else v for v in values]
            sheet.append(values)
            for col, v in enumerate(values, 1):
                if isinstance(v, str) and not isinstance(v, Formula):
                    sheet.cell(row=at, column=col).data_type = "s"  # 「=」で始まる文字を式にしない
        for col, v in enumerate(header, 1):
            if "\n" in v:  # 2段の見出しは折り返す
                sheet.cell(row=1, column=col).alignment = Alignment(wrap_text=True, vertical="top")
        if "paint" in look:
            paint(sheet, **look["paint"])
        for (row, col), (color, note) in look.get("marks", {}).items():
            cell = sheet.cell(row=row + 2, column=col + 1)
            cell.fill = fill(color)
            if note:
                cell.comment = Comment(note, "")
        for (row, col), form in look.get("formats", {}).items():
            sheet.cell(row=row + 2, column=col + 1).number_format = form
        sheet.freeze_panes = look.get("freeze", "A2")
        for area, formula in look.get("rules", []):
            sheet.conditional_formatting.add(area, FormulaRule(formula=[formula], fill=PatternFill("solid", fgColor=OWN_FILL, bgColor=OWN_FILL)))
        for letter in look.get("fold", []):
            sheet.column_dimensions.group(letter, letter, hidden=True)
        if look.get("hidden"):
            sheet.sheet_state = "hidden"
    wb.save(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="品目・構成・原価・年間台数の CSV と製品品番から、構成と原価の Excel を出す")
    for name, label in (("items", "品目"), ("lines", "構成"), ("costs", "原価"), ("volumes", "年間台数")):
        parser.add_argument(f"--{name}", required=True, type=Path, help=f"{label}の CSV")
    parser.add_argument("--adjustment", required=True, type=Decimal, help="諸経費の率（%%）")
    parser.add_argument("--indirect", required=True, type=Decimal, help="間接費の率（%%）")
    parser.add_argument("--out", required=True, type=Path, help="出す Excel")
    parser.add_argument("codes", nargs="+", help="製品品番")
    args = parser.parse_args(argv)
    data = read_data(args.items, args.lines, args.costs, args.volumes)
    write(build(data, args.codes, (args.adjustment / 100, args.indirect / 100)), args.out)
    print(args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
