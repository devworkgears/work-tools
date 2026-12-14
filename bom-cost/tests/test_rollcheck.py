"""積上げの確かめ: 直下から積み上げた製品の原価と、製品として登録された原価を並べる。データは架空。"""

import io
import json
import unittest
from decimal import Decimal

import example_settings  # noqa: F401
from test_study_level import ALL, raw_bom
from bomcost.api import Api
from bomcost.formula import Head, breakdown, registered_own
from bomcost.importer import load_openpyxl
from bomcost.model import BomLine, CostHead, CostRow, Item
from bomcost.rollcheck import check_rows, rollup, summary_rows
from bomcost.store import Store
from bomcost.study import Prices, StudyStore

D = Decimal


def sample():
    v = raw_bom(U="50")  # 組立品 U は登録の単価（中から積めば 35）・製品は未登録
    v.add_item(Item("P4", "P4 の名称"))
    v.add_item(Item("Z", "単価の無い部品"))
    v.add_bom_lines([BomLine("P4", "1", "K", 1), BomLine("P4", "2", "Z", 1)])
    return v


class Rollup(unittest.TestCase):
    def test_level_one_uses_the_registered_price_of_assemblies(self) -> None:
        v = sample()
        self.assertEqual(rollup(v, "P1", Prices(v)), (D(90), True))  # U 50 + K 10 + S 30
        self.assertEqual(rollup(v, "P4", Prices(v)), (D(10), False))

    def test_verdicts_and_the_mismatched_heads(self) -> None:
        v = sample()
        made = breakdown(D(90), registered_own(v, "P1"))
        v.add_cost(CostRow("P1", {CostHead.MATERIAL: "90", CostHead.MANUFACTURING: str(made.value(Head.MANUFACTURING))}))
        v.add_cost(CostRow("P2", {CostHead.MANUFACTURING: "1"}))
        v.add_cost(CostRow("P4", {CostHead.MANUFACTURING: "1"}))
        head, rows = check_rows(v)
        got = {r[1]: (r[0], r[3]) for r in rows}
        self.assertEqual(got["P1"], ("合う", None))
        self.assertEqual(got["P2"], ("合わない", "製造原価"))
        self.assertEqual(got["P3"][0], "登録なし")
        self.assertEqual(got["P4"][0], "積上げ不完全")
        self.assertEqual([r[1] for r in rows], ["P2", "P4", "P3", "P1"])  # 合わない物を先に
        self.assertNotIn("U", got)  # 比べるのは製品だけ
        manufacturing = head.index("製造原価（差）")
        self.assertEqual(rows[0][manufacturing], rows[0][manufacturing - 2] - 1)  # 差＝積上げ − 登録
        _, summary = summary_rows(head, rows)
        counts = {(r[0], r[1]): r[2] for r in summary}
        self.assertEqual(counts[("判定", "合わない")], 1)
        self.assertEqual(counts[("判定", "合う")], 1)
        self.assertEqual(counts[("ずれた費目", "製造原価")], 1)
        self.assertEqual([r[0] for r in summary][:4], ["判定"] * 4)  # 判定の件数が先、ずれた費目の組が後


class Export(unittest.TestCase):
    def test_the_check_comes_out_as_a_workbook(self) -> None:
        store = Store(":memory:")
        self.addCleanup(store.close)
        StudyStore(store.connection).replace_bom(sample(), ALL)
        api = Api(store)
        r = api.handle("GET", "/api/v2/export/rollup-check", "", b"")
        self.assertEqual(r.status, 200, r.body[:200])
        book = load_openpyxl().load_workbook(io.BytesIO(r.body))
        self.assertEqual(book.sheetnames, ["集計", "明細", "計算条件"])
        self.assertEqual(book["明細"]["B1"].value, "品番")
        self.assertTrue(book["明細"].auto_filter.ref)

    def test_an_empty_bom_is_refused(self) -> None:
        store = Store(":memory:")
        self.addCleanup(store.close)
        r = Api(store).handle("GET", "/api/v2/export/rollup-check", "", b"")
        self.assertEqual(r.status, 400)
        self.assertIn("部品表", json.loads(r.body)["error"])


if __name__ == "__main__":
    unittest.main()
