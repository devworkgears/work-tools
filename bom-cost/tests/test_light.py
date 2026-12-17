"""light/ の使う側が頼りにする動き: 4シート・式・合算・並び・構成全部・見出しが無い時に止まる・取り込み・設定・書き出し・zip。"""

import csv
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "light"))

import cost_sheet as cs  # noqa: E402

SAMPLES = ROOT / "samples_v2"


def write_csv(path: Path, columns: dict, rows: list[dict]) -> Path:
    """語の表の見出しで CSV を書く（語の表を書き替えてもテストが追う）。"""
    keys = [k for k, name in columns.items() if name]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow([columns[k] for k in keys])
        w.writerows([[r.get(k, "") for k in keys] for r in rows])
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def run_samples(self, *extra, codes=("PR1001-001", "PR1002-001")):
        out = self.dir / "out.xlsx"
        cs.main(["--items", str(SAMPLES / "部品マスタ.csv"), "--lines", str(SAMPLES / "構成マスタ.csv"),
                 "--costs", str(SAMPLES / "原価.csv"), "--volumes", str(SAMPLES / "年間台数.csv"),
                 "--adjustment", "10", "--indirect", "20", "--out", str(out), *extra, *codes])
        return openpyxl.load_workbook(out)

    def column(self, sheet, head):
        """見出しの名前で列の値（見出しの下、最初の空まで）を返す。"""
        at = [c.value for c in sheet[1]].index(head) + 1
        values = []
        for row in range(2, sheet.max_row + 1):
            v = sheet.cell(row=row, column=at).value
            if v is None:
                break
            values.append(v)
        return values


class SampleWorkbook(Base):
    def test_four_sheets_with_names(self):
        book = self.run_samples()
        self.assertEqual(book.sheetnames, list(cs.SHEETS.values()))

    def test_product_without_children_is_left_out_of_grid_sheets(self):
        book = self.run_samples(codes=("PR1001-001", "ST0050-001"))
        self.assertEqual(book.sheetnames, list(cs.SHEETS.values()))
        heads = [c.value or "" for c in book[cs.SHEETS["balloon"]][1]]
        self.assertTrue(any("PR1001-001" in h for h in heads))
        self.assertFalse(any("ST0050-001" in h for h in heads))
        self.assertEqual(self.column(book[cs.SHEETS["products"]], cs.HEAD["code"]), ["PR1001-001", "ST0050-001"])

    def test_only_products_without_children_give_no_grid_sheets(self):
        book = self.run_samples(codes=("ST0050-001",))
        self.assertEqual(book.sheetnames, [cs.SHEETS["products"], cs.SHEETS["parts"]])

    def test_grid_has_formulas_rules_and_freeze(self):
        book = self.run_samples()
        for title in (cs.SHEETS["balloon"], cs.SHEETS["flat"]):
            sheet = book[title]
            labels = {c.value: c.row for c in sheet[next(c.column_letter for c in sheet[1] if c.value == cs.HEAD["name"])]}
            for name in (cs.FOOT["built"], cs.FOOT["material"], cs.FOOT["manufacturing"]):
                cells = [c.value for c in sheet[labels[name]]]
                self.assertTrue(any(isinstance(v, str) and v.startswith("=") for v in cells), (title, name))
            self.assertTrue(sheet.conditional_formatting, title)
            self.assertIsNotNone(sheet.freeze_panes)
            self.assertNotEqual(sheet.freeze_panes, "A1")
            # 製品ごとに量産・試作の2列
            heads = [c.value for c in sheet[1] if c.value and "PR1001-001" in c.value]
            self.assertEqual([h.split("\n")[0] for h in heads], [cs.HEAD["mass"], cs.HEAD["trial"]])

    def test_mass_material_is_erp_value(self):
        sheet = self.run_samples()[cs.SHEETS["balloon"]]
        row = next(c.row for c in sheet["E"] if c.value == cs.FOOT["material"])
        self.assertEqual(sheet.cell(row=row, column=12).value, 7050)  # 量産列は ERP の値

    def test_parts_direct_only_by_default(self):
        parts = self.column(self.run_samples()[cs.SHEETS["parts"]], cs.HEAD["code"])
        self.assertIn("FR0010-001", parts)
        self.assertNotIn("PN0041-001", parts)

    def test_parts_whole_goes_down_into_assemblies(self):
        parts = self.column(self.run_samples("--whole")[cs.SHEETS["parts"]], cs.HEAD["code"])
        for code in ("FR0010-001", "HG0040-001", "PN0041-001", "PL0030-001", "PL0031-001"):
            self.assertIn(code, parts)
        self.assertEqual(len(parts), len(set(parts)))  # 1回ずつ
        self.assertLess(parts.index("FR0010-001"), parts.index("HG0040-001"))  # 組立品の後ろに中身


class SmallData(Base):
    """並びと合算を確かめる小さなデータ。"""

    def make(self, lines_columns=cs.IN_LINES):
        items = [{"code": c, "name": c} for c in ("A", "B", "X1", "X2", "Y", "Z", "W")]
        lines = [{"parent": "A", "balloon": "10", "child": "X2", "quantity": "1"},
                 {"parent": "A", "balloon": "10", "child": "X1", "quantity": "2"},
                 {"parent": "A", "balloon": "2", "child": "X1", "quantity": "1"},
                 {"parent": "A", "balloon": "", "child": "Z", "quantity": "1"},
                 {"parent": "A", "balloon": "0", "child": "Y", "quantity": "1"},
                 {"parent": "B", "balloon": "2", "child": "W", "quantity": "5"},
                 {"parent": "B", "balloon": "2", "child": "X1", "quantity": "3"}]
        costs = [{"code": "A", "material": "100"}, {"code": "X1", "material": "10"}]
        volumes = [{"product": "A", "annual": "12"}]
        return [write_csv(self.dir / "items.csv", cs.IN_ITEMS, items),
                write_csv(self.dir / "lines.csv", lines_columns, lines),
                write_csv(self.dir / "costs.csv", cs.IN_COSTS, costs),
                write_csv(self.dir / "volumes.csv", cs.IN_VOLUMES, volumes)]

    def run_small(self, paths):
        out = self.dir / "small.xlsx"
        cs.main(["--items", str(paths[0]), "--lines", str(paths[1]), "--costs", str(paths[2]),
                 "--volumes", str(paths[3]), "--adjustment", "10", "--indirect", "20", "--out", str(out), "A", "B"])
        return openpyxl.load_workbook(out)

    def test_order_by_balloon_number_then_code_and_none_last(self):
        sheet = self.run_small(self.make())[cs.SHEETS["balloon"]]
        codes = self.column(sheet, cs.HEAD["code"])
        # 2 は 10 より前（数の順）、同じ 2 は品番順、同じ 10 も品番順、風船番号なし（空・0）は最後に品番順
        self.assertEqual(codes, ["W", "X1", "X1", "X2", "Y", "Z"])

    def test_flat_sheet_sums_quantity_by_code(self):
        sheet = self.run_small(self.make())[cs.SHEETS["flat"]]
        codes = self.column(sheet, cs.HEAD["code"])
        self.assertEqual(codes, ["W", "X1", "X2", "Y", "Z"])
        heads = [c.value for c in sheet[1]]
        row = codes.index("X1") + 2
        a_mass = heads.index(f"{cs.HEAD['mass']}\nA\nA") + 1
        b_trial = heads.index(f"{cs.HEAD['trial']}\nB\nB") + 1
        self.assertEqual(sheet.cell(row=row, column=a_mass).value, 3)  # 10 番の 2 ＋ 2 番の 1
        self.assertEqual(sheet.cell(row=row, column=b_trial).value, 3)
        self.assertIsNone(sheet.cell(row=codes.index("W") + 2, column=a_mass).value)  # A に無い部品は空

    def test_blank_values_stay_blank(self):
        sheet = self.run_small(self.make())[cs.SHEETS["balloon"]]
        heads = [c.value for c in sheet[1]]
        price = heads.index(cs.HEAD["price"]) + 1
        codes = self.column(sheet, cs.HEAD["code"])
        self.assertIsNone(sheet.cell(row=codes.index("Z") + 2, column=price).value)  # 原価の無い部品の単価

    def test_stops_with_missing_header_name(self):
        columns = {**cs.IN_LINES, "quantity": "数量の打ち間違い"}
        with self.assertRaises(SystemExit) as e:
            self.run_small(self.make(lines_columns=columns))
        self.assertIn(cs.IN_LINES["quantity"], str(e.exception.code))


# ---- Excel の入力・見出しの推し量り・画面・配る zip ----

import base64
import datetime
import json
import re
import subprocess
import sys
import zipfile
from unittest import mock

import app
import build_zip
import header_guess

SAMPLE_FILES = {"items": "部品マスタ.csv", "lines": "構成マスタ.csv", "costs": "原価.csv", "volumes": "年間台数.csv"}


def csv_to_xlsx(src: Path, dst: Path, rename: dict | None = None) -> Path:
    """Excel で保存した時のように、数字は数、日付は日付のセルにする。rename で見出しを替える。"""
    book = openpyxl.Workbook()
    sheet = book.active
    with src.open(encoding="utf-8-sig", newline="") as f:
        for at, row in enumerate(csv.reader(f)):
            if at == 0:
                sheet.append([(rename or {}).get(h, h) for h in row])
                continue
            cells = []
            for v in row:
                if re.fullmatch(r"-?\d+", v):
                    cells.append(int(v))
                elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                    cells.append(datetime.datetime.fromisoformat(v))
                else:
                    cells.append(v or None)
            sheet.append(cells)
    book.save(dst)
    return dst


def dump(path: Path) -> dict:
    book = openpyxl.load_workbook(path)
    return {s.title: [[c.value for c in r] for r in s.iter_rows()] for s in book}


class ExcelInput(Base):
    def xlsx_samples(self, rename: dict | None = None) -> dict:
        return {k: csv_to_xlsx(SAMPLES / n, self.dir / f"{k}.xlsx", rename) for k, n in SAMPLE_FILES.items()}

    def run_cli(self, paths: dict, out: Path, *extra) -> Path:
        cs.main(["--items", str(paths["items"]), "--lines", str(paths["lines"]), "--costs", str(paths["costs"]),
                 "--volumes", str(paths["volumes"]), "--adjustment", "10", "--indirect", "20", "--out", str(out),
                 *extra, "PR1001-001", "PR1002-001", "PR2003-001"])
        return out

    def test_excel_input_gives_same_workbook_as_csv(self):
        csvs = {k: SAMPLES / n for k, n in SAMPLE_FILES.items()}
        xlsx = self.xlsx_samples()
        for extra in ((), ("--whole",)):
            a = dump(self.run_cli(csvs, self.dir / "a.xlsx", *extra))
            b = dump(self.run_cli(xlsx, self.dir / "b.xlsx", *extra))
            self.assertEqual(a, b)

    def test_cost_sheet_does_not_import_header_guess(self):
        self.assertNotIn("header_guess", Path(cs.__file__).read_text(encoding="utf-8"))

    def test_guess_maps_aliases_and_folds_width_and_spaces(self):
        got = header_guess.guess("lines", cs.IN_LINES, ["親品番", "風船", "サブ番号", "子品番", "数　量"])
        self.assertEqual(got, {"parent": "親品番", "balloon": "風船", "branch": "サブ番号", "child": "子品番",
                               "quantity": "数　量"})
        self.assertEqual(header_guess.guess("items", cs.IN_ITEMS, ["品番", "名称", "材料", "状態"])["name"], "名称")

    def test_guess_keeps_setting_name_when_nothing_matches(self):
        self.assertEqual(header_guess.guess("volumes", cs.IN_VOLUMES, ["x", "y"]), cs.IN_VOLUMES)


class Screen(Base):
    """画面の頼みを、サーバーを立てずに app.handle で送る。"""

    def setUp(self):
        super().setUp()
        self.store = app.Store(self.dir / "data")
        self.paths = {k: csv_to_xlsx(SAMPLES / n, self.dir / f"{n[:-4]}.xlsx") for k, n in SAMPLE_FILES.items()}

    def call(self, method, path, body=None, store=None, ok=True):
        status, kind, headers, data = app.handle(store or self.store, method, path, json.dumps(body or {}).encode())
        if ok:
            self.assertEqual(status, 200, data[:300])
        return (json.loads(data) if kind.startswith("application/json") else data), headers, status

    def upload(self, path: Path) -> dict:
        return {"filename": path.name, "content": base64.b64encode(path.read_bytes()).decode()}

    def chosen(self, kind: str, path: Path) -> dict:
        """画面と同じく、preview の対応づけ（前回の物か推定）をそのまま使って一覧に入れる1件。"""
        d = self.call("POST", "/api/preview", self.upload(path))[0]
        table = next(t for t in d["tables"] if t["id"] == kind)
        return {**self.upload(path), "sheet": d["sheet"], "table": kind, "columns": table["saved"] or table["guess"]}

    def import_all(self, store=None):
        files = [self.chosen(k, p) for k, p in self.paths.items()]
        self.call("POST", "/api/import", {"files": files}, store=store)

    def settings(self, **labels):
        return self.call("PUT", "/api/settings", {"settings": {"adjustment_percent": "10", "indirect_percent": "20",
                                                                "labels": labels}})[0]

    def excel(self, whole=False, store=None) -> Path:
        data, headers, _ = self.call("POST", "/api/excel", {"codes": "PR1001-001\r\nPR1002-001\r\n\r\n", "whole": whole},
                                     store=store)
        self.assertIn("attachment", headers["Content-Disposition"])
        out = self.dir / "screen.xlsx"
        out.write_bytes(data)
        return out

    def test_preview_suggests_table_and_guesses_columns(self):
        for kind, path in self.paths.items():
            d = self.call("POST", "/api/preview", self.upload(path))[0]
            self.assertEqual(d["suggested"], kind)
            self.assertEqual(d["sheets"], ["Sheet"])
            self.assertLessEqual(len(d["sample"]), 5)
        renamed = csv_to_xlsx(SAMPLES / "構成マスタ.csv", self.dir / "renamed.xlsx", {"員数": "数量", "風船番号": "風船"})
        d = self.call("POST", "/api/preview", self.upload(renamed))[0]
        lines = next(t for t in d["tables"] if t["id"] == "lines")
        self.assertEqual((lines["guess"]["quantity"], lines["guess"]["balloon"]), ("数量", "風船"))
        with mock.patch.object(app, "header_guess", None):  # 推し量りなし: 設定の名前と同じ見出しだけ
            lines = next(t for t in self.call("POST", "/api/preview", self.upload(renamed))[0]["tables"] if t["id"] == "lines")
        self.assertNotIn("quantity", lines["guess"])
        self.assertEqual(lines["guess"]["child"], "子品番")

    def test_saved_mapping_is_used_next_time(self):
        path = csv_to_xlsx(SAMPLES / "構成マスタ.csv", self.dir / "odd.xlsx", {"員数": "個数X", "子品番": "部品"})
        d = self.call("POST", "/api/preview", self.upload(path))[0]
        self.assertIsNone(next(t for t in d["tables"] if t["id"] == "lines")["saved"])
        columns = {"parent": "親品番", "balloon": "風船番号", "child": "部品", "quantity": "個数X"}
        self.call("POST", "/api/import", {"files": [{**self.upload(path), "table": "lines", "columns": columns}]})
        d = self.call("POST", "/api/preview", self.upload(path), store=app.Store(self.dir / "data"))[0]
        self.assertEqual(d["suggested"], "lines")
        self.assertEqual(next(t for t in d["tables"] if t["id"] == "lines")["saved"], columns)

    def test_check_counts_without_saving_and_decide_saves(self):
        files = [self.chosen(k, p) for k, p in self.paths.items()]
        r = self.call("POST", "/api/import", {"files": files, "check": True})[0]
        self.assertEqual(r["counts"], {"items": 32, "lines": 69, "costs": 32, "volumes": 10})
        self.assertEqual(self.call("GET", "/api/state")[0]["counts"], dict.fromkeys(SAMPLE_FILES))
        r = self.call("POST", "/api/import", {"files": files})[0]
        self.assertEqual(r["counts"], {"items": 32, "lines": 69, "costs": 32, "volumes": 10})

    def test_missing_required_column_is_refused(self):
        f = {**self.chosen("lines", self.paths["lines"])}
        f["columns"] = {k: v for k, v in f["columns"].items() if k != "quantity"}
        data, _, status = self.call("POST", "/api/import", {"files": [f], "check": True}, ok=False)
        self.assertEqual(status, 400)
        self.assertIn("必須の列", data["error"])

    def test_imported_tables_and_settings_remain_after_reopen(self):
        self.import_all()
        self.settings(積上合計="積上げ")
        again = app.Store(self.dir / "data")  # 閉じて開き直す
        state = self.call("GET", "/api/state", store=again)[0]
        self.assertEqual(state["counts"]["lines"], 69)
        self.assertEqual(state["settings"]["labels"], {"積上合計": "積上げ"})
        self.assertEqual(openpyxl.load_workbook(self.excel(store=again)).sheetnames, list(cs.SHEETS.values()))

    def test_clear_removes_all_tables(self):
        self.import_all()
        self.assertEqual(self.call("POST", "/api/clear")[0]["counts"], dict.fromkeys(SAMPLE_FILES))
        _, _, status = self.call("POST", "/api/excel", {"codes": "PR1001-001"}, ok=False)
        self.assertEqual(status, 400)

    def test_screen_excel_is_same_as_command(self):
        self.import_all()
        self.settings()
        screen = dump(self.excel(whole=True))
        cs.main(["--items", str(self.paths["items"]), "--lines", str(self.paths["lines"]), "--costs", str(self.paths["costs"]),
                 "--volumes", str(self.paths["volumes"]), "--adjustment", "10", "--indirect", "20",
                 "--out", str(self.dir / "cli.xlsx"), "--whole", "PR1001-001", "PR1002-001"])
        self.assertEqual(screen, dump(self.dir / "cli.xlsx"))

    def test_setting_words_change_the_excel(self):
        self.import_all()
        self.settings(**{"構成と原価（風船番号あり）": "明細あり", "積上合計": "積上げ", "単価": "部品単価"})
        book = openpyxl.load_workbook(self.excel())
        self.assertEqual(book.sheetnames[0], "明細あり")
        values = {c.value for row in book["明細あり"].iter_rows() for c in row}
        self.assertTrue({"積上げ", "部品単価"} <= values)
        self.assertNotIn("積上合計", values)
        self.assertEqual(cs.SHEETS["balloon"], "構成と原価（風船番号あり）")  # 元の表は戻る

    def test_settings_refuse_two_words_becoming_one(self):
        data, _, status = self.call("PUT", "/api/settings", {"settings": {"labels": {"積上合計": "ずれ"}}}, ok=False)
        self.assertEqual(status, 400)
        self.assertIn("ずれ", data["error"])

    LABELS = {"員数": "数量", "品番": "部品番号", "構成と原価（風船番号あり）": "明細あり"}

    def export(self) -> str:
        before = Path(cs.__file__).read_bytes()
        data, headers, _ = self.call("POST", "/api/export", {"settings": {"labels": self.LABELS}})
        self.assertIn("cost_sheet.py", headers["Content-Disposition"])
        self.assertEqual(Path(cs.__file__).read_bytes(), before)  # 元は変わらない
        return data.decode("utf-8")

    def test_export_replaces_word_table_and_comments_only(self):
        script = self.export()
        self.assertIn('"quantity": "数量"', script)
        self.assertIn('"code": "部品番号"', script)
        self.assertIn('"balloon": "明細あり"', script)
        self.assertIn("# 1. 部品番号・構成", script)
        self.assertIn("# 5. 横持ちの表の子品番を", script)  # 長い語の中の語は替えない
        self.assertIn('"原価の品番"', script)
        original = Path(cs.__file__).read_text(encoding="utf-8").splitlines()
        changed = [(a, b) for a, b in zip(original, script.splitlines()) if a != b]
        self.assertTrue(changed)
        for a, b in changed:  # 替わった行は、言葉の表の行かコメントの行だけ
            self.assertTrue(b.lstrip().startswith("#") or b.split("=")[0].strip().isupper() or b.startswith(" "), b)
        self.assertEqual(len(original), len(script.splitlines()))

    def test_exported_script_runs_alone(self):
        folder = self.dir / "copy"
        folder.mkdir()
        (folder / "cost_sheet.py").write_text(self.export(), encoding="utf-8")
        paths = {"items": csv_to_xlsx(SAMPLES / "部品マスタ.csv", folder / "items.xlsx", {"品番": "部品番号"}),
                 "lines": csv_to_xlsx(SAMPLES / "構成マスタ.csv", folder / "lines.xlsx", {"員数": "数量"}),
                 "costs": SAMPLES / "原価.csv", "volumes": SAMPLES / "年間台数.csv"}
        out = folder / "out.xlsx"
        done = subprocess.run([sys.executable, str(folder / "cost_sheet.py"), "--items", str(paths["items"]),
                               "--lines", str(paths["lines"]), "--costs", str(paths["costs"]),
                               "--volumes", str(paths["volumes"]), "--adjustment", "10", "--indirect", "20",
                               "--out", str(out), "PR1001-001"], cwd=folder, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        book = openpyxl.load_workbook(out)
        self.assertEqual(book.sheetnames[0], "明細あり")
        self.assertIn("部品番号", [c.value for c in book["明細あり"][1]])

    def test_page_has_import_dialog_excel_and_settings(self):
        for part in ('id="imp"', 'id="file"', 'id="sheet"', 'id="kind"', "一覧追加", 'id="runCheck"', "決定", 'id="clear"',
                     'id="codes"', 'id="whole"', 'id="excel"', 'id="save"', 'id="export"'):
            self.assertIn(part, app.PAGE)


class Zip(Base):
    def make_cache(self) -> Path:
        cache = self.dir / "cache"
        cache.mkdir()
        files = {"python-3.12.10-embed-amd64.zip": {"python.exe": b"MZ", "python312.zip": b"PK", "LICENSE.txt": b"PSF",
                                                    "python312._pth": b"python312.zip\r\n.\r\n\r\n#import site\r\n"},
                 "openpyxl-3.1.5-py2.py3-none-any.whl": {"openpyxl/__init__.py": b"",
                                                         "openpyxl-3.1.5.dist-info/LICENCE.rst": b"MIT"},
                 "et_xmlfile-2.0.0-py3-none-any.whl": {"et_xmlfile/__init__.py": b"",
                                                       "et_xmlfile-2.0.0.dist-info/LICENCE.rst": b"MIT"}}
        for name, members in files.items():
            with zipfile.ZipFile(cache / name, "w") as z:
                for member, data in members.items():
                    z.writestr(member, data)
        return cache

    def test_zip_contents(self):
        target = build_zip.build(self.make_cache(), self.dir / "dist")
        with zipfile.ZipFile(target) as z:
            names = sorted(z.namelist())
            top = "bom-cost-light/"
            self.assertEqual(names, sorted(top + n for n in [
                "start.bat", "app/cost_sheet.py", "app/header_guess.py", "app/app.py",
                "python/python.exe", "python/python312.zip", "python/LICENSE.txt", "python/python312._pth",
                "lib/openpyxl/__init__.py", "lib/openpyxl-3.1.5.dist-info/LICENCE.rst",
                "lib/et_xmlfile/__init__.py", "lib/et_xmlfile-2.0.0.dist-info/LICENCE.rst",
                "licenses/python/LICENSE.txt", "licenses/openpyxl/LICENCE.rst", "licenses/et_xmlfile/LICENCE.rst"]))
            bat = z.read(top + "start.bat")
            bat.decode("ascii")
            self.assertNotIn(b"\n", bat.replace(b"\r\n", b""))
            self.assertIn(b"app\\app.py", bat)
            pth = z.read(top + "python/python312._pth").decode()
            self.assertIn("..\\app\r\n..\\lib", pth)
            self.assertEqual(z.read(top + "app/cost_sheet.py"), Path(cs.__file__).read_bytes())  # コメントを落とさない

    def test_zip_stops_when_material_missing(self):
        cache = self.make_cache()
        (cache / "et_xmlfile-2.0.0-py3-none-any.whl").unlink()
        with self.assertRaises(FileNotFoundError):
            build_zip.build(cache, self.dir / "dist")


if __name__ == "__main__":
    unittest.main()
