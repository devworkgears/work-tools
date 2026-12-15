"""単体の参照実装（standalone/cost_sheet.py）が、画面の入口（build と write_sheets）と同じ Excel を出すか。データは見本（架空）。"""

import importlib.util
import io
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any

from bomcost import settings
from bomcost.importer import load_openpyxl, read_csv, save_workbook
from bomcost.sheet import build
from bomcost.study import StudyStore
from bomcost.studyapi import SAMPLES_DIR, import_tables, write_sheets

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("cost_sheet", ROOT / "standalone" / "cost_sheet.py")
cost_sheet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cost_sheet)

FILES = {"items": "部品マスタ.csv", "lines": "構成マスタ.csv", "costs": "原価.csv", "volumes": "年間台数.csv"}
# 時刻で変わるセル（計算条件の 出力日時・取り込んだ日時 の値）
CLOCK = ("出力日時", "原価", "構成", "品目", "年間台数")
COMBOS = [
    ["PR1001-001", "PR1002-001", "PR1004-001"],  # 元の製品とバリエーション・単価の違う部品
    ["PR1501-001", "PR1503-001"],
    ["PR2003-001", "PR2001-001", "PR1002-001"],  # 品番自身の費目が空の製品・ずれのある製品
    ["PR1503-001"],
    ["PR1001-001", "X9", "BT0008-001", "PR1002-001", "PR1003-001", "PR1004-001", "PR1501-001", "PR1502-001",
     "PR1503-001", "PR2001-001", "PR2002-001", "PR2003-001"],  # 全部の製品と、部品表に無い品番・構成の無い品番
]


def _color(c: Any) -> Any:
    return None if c is None else (c.type, c.rgb if c.type == "rgb" else c.theme if c.type == "theme" else c.indexed)


def _side(s: Any) -> Any:
    return (s.style, _color(s.color))


def cell_look(cell: Any) -> tuple:
    f, b, a = cell.fill, cell.border, cell.alignment
    return (cell.data_type, f.fill_type, _color(f.fgColor), cell.font.b, _color(cell.font.color),
            _side(b.left), _side(b.right), _side(b.top), _side(b.bottom), cell.number_format, a.wrap_text, a.vertical,
            cell.comment.text if cell.comment else None)


def sheet_facts(sheet: Any) -> dict[str, Any]:
    """シート1枚の見比べる中身。値・式・見た目はセルごと、列と行の幅・隠し・畳み、条件付き書式、固定するセル、隠したシート。"""
    cells = {}
    clock_rows = set()
    if sheet.title == "計算条件":
        clock_rows = {r for r in range(2, sheet.max_row + 1)
                      if sheet.cell(r, 1).value in ("出力", "取り込んだ日時") and sheet.cell(r, 3).value in CLOCK}
    for row in sheet.iter_rows():
        for cell in row:
            value = "<時刻>" if cell.row in clock_rows and cell.column == 4 else cell.value
            cells[cell.coordinate] = (value, cell_look(cell))
    rules = sorted((str(area.sqref), r.formula, _color(r.dxf.fill.fgColor), _color(r.dxf.fill.bgColor))
                   for area in sheet.conditional_formatting for r in area.rules)
    columns = {k: (d.width, d.hidden, d.outline_level, d.min, d.max) for k, d in sheet.column_dimensions.items()}
    rows = {k: (d.height, d.hidden, d.outline_level) for k, d in sheet.row_dimensions.items() if d.height or d.hidden or d.outline_level}
    return {"state": sheet.sheet_state, "freeze": sheet.freeze_panes, "size": (sheet.max_row, sheet.max_column),
            "cells": cells, "rules": rules, "columns": columns, "rows": rows}


class SameAsTheApp(unittest.TestCase):
    def setUp(self) -> None:
        kept = settings.current()
        self.addCleanup(settings.use, kept)
        # 品番の桁の変換を使わない設定（見本の原価の品番は品目の品番と同じ形）。率は 10%・20%
        settings.use(settings.Settings(adjustment_percent=Decimal(10), indirect_percent=Decimal(20)))
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        self.store = StudyStore(conn)
        version, kinds, _, attributes = import_tables([read_csv(p) for p in sorted(SAMPLES_DIR.glob("*.csv"))])
        self.store.replace_bom(version, kinds, attributes)
        self.data = cost_sheet.read_data(*(SAMPLES_DIR / FILES[k] for k in ("items", "lines", "costs", "volumes")))
        made = tempfile.TemporaryDirectory()
        self.addCleanup(made.cleanup)
        self.dir = Path(made.name)

    def books(self, codes: list[str]) -> tuple[Any, Any]:
        openpyxl = load_openpyxl()
        app = save_workbook(write_sheets(build(self.store, codes, "codes.txt")), {"計算条件": [1, 3]})
        out = self.dir / "standalone.xlsx"
        cost_sheet.write(cost_sheet.build(self.data, codes, (Decimal("0.1"), Decimal("0.2")), "codes.txt"), out)
        return openpyxl.load_workbook(io.BytesIO(app)), openpyxl.load_workbook(out)

    def assert_same(self, codes: list[str]) -> None:
        app, alone = self.books(codes)
        self.assertEqual(alone.sheetnames, app.sheetnames)
        for name in app.sheetnames:
            want, got = sheet_facts(app[name]), sheet_facts(alone[name])
            for key in want:
                if key == "cells":
                    diff = {k: (want["cells"].get(k), got["cells"].get(k)) for k in {*want["cells"], *got["cells"]}
                            if want["cells"].get(k) != got["cells"].get(k)}
                    self.assertEqual(diff, {}, f"{name} のセル")
                else:
                    self.assertEqual(got[key], want[key], f"{name} の {key}")

    def test_every_sheet_and_cell_is_the_same(self) -> None:
        for codes in COMBOS:
            with self.subTest(codes=codes):
                self.assert_same(codes)

    def test_a_product_without_its_material_is_the_same_and_listed_in_the_checks(self) -> None:
        # 見本の原価の表から PR1503-001 の材料費を消した物を、両方の作りに読ませる
        costs = (SAMPLES_DIR / FILES["costs"]).read_text(encoding="utf-8-sig").splitlines()
        head = costs[0].split(",")
        at = head.index("材料費")
        for i, line in enumerate(costs):
            cells = line.split(",")
            if cells[0] == "PR1503-001":
                cells[at] = ""
                costs[i] = ",".join(cells)
        files = {k: self.dir / FILES[k] for k in FILES}
        for k, path in files.items():
            path.write_text("\n".join(costs) + "\n" if k == "costs" else (SAMPLES_DIR / FILES[k]).read_text(encoding="utf-8-sig"),
                            encoding="utf-8")
        version, kinds, _, attributes = import_tables([read_csv(p) for p in sorted(files.values())])
        self.store.replace_bom(version, kinds, attributes)
        self.data = cost_sheet.read_data(*(files[k] for k in ("items", "lines", "costs", "volumes")))
        for codes in (["PR1503-001"], ["PR1001-001", "PR1503-001", "PR1002-001"]):
            with self.subTest(codes=codes):
                self.assert_same(codes)
        for sheets in (build(self.store, ["PR1001-001", "PR1503-001"]),
                       cost_sheet.build(self.data, ["PR1001-001", "PR1503-001"], (Decimal("0.1"), Decimal("0.2")))):
            checks = next(s[2] for s in sheets if s[0] == "確認")
            self.assertIn(["製品の材料費が未登録", "PR1503-001", "製品の材料費が未登録（ずれを空にし、積上げ＋品番自身の費目で計算）"],
                          checks)
            self.assertNotIn("PR1001-001", [r[1] for r in checks if r[0] == "製品の材料費が未登録"])


class PartItemsOrder(unittest.TestCase):
    """品目（部品）の並び: 構成と原価（1列の形）の格子で初めて出てきた順。データは見本（架空）。"""

    def setUp(self) -> None:
        kept = settings.current()
        self.addCleanup(settings.use, kept)
        settings.use(settings.Settings(adjustment_percent=Decimal(10), indirect_percent=Decimal(20)))
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        self.store = StudyStore(conn)
        version, kinds, _, attributes = import_tables([read_csv(p) for p in sorted(SAMPLES_DIR.glob("*.csv"))])
        self.store.replace_bom(version, kinds, attributes)
        self.data = cost_sheet.read_data(*(SAMPLES_DIR / FILES[k] for k in ("items", "lines", "costs", "volumes")))

    @staticmethod
    def parts_and_grid(sheets: list) -> tuple[list[str], list[str]]:
        found = {s[0]: s for s in sheets}
        _, head, rows, *_ = found["構成と原価"]
        code = head.index("品番")
        grid = [r[code] for r in rows[:rows.index([None] * len(head))]]
        return [r[0] for r in found["品目（部品）"][2]], list(dict.fromkeys(grid))

    def test_both_follow_the_grid_rows(self) -> None:
        # PR1001-001: 組立品 FR0010-001 の中にも BT0008-001 があるが、格子では ST0050-001（風船 20）の後（風船 31）
        direct = ["FR0010-001", "ST0050-001", "CV0210-001", "BT0008-001", "MT0300-001"]
        app = build(self.store, ["PR1001-001"])
        alone = cost_sheet.build(self.data, ["PR1001-001"], (Decimal("0.1"), Decimal("0.2")))
        for name, sheets in (("今の作り", app), ("単体版", alone)):
            parts, grid = self.parts_and_grid(sheets)
            self.assertEqual(parts, direct, name)
            self.assertEqual(parts, grid, name)
            self.assertGreater(parts.index("BT0008-001"), parts.index("ST0050-001"), name)

    def test_several_products_list_each_part_once_in_the_grid_order(self) -> None:
        codes = ["PR1001-001", "PR1002-001", "PR2003-001"]
        app = build(self.store, codes)
        alone = cost_sheet.build(self.data, codes, (Decimal("0.1"), Decimal("0.2")))
        for name, sheets in (("今の作り", app), ("単体版", alone)):
            parts, grid = self.parts_and_grid(sheets)
            self.assertEqual(parts, grid, name)
            self.assertEqual(len(parts), len(set(parts)), name)

    def test_the_inside_parts_follow_the_direct_ones_when_asked(self) -> None:
        # 今の作りで組立品の中まで出す時: 直下の品番（格子の順）の後ろに、FR0010-001 の中の部品をたどった順で
        parts, _ = self.parts_and_grid(build(self.store, ["PR1001-001"], all_parts=True))
        self.assertEqual(parts, ["FR0010-001", "ST0050-001", "CV0210-001", "BT0008-001", "MT0300-001",
                                 "HG0040-001", "PN0041-001", "KB0120-001", "PL0030-001"])

    def test_the_gap_row_and_the_unchanged_cost(self) -> None:
        """何も打ち替えていない時: ずれは ERP − 積上げ（現行）− 品番自身の費目、製造原価（現行）は 4章の式の値。"""
        sheets = {s[0]: s for s in cost_sheet.build(self.data, ["PR2003-001"], (Decimal("0.1"), Decimal("0.2")))}
        _, head, rows, _ = sheets["構成と原価"]
        lines = {r[4]: r for r in rows if r and r[4] in ("積上げ（現行）", "材料費小計（ERP）", "ずれ", "製造原価（現行）")}
        col = head.index("PR2003-001\n製品10")
        # 積上げ（現行）: FR0020 1056 + ST0052 310×4 + CV0220 1100 + BT0010 12×8 + MT0310 6200
        self.assertEqual(lines["積上げ（現行）"][col], Decimal(1056 + 1240 + 1100 + 96 + 6200))
        self.assertEqual(lines["材料費小計（ERP）"][col], Decimal(12000))
        r = {name: rows.index(line) + 2 for name, line in lines.items()}
        c = cost_sheet.column(col + 1)
        self.assertEqual(lines["ずれ"][col], f"={c}{r['材料費小計（ERP）']}-{c}{r['積上げ（現行）']}"
                                            + "".join(f"-{c}{r['積上げ（現行）'] - 3 + i}" for i in range(3)))
        # （12000 ＋ 900 ＋ 750）× 1.1 × 1.2 ＋ 2450
        self.assertEqual(lines["製造原価（現行）"][col], Decimal("13650") * Decimal("1.1") * Decimal("1.2") + 2450)


if __name__ == "__main__":
    unittest.main()
