"""⑧の単価の列と下の結果の行、部品表を取り込んだ日時。データは架空。"""

import io
import json
import sqlite3
import unittest
from decimal import Decimal

import example_settings  # noqa: F401
from test_study_level import ALL, bom, raw_bom
from bomcost.api import Api
from bomcost.formula import Head
from bomcost.importer import load_openpyxl
from bomcost.model import CostHead, CostRow, Version
from bomcost.store import Store
from bomcost.study import Prices, StudyStore, calculate_heads

D = Decimal


class Money(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.api = Api(self.store)
        StudyStore(self.store.connection).replace_bom(bom(), ALL)
        self.number = self.ok("POST", "/api/v2/studies", {"products": ["P1", "P2", "P3"]}, "")["header"]["number"]
        self.q = f"number={self.number}&plan=A"

    def ok(self, method: str, path: str, body: object = None, query: str | None = None) -> dict:
        r = self.api.handle(method, path, self.q if query is None else query, b"" if body is None else json.dumps(body).encode())
        self.assertLess(r.status, 300, r.body.decode("utf-8"))
        return r.json()

    def money(self, products: list[str]) -> dict:
        return self.ok("POST", "/api/v2/structure/money", {"products": products})

    def test_prices_are_per_piece_and_sum_to_the_material_of_each_product(self) -> None:
        # 単価は1個あたりの材料費（組立品も原価の表の材料費）。直下の数量 × 単価の縦の合計が、その製品の材料費小計になる
        got = self.money(["P1", "P2"])
        prices = {c: D(p["value"]) for c, p in got["prices"].items()}
        self.assertEqual(prices, {"U": D(35), "K": D(10), "S": D(30)})
        structure = self.ok("GET", "/api/v2/structure", query=self.q + "&all=1")["direct"]
        for product in ("P1", "P2"):
            column = sum(D(s["quantity"]) * prices[s["part"]] for s in structure[product])
            self.assertEqual(D(got["totals"][product]["material"]), column)
        self.assertEqual(sorted(got["totals"]), ["P1", "P2"])  # 出している製品だけ

    def test_a_replaced_part_moves_the_totals_and_the_old_price_is_sent_too(self) -> None:
        self.ok("POST", "/api/v2/replace/apply", {"rows": [{"product": "P1", "balloon": "3", "old": "S", "new": "N"}]})
        got = self.money(["P1"])
        self.assertEqual((got["prices"]["N"]["value"], got["prices"]["S"]["value"]), ("7", "30"))  # 単価の差に使う現行の単価も来る
        t = got["totals"]["P1"]
        self.assertEqual((D(t["material"]), D(t["now"]) - D(t["after"]) > 0), (D(75 - 30 + 7), True))

    def test_an_unknown_price_is_none_and_the_totals_are_incomplete(self) -> None:
        StudyStore(self.store.connection).replace_bom(bom(B=None), ALL)
        got = self.money(["P1"])
        self.assertEqual((got["prices"]["K"]["full"], got["prices"]["U"]["full"]), (True, False))  # U は原価の表に材料費が無い
        self.assertTrue(got["totals"]["P1"]["incomplete"])

    def test_a_part_with_children_but_no_registered_material_has_no_price(self) -> None:
        # 原価の表で材料費が空の部品は、構成の表で子を持ち、中の材料費が全部分かっても足し上げず、単価が分からない
        v = raw_bom()  # 組立品 U（K×2・V×1）・V（B×3）は材料費が空。K・B は登録あり
        StudyStore(self.store.connection).replace_bom(v, ALL)
        got = self.money(["P1"])["prices"]
        self.assertEqual((got["U"]["value"], got["U"]["full"]), (None, False))
        self.assertEqual(got["K"]["value"], "10")
        self.assertEqual([Prices(v).of(code).value for code in ("U", "V")], [None, None])

    def test_heads_rewritten_in_the_own_screen_are_marked(self) -> None:
        self.assertFalse(self.money(["P1"])["totals"]["P1"]["own"])
        self.ok("PUT", "/api/v2/own", {"rows": [{"product": "P1", "head": "direct", "value": "500"}]})
        got = self.money(["P1", "P2"])["totals"]
        self.assertEqual((got["P1"]["own"], got["P2"]["own"]), (True, False))
        self.assertEqual(D(got["P1"]["after"]) - D(got["P1"]["now"]), D(500))

    def test_products_outside_the_targets_and_odd_values_are_left_out(self) -> None:
        got = self.money(["P1", "X", 3, ["P2"]])  # type: ignore[list-item]
        self.assertEqual(sorted(got["totals"]), ["P1"])

    def test_the_annual_volume_comes_with_the_totals(self) -> None:
        self.ok("PUT", "/api/v2/conditions", {"annual": {"P1": "120"}})
        self.assertEqual(self.money(["P1"])["totals"]["P1"]["annual"], "120")


class CalculateSome(unittest.TestCase):
    def test_only_the_given_products_are_calculated(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        store = StudyStore(conn)
        store.replace_bom(bom(), ALL)
        number = store.create_study()
        store.save_targets(number, ["P1", "P2", "P3"])
        ws = store.workspace(number)
        some = calculate_heads(ws, (Head.MATERIAL,), ["P3", "P1"])[Head.MATERIAL]["rows"]
        every = {r["product"]: r for r in calculate_heads(ws, (Head.MATERIAL,))[Head.MATERIAL]["rows"]}
        self.assertEqual([r["product"] for r in some], ["P1", "P3"])  # 対象品番の順
        self.assertEqual([r["now"] for r in some], [every["P1"]["now"], every["P3"]["now"]])


class ImportedAt(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.store = StudyStore(self.conn)

    def test_each_table_keeps_the_time_it_was_last_imported(self) -> None:
        self.assertEqual(self.store.imported_at(), {})
        self.store.replace_bom(bom(), ("item", "bom_line"))
        first = self.store.imported_at()
        self.assertEqual(sorted(first), ["bom_line", "item"])
        self.assertRegex(first["item"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        costs = Version("c")
        costs.add_cost(CostRow("K", {CostHead.MATERIAL: D(10)}))
        self.store.replace_bom(costs, ("cost",))
        self.assertEqual(sorted(self.store.imported_at()), ["bom_line", "cost", "item"])
        self.assertEqual(self.store.imported_at()["item"], first["item"])  # 入れていない表の日時は変えない

    def test_clearing_the_bom_forgets_the_times(self) -> None:
        self.store.replace_bom(bom(), ALL)
        self.store.clear_bom()
        self.assertEqual(self.store.imported_at(), {})

    def test_the_study_excel_shows_when_each_table_was_imported(self) -> None:
        store = Store(":memory:")
        self.addCleanup(store.close)
        api = Api(store)
        StudyStore(store.connection).replace_bom(bom(), ("item", "bom_line", "cost"))
        number = api.handle("POST", "/api/v2/studies", "", json.dumps({"products": ["P1"]}).encode()).json()["header"]["number"]
        body = api.handle("GET", "/api/v2/export/study", f"number={number}&plan=A", b"").body
        rows = list(load_openpyxl().load_workbook(io.BytesIO(body))["計算条件"].iter_rows(min_row=2, values_only=True))
        got = {r[2]: (r[3], r[4]) for r in rows if r[0] == "取り込んだ日時"}
        self.assertEqual(list(got), ["原価", "構成", "品目", "年間台数"])
        self.assertRegex(got["原価"][0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(got["年間台数"], (None, "取り込んでいない"))
        self.assertFalse(any(r[0] == "単価の時点" for r in rows))


if __name__ == "__main__":
    unittest.main()
