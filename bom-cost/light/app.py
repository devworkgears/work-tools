# 使い方:
#     python app.py [--data <保存先のフォルダ>] [--port 8765] [--no-browser]
#
# 部品表データ取込（ファイル → シートと表 → 列の対応 → 一覧追加 → 確認 → 決定）、製品品番から Excel を出す、設定（率と語の読み替え）
# を1枚の画面で行う。取り込んだ表・設定・列の対応づけは保存先のフォルダに置き、次に開いた時も残る。

import argparse
import ast
import base64
import binascii
import csv
import io
import json
import sys
import tempfile
import threading
import tokenize
import webbrowser
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import openpyxl

import cost_sheet

try:
    import header_guess
except ImportError:
    header_guess = None

TABLES = {"items": "品番", "lines": "構成", "costs": "原価", "volumes": "年間台数"}
IN = {"items": cost_sheet.IN_ITEMS, "lines": cost_sheet.IN_LINES, "costs": cost_sheet.IN_COSTS,
      "volumes": cost_sheet.IN_VOLUMES}
REQUIRED = {"items": ("code",), "lines": ("parent", "child", "quantity"), "costs": ("code",),
            "volumes": ("product", "annual")}
WORD_TABLES = (cost_sheet.SHEETS, cost_sheet.HEAD, cost_sheet.FOOT)  # 出す Excel の語（読み替えて使う）
ORIGINAL = [dict(t) for t in WORD_TABLES]
SAMPLE_ROWS = 5
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
OUT_NAME = "構成と原価.xlsx"
LOCK = threading.Lock()  # 語の読み替えは cost_sheet の表を一時的に書き替えるので、Excel を作るのは1つずつ


# ==== 語の読み替え ====================================================================

# 設定の画面に並べる語の組。語は最初に出た組に1回だけ入れる。
def word_groups() -> list[dict]:
    raw = [(f"取り込みの見出し（{TABLES[k]}）", [v for v in IN[k].values() if v]) for k in TABLES]
    raw += [(name, list(t.values())) for name, t in zip(("シート名", "列の見出し", "集計行"), ORIGINAL)]
    seen, out = set(), []
    for name, words in raw:
        words = [w for w in dict.fromkeys(words) if w not in seen]
        seen.update(words)
        if words:
            out.append({"name": name, "words": words})
    return out


WORDS = word_groups()
ALL_WORDS = [w for g in WORDS for w in g["words"]]


# 取り込みの窓に出す項目の名前（列名の設定の語。設定に名前の無い項目は列の見出しの語）。
def field_label(kind: str, key: str, labels: dict) -> str:
    word = IN[kind][key] or ORIGINAL[1].get(key) or key
    return labels.get(word, word)


# 率は 0 以上 100 未満の % か空。語の読み替えは一覧の語だけで、2つの語が同じ語になる物は断る。
def parse_settings(data) -> dict:
    if not isinstance(data, dict):
        raise ValueError("設定の形が違います")
    out = {}
    for key, name in (("adjustment_percent", "諸経費の率"), ("indirect_percent", "間接費の率")):
        text = str(data.get(key) or "").strip()
        if text:
            try:
                value = Decimal(text)
            except InvalidOperation:
                raise ValueError(f"{name}は数で入れてください（{text}）") from None
            if not value.is_finite() or not 0 <= value < 100:
                raise ValueError(f"{name}は 0 以上 100 未満の % で入れてください（{text}）")
        out[key] = text
    labels = data.get("labels") or {}
    if not isinstance(labels, dict):
        raise ValueError("語の読み替えの形が違います（元の語 → 使う語）")
    labels = {str(k).strip(): str(v).strip() for k, v in labels.items() if str(v).strip() and str(k).strip() != str(v).strip()}
    unknown = [k for k in labels if k not in ALL_WORDS]
    if unknown:
        raise ValueError(f"読み替えられない語です: {'・'.join(unknown)}")
    shown = {}
    for word in ALL_WORDS:
        use = labels.get(word, word)
        if use in shown:
            raise ValueError(f"語の読み替えで「{shown[use]}」と「{word}」が同じ「{use}」になります")
        shown[use] = word
    out["labels"] = labels
    return out


# 出す Excel の語（シート名・列の見出し・集計行）を、その間だけ読み替える。
@contextmanager
def words_applied(labels: dict):
    try:
        for table in WORD_TABLES:
            table.update({k: labels.get(v, v) for k, v in table.items()})
        yield
    finally:
        for table, original in zip(WORD_TABLES, ORIGINAL):
            table.clear()
            table.update(original)


# cost_sheet.py の写しの中身。冒頭の言葉の表（最初の「# ====」の行より上）の文字と、コメントの中の語を読み替える。
# コメントの中は長い語から当てる（「子品番」の中の「品番」は「子品番」として扱う）。
def export_script(labels: dict) -> str:
    source = Path(cost_sheet.__file__).read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    table_end = next(i for i, line in enumerate(lines, 1) if line.startswith("# ===="))
    words = sorted(ALL_WORDS, key=len, reverse=True)
    edits = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            new, at = "", 0
            while at < len(tok.string):
                word = next((w for w in words if tok.string.startswith(w, at)), None)
                new += labels.get(word, word) if word else tok.string[at]
                at += len(word) if word else 1
        elif tok.type == tokenize.STRING and tok.start[0] < table_end and ast.literal_eval(tok.string) in labels:
            new = json.dumps(labels[ast.literal_eval(tok.string)], ensure_ascii=False)
        else:
            continue
        if new != tok.string:
            edits.append((tok.start[0], tok.start[1], tok.end[1], new))
    for row, start, end, new in sorted(edits, reverse=True):
        lines[row - 1] = lines[row - 1][:start] + new + lines[row - 1][end:]
    return "".join(lines)


# ==== 保存先 =========================================================================
# tables/<表>.csv … 取り込んだ表（見出しは項目のキー）。settings.json … 設定。columns.json … 列の対応づけ。

class Store:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        (self.folder / "tables").mkdir(parents=True, exist_ok=True)

    def table(self, kind: str) -> Path:
        return self.folder / "tables" / f"{kind}.csv"

    def counts(self) -> dict:
        return {k: len(cost_sheet.read_rows(self.table(k))) - 1 if self.table(k).exists() else None for k in TABLES}

    def _read(self, name: str, default):
        path = self.folder / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

    def _write(self, name: str, value) -> None:
        (self.folder / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    def settings(self) -> dict:
        return self._read("settings.json", {"adjustment_percent": "", "indirect_percent": "", "labels": {}})

    def save_settings(self, settings: dict) -> None:
        self._write("settings.json", settings)

    def find_columns(self, headers: list, kind: str) -> dict | None:
        return next((e["columns"] for e in self._read("columns.json", []) if e["headers"] == headers and e["kind"] == kind), None)

    def save_columns(self, headers: list, kind: str, columns: dict) -> None:
        saved = [e for e in self._read("columns.json", []) if not (e["headers"] == headers and e["kind"] == kind)]
        self._write("columns.json", saved + [{"headers": headers, "kind": kind, "columns": columns}])

    def replace(self, kind: str, records: list[dict]) -> None:
        with self.table(kind).open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(list(IN[kind]))
            writer.writerows([[r[k] for k in IN[kind]] for r in records])

    def clear(self) -> None:
        for kind in TABLES:
            self.table(kind).unlink(missing_ok=True)


# ==== 画面からの頼み ===================================================================

# 送られたファイル（filename と base64 の content）を folder に置き、パス・ファイル名・シート名を返す。
def save_upload(f: dict, folder: Path, at: int) -> tuple[Path, str, str | None]:
    name = str(f.get("filename") or "").strip()
    suffix = Path(name).suffix.lower()
    if suffix not in (".xlsx", ".csv"):
        raise ValueError(f"{name} は .xlsx か .csv で選んでください")
    if len(f.get("content") or "") > MAX_UPLOAD_BYTES * 4 // 3 + 4:
        raise ValueError(f"{name} が大きすぎます（上限 16 MB）")
    try:
        data = base64.b64decode(f.get("content") or "", validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f"{name} の中身を読めません") from None
    path = folder / f"{at}{suffix}"
    path.write_bytes(data)
    return path, name, (f.get("sheet") or "").strip() or None


def sheet_names(path: Path) -> list[str]:
    if path.suffix != ".xlsx":
        return []
    book = openpyxl.load_workbook(path, read_only=True)
    try:
        return list(book.sheetnames)
    finally:
        book.close()


# ファイルの見出し・行数・先頭の行と、表ごとの項目・推定した列・前回の対応づけ。仮に選ぶ表は、前回の対応づけのある表か、
# 推定で当たった列がいちばん多い表。
def preview(store: Store, body: dict) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path, name, sheet = save_upload(body, Path(tmp), 0)
        sheets = sheet_names(path)
        sheet = sheet or (sheets[0] if sheets else None)
        rows = cost_sheet.read_rows(path, sheet)
    headers = [h.strip() for h in rows[0]] if rows else []
    labels = store.settings()["labels"]
    tables, scores = [], {}
    for kind in TABLES:
        base = {k: labels.get(v, v) if v else None for k, v in IN[kind].items()}
        guess = header_guess.guess(kind, base, headers) if header_guess else base
        guess = {k: v for k, v in guess.items() if v in headers}
        scores[kind] = len(guess)
        tables.append({"id": kind, "label": TABLES[kind], "guess": guess, "saved": store.find_columns(headers, kind),
                       "fields": [{"name": k, "label": field_label(kind, k, labels), "required": k in REQUIRED[kind]}
                                  for k in IN[kind]]})
    saved = next((t["id"] for t in tables if t["saved"] is not None), None)
    best = max(scores, key=scores.get)
    return {"filename": name, "sheets": sheets, "sheet": sheet, "headers": headers,
            "row_count": sum(1 for r in rows[1:] if any(v.strip() for v in r)), "sample": rows[1:1 + SAMPLE_ROWS],
            "tables": tables, "suggested": saved or (best if scores[best] else None)}


# 一覧のファイルを、選んだ表と列の対応で読む。check なら読んだ件数を返すだけ。決定なら表を入れ替え、対応づけを覚える。
def import_files(store: Store, body: dict) -> dict:
    files = body.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("取り込む一覧が空です")
    labels = store.settings()["labels"]
    read, maps = {}, []
    with tempfile.TemporaryDirectory() as tmp:
        for at, f in enumerate(files):
            kind = f.get("table")
            if kind not in TABLES:
                raise ValueError("表を選んでください")
            path, name, sheet = save_upload(f, Path(tmp), at)
            chosen = {k: v for k, v in (f.get("columns") or {}).items() if k in IN[kind] and v}
            missing = [field_label(kind, k, labels) for k in REQUIRED[kind] if k not in chosen]
            if missing:
                raise ValueError(f"{name}: 必須の列が対応づいていません: {'・'.join(missing)}")
            read.setdefault(kind, []).extend(cost_sheet.read_csv(path, {k: chosen.get(k) for k in IN[kind]}, sheet))
            maps.append(([h.strip() for h in cost_sheet.read_rows(path, sheet)[0]], kind, chosen))
    if body.get("check"):
        return {"counts": {k: len(v) for k, v in read.items()}}
    for kind, records in read.items():
        store.replace(kind, records)
    for headers, kind, chosen in maps:
        store.save_columns(headers, kind, chosen)
    return {"counts": store.counts()}


# 取り込んだ表と設定（率・語）で、cost_sheet の関数を呼んで Excel を作る。
def make_excel(store: Store, body: dict) -> bytes:
    codes = [c.strip() for c in str(body.get("codes") or "").splitlines() if c.strip()]
    if not codes:
        raise ValueError("製品品番を入れてください")
    missing = [TABLES[k] for k in TABLES if not store.table(k).exists()]
    if missing:
        raise ValueError(f"取り込んでいない表があります: {'・'.join(missing)}")
    s = store.settings()
    if not s["adjustment_percent"] or not s["indirect_percent"]:
        raise ValueError("設定で諸経費の率と間接費の率を入れて保存してください")
    rates = (Decimal(s["adjustment_percent"]) / 100, Decimal(s["indirect_percent"]) / 100)
    names = {k: {key: key for key in IN[k]} for k in TABLES}
    with LOCK, words_applied(s["labels"]), tempfile.TemporaryDirectory() as tmp:
        data = cost_sheet.read_all(*(store.table(k) for k in TABLES), names)
        out = Path(tmp) / "out.xlsx"
        cost_sheet.build(data, codes, rates, bool(body.get("whole")), out)
        return out.read_bytes()


def attachment(name: str) -> dict:
    return {"Content-Disposition": f"attachment; filename=\"download\"; filename*=UTF-8''{quote(name)}"}


# 頼み1つへの応答（状態・種類・追加の見出し・本文）。失敗は 400 と理由。
def handle(store: Store, method: str, path: str, body: bytes) -> tuple[int, str, dict, bytes]:
    def reply(value) -> tuple[int, str, dict, bytes]:
        return 200, "application/json; charset=utf-8", {}, json.dumps(value, ensure_ascii=False).encode("utf-8")
    try:
        data = json.loads(body or b"{}")
        if method == "GET" and path == "/":
            return 200, "text/html; charset=utf-8", {}, PAGE.encode("utf-8")
        if method == "GET" and path == "/api/state":
            return reply({"counts": store.counts(), "settings": store.settings(), "words": WORDS, "tables": TABLES})
        if method == "POST" and path == "/api/preview":
            return reply(preview(store, data))
        if method == "POST" and path == "/api/import":
            return reply(import_files(store, data))
        if method == "POST" and path == "/api/clear":
            store.clear()
            return reply({"counts": store.counts()})
        if method == "POST" and path == "/api/excel":
            xlsx = make_excel(store, data)
            return 200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", attachment(OUT_NAME), xlsx
        if method == "PUT" and path == "/api/settings":
            settings = parse_settings(data.get("settings"))
            store.save_settings(settings)
            return reply({"settings": settings})
        if method == "POST" and path == "/api/export":
            script = export_script(parse_settings(data.get("settings"))["labels"])
            return 200, "text/x-python; charset=utf-8", attachment("cost_sheet.py"), script.encode("utf-8")
        return 404, "application/json; charset=utf-8", {}, b'{"error": "not found"}'
    except SystemExit as e:
        message = str(e.code)
    except (ValueError, KeyError) as e:
        message = str(e)
    return 400, "application/json; charset=utf-8", {}, json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    store: Store

    def answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, kind, headers, data = handle(self.store, self.command, self.path.split("?")[0], body)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = answer


def server(store: Store, port: int = 0) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"store": store})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


# ==== 画面 ===========================================================================

PAGE = r"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><title>構成と原価</title>
<style>
body { font-family: sans-serif; max-width: 900px; margin: 16px auto; padding: 0 16px; }
table.list { border-collapse: collapse; } table.list td, table.list th { border: 1px solid #ccc; padding: 2px 6px; font-size: 13px; }
textarea { width: 100%; height: 8em; } .mini { font-size: 12px; color: #555; } #msg { min-height: 1.4em; font-weight: bold; }
dialog { width: min(860px, 95vw); } section { border: 1px solid #ccc; padding: 8px 12px; margin: 12px 0; }
</style></head><body>
<h1>構成と原価</h1>
<div id="msg" role="status"></div>
<section>
  <button id="openImport">部品表データ取込</button>
  <div id="now"></div>
</section>
<section>
  <div>製品品番（1行に1つ・左から並べる順）</div>
  <textarea id="codes"></textarea>
  <label><input type="checkbox" id="whole"> 部品一覧は構成全部（組立品の中まで）。構成と原価のシートは直下のみ</label>
  <button id="excel">Excel</button>
</section>
<section>
  <b>設定</b>
  <table class="list" id="rates"></table>
  <div class="mini">語の読み替え（空はそのまま）</div>
  <table class="list" id="words"></table>
  <p><button id="save">保存</button> <button id="export">渡す用の script を書き出す</button></p>
</section>
<dialog id="imp">
  <h3>部品表データ取込</h3>
  <div id="impNow"></div>
  <div><input type="file" id="file" accept=".csv,.xlsx">
    <label id="sheetLabel" hidden>シート <select id="sheet"></select></label>
    <label>表 <select id="kind"></select></label></div>
  <div id="mapping"></div><div id="list"></div><div id="check"></div>
  <p><button id="clear">消す</button> <button id="runCheck">確認</button> <button id="close">閉じる</button></p>
</dialog>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
let state = {};
const pending = [];
let preview = null, checked = null;

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v); else node[k] = v;
  }
  node.append(...kids.flat().filter((x) => x !== null && x !== undefined));
  return node;
}
function say(text, bad = false) { $("msg").textContent = text; $("msg").style.color = bad ? "#b00" : ""; }
const act = (work) => async (...a) => { try { await work(...a); } catch (e) { say(e.message, true); } };
async function api(method, path, body) {
  const res = await fetch(path, { method, headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  if (!res.ok) throw new Error((await res.json().catch(() => ({ error: res.statusText }))).error);
  return res;
}
const json = async (...a) => (await api(...a)).json();
async function download(res, fallback) {
  const m = /filename\*=UTF-8''([^;]+)/.exec(res.headers.get("Content-Disposition") || "");
  const a = el("a", { href: URL.createObjectURL(await res.blob()), download: m ? decodeURIComponent(m[1]) : fallback });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
function toBase64(buf) {
  let s = "";
  const b = new Uint8Array(buf);
  for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode(...b.subarray(i, i + 0x8000));
  return btoa(s);
}
function setOptions(select, pairs, value) {
  select.replaceChildren(...pairs.map(([v, t]) => el("option", { value: v, textContent: t })));
  if (value !== undefined && value !== null) select.value = value;
}
const countsTable = (counts) => el("table", { className: "list" },
  Object.entries(state.tables).map(([k, label]) => el("tr", {}, el("td", {}, label), el("td", {}, counts[k] ?? "なし"))));
function showNow(counts) {
  for (const id of ["now", "impNow"]) $(id).replaceChildren(el("div", { className: "mini" }, "いま入っている件数"), countsTable(counts));
}

// ---- 部品表データ取込: ファイルを選ぶ → シートと表を選ぶ → 列の対応を確かめる → 一覧に加える → 確認 → 決定
function clearCheck() { checked = null; $("check").replaceChildren(); }
function drawMapping() {
  if (!preview) { $("mapping").replaceChildren(); return; }
  const d = preview.data;
  const def = d.tables.find((t) => t.id === $("kind").value) || d.tables[0];
  const selects = {};
  const rows = def.fields.map((f) => {
    const select = el("select");
    setOptions(select, [["", "（使わない）"], ...d.headers.filter(Boolean).map((h) => [h, h])], (def.saved ?? def.guess)[f.name] || "");
    selects[f.name] = select;
    return el("tr", {}, el("td", {}, f.label, f.required ? "（必須）" : ""), el("td", {}, select));
  });
  const add = () => {
    const missing = def.fields.filter((f) => f.required && !selects[f.name].value).map((f) => f.label);
    if (missing.length) { say(`必須の列が対応づいていません: ${missing.join("・")}`, true); return; }
    pending.push({ filename: d.filename, content: preview.content, sheet: d.sheet || undefined, table: def.id,
      columns: Object.fromEntries(Object.entries(selects).filter(([, s]) => s.value).map(([k, s]) => [k, s.value])),
      labels: Object.fromEntries(def.fields.map((f) => [f.name, f.label])) });
    preview = null;
    $("file").value = "";
    $("sheetLabel").hidden = true;
    drawMapping();
    drawPending();
  };
  $("mapping").replaceChildren(
    el("div", { className: "mini" }, `${d.filename}${d.sheet ? `（シート ${d.sheet}）` : ""}・${d.row_count} 行・列 ${d.headers.length}`),
    el("table", { className: "list" }, el("tr", {}, el("th", {}, "項目"), el("th", {}, "元の列")), rows),
    el("div", { className: "mini" }, `先頭 ${d.sample.length} 行`),
    el("div", { style: "overflow:auto" }, el("table", { className: "list" },
      el("tr", {}, d.headers.map((h) => el("th", {}, h || "（空）"))),
      d.sample.map((r) => el("tr", {}, r.map((c) => el("td", {}, c)))))),
    el("p", {}, el("button", { onclick: add }, "一覧追加")));
}
function drawPending() {
  clearCheck();
  $("list").replaceChildren(el("div", { className: "mini" }, "取り込む一覧"), pending.length
    ? el("table", { className: "list" }, el("tr", {}, ["ファイル", "表", "対応づけ", ""].map((t) => el("th", {}, t))),
      pending.map((f, i) => el("tr", {}, el("td", {}, `${f.filename}${f.sheet ? `（${f.sheet}）` : ""}`), el("td", {}, state.tables[f.table]),
        el("td", {}, Object.entries(f.columns).map(([k, v]) => `${f.labels[k]}←${v}`).join("・")),
        el("td", {}, el("button", { onclick: () => { pending.splice(i, 1); drawPending(); } }, "外す")))))
    : el("div", { className: "mini" }, "なし"));
}
async function load(sheetName) {
  const f = $("file").files[0];
  if (!f) return;
  const content = preview?.file === f ? preview.content : toBase64(await f.arrayBuffer());
  const data = await json("POST", "/api/preview", { filename: f.name, content, sheet: sheetName });
  preview = { file: f, content, data };
  $("sheetLabel").hidden = !data.sheets.length;
  setOptions($("sheet"), data.sheets.map((s) => [s, s]), data.sheet);
  setOptions($("kind"), data.tables.map((t) => [t.id, `${t.label}${t.saved ? "（保存した対応づけあり）" : ""}`]), data.suggested || data.tables[0].id);
  drawMapping();
}
const files = () => ({ files: pending.map((f) => ({ filename: f.filename, content: f.content, sheet: f.sheet, table: f.table, columns: f.columns })) });
async function runCheck() {
  if (!pending.length) throw new Error("取り込む一覧が空です");
  const body = files();
  const r = await json("POST", "/api/import", { ...body, check: true });
  checked = body;
  $("check").replaceChildren(el("div", { className: "mini" }, "取り込みの確認（読んだ件数。この表の中身を入れ替えます）"), countsTable(r.counts),
    el("p", {}, el("button", { onclick: act(decide) }, "決定"), " ", el("button", { onclick: clearCheck }, "取消")));
}
async function decide() {
  const r = await json("POST", "/api/import", checked);
  pending.length = 0;
  drawPending();
  showNow(r.counts);
  say("取込しました");
}
$("openImport").onclick = () => { setOptions($("kind"), Object.entries(state.tables), "items"); drawPending(); $("imp").showModal(); };
$("file").onchange = act(() => load());
$("sheet").onchange = act(() => load($("sheet").value));
$("kind").onchange = drawMapping;
$("runCheck").onclick = act(runCheck);
$("close").onclick = () => $("imp").close();
$("clear").onclick = act(async () => {
  if (!confirm("取り込んだ部品表（品番・構成・原価・年間台数）を全部消します。よろしいですか？")) return;
  showNow((await json("POST", "/api/clear", {})).counts);
  say("部品表を消しました");
});

// ---- Excel
$("excel").onclick = act(async () => {
  await download(await api("POST", "/api/excel", { codes: $("codes").value, whole: $("whole").checked }), "構成と原価.xlsx");
  say("Excel を出しました");
});

// ---- 設定
function drawSettings(s) {
  $("rates").replaceChildren(...[["adjustment_percent", "諸経費の率"], ["indirect_percent", "間接費の率"]].map(([k, name]) => {
    const node = el("input", { value: s[k] ?? "", size: 6 });
    node.dataset.key = k;
    return el("tr", {}, el("th", {}, name), el("td", {}, node, " %"));
  }));
  $("words").replaceChildren(...state.words.flatMap((g) => [el("tr", {}, el("th", { colSpan: 2 }, g.name)),
    ...g.words.map((w) => { const node = el("input", { value: s.labels[w] ?? "", placeholder: w }); node.dataset.word = w;
      return el("tr", {}, el("td", {}, w), el("td", {}, node)); })]));
}
function readSettings() {
  const s = { labels: {} };
  for (const node of $("rates").querySelectorAll("input")) s[node.dataset.key] = node.value.trim();
  for (const node of $("words").querySelectorAll("input")) if (node.value.trim()) s.labels[node.dataset.word] = node.value.trim();
  return s;
}
$("save").onclick = act(async () => {
  state.settings = (await json("PUT", "/api/settings", { settings: readSettings() })).settings;
  drawSettings(state.settings);
  say("保存しました");
});
$("export").onclick = act(async () => {
  await download(await api("POST", "/api/export", { settings: readSettings() }), "cost_sheet.py");
  say("今の画面の設定で cost_sheet.py の写しを書き出しました（保存はしていません）");
});

act(async () => {
  state = await json("GET", "/api/state");
  showNow(state.counts);
  drawSettings(state.settings);
})();
</script>
</body></html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="構成と原価の Excel を出す画面をローカルのブラウザで開く")
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parent / "data",
                        help="取り込んだ表と設定の保存先（既定はこのファイルの隣の data）")
    parser.add_argument("--port", type=int, default=0, help="待ち受けるポート（既定は空いているポート）")
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを開かない")
    args = parser.parse_args(argv)
    httpd = server(Store(args.data), args.port)
    url = f"http://127.0.0.1:{httpd.server_port}/"
    print(f"{url} を開いています。終わる時はこの窓を閉じてください。")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
