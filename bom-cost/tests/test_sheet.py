"""画面を通さずに、製品品番の一覧から構成と原価の Excel を出す入口。データは架空。"""

import contextlib
import csv
import io
import json
import sqlite3
import tempfile
import unittest
from typing import Any
from datetime import date
from decimal import Decimal
from pathlib import Path

import example_settings
from test_study_level import ALL, bom, raw_bom, with_sums
from bomcost import settings
from bomcost.api import Api
from bomcost.importer import load_openpyxl, save_workbook
from bomcost.model import CostHead, CostRow, Item, Volume
from bomcost.sheet import build, main, read_codes
from bomcost.store import Store
from bomcost.studyapi import write_sheets
from bomcost.study import Prices, StudyStore

D = Decimal
GRID, FLAT = "構成と原価（風船番号あり）", "構成と原価（風船番号なし）"
SHEETS = [GRID, FLAT, "製品一覧", "部品一覧"]  # 出すシートはこの4枚だけ（この順）


def folder(case: unittest.TestCase) -> Path:
    made = tempfile.TemporaryDirectory()
    case.addCleanup(made.cleanup)
    return Path(made.name)


class ReadCodes(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = folder(self)

    def test_text_keeps_the_order_and_drops_blanks_and_repeats(self) -> None:
        path = self.dir / "codes.txt"
        path.write_text("品番\nP1\n\n P2 \nP1\nP3\tメモ\n", encoding="utf-8")
        self.assertEqual(read_codes(path), ["品番", "P1", "P2", "P3"])

    def test_csv_and_xlsx_read_the_first_column(self) -> None:
        path = self.dir / "codes.csv"
        with path.open("w", encoding="cp932", newline="") as f:
            csv.writer(f).writerows([["品番", "名称"], ["P1", "製品1"], ["P2", ""]])
        self.assertEqual(read_codes(path), ["品番", "P1", "P2"])
        book = load_openpyxl().Workbook()
        for row in (["品番"], [12345], ["P2"]):
            book.active.append(row)
        book.save(self.dir / "codes.xlsx")
        self.assertEqual(read_codes(self.dir / "codes.xlsx"), ["品番", "12345", "P2"])  # 数字だけの品番は文字に


class Build(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.store = StudyStore(self.conn)
        v = raw_bom()
        v.add_cost(CostRow("P1", {CostHead.PROCESSING: D(100), CostHead.AMORTIZATION: D(50), CostHead.DIRECT: D(200)}))
        v.add_volume(Volume("P1", D(1000)))
        self.store.replace_bom(with_sums(v), ALL)

    def sheets(self, codes: list[str]) -> dict:
        return {name: (head, rows) for name, head, rows, *_ in build(self.store, codes)}

    def test_only_the_four_sheets_come_out_and_products_without_parts_are_left_out(self) -> None:
        got = self.sheets(["品番", "P1", "X9", "K", "P2"])
        self.assertEqual(list(got), SHEETS)
        # 1つ目の数字の無い値は見出しとみて捨てる。部品表に無い品番（X9）・子部品の無い品番（K）は構成と原価の列に出さない
        for name in (GRID, FLAT):
            head, _ = got[name]
            self.assertEqual([h.split("\n")[0] for h in head[head.index("単価の差") + 1:]], ["現行", "P1", "現行", "P2"], name)
        # 製品一覧には選択した品番を全部、選択した順に出す。部品表に無い品番は品番だけの行
        made = got["製品一覧"][1]
        self.assertEqual([r[0] for r in made], ["P1", "X9", "K", "P2"])
        self.assertEqual(made[1][1:], [None] * (len(made[1]) - 1))
        self.assertIsNotNone(made[2][1])  # 部品表にある K は名称が入る
        head, _ = got[GRID]
        self.assertEqual(head[:11], ["風船", "サブ番号", "品番（現行）", "品番", "名称", "仕様", "材料", "状態", "単価（現行）", "単価", "単価の差"])

    def test_with_no_product_that_has_parts_only_the_empty_lists_come_out(self) -> None:
        got = self.sheets(["X9", "K"])
        self.assertEqual(list(got), ["製品一覧", "部品一覧"])
        self.assertEqual([r[0] for r in got["製品一覧"][1]], ["X9", "K"])
        self.assertEqual(got["部品一覧"][1], [])

    def test_missing_costs_and_volumes_are_colored_in_the_grid(self) -> None:
        # 未登録の償却費・年間台数は、変更後の列のセルに色（P1 は登録あり・P2 は無い）
        _, head, rows, style = next(s for s in build(self.store, ["P1", "P2"]) if s[0] == GRID)
        foot = {r[4]: at for at, r in enumerate(rows)}
        for name in ("償却費", "年間台数"):
            self.assertIn((foot[name], 14), style.marks, name)
            self.assertNotIn((foot[name], 12), style.marks, name)

    def test_the_prices_times_quantities_add_up_to_the_material_of_each_product(self) -> None:
        head, rows = self.sheets(["P1", "P2"])[GRID]
        grid = rows[:rows.index([None] * len(head))]
        prices = Prices(self.store.load_bom())
        for i, product in enumerate(["P1", "P2"]):
            column = sum(r[9] * r[12 + 2 * i] for r in grid if r[12 + 2 * i] is not None)  # 変更後の列
            self.assertEqual(column, prices.of(product).value)
        foot = {r[4]: r for r in rows[len(grid) + 1:]}
        self.assertEqual(foot["積上げ"][12], f"=SUMPRODUCT($J$2:$J${len(grid) + 1},M2:M{len(grid) + 1})")
        self.assertEqual((foot["諸経費"][8], foot["諸経費"][9]), ("率", settings.rates().adjustment))
        self.assertEqual([foot["年間台数"][c] for c in (12, 14)], [D(1000), None])

    def test_formulas_are_written_as_formulas_and_names_stay_text(self) -> None:
        v = bom()
        v.add_item(Item("K", "=1+1"))  # 「=」で始まる名称は式にしない
        self.store.replace_bom(v, ("item",))
        book = load_openpyxl().load_workbook(io.BytesIO(save_workbook(write_sheets(build(self.store, ["P1"])))))
        sheet = book[GRID]
        cells = {sheet.cell(row=r, column=5).value: r for r in range(2, sheet.max_row + 1)}
        self.assertEqual(sheet.cell(row=cells["材料費小計"], column=13).data_type, "f")
        self.assertEqual(sheet.cell(row=cells["=1+1"], column=5).data_type, "s")
        self.assertEqual(sheet.cell(row=cells["諸経費"], column=10).number_format, "0.0%")
        self.assertEqual(sheet.freeze_panes, "L2")
        # 品番・単価を打ち替えると色が付く（条件付き書式）
        rules = {str(area.sqref): [r.formula[0] for r in found] for area, found in sheet.conditional_formatting._cf_rules.items()}
        self.assertIn('$D2<>$C2', rules["D2:D4"][0])
        self.assertIn('$J2<>$I2', rules["J2:J4"][0])

    def foot_of(self, codes: list[str]) -> dict:
        head, rows = self.sheets(codes)[GRID]
        grid = rows[:rows.index([None] * len(head))]
        return {r[4]: r for r in rows[len(grid) + 1:]}

    def test_the_foot_rows_and_the_own_costs_of_the_current_column(self) -> None:
        # 下の行の並び。品番自身の費目は現行の列に原価の表の値、変更後の列はそのセルを見る
        v = raw_bom(U="35")
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: D(500)}))
        self.store.replace_bom(v, ALL, {"P1": {"own_other": "10", "own_finish": "20", "own_packing": "5"}})
        foot = self.foot_of(["P1", "P2"])
        self.assertEqual(list(foot), ["積上げ", "その他", "表面処理費", "包装費", "ずれ", "材料費小計", "加工費", "償却費", "諸経費", "材料費合計",
                                      "間接費", "直接費", "製造原価", "差", "差（%）", "年間台数", "年間の影響"])
        self.assertEqual([foot[n][11] for n in ("その他", "表面処理費", "包装費")], [D(10), D(20), D(5)])

    def test_the_two_column_form_fixes_the_gap_when_the_current_structure_is_corrected(self) -> None:
        # 2列の形: 現行の列の材料費小計は ERP の値、ずれは そこ − 現行の積上げ − 費目 の式。変更後の列のずれは現行の列を見る
        v = raw_bom(U="35")  # 組立品は登録の単価・製品 P2 は ERP の材料費が無い
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: D(500)}))
        self.store.replace_bom(v, ALL, {"P1": {"own_other": "10"}})
        book = load_openpyxl().load_workbook(io.BytesIO(save_workbook(write_sheets(build(self.store, ["P1", "P2"])))))
        sheet = book[GRID]
        cells = {sheet.cell(row=r, column=5).value: r for r in range(2, sheet.max_row + 1)}
        self.assertNotIn("材料費小計（ERP）", cells)
        self.assertNotIn("積上げ（現行）", cells)
        row = lambda name, col: sheet.cell(row=cells[name], column=col).value  # noqa: E731
        self.assertEqual(row("材料費小計", 12), 500)  # 現行の列（L）
        self.assertEqual(row("ずれ", 12), f'=L{cells["材料費小計"]}-L{cells["積上げ"]}-L{cells["その他"]}-L{cells["表面処理費"]}'
                                          f'-L{cells["包装費"]}')
        self.assertEqual(row("ずれ", 13), f'=L{cells["ずれ"]}')  # 変更後の列（M）
        self.assertEqual(row("材料費小計", 13), "=" + "+".join(f"M{cells[n]}" for n in ("積上げ", "その他", "表面処理費", "包装費", "ずれ")))
        # ERP の材料費が無い製品（P2）は、ずれが空で、現行の材料費小計も式
        self.assertIsNone(row("ずれ", 14))
        self.assertEqual(row("材料費小計", 14), "=" + "+".join(f"N{cells[n]}" for n in ("積上げ", "その他", "表面処理費", "包装費", "ずれ")))

    def test_the_product_items_show_the_values_without_comparing_them(self) -> None:
        # 製品一覧は原価の表の値のままで、値どうしを見比べない（色が無い）。数字として読めない値は空
        v = bom()
        v.add_cost(CostRow("P2", {CostHead.MATERIAL: D(300)}))
        self.store.replace_bom(v, ALL, {"P2": {"own_material": "40", "others_material": "0", "own_other": "abc"}})
        got = build(self.store, ["P1", "P2"])
        name, head, made, style = next(s for s in got if s[0] == "製品一覧")
        tail = head.index("材料費（自身）")
        self.assertEqual(made[1][tail:tail + 3], [D(40), D(0), D(300)])
        self.assertIsNone(made[1][head.index("その他")])
        self.assertEqual(style.marks, {})
        # 構成と原価の下の行には、材料費の内訳を出さない
        foot = self.foot_of(["P2"])
        self.assertFalse(set(foot) & {"材料費（自身）", "材料費（自身以外）"})
        self.assertIsNone(foot["その他"][11])

    def test_stuff_sits_right_of_the_specification_and_items_are_split(self) -> None:
        # 材料は構成と原価の仕様の右に。品目は製品と部品に分け、材料・最終見積日・年間台数を持つ
        v = raw_bom()  # 組立品 U も原価の表に材料費が無い
        v.add_volume(Volume("P1", D(1000)))
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: D(500), CostHead.PROCESSING: D(100), CostHead.ADJUSTMENT: D(30),
                                  CostHead.INDIRECT: D(40), CostHead.MANUFACTURING: D(900)}))
        v.add_cost(CostRow("K", {CostHead.MATERIAL: D(7)}))
        # 最終見積日は原価の表の項目なので、原価の行のある品番だけ残る（Q は原価の行が無い）
        self.store.replace_bom(v, ALL, {"U": {"stuff": "SPCC"}, "K": {"quoted": "2026-11-02"},
                                        "P1": {"quoted": "2026-10-01", "own_other": "10", "material_total": "650"},
                                        "Q": {"quoted": "2026-01-01"}})
        self.assertNotIn("Q", self.store.load_attributes())
        got = self.sheets(["P1", "P2"])
        for name in (GRID, FLAT):
            head, rows = got[name]
            at = head.index("材料")
            self.assertEqual(head[at - 1], "仕様", name)
            code = head.index("品番")
            self.assertEqual({r[code]: r[at] for r in rows if r[code] in ("U", "K")}, {"U": "SPCC", "K": None}, name)
        head, made = got["製品一覧"]
        # 製品は仕様・材料を持たず、費目を製造原価まで、原価の表（ERP）の値のまま並べる（式は無い・未登録は空）
        self.assertEqual(head, ["品番", "名称", "年間台数", "最終見積日", "その他", "表面処理費", "包装費", "材料費（自身）",
                                "材料費（自身以外）", "材料費", "加工費", "償却費", "諸経費", "材料費合計", "間接費", "直接費", "製造原価"])
        self.assertEqual([r[0] for r in made], ["P1", "P2"])
        self.assertEqual(made[0], ["P1", "P1 の名称", D(1000), "2026-10-01", D(10), None, None, None, None,
                                   D(500), D(100), None, D(30), D(650), D(40), None, D(900)])
        self.assertFalse([x for r in made for x in r if isinstance(x, str) and x.startswith("=")])
        head, bought = got["部品一覧"]
        self.assertEqual(head, ["品番", "名称", "仕様", "材料", "年間台数", "最終見積日", "材料費"])
        parts = {r[0]: r for r in bought}
        self.assertNotIn("P1", parts)
        self.assertEqual(parts["U"][3], "SPCC")
        self.assertEqual(parts["K"][3:], [None, None, "2026-11-02", D(7)])  # 材料費は原価の表の値（積み上げない）
        self.assertIsNone(parts["U"][6])

    def test_the_quote_date_is_read_from_the_cost_table_and_stuff_from_the_items(self) -> None:
        from bomcost.importer import Table
        from bomcost.studyapi import BomMap, import_tables

        items = Table("品目.csv", ("品番", "名称", "材料"), (("U", "u", "SPCC"),))
        costs = Table("原価.csv", ("原価の品番", "材料費", "最終見積日", "その他", "材料費（自身以外）"),
                      (("123456010", "35", "2026-11-02", "3", "30"),))  # 設定の桁で 12345601 に戻る
        read = import_tables([items, costs], [BomMap("item", {"code": "品番", "name": "名称", "stuff": "材料"}),
                                              BomMap("cost", {"mbom_code": "原価の品番", "material": "材料費", "quoted": "最終見積日",
                                                              "own_other": "その他", "others_material": "材料費（自身以外）"})])
        self.assertEqual(read.attributes["U"]["stuff"], "SPCC")
        got = read.attributes["12345601"]
        self.assertEqual([got.get(n) for n in ("quoted", "own_other", "others_material")], ["2026-11-02", "3", "30"])

    def book(self) -> Any:
        return load_openpyxl().load_workbook(io.BytesIO(save_workbook(write_sheets(build(self.store, ["P1", "P2"])))))

    def test_without_balloons_the_two_column_form_has_one_row_per_part(self) -> None:
        book = self.book()
        with_balloon, flat = book[GRID], book[FLAT]
        self.assertEqual([flat.cell(row=1, column=c).value for c in range(1, 10)],
                         ["品番（現行）", "品番", "名称", "仕様", "材料", "状態", "単価（現行）", "単価", "単価の差"])

        def grid(sheet: Any, code: int, columns: tuple[int, int]) -> dict[str, list[Any]]:
            out: dict[str, list[Any]] = {}
            for r in range(2, sheet.max_row + 1):
                part = sheet.cell(row=r, column=code).value
                if part is None:
                    break
                got = out.setdefault(part, [0, 0])
                for i, c in enumerate(columns):
                    got[i] += sheet.cell(row=r, column=c).value or 0
            return out

        flat_rows = grid(flat, 2, (11, 13))  # 製品ごとに 現行・変更後 の2列（変更後を見る）
        self.assertEqual(flat_rows, grid(with_balloon, 4, (13, 15)))
        self.assertEqual(flat_rows, grid(flat, 2, (10, 12)))  # 現行の列も同じ
        parts = [flat.cell(row=r, column=2).value for r in range(2, len(flat_rows) + 2)]
        self.assertEqual(parts, sorted(parts))
        rules = {str(area.sqref): [r.formula[0] for r in found] for area, found in flat.conditional_formatting._cf_rules.items()}
        self.assertEqual(rules[f"K2:K{len(flat_rows) + 1}"], ["K2<>J2"])
        cells = {flat.cell(row=r, column=3).value: r for r in range(2, flat.max_row + 1)}
        self.assertEqual(flat.cell(row=cells["差"], column=11).value, f"=K{cells['製造原価']}-J{cells['製造原価']}")
        self.assertNotIn("現行（風船なし）", book.sheetnames)

    def test_an_old_quote_is_colored_in_the_items_and_not_shown_in_the_grid(self) -> None:
        v = bom()
        v.add_cost(CostRow("P1", {CostHead.PROCESSING: D(1)}))
        self.store.replace_bom(v, ALL, {"K": {"quoted": "2020-01-01"}, "S": {"quoted": date.today().isoformat()},
                                        "P1": {"quoted": "2020-01-01"}})
        book = self.book()
        for name in (GRID, FLAT):
            self.assertNotIn("最終見積日", [c.value for c in book[name][1]], name)
        for name, key, at in (("部品一覧", "K", 6), ("製品一覧", "P1", 4)):
            sheet = book[name]
            self.assertEqual(sheet.cell(row=1, column=at).value, "最終見積日")
            rows = {sheet.cell(row=r, column=1).value: r for r in range(2, sheet.max_row + 1)}
            self.assertEqual(sheet.cell(row=rows[key], column=at).value, "2020-01-01")
            self.assertTrue(sheet.cell(row=rows[key], column=at).fill.fgColor.rgb.endswith("FCE4D6"), name)
        parts = book["部品一覧"]
        s = next(r for r in range(2, parts.max_row + 1) if parts.cell(row=r, column=1).value == "S")
        self.assertFalse(parts.cell(row=s, column=6).fill.fgColor.rgb.endswith("FCE4D6"))

    def test_the_same_part_under_two_balloons_becomes_one_row(self) -> None:
        from bomcost.sheet import _without_balloon
        from bomcost.studyapi import GridRow

        head = ["風船", "サブ番号", "品番", "名称", "仕様", "状態", "P1", "P2"]
        grid = [GridRow(["2", None, "B", "b", None, None, D(1), None], {}, False),
                GridRow(["1", None, "A", "a", None, None, D(2), D(1)], {2: ("X", None)}, False),
                GridRow(["3", None, "A", "a", None, None, D(3), None], {}, False)]
        got_head, got = _without_balloon(head, grid)
        self.assertEqual(got_head, head[2:])
        self.assertEqual([g.values for g in got], [["A", "a", None, None, D(5), D(1)], ["B", "b", None, None, D(1), None]])
        self.assertEqual(got[0].marks, {0: ("X", None)})

    def test_the_current_values_are_grey_and_the_totals_stand_out(self) -> None:
        # 比べる元（品番（現行）・単価（現行）・現行の列）は灰色、合計の行は太字、金額は桁区切りで負を赤
        book = self.book()
        sheet = book[GRID]
        cells = {sheet.cell(row=r, column=5).value: r for r in range(2, sheet.max_row + 1)}
        self.assertEqual({c for c in "ABCDEFGHIJKLMNOP" if sheet[f"{c}2"].fill.fgColor.rgb.endswith("F2F2F2")}, {"C", "I", "L", "N"})
        self.assertTrue(sheet["A1"].font.bold)
        self.assertTrue(sheet.cell(row=cells["製造原価"], column=5).font.bold)
        self.assertEqual(sheet["J2"].number_format, "#,##0.00;[Red]-#,##0.00")

    def test_the_two_column_form_puts_the_current_quantity_beside_unfolded(self) -> None:
        book = self.book()
        sheet = book[GRID]
        head = [sheet.cell(row=1, column=c).value for c in range(12, 16)]
        self.assertEqual([h.split("\n")[:2] for h in head], [["現行", "P1"], ["P1", self.store.load_bom().items["P1"].name],
                                                            ["現行", "P2"], ["P2", self.store.load_bom().items["P2"].name]])
        self.assertFalse(sheet.column_dimensions["L"].hidden)  # 現行の列は畳まない
        self.assertFalse(sheet.column_dimensions["N"].hidden)
        cells = {sheet.cell(row=r, column=5).value: r for r in range(2, sheet.max_row + 1)}
        last = cells[None] - 1
        for r in range(2, last + 1):
            self.assertEqual(sheet.cell(row=r, column=12).value, sheet.cell(row=r, column=13).value)
        # 下の行は現行の列にも同じ式で出し、差は 変更後 − 現行。変更後の費目は現行の列のセルを見る
        self.assertEqual(sheet.cell(row=cells["積上げ"], column=15).value, f"=SUMPRODUCT($J$2:$J${last},O2:O{last})")
        self.assertEqual(sheet.cell(row=cells["積上げ"], column=14).value, f"=SUMPRODUCT($I$2:$I${last},N2:N{last})")
        self.assertEqual(sheet.cell(row=cells["加工費"], column=12).value, 100)
        self.assertEqual(sheet.cell(row=cells["加工費"], column=13).value, f"=L{cells['加工費']}")
        self.assertIsNone(sheet.cell(row=cells["償却費"], column=15).value)  # 登録の無い費目は両方とも空
        self.assertEqual(sheet.cell(row=cells["製造原価"], column=12).value,
                         f"=L{cells['材料費合計']}+L{cells['間接費']}+L{cells['直接費']}")
        self.assertEqual(sheet.cell(row=cells["差"], column=13).value, f"=M{cells['製造原価']}-L{cells['製造原価']}")
        self.assertIsNone(sheet.cell(row=cells["差"], column=12).value)
        now = f"L{cells['製造原価']}"
        self.assertEqual(sheet.cell(row=cells["差（%）"], column=13).value, f'=IF({now}=0,"",M{cells["差"]}/{now})')
        self.assertEqual(sheet.cell(row=cells["差（%）"], column=13).number_format, "0.0%")
        self.assertIsNone(sheet.cell(row=cells["差（%）"], column=12).value)
        self.assertEqual(sheet.cell(row=cells["材料費小計"], column=13).value,
                         "=" + "+".join(f"M{cells[n]}" for n in ("積上げ", "その他", "表面処理費", "包装費", "ずれ")))
        self.assertNotIn("製造原価（現行）", cells)
        rules = {str(area.sqref): [r.formula[0] for r in found] for area, found in sheet.conditional_formatting._cf_rules.items()}
        self.assertEqual(rules[f"M2:M{last}"], ["M2<>L2"])
        self.assertEqual(rules[f"O2:O{last}"], ["O2<>N2"])


class FromSearch(unittest.TestCase):
    """画面の［品番から Excel］: 品番検索で選んだ品番から、同じ Excel を検討を作らずに出す。"""

    def setUp(self) -> None:
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.api = Api(self.store)
        StudyStore(self.store.connection).replace_bom(bom(), ALL)

    def post(self, body: object):
        return self.api.handle("POST", "/api/v2/export/sheet", "", json.dumps(body).encode())

    def test_the_chosen_products_come_out_as_the_same_workbook(self) -> None:
        r = self.post({"products": ["P1", "P2"]})
        self.assertEqual(r.status, 200, r.body[:200])
        self.assertIn("filename*=UTF-8''%E6%A7%8B%E6%88%90%E5%8E%9F%E4%BE%A1_", r.headers["Content-Disposition"])  # 構成原価_
        book = load_openpyxl().load_workbook(io.BytesIO(r.body))
        self.assertEqual(book.sheetnames, SHEETS)
        self.assertEqual([book[GRID].cell(row=1, column=c).value.split("\n")[0] for c in (13, 15)], ["P1", "P2"])
        self.assertEqual(self.api.handle("GET", "/api/v2/studies", "", b"").json()["studies"], [])  # 検討は作らない

    def test_the_part_items_are_level_one_unless_asked_for_the_inside(self) -> None:
        # 見本: P1・P2 の直下は U・K・S。U の中に K・V、V の中に B
        def parts(body: dict) -> list[str]:
            book = load_openpyxl().load_workbook(io.BytesIO(self.post(body).body))
            return sorted(r[0] for r in book["部品一覧"].iter_rows(min_row=2, values_only=True))

        self.assertEqual(parts({"products": ["P1", "P2"]}), ["K", "S", "U"])
        self.assertEqual(parts({"products": ["P1", "P2"], "all_parts": True}), ["B", "K", "S", "U", "V"])
        self.assertEqual(parts({"products": ["P1"], "all_parts": "yes"}), ["K", "S", "U"])  # 真偽でない値は印なしと同じ

    def test_nothing_chosen_is_refused(self) -> None:
        for body in ({}, {"products": []}, {"products": [" "]}, {"products": "P1"}):
            r = self.post(body)
            self.assertEqual(r.status, 400, body)
            self.assertIn("品番を選んで", r.json()["error"])


class Main(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = folder(self)
        self.db = self.dir / "bom-cost.sqlite"
        (self.dir / "settings.json").write_text(json.dumps({"adjustment_percent": "5", "indirect_percent": "10"}), encoding="utf-8")
        self.addCleanup(settings.use, example_settings.EXAMPLE)  # main が DB の隣の設定を読むので、ほかのテストの設定に戻す
        (self.dir / "codes.txt").write_text("P1\nP2\n", encoding="utf-8")

    def run_main(self, *extra: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(["--db", str(self.db), str(self.dir / "codes.txt"), "--no-open", *extra])

    def test_writes_the_workbook_next_to_the_list(self) -> None:
        conn = sqlite3.connect(str(self.db))
        settings.load(self.db)
        StudyStore(conn).drop_old_bom()  # 画面で起動した時と同じく、DB の隣の設定を控えてから取り込む
        StudyStore(conn).replace_bom(bom(), ALL)
        conn.close()
        self.assertEqual(self.run_main(), 0)
        made = list(self.dir.glob("構成原価_*.xlsx"))
        self.assertEqual(len(made), 1)
        self.assertEqual(load_openpyxl().load_workbook(made[0]).sheetnames, SHEETS)
        out = self.dir / "out.xlsx"
        self.assertEqual(self.run_main("--out", str(out)), 0)
        self.assertTrue(out.is_file())

    def test_a_bom_read_with_other_settings_is_dropped_and_stops(self) -> None:
        # 画面と同じく、前に見た設定と違えば部品表を消す（前の設定で読んだ品番の桁などが残らないように）
        conn = sqlite3.connect(str(self.db))
        StudyStore(conn).drop_old_bom()  # 今のテストの設定（DB の隣の設定と違う）を控える
        StudyStore(conn).replace_bom(bom(), ALL)
        conn.close()
        self.assertEqual(self.run_main(), 1)
        conn = sqlite3.connect(str(self.db))
        self.addCleanup(conn.close)
        self.assertEqual(StudyStore(conn).load_bom().items, {})

    def test_no_database_or_no_bom_stops(self) -> None:
        self.assertEqual(self.run_main(), 1)
        self.assertFalse(self.db.exists())  # 無い DB を作らない
        sqlite3.connect(str(self.db)).close()
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(list(self.dir.glob("構成原価_*.xlsx")), [])


if __name__ == "__main__":
    unittest.main()
