"""excel/（品番から Excel の版）の使う側が頼りにする動き: 最初の画面・見本の取り込み・品番検索・4枚の Excel・
設定の保存・配る zip。データは見本（samples_v2）と架空の物。"""

import base64
import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import zipfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCEL = ROOT / "excel"
if str(EXCEL) not in sys.path:
    sys.path.insert(0, str(EXCEL))

import openpyxl  # noqa: E402

import like_windows  # noqa: E402,F401
import make_zip  # noqa: E402
from bomexcel import settings  # noqa: E402
from bomexcel.api import Api  # noqa: E402
from bomexcel.app import HOST, running_port, static_response  # noqa: E402
from bomexcel.sheet import main as sheet_main  # noqa: E402
from bomexcel.store import Store  # noqa: E402

SAMPLES = ROOT / "samples_v2"
SHEETS = ["構成と原価（風船番号あり）", "構成と原価（風船番号なし）", "製品一覧", "部品一覧"]
RATES = {"adjustment_percent": Decimal(10), "indirect_percent": Decimal(20)}


def use_rates(case: unittest.TestCase) -> None:
    """この版の設定を率だけにする（終わったら元に戻す）。"""
    before = settings.current()
    settings.use(settings.Settings(**RATES))
    case.addCleanup(settings.use, before)


def body(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


class Screen(unittest.TestCase):
    def test_first_screen_is_the_product_search(self) -> None:
        index = static_response("/")
        self.assertEqual(index.status, 200)
        self.assertIn("text/html", index.content_type)
        page = index.body.decode("utf-8")
        scripts = re.findall(r'<script src="([^"]+)"', page)
        self.assertEqual(scripts[-1], "boot.js")
        for name in [*scripts, "style.css"]:
            self.assertEqual(static_response("/" + name).status, 200, name)
        code = "".join(static_response("/" + name).body.decode("utf-8") for name in scripts)
        # 起動すると品番検索の画面を描き、右上（上の帯）に取込のボタン、品番を選んで Excel 出力のボタン・選択解除・部品一覧（多段）のチェック欄がある
        self.assertIn("searchScreen(document.getElementById(\"screen\"), document.getElementById(\"top\"))", code)
        for words in ("品番検索", "\"取込\"", "importDialog(", "Excel 出力", "選択解除", "部品一覧（多段）", "/api/v2/export/sheet"):
            self.assertIn(words, code)
        self.assertIn('id="top"', page)

    def test_settings_screen_stays(self) -> None:
        self.assertEqual(static_response("/settings").status, 301)
        page = static_response("/settings/")
        self.assertEqual(page.status, 200)
        self.assertIn("/style.css", page.body.decode("utf-8"))
        self.assertEqual(static_response("/settings/settings.js").status, 200)

    def test_no_external_resources(self) -> None:
        for path in (EXCEL / "bomexcel" / "web").rglob("*.*"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?i)(src|href)=[\"']?(https?:)?//", path.name)
            self.assertNotIn("@import", text, path.name)


class Server(unittest.TestCase):
    def test_started_app_answers_the_first_screen(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "bom-cost.sqlite"
        # 埋め込み版の Python（._pth あり）は今のフォルダを読み込む先に足さないので、excel/ を自分で足してから起動する
        start = f"import runpy, sys; sys.path.insert(0, {str(EXCEL)!r}); runpy.run_module('bomexcel.app', run_name='__main__')"
        p = subprocess.Popen([sys.executable, "-X", "utf8", "-c", start, "--db", str(db), "--port", "0", "--no-browser"],
                             cwd=EXCEL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        for _ in range(150):
            port = running_port(db)
            if port is not None:
                break
            time.sleep(0.2)
        else:
            self.fail("起動しない")
        with urllib.request.urlopen(f"http://{HOST}:{port}/", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("品番から Excel", r.read().decode("utf-8"))


class Flow(unittest.TestCase):
    def setUp(self) -> None:
        use_rates(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = Store(self.dir / "bom-cost.sqlite")
        self.addCleanup(self.store.close)
        self.api = Api(self.store)

    def call(self, method: str, path: str, data: dict | None = None, query: str = ""):
        return self.api.handle(method, path, query, b"" if data is None else body(data))

    def import_samples(self) -> dict:
        r = self.call("POST", "/api/v2/bom/import", {"sample": True})
        self.assertEqual(r.status, 200, r.body)
        return r.json()

    def test_samples_import_and_search(self) -> None:
        self.assertTrue(self.call("GET", "/api/v2/bom").json()["samples"])
        counts = self.import_samples()["counts"]
        self.assertTrue(all(counts[k] > 0 for k in ("item", "bom_line", "cost", "volume")), counts)
        found = self.call("GET", "/api/v2/products").json()
        self.assertIn("PR1001-001", [p["code"] for p in found["products"]])
        only = self.call("GET", "/api/v2/products", query="code=PR1002").json()["products"]
        self.assertEqual([p["code"] for p in only], ["PR1002-001"])

    def test_uploaded_file_is_previewed_and_imported_with_chosen_columns(self) -> None:
        f = {"filename": "部品マスタ.csv", "content": base64.b64encode((SAMPLES / "部品マスタ.csv").read_bytes()).decode("ascii")}
        seen = self.call("POST", "/api/v2/bom/preview", f).json()
        self.assertEqual(seen["suggested"], "item")
        item = next(t for t in seen["tables"] if t["id"] == "item")
        r = self.call("POST", "/api/v2/bom/import", {"files": [{**f, "table": "item", "columns": item["guess"]}]})
        self.assertEqual(r.status, 200, r.body)
        self.assertGreater(r.json()["counts"]["item"], 0)
        self.assertEqual(self.call("POST", "/api/v2/bom/clear", {}).json()["counts"]["item"], 0)

    def test_product_codes_give_the_four_sheets(self) -> None:
        self.import_samples()
        r = self.call("POST", "/api/v2/export/sheet", {"products": ["PR1001-001", "PR1002-001"]})
        self.assertEqual(r.status, 200, r.body)
        self.assertIn("spreadsheetml", r.content_type)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        book = openpyxl.load_workbook(io.BytesIO(r.body))
        self.assertEqual(book.sheetnames, SHEETS)
        self.assertEqual(self.call("POST", "/api/v2/export/sheet", {"products": []}).status, 400)

    def test_rollup_check_comes_from_the_import_dialog(self) -> None:
        self.import_samples()
        r = self.call("GET", "/api/v2/export/rollup-check")
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual(openpyxl.load_workbook(io.BytesIO(r.body)).sheetnames, ["集計", "明細", "計算条件"])

    def test_settings_are_saved_next_to_the_db(self) -> None:
        got = self.call("GET", "/api/settings").json()
        words = [w for g in got["words"] for w in g["words"]]
        self.assertIn("品番検索", words)
        self.import_samples()
        new = {"adjustment_percent": "12", "indirect_percent": "20", "labels": {"品番検索": "製品を探す"}}
        r = self.call("PUT", "/api/settings", {"settings": new})
        self.assertEqual(r.status, 200, r.body)
        saved = json.loads((self.dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual((saved["adjustment_percent"], saved["labels"]), ("12", {"品番検索": "製品を探す"}))
        self.assertTrue(r.json()["bom_dropped"])  # 設定を変えたら、取り込んだ部品表は消える
        self.assertEqual(self.call("GET", "/api/v2/labels").json()["labels"], {"品番検索": "製品を探す"})
        self.assertEqual(self.call("PUT", "/api/settings", {"settings": {"adjustment_percent": "x"}}).status, 400)

    def test_dropped_list_file_gives_the_same_workbook(self) -> None:
        self.import_samples()
        (self.dir / "settings.json").write_text(json.dumps({k: str(v) for k, v in RATES.items()}), encoding="utf-8")
        codes = self.dir / "codes.txt"
        codes.write_text("PR1001-001\nPR1002-001\n", encoding="utf-8")
        out = self.dir / "out.xlsx"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sheet_main(["--db", str(self.dir / "bom-cost.sqlite"), str(codes), "--out", str(out), "--no-open"]), 0)
        self.assertEqual(openpyxl.load_workbook(out).sheetnames, SHEETS)


DEFAULT_PTH = "python312.zip\r\n.\r\n\r\n# Uncomment to run site.main() automatically\r\n#import site\r\n"


def _zip(path: Path, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)


def make_cache(cache: Path) -> None:
    _zip(cache / "python-3.12.10-embed-amd64.zip", {
        "python.exe": b"MZ",
        "python312.zip": b"PK",
        "python312._pth": DEFAULT_PTH.encode("ascii"),
        "LICENSE.txt": b"PSF LICENSE",
    })
    _zip(cache / "openpyxl-3.1.5-py2.py3-none-any.whl", {
        "openpyxl/__init__.py": b"",
        "openpyxl-3.1.5.dist-info/LICENCE.rst": b"MIT openpyxl",
        "openpyxl-3.1.5.dist-info/METADATA": b"Name: openpyxl",
    })
    _zip(cache / "et_xmlfile-2.0.0-py3-none-any.whl", {
        "et_xmlfile/__init__.py": b"",
        "et_xmlfile-2.0.0.dist-info/LICENCE.rst": b"MIT et_xmlfile",
        "et_xmlfile-2.0.0.dist-info/LICENCE.python": b"PSF et_xmlfile",
    })


def make_app(app: Path) -> None:
    (app / "web").mkdir(parents=True)
    (app / "__pycache__").mkdir()
    (app / "__init__.py").write_text("")
    (app / "app.py").write_text("print('app')\n")
    (app / "web" / "index.html").write_text("<!doctype html>")
    (app / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"\0")
    (app / "stray.pyc").write_bytes(b"\0")


class Zip(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache = self.tmp / "cache"
        self.cache.mkdir()
        make_cache(self.cache)

    def test_layout_and_launchers(self) -> None:
        target = make_zip.build(self.cache, self.tmp / "dist", version="bom-cost-excel-v1.2.3", commit="abcdef1")
        self.assertEqual(target.name, "bom-cost-excel-win64.zip")
        with zipfile.ZipFile(target) as z:
            names = z.namelist()
            start = z.read("bom-cost-excel/start.bat").decode("ascii")
            sheet = z.read("bom-cost-excel/excel.bat").decode("ascii")
            version = z.read("bom-cost-excel/VERSION.txt").decode("ascii")
            pth = z.read("bom-cost-excel/python/python312._pth").decode("utf-8")
        self.assertIn("-m bomexcel.app --db \"%HERE%data\\bom-cost.sqlite\"", start)
        self.assertIn("title bom-cost-excel bom-cost-excel-v1.2.3", start)
        self.assertIn("-m bomexcel.sheet", sheet)
        self.assertTrue(all(line.endswith("\r") for line in start.split("\n")[:-1]))
        self.assertEqual(version, "bom-cost-excel-v1.2.3\r\nabcdef1\r\n")
        self.assertIn("..\\app", pth)
        for name in ("bom-cost-excel/app/bomexcel/app.py", "bom-cost-excel/app/bomexcel/web/index.html",
                     "bom-cost-excel/app/bomexcel/web/settings/settings.js", "bom-cost-excel/lib/openpyxl/__init__.py",
                     "bom-cost-excel/licenses/python/LICENSE.txt"):
            self.assertIn(name, names)
        self.assertFalse([n for n in names if "__pycache__" in n or n.endswith(".pyc") or "samples" in n or "/bomcost/" in n])

    def test_sources_go_in_without_comments(self) -> None:
        app = self.tmp / "src" / "bomexcel"
        make_app(app)
        (app / "app.py").write_text('"""説明。"""\n# 書き手のメモ\nprint("# 文字列の中は残す")  # 行末\n', encoding="utf-8")
        (app / "web" / "a.js").write_text('// 説明\nconst u = "http://x"; /* 中 */ f(1);\n', encoding="utf-8")
        with zipfile.ZipFile(make_zip.build(self.cache, self.tmp / "dist", app)) as z:
            self.assertEqual(z.read("bom-cost-excel/app/bomexcel/app.py").decode(), "print('# 文字列の中は残す')\n")
            self.assertEqual(z.read("bom-cost-excel/app/bomexcel/web/a.js").decode(), 'const u = "http://x";   f(1);\n')
            self.assertNotIn("bom-cost-excel/VERSION.txt", z.namelist())

    def test_materials_not_matching_the_sums_stop(self) -> None:
        sums = self.tmp / "sums"
        sums.write_text("0" * 64 + "  python-3.12.10-embed-amd64.zip\n", encoding="ascii")
        with self.assertRaises(ValueError):
            make_zip.build(self.cache, self.tmp / "dist", materials_sha256=sums)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(make_zip.main(["--cache", str(self.cache), "--out", str(self.tmp / "o"), "--version", "bad&name"]), 1)


if __name__ == "__main__":
    unittest.main()
