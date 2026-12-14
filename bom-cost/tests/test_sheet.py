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
from test_study_level import ALL, bom
from bomcost import settings
from bomcost.api import Api
from bomcost.formula import Head, breakdown, registered_own
from bomcost.importer import load_openpyxl, save_workbook
from bomcost.model import CostHead, CostRow, Item, Volume
from bomcost.sheet import build, main, read_codes
from bomcost.store import Store
from bomcost.studyapi import write_sheets
from bomcost.study import Prices, StudyStore

D = Decimal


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
        v = bom()
        v.add_cost(CostRow("P1", {CostHead.PROCESSING: D(100), CostHead.AMORTIZATION: D(50), CostHead.DIRECT: D(200)}))
        v.add_volume(Volume("P1", D(1000)))
        self.store.replace_bom(v, ALL)

    def sheets(self, codes: list[str]) -> dict:
        return {name: (head, rows) for name, head, rows, *_ in build(self.store, codes, "codes.txt")}

    def test_the_sheets_and_what_goes_to_the_check_sheet(self) -> None:
        got = self.sheets(["品番", "P1", "X9", "K", "P2"])
        self.assertEqual(list(got), ["構成と原価", "構成と原価（2列）", "構成と原価（2列・風船なし）", "構成（全階層）", "構成（全階層・レベル）", "品目（製品）", "品目（部品）", "計算条件", "確認", "現行"])
        checks = [(r[0], r[1]) for r in got["確認"][1]]
        # 1つ目の数字の無い値は見出しとみて捨てる。部品表に無い・構成の無い品番は列に出さない
        self.assertIn(("部品表に無い", "X9"), checks)
        self.assertIn(("構成が無い", "K"), checks)
        self.assertNotIn(("部品表に無い", "品番"), checks)
        self.assertIn(("償却費が未登録", "P2"), checks)
        self.assertIn(("年間台数が未登録", "P2"), checks)
        self.assertNotIn(("償却費が未登録", "P1"), checks)
        head, _ = got["構成と原価"]
        self.assertEqual(head[:11], ["風船", "サブ番号", "品番（現行）", "品番", "名称", "仕様", "材料", "状態", "単価（現行）", "単価", "単価の差"])
        self.assertEqual([h.split("\n")[0] for h in head[11:]], ["P1", "P2", "現行の行"])

    def test_the_prices_times_quantities_add_up_to_the_material_of_each_product(self) -> None:
        head, rows = self.sheets(["P1", "P2"])["構成と原価"]
        grid = rows[:rows.index([None] * len(head))]
        prices = Prices(self.store.load_bom())
        for i, product in enumerate(["P1", "P2"]):
            column = sum(r[9] * r[11 + i] for r in grid if r[11 + i] is not None)
            self.assertEqual(column, prices.of(product).value)
        foot = {r[4]: r for r in rows[len(grid) + 1:]}
        self.assertEqual(foot["積上げ"][11], f"=SUMPRODUCT($J$2:$J${len(grid) + 1},L2:L{len(grid) + 1})")
        # 現行の製造原価はシステムの計算の値（式の結果と比べる元）
        now = breakdown(prices.of("P1").value, registered_own(self.store.load_bom(), "P1"), rates=settings.rates()).value(Head.MANUFACTURING)
        self.assertEqual(foot["製造原価（現行）"][11], now)
        self.assertEqual((foot["諸経費"][8], foot["諸経費"][9]), ("率", settings.rates().adjustment))
        self.assertEqual(foot["年間台数"][11:13], [D(1000), None])

    def test_formulas_are_written_as_formulas_and_names_stay_text(self) -> None:
        v = bom()
        v.add_item(Item("K", "=1+1"))  # 「=」で始まる名称は式にしない
        self.store.replace_bom(v, ("item",))
        book = load_openpyxl().load_workbook(io.BytesIO(save_workbook(write_sheets(build(self.store, ["P1"])))))
        sheet = book["構成と原価"]
        cells = {sheet.cell(row=r, column=5).value: r for r in range(2, sheet.max_row + 1)}
        self.assertEqual(sheet.cell(row=cells["材料費小計"], column=12).data_type, "f")
        self.assertEqual(sheet.cell(row=cells["=1+1"], column=5).data_type, "s")
        self.assertEqual(sheet.cell(row=cells["諸経費"], column=10).number_format, "0.0%")
        self.assertEqual(sheet.freeze_panes, "L2")
        # 品番・単価を打ち替えると色が付く（条件付き書式）
        rules = {str(area.sqref): [r.formula[0] for r in found] for area, found in sheet.conditional_formatting._cf_rules.items()}
        self.assertIn('$D2<>$C2', rules["D2:D4"][0])
        self.assertIn('$J2<>$I2', rules["J2:J4"][0])

    def foot_of(self, codes: list[str]) -> tuple[dict, dict, list]:
        got = self.sheets(codes)
        head, rows = got["構成と原価"]
        grid = rows[:rows.index([None] * len(head))]
        foot = {r[4]: r for r in rows[len(grid) + 1:]}
        return foot, {name: rows.index(r) + 2 for name, r in foot.items()}, [(r[0], r[1], r[2]) for r in got["確認"][1]]

    def built_of(self, product: str) -> D:
        head, rows = self.sheets([product])["構成と原価"]
        return sum(r[9] * r[11] for r in rows[:rows.index([None] * len(head))] if r[11] is not None)

    def test_the_material_starts_at_the_erp_value_and_the_gap_is_an_adjustment_row(self) -> None:
        # 材料費小計は 積上げ ＋ 品番自身の費目 ＋ ずれ。ずれは現行で ERP の材料費に合わせる決まった額
        v = bom()
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: D(500), CostHead.PROCESSING: D(100), CostHead.AMORTIZATION: D(50),
                                  CostHead.DIRECT: D(200)}))
        self.store.replace_bom(v, ALL, {"P1": {"own_other": "10", "own_finish": "20", "own_packing": "5"}})
        foot, at, checks = self.foot_of(["P1", "P2"])
        self.assertEqual(list(foot), ["積上げ", "その他", "表面処理費", "包装費", "ずれ", "材料費小計", "加工費", "償却費",
                                          "諸経費", "材料費合計", "間接費", "直接費", "製造原価", "製造原価（現行）", "差", "差（%）",
                                          "年間台数", "年間の影響"])
        built = self.built_of("P1")
        self.assertEqual(foot["ずれ"][11:13], [D(500) - built - 35, None])  # ERP の材料費が無い製品は空
        self.assertEqual([foot[n][11] for n in ("その他", "表面処理費", "包装費")], [D(10), D(20), D(5)])
        self.assertEqual(foot["材料費小計"][11], f'=L{at["積上げ"]}+L{at["その他"]}+L{at["表面処理費"]}+L{at["包装費"]}+L{at["ずれ"]}')
        # 打ち替える前の製造原価は、ERP の材料費で計算したシステムの値（差は部品を替えた分だけ）
        now = breakdown(D(500), registered_own(self.store.load_bom(), "P1"), rates=settings.rates()).value(Head.MANUFACTURING)
        self.assertEqual(foot["製造原価（現行）"][11], now)
        p = at["製造原価（現行）"]
        self.assertEqual(foot["差（%）"][11], f'=IF(OR(L{p}="",L{p}=0),"",L{at["差"]}/L{p})')
        self.assertNotIn("製品の材料費が未登録", {k for k, p, _ in checks if p == "P1"})
        self.assertIn(("製品の材料費が未登録", "P2"), {(k, p) for k, p, _ in checks})

    def test_a_product_without_built_sum_gets_the_whole_erp_value_as_the_adjustment(self) -> None:
        v = bom(K="0", S="0", B="0")
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: D(500)}))
        self.store.replace_bom(v, ALL)
        self.assertEqual(self.built_of("P1"), 0)
        foot, at, _ = self.foot_of(["P1"])
        self.assertEqual(foot["ずれ"][11], D(500))

    def test_the_product_items_compare_the_erp_value_and_check_level_one(self) -> None:
        built = self.built_of("P1")
        v = bom()
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: built + 40, CostHead.PROCESSING: D(100), CostHead.AMORTIZATION: D(50),
                                  CostHead.DIRECT: D(200)}))
        v.add_cost(CostRow("P2", {CostHead.MATERIAL: D(300)}))  # 原価の表の項目は、原価の行がある品番だけに付く
        # P1: 自身(40)＋自身以外は材料費と合い、自身以外は積上げと合い、自身は取り込む3つ（35）より 5 多い＝ERP との差 5。
        # P2: 子があるのに自身以外が 0（購入品の見立て）
        self.store.replace_bom(v, ALL, {"P1": {"own_material": "40", "others_material": str(built),
                                               "own_other": "10", "own_finish": "20", "own_packing": "5"},
                                        "P2": {"others_material": "0"}})
        got = build(self.store, ["P1", "P2"])
        name, head, made, style = next(s for s in got if s[0] == "品目（製品）")
        tail = head.index("材料費（自身）")
        self.assertEqual(head[tail:tail + 2], ["材料費（自身）", "材料費（自身以外）"])
        self.assertEqual(made[0][tail:tail + 2], [D(40), built])
        self.assertEqual(made[1][tail + 1], D(0))
        self.assertIn((1, tail + 1), style.marks)  # 購入品の見立ては自身以外に色
        kinds = {(r[0], r[1]) for r in next(s for s in got if s[0] == "確認")[2]}
        self.assertIn(("購入品の見立て", "P2"), kinds)
        self.assertNotIn(("自身以外が積上げと合わない", "P1"), kinds)
        self.assertNotIn(("自身＋自身以外が材料費と合わない", "P1"), kinds)
        # 構成と原価の下の行には、ERP とのずれの行を出さない
        foot, _, _ = self.foot_of(["P1"])
        self.assertFalse(set(foot) & {"材料費（自身）", "材料費（自身以外）", "積上げ（現行）", "そのほかの自身"})
        # 自身以外が積上げと、自身＋自身以外が材料費と合わなければ確認に出す。数字として読めない値も出す
        self.store.replace_bom(v, ALL, {"P1": {"own_material": "30", "others_material": str(built + 1), "own_other": "abc"}})
        foot, _, checks = self.foot_of(["P1"])
        kinds = {(k, p) for k, p, _ in checks}
        self.assertIn(("自身以外が積上げと合わない", "P1"), kinds)
        self.assertIn(("自身＋自身以外が材料費と合わない", "P1"), kinds)
        self.assertIn(("数字として読めない", "P1"), kinds)
        self.assertIsNone(foot["その他"][11])

    def test_without_the_new_heads_nothing_is_checked(self) -> None:
        foot, at, checks = self.foot_of(["P1"])
        self.assertEqual([foot[n][11] for n in ("その他", "表面処理費", "包装費")], [None, None, None])
        self.assertFalse({k for k, *_ in checks} & {"購入品の見立て", "自身以外が積上げと合わない",
                                                    "自身＋自身以外が材料費と合わない"})

    def test_stuff_sits_right_of_the_specification_and_items_are_split(self) -> None:
        # 材料は構成と原価の仕様の右に。品目は製品と部品に分け、材料・最終見積日・年間台数を持つ
        v = bom()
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
        for name in ("構成と原価", "構成と原価（2列）", "構成と原価（2列・風船なし）"):
            head, rows = got[name]
            at = head.index("材料")
            self.assertEqual(head[at - 1], "仕様", name)
            code = head.index("品番")
            self.assertEqual({r[code]: r[at] for r in rows if r[code] in ("U", "K")}, {"U": "SPCC", "K": None}, name)
        head, made = got["品目（製品）"]
        # 製品は仕様・材料を持たず、費目を製造原価まで、原価の表（ERP）の値のまま並べる（式は無い・未登録は空）
        self.assertEqual(head, ["品番", "名称", "年間台数", "最終見積日", "その他", "表面処理費", "包装費", "材料費（自身）",
                                "材料費（自身以外）", "材料費", "加工費", "償却費", "諸経費", "材料費合計", "間接費", "直接費", "製造原価"])
        self.assertEqual([r[0] for r in made], ["P1", "P2"])
        self.assertEqual(made[0], ["P1", "P1 の名称", D(1000), "2026-10-01", D(10), None, None, None, None,
                                   D(500), D(100), None, D(30), D(650), D(40), None, D(900)])
        self.assertFalse([x for r in made for x in r if isinstance(x, str) and x.startswith("=")])
        head, bought = got["品目（部品）"]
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

    def test_changed_quantities_are_compared_with_the_hidden_copy_by_row(self) -> None:
        # 1列の形: 出した時の格子を隠したシートに写し、右端の畳んだ列が持つ行の番号で引いて比べる（行を足しても並べ替えてもずれない）
        book = self.book()
        sheet, now = book["構成と原価"], book["現行"]
        self.assertEqual(now.sheet_state, "hidden")
        last = next(r for r in range(2, sheet.max_row + 1) if sheet.cell(row=r, column=5).value is None) - 1
        for r in range(2, last + 1):
            self.assertEqual(sheet.cell(row=r, column=14).value, r)  # 現行の行
            self.assertEqual([sheet.cell(row=r, column=c).value for c in (4, 12, 13)],
                             [now.cell(row=r, column=c).value for c in (4, 12, 13)])
        self.assertTrue(sheet.column_dimensions["N"].hidden)
        rules = {str(area.sqref): [r.formula[0] for r in found] for area, found in sheet.conditional_formatting._cf_rules.items()}
        self.assertEqual(rules[f"L2:M{last}"], [f"AND($N2<>\"\",L2<>INDEX('現行'!L:L,$N2))", 'AND($N2="",L2<>"")'])

    def test_without_balloons_the_two_column_form_has_one_row_per_part(self) -> None:
        book = self.book()
        with_balloon, flat = book["構成と原価"], book["構成と原価（2列・風船なし）"]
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
        self.assertEqual(flat_rows, grid(with_balloon, 4, (12, 13)))
        self.assertEqual(flat_rows, grid(flat, 2, (10, 12)))  # 現行の列も同じ
        parts = [flat.cell(row=r, column=2).value for r in range(2, len(flat_rows) + 2)]
        self.assertEqual(parts, sorted(parts))
        rules = {str(area.sqref): [r.formula[0] for r in found] for area, found in flat.conditional_formatting._cf_rules.items()}
        self.assertEqual(rules[f"K2:K{len(flat_rows) + 1}"], ["K2<>J2"])
        cells = {flat.cell(row=r, column=3).value: r for r in range(2, flat.max_row + 1)}
        self.assertEqual(flat.cell(row=cells["差"], column=11).value, f"=K{cells['製造原価']}-J{cells['製造原価']}")
        self.assertNotIn("現行（風船なし）", book.sheetnames)

    def test_all_levels_are_a_flat_list_to_look_at(self) -> None:
        # 見本: P1 は U×1・K×1・S×1、P2 は U×2・K×4・S×1。U は組立品（K×2・V×1）、V の下に B×3
        book = self.book()
        sheet = book["構成（全階層）"]
        head = [sheet.cell(row=1, column=c).value for c in range(1, 11)]
        self.assertEqual(head, ["段", "風船", "サブ番号", "品番", "名称", "仕様", "材料", "状態", "親あたり数量", "単価"])
        self.assertEqual([sheet.cell(row=1, column=c).value.split("\n")[0] for c in (11, 12)], ["P1", "P2"])
        rows: dict[tuple[int, str], int] = {}
        for r in range(2, sheet.max_row + 1):
            rows[(sheet.cell(row=r, column=1).value, sheet.cell(row=r, column=4).value)] = r
        u, v, b = rows[(1, "U")], rows[(2, "V")], rows[(3, "B")]
        # 製品の列は製品1台あたりの数量（下の段も）。親あたり数量は下の段だけ
        self.assertEqual([sheet.cell(row=b, column=c).value for c in (9, 11, 12)], [3, 3, 6])
        self.assertEqual([sheet.cell(row=rows[(2, "K")], column=c).value for c in (11, 12)], [2, 4])
        self.assertEqual([sheet.cell(row=u, column=c).value for c in (9, 11, 12)], [None, 1, 2])
        self.assertEqual(sheet.cell(row=u, column=10).value, Prices(self.store.load_bom()).of("U").value)
        self.assertFalse(sheet.cell(row=b, column=5).alignment.indent)  # 名称は字下げしない（段は段の列で見る）
        # 式も行の畳みも無く、フィルタで絞る
        values = [sheet.cell(row=r, column=c).value for r in range(2, sheet.max_row + 1) for c in range(1, 13)]
        self.assertFalse([x for x in values if isinstance(x, str) and x.startswith("=")])
        self.assertEqual((sheet.row_dimensions[v].outline_level, sheet.row_dimensions[v].hidden), (0, False))
        self.assertTrue(sheet.auto_filter.ref)
        self.assertNotIn("現行（全階層）", book.sheetnames)

    def test_the_level_form_puts_the_quantity_per_parent_in_the_column_of_its_level(self) -> None:
        # 見本: P1 は U×1・K×1・S×1、P2 は U×2・K×4・S×1。U は組立品（K×2・V×1）、V の下に B×3
        sheet = self.book()["構成（全階層・レベル）"]
        head = [sheet.cell(row=1, column=c).value for c in range(1, 14)]
        self.assertEqual(head[:11], ["風船", "サブ番号", "品番", "名称", "仕様", "材料", "状態", "1", "2", "3", "単価"])
        self.assertEqual([h.split("\n")[0] for h in head[11:]], ["P1", "P2"])
        rows = {}
        for r in range(2, sheet.max_row + 1):
            rows.setdefault(sheet.cell(row=r, column=3).value, []).append([sheet.cell(row=r, column=c).value for c in range(8, 14)])
        self.assertEqual(rows["B"], [[None, None, 3, Prices(self.store.load_bom()).of("B").value, 3, 6]])
        self.assertIn([None, 2, None, Prices(self.store.load_bom()).of("K").value, 2, 4], rows["K"])  # U の中の K
        # 1段目は、使う製品の数量がそろう時だけ（S は 1 と 1、U は 1 と 2）
        self.assertEqual(rows["S"][0][0], 1)
        self.assertIsNone(rows["U"][0][0])
        self.assertEqual(sheet.freeze_panes, "L2")
        self.assertTrue(sheet.auto_filter.ref)

    def test_an_old_quote_is_colored_in_the_items_and_not_shown_in_the_grid(self) -> None:
        v = bom()
        v.add_cost(CostRow("P1", {CostHead.PROCESSING: D(1)}))
        self.store.replace_bom(v, ALL, {"K": {"quoted": "2020-01-01"}, "S": {"quoted": date.today().isoformat()},
                                        "P1": {"quoted": "2020-01-01"}})
        book = self.book()
        for name in ("構成と原価", "構成と原価（2列）", "構成と原価（2列・風船なし）", "構成（全階層）"):
            self.assertNotIn("最終見積日", [c.value for c in book[name][1]], name)
        for name, key, at in (("品目（部品）", "K", 6), ("品目（製品）", "P1", 4)):
            sheet = book[name]
            self.assertEqual(sheet.cell(row=1, column=at).value, "最終見積日")
            rows = {sheet.cell(row=r, column=1).value: r for r in range(2, sheet.max_row + 1)}
            self.assertEqual(sheet.cell(row=rows[key], column=at).value, "2020-01-01")
            self.assertTrue(sheet.cell(row=rows[key], column=at).fill.fgColor.rgb.endswith("FCE4D6"), name)
        parts = book["品目（部品）"]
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
        for name, refs in (("構成と原価", ("C", "I", "N")), ("構成と原価（2列）", ("C", "I", "L", "N"))):
            sheet = book[name]
            cells = {sheet.cell(row=r, column=5).value: r for r in range(2, sheet.max_row + 1)}
            self.assertEqual({c for c in "ABCDEFGHIJKLMNOP" if sheet[f"{c}2"].fill.fgColor.rgb.endswith("F2F2F2")}, set(refs), name)
            self.assertTrue(sheet["A1"].font.bold)
            self.assertTrue(sheet.cell(row=cells["製造原価"], column=5).font.bold)
            self.assertEqual(sheet["J2"].number_format, "#,##0.00;[Red]-#,##0.00")

    def test_the_two_column_form_puts_the_current_quantity_beside_unfolded(self) -> None:
        book = self.book()
        sheet = book["構成と原価（2列）"]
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
        self.assertEqual(book.sheetnames, ["構成と原価", "構成と原価（2列）", "構成と原価（2列・風船なし）", "構成（全階層）", "構成（全階層・レベル）", "品目（製品）", "品目（部品）", "計算条件", "確認", "現行"])
        self.assertEqual([book["構成と原価"].cell(row=1, column=c).value.split("\n")[0] for c in (12, 13)], ["P1", "P2"])
        conditions = {(r[0], r[2]): r[3] for r in book["計算条件"].iter_rows(min_row=2, values_only=True)}
        self.assertEqual(conditions[("出力", "品番の一覧")], "品番検索")
        self.assertEqual(self.api.handle("GET", "/api/v2/studies", "", b"").json()["studies"], [])  # 検討は作らない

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
        self.assertIn("構成と原価", load_openpyxl().load_workbook(made[0]).sheetnames)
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
