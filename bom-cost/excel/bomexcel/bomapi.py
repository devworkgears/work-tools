"""部品表の取り込み・品番検索・Excel の API と、Excel のシートを書く道具。

本体（bomcost/studyapi.py）から、取り込みの窓・品番検索・最低構成の Excel・積上げの確かめに要る所だけを写した。
"""

import re
from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, NamedTuple, Sequence
from urllib.parse import quote

from . import settings
from .importer import TABLE_FIELDS, ColumnMap, FieldSpec, Table, VersionImport, guess_columns, load_openpyxl, read_csv, save_workbook
from .model import Version, mbom_to_ebom, split_balloon
from .normalize import to_code, to_optional_code
from .structure import structure
from .bomstore import ATTRIBUTES, COST_TEXTS, Attributes, BomStore, Workspace
from .upload import preview, read_upload

if TYPE_CHECKING:
    from .api import Api, Response

ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")  # Excel に書けない制御文字
# 取り込みの見本。パッケージの外（bom-cost/samples_v2）に置き、配る zip には入れない
SAMPLES_DIR = Path(__file__).resolve().parent.parent.parent / "samples_v2"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
OWN_FILL = "FFF4D6"  # 変えたセルの色
BAD_FILL = "FDECEA"  # 要確認のセルの色


class SheetStyle(NamedTuple):
    """Excel のシートの見た目。marks は (行, 列)（見出しを除いて 0 から）→ (色, メモ)、freeze は固定するセル、
    formats は (行, 列) → 数の書式（例 0.0%）。"""

    marks: dict[tuple[int, int], tuple[str, str | None]] = {}
    freeze: str = "A2"
    formats: dict[tuple[int, int], str] = {}
    autofilter: bool = False  # 見出しの行にフィルタを付ける
    rules: list[tuple[str, str, str]] = []  # 条件付き書式 (範囲, 式, 色)。式が真のセルに色を付ける
    paint: Callable[[Any], None] | None = None  # 行を書いた後、marks の前にシート（openpyxl）を受けて色・罫線・幅を付ける


# Excel のシート1枚: 名前・見出し・行（見た目を足す時は4つ目に SheetStyle）
Sheet = tuple[str, list[str], list[list[Any]]] | tuple[str, list[str], list[list[Any]], SheetStyle]


def _s(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _number_order(text: str) -> tuple[int, int, str]:
    return (0, int(text), "") if text.isascii() and text.isdigit() else (1, 0, text)


def _balloon_order(balloon: str | None) -> tuple[int, tuple[int, int, str], tuple[int, int, str]]:
    """風船番号の並べ方: 風船番号、サブ番号（無いのが先）の順。数字は数の順、ほかは文字の順、空欄は最後（空欄どうしは、呼ぶ側で品番の順にする）。"""
    if balloon is None:
        return (1, (0, 0, ""), (0, 0, ""))
    head, branch = split_balloon(balloon)
    return (0, _number_order(head), (-1, 0, "") if branch is None else _number_order(branch))


# 取り込みの画面で選ぶ項目（計算か画面で使う物だけ）。系列・タイプ・図面は品目の属性
BOM_FIELDS: dict[str, tuple[FieldSpec, ...]] = {
    "item": (*(f for f in TABLE_FIELDS["item"] if f.name in ("code", "name", "specification", "lifecycle")),
             *(FieldSpec(name, label, False) for name, label in ATTRIBUTES)),
    # 風船番号の列を使わないと、同じ部品の2か所が1行に畳まれて数量が減る（空欄の行はあってよい）
    "bom_line": tuple(replace(f, required=True) if f.name == "balloon" else f
                      for f in TABLE_FIELDS["bom_line"] if f.name != "level"),
    "cost": (*(f for f in TABLE_FIELDS["cost"] if f.name in ("mbom_code", "material", "direct", "amortization", "processing",
                                                              "adjustment", "indirect", "manufacturing")),
             *(FieldSpec(name, label, False) for name, label in COST_TEXTS)),
    "volume": TABLE_FIELDS["volume"],
}
TABLE_NAMES = {"item": "品目", "bom_line": "構成", "cost": "原価", "volume": "年間台数"}


class BomMap(NamedTuple):
    """取り込む表の種類と列の対応（項目の name → 見出し）。"""

    kind: str
    columns: dict[str, str]


def _missing(kind: str, columns: Mapping[str, str]) -> list[str]:
    return [f.label for f in BOM_FIELDS[kind] if f.required and f.name not in columns]


def table_kind(table: Table) -> BomMap:
    """見出しから表の種類（品目・構成・原価・年間台数）を当て、列の対応を作る。"""
    found: list[tuple[int, BomMap]] = []
    for kind, fields in BOM_FIELDS.items():
        columns, score = guess_columns(kind, table.headers, fields)
        if not _missing(kind, columns):
            found.append((score, BomMap(kind, columns)))
    if not found:
        raise ValueError(f"見出しから表の種類を判別できません（{table.name}）")
    return max(found, key=lambda x: x[0])[1]


def chosen_columns(f: Mapping[str, Any], table: Table) -> BomMap:
    """画面で選んだ表の種類と列の対応。"""
    kind, columns = f.get("table"), f.get("columns")
    if kind not in BOM_FIELDS or not isinstance(columns, dict):
        raise ValueError(f"{table.name} の表の種類と列の対応づけを選んでください")
    chosen = {str(k): str(v).strip() for k, v in columns.items() if v not in (None, "")}
    unknown = set(chosen) - {x.name for x in BOM_FIELDS[kind]}
    if unknown:
        raise ValueError(f"{TABLE_NAMES[kind]}に無い項目です: {'・'.join(sorted(unknown))}")
    for header in chosen.values():
        if header not in table.headers:
            raise ValueError(f"列「{header}」は {table.name} の見出しにありません")
    missing = _missing(kind, chosen)
    if missing:
        raise ValueError(f"{table.name}: {TABLE_NAMES[kind]}の必須の列が対応づいていません: {'・'.join(missing)}")
    return BomMap(kind, chosen)


def item_attributes(table: Table, columns: Mapping[str, str], fields: Sequence[tuple[str, str]] = ATTRIBUTES,
                    key: str = "code") -> Attributes:
    """品目の属性（系列・タイプ・図面・材料）を品番ごとに。対応の無い項目は空文字。
    原価の表の文字の項目（最終見積日）も同じ形で読む（fields=COST_TEXTS・key="mbom_code"。品番は設計の品番に直す）。"""
    at = {name: table.headers.index(columns[name]) if name in columns else None for name, _ in fields}
    code_at = table.headers.index(columns[key])
    result: Attributes = {}
    for row in table.rows:
        cell = row[code_at] if code_at < len(row) else None
        if cell is None or str(cell).strip() == "":
            continue
        try:
            code = mbom_to_ebom(cell) if key == "mbom_code" else to_code(cell)
        except (TypeError, ValueError):
            continue
        result[code] = {name: "" if i is None or i >= len(row) or row[i] is None else str(row[i]).strip()
                        for name, i in at.items()}
    return result


def _blank_balloon_repeats(table: Table, column_map: ColumnMap) -> list[tuple[str, str]]:
    """風船番号が空で、2行以上ある親と子（1行に畳まれる）。"""
    count: Counter[tuple[str, str]] = Counter()
    for _, r in column_map.records(table):
        try:
            if to_optional_code(r.get("balloon")) is None:
                count[(to_code(r["parent"]), to_code(r["child"]))] += 1
        except (TypeError, ValueError):
            continue
    return [pair for pair, n in count.items() if n > 1 and pair[0] != pair[1]]


class BomRead(NamedTuple):
    """取り込む表を読んだ物: 版・入った表の種類・警告の文・品目の属性。"""

    version: Version
    kinds: list[str]
    warnings: list[str]
    attributes: Attributes


def import_tables(tables: list[Table], maps: list[BomMap | None] | None = None) -> BomRead:
    """maps は表ごとの列の対応（tables と同じ並び）。無い表は見出しから表の種類を当てる。"""
    work = VersionImport(Version("v2", datetime.now().replace(microsecond=0)))
    kinds: list[str] = []
    notes: list[str] = []
    attributes: Attributes = {}
    names = {name for name, _ in (*ATTRIBUTES, *COST_TEXTS)}
    for i, table in enumerate(tables):
        kind, columns = (maps[i] if maps else None) or table_kind(table)
        column_map = ColumnMap(kind, table.headers, {k: v for k, v in columns.items() if k not in names})
        work.add_table(table, column_map)
        kinds.append(kind)
        found = (item_attributes(table, columns) if kind == "item" else
                 item_attributes(table, columns, COST_TEXTS, "mbom_code") if kind == "cost" else {})
        for code, values in found.items():
            attributes.setdefault(code, {}).update(values)
        if kind == "bom_line":
            repeats = _blank_balloon_repeats(table, column_map)
            if repeats:
                some = "・".join(f"{p} の {c}" for p, c in repeats[:5])
                notes.append(f"{table.name}: 風船番号が空で、同じ親と子の行が2行以上ある物が {len(repeats)} 組あり、"
                             f"1行分の数量で取り込みます（{some}{' など' if len(repeats) > 5 else ''}）")
    warnings = [f"{w.file}{'' if w.row is None else f' {w.row}行'}: {w.message}" for w in work.warnings]
    return BomRead(work.version, kinds, [*notes, *warnings], attributes)


class BomApi:
    def __init__(self, api: "Api") -> None:
        self.api = api
        self._store: BomStore | None = None

    @property
    def store(self) -> BomStore:
        # 表は最初の要求で作る。Api は DB の接続と別のスレッドで作られ、sqlite3 の接続は作ったスレッドでしか使えない
        if self._store is None:
            self._store = BomStore(self.api.store.connection)
            self.drop_old_bom()  # settings.json を置き換えて起動し直した時
        return self._store

    def drop_old_bom(self) -> bool:
        """設定が変わっていれば部品表を消す。"""
        return self.store.drop_old_bom()

    def routes(self) -> list[tuple[str, str, Callable[..., "Response"]]]:
        return [
            ("GET", r"/api/v2/labels", self.labels),
            ("GET", r"/api/v2/bom", self.bom_status),
            ("POST", r"/api/v2/bom/preview", self.bom_preview),
            ("POST", r"/api/v2/bom/import", self.bom_import),
            ("POST", r"/api/v2/bom/clear", self.bom_clear),
            ("GET", r"/api/v2/products", self.products),
            ("POST", r"/api/v2/export/sheet", self.export_sheet),
            ("GET", r"/api/v2/export/rollup-check", self.export_rollup_check),
        ]

    def _json(self, data: Any) -> "Response":
        from .api import _json_response

        return _json_response(data)

    # 部品表 -----------------------------------------------------------------

    def labels(self, params: dict[str, str]) -> "Response":
        return self._json({"labels": dict(settings.labels())})

    def bom_status(self, params: dict[str, str]) -> "Response":
        return self._json({"counts": self.store.bom_counts(), "samples": SAMPLES_DIR.is_dir()})

    def bom_clear(self, params: dict[str, str], body: dict[str, Any]) -> "Response":
        """取り込んだ部品表を全部消す。"""
        self.store.clear_bom()
        return self._json({"counts": self.store.bom_counts()})

    def bom_preview(self, params: dict[str, str], body: dict[str, Any]) -> "Response":
        """送られたファイルの見出しと先頭の行、表ごとの項目と列の当たり（保存した対応づけがあれば saved）。"""
        table, data = preview(body)
        tables = []
        scores: dict[str, int] = {}
        for kind, fields in BOM_FIELDS.items():
            guess, scores[kind] = guess_columns(kind, table.headers, fields)
            tables.append({"id": kind, "label": TABLE_NAMES[kind], "guess": guess,
                           "fields": [{"name": f.name, "label": f.label, "required": f.required} for f in fields],
                           "saved": self.store.find_columns(table.headers, kind)})
        saved = next((t["id"] for t in tables if t["saved"] is not None), None)
        guessed = max(scores, key=lambda k: scores[k])
        return self._json({**data, "tables": tables, "suggested": saved or (guessed if scores[guessed] else None)})

    def bom_import(self, params: dict[str, str], body: dict[str, Any]) -> "Response":
        """files（filename・content の base64）か、sample: true で見本の CSV を取り込む。入った表だけ入れ替える。

        files の1件に table と columns（項目 → 見出し）があればその対応で読み、決定の時に対応を保存する。無ければ見出しから
        表の種類を当てる。sheet は Excel のシート名。check: true は読んだ件数・警告・数量の食い違いを返すだけで、何も保存しない。
        """
        tables: list[Table] = []
        maps: list[BomMap | None] = []
        if body.get("sample"):
            if not SAMPLES_DIR.is_dir():
                raise ValueError("見本のデータがありません")
            tables = [read_csv(p) for p in sorted(SAMPLES_DIR.glob("*.csv"))]
        else:
            files = body.get("files")
            if not isinstance(files, list) or not files:
                raise ValueError("取り込むファイルを選んでください")
            for f in files:
                table, _, _ = read_upload(f)
                tables.append(table)
                maps.append(chosen_columns(f, table) if f.get("columns") is not None else None)
        version, kinds, warnings, attributes = import_tables(tables, maps)
        if body.get("check"):
            read = {"item": len(version.items), "bom_line": len(version.lines), "cost": len(version.cost_rows),
                    "volume": len(version.volumes)}
            return self._json({"tables": kinds, "warnings": warnings, "counts": {k: read[k] for k in dict.fromkeys(kinds)},
                               "conflicts": [{"parent": c.key[0], "balloon": c.key[1], "child": c.key[2],
                                              "quantities": [_s(x) for x in c.quantities]} for c in version.conflicts]})
        self.store.replace_bom(version, kinds, attributes)
        for table, chosen in zip(tables, maps):
            if chosen is not None:
                self.store.save_columns(table.headers, chosen.kind, chosen.columns)
        return self._json({"tables": kinds, "warnings": warnings, "counts": self.store.bom_counts()})

    def products(self, params: dict[str, str]) -> "Response":
        """品番検索: 製品（どこの子でもない親か、年間台数のある品目）のうち、品番・名称・系列に語を含み、タイプが合う物。

        product_specs は製品にあるタイプの一覧（条件の選択肢）。
        """
        bom = self.store.load_bom()
        attributes = self.store.load_attributes()
        words = {key: params.get(key, "").strip().casefold() for key in ("code", "name", "model")}
        spec = params.get("product_spec", "").strip()
        children = {line.child for line in bom.lines}
        products = {p for p in bom.parents() if p not in children} | set(bom.volumes)
        rows = []
        specs: dict[str, None] = {}
        for item in bom.items.values():
            if item.code not in products:
                continue
            attrs = {name: attributes.get(item.code, {}).get(name, "") for name, _ in ATTRIBUTES}
            if attrs["product_spec"]:
                specs[attrs["product_spec"]] = None
            texts = {"code": item.code, "name": item.name, "model": attrs["model"]}
            if any(word and word not in texts[key].casefold() for key, word in words.items()):
                continue
            if spec and attrs["product_spec"] != spec:
                continue
            volume = bom.volume(item.code)
            rows.append({"code": item.code, "name": item.name, **attrs,
                         "annual": None if volume is None else _s(volume.annual)})
        return self._json({"products": rows[:500], "product_specs": list(specs)})

    # Excel -----------------------------------------------------------------

    def export_sheet(self, params: dict[str, str], body: dict[str, Any]) -> "Response":
        """品番検索で選んだ製品品番から、構成と原価の Excel（excel.bat の入口と同じ物）。"""
        from .sheet import build  # sheet がこのモジュールを読むので、使う時に読む

        products = body.get("products")
        codes = [p for p in products if isinstance(p, str) and p.strip()] if isinstance(products, list) else []
        if not codes:
            raise ValueError("品番を選んでください")
        return self._xlsx(f"構成原価_{datetime.now():%Y%m%d-%H%M%S}",
                          build(self.store, codes, all_parts=body.get("all_parts") is True))

    def export_rollup_check(self, params: dict[str, str]) -> "Response":
        """積上げの確かめ: 製品ごとに、直下から積み上げた原価と、製品として登録された原価を並べる（データが足りているかを見る試し）。"""
        from .rollcheck import check_rows, summary_rows

        bom = self.store.load_bom()
        if not bom.items:
            raise ValueError("部品表が入っていません")
        head, rows = check_rows(bom)
        summary_head, summary = summary_rows(head, rows)
        rates = settings.rates()
        conditions = [["出力", None, "出力日時", datetime.now().replace(microsecond=0).isoformat(sep=" "), None],
                      *imported_rows(self.store.imported_at()),
                      ["率", None, "諸経費", rates.adjustment, None], ["率", None, "間接費", rates.indirect, None]]
        return self._xlsx(f"積上げの確かめ_{datetime.now():%Y%m%d-%H%M%S}",
                          [("集計", summary_head, summary), ("明細", head, rows, SheetStyle(freeze="E2", autofilter=True)),
                           ("計算条件", ["種類", "対象", "項目", "値", "備考"], conditions)])

    def _xlsx(self, name: str, sheets: list[Sheet]) -> "Response":
        from .api import Response

        data = save_workbook(write_sheets(sheets), {"計算条件": [1, 3]})
        return Response(200, data, XLSX_TYPE,
                        {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.xlsx"})


def part_rows(ws: Workspace, products: Sequence[str]) -> list[list[Any]]:
    """products の構成（全階層）に出てくる品番を1行に1つ（品番・名称・仕様）。並びは製品ごとに上からたどって出てきた順。"""
    found = structure(ws.bom, products)
    items = ws.bom.items
    codes: list[str] = []

    def walk(lines: list[Any], path: frozenset[str]) -> None:
        for p in lines:
            codes.append(p.part)
            if p.part in found.inside and p.part not in path:  # 循環はたどらない
                walk(found.inside[p.part], path | {p.part})

    for product in products:
        walk(found.direct.get(product, []), frozenset({product}))
    return [[code, items[code].name if code in items else None, items[code].specification if code in items else None]
            for code in dict.fromkeys(codes)]


class Formula(str):
    """Excel に式のまま書く文字（「=」で始まる）。ただの文字は「=」で始まっても式にしない。"""


def write_sheets(sheets: Sequence[Sheet]) -> Any:
    """シートの並びをブックにする（見出しの読み替えは save_workbook がする）。"""
    openpyxl = load_openpyxl()
    from openpyxl.comments import Comment
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, PatternFill

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, header, rows, *style in sheets:
        look = style[0] if style else SheetStyle()
        sheet = wb.create_sheet(title)
        for at, values in enumerate((header, *rows), 1):
            values = [v if isinstance(v, Formula) else ILLEGAL.sub("", v) if isinstance(v, str) else v for v in values]
            sheet.append(values)
            # 「=」で始まる文字を式にしない（式は Formula だけ）。sheet[sheet.max_row] は呼ぶたびに全セルを数え直す（行の数の2乗で遅い）ので、番号で指す
            for col, v in enumerate(values, 1):
                if isinstance(v, str) and not isinstance(v, Formula):
                    sheet.cell(row=at, column=col).data_type = "s"
        for col, v in enumerate(header, 1):
            if "\n" in v:  # 2段の見出しは折り返して見せる
                sheet.cell(row=1, column=col).alignment = Alignment(wrap_text=True, vertical="top")
        if look.paint:
            look.paint(sheet)
        for (row, col), (color, note) in look.marks.items():
            cell = sheet.cell(row=row + 2, column=col + 1)
            cell.fill = PatternFill("solid", fgColor=color)
            if note:
                cell.comment = Comment(ILLEGAL.sub("", note), "")
        for (row, col), form in look.formats.items():
            sheet.cell(row=row + 2, column=col + 1).number_format = form
        sheet.freeze_panes = look.freeze
        if look.autofilter:
            sheet.auto_filter.ref = sheet.dimensions
        for area, formula, color in look.rules:
            sheet.conditional_formatting.add(area, FormulaRule(formula=[formula], fill=PatternFill("solid", fgColor=color, bgColor=color)))
    return wb


IMPORTED_KINDS = (("cost", "原価"), ("bom_line", "構成"), ("item", "品目"), ("volume", "年間台数"))


def imported_rows(imported: Mapping[str, str]) -> list[list[Any]]:
    """計算条件の「取り込んだ日時」の行（種類・対象・項目・値・備考）。"""
    return [["取り込んだ日時", None, name, imported.get(kind), None if kind in imported else "取り込んでいない"]
            for kind, name in IMPORTED_KINDS]


class GridRow(NamedTuple):
    """構成と原価の格子の行1つ。marks は列（0 から）→ (色, メモ)。"""

    values: list[Any]
    marks: dict[int, tuple[str, str | None]]


GRID_LEFT = ["風船", "サブ番号", "品番", "名称", "仕様", "状態"]


def _rewrite_grid(ws: Workspace, products: Sequence[str]) -> tuple[list[str], list[GridRow]]:
    """products を横に並べ、その直下の1階層を出す表。行は風船番号と品番ごと、セルは数量。

    並びは風船番号の順。同じ風船番号の中は先に出てくる製品の順、風船番号の無い行は最後に品番の順。
    """
    found = structure(ws.bom, products)
    items = ws.bom.items
    grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for rank, product in enumerate(products):
        for s in found.direct.get(product, []):
            row = grouped.setdefault((s.balloon, s.part), {"balloon": s.balloon, "part": s.part, "rank": rank, "cells": {}})
            row["cells"][product] = s
    order = sorted(grouped.values(), key=lambda r: (
        _balloon_order(r["balloon"]),
        (r["rank"], 0, "") if r["balloon"] is not None else _number_order(r["part"]),
        r["part"]))
    head = [*GRID_LEFT, *(f"{p}\n{items[p].name if p in items else '未登録'}" for p in products)]
    out: list[GridRow] = []
    for r in order:
        part, cells = r["part"], r["cells"]
        item = items.get(part)
        marks: dict[int, tuple[str, str | None]] = {}
        state = None if item is None else item.lifecycle
        values: list[Any] = [*split_balloon(r["balloon"]), part, item.name if item else "未登録", item.specification if item else None, state]
        if item is None:
            marks[3] = (BAD_FILL, None)
        for product in products:
            s = cells.get(product)
            values.append(None if s is None else s.quantity)
        out.append(GridRow(values, marks))
    return head, out


def bom_routes(api: "Api") -> list[tuple[str, str, Callable[..., "Response"]]]:
    return BomApi(api).routes()
