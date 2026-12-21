"""部品表の表（v2_*）と、Excel を作る時に部品表と品目の属性をまとめて渡す入れ物。

本体（bomcost/study.py）から、部品表の保存と最低構成の Excel に要る所だけを写した。表の形は本体と同じ。
"""

import json
import sqlite3
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Container, Iterable, Mapping, NamedTuple, Sequence

from . import settings
from .model import BomLine, CostHead, CostRow, Item, Version, Volume
from .normalize import to_code

SCHEMA = """
CREATE TABLE IF NOT EXISTS v2_item (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    specification TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    product_spec TEXT NOT NULL DEFAULT '',
    drawing TEXT NOT NULL DEFAULT '',
    lifecycle TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS v2_line (
    parent TEXT NOT NULL,
    balloon TEXT,
    child TEXT NOT NULL,
    quantity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v2_cost (
    code TEXT PRIMARY KEY,
    material TEXT, direct TEXT, indirect TEXT, adjustment TEXT,
    amortization TEXT, manufacturing TEXT, processing TEXT
);
CREATE TABLE IF NOT EXISTS v2_volume (
    product TEXT PRIMARY KEY,
    annual TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v2_bom_settings (settings TEXT NOT NULL);
-- 部品表を書き換えるたびに1つ増やす（読み出しの控えを使い続けてよいかの印）
CREATE TABLE IF NOT EXISTS v2_bom_stamp (n INTEGER NOT NULL);
-- 表（item・bom_line・cost・volume）ごとの、最後に取り込んだ日時
CREATE TABLE IF NOT EXISTS v2_bom_imported (kind TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS v2_column_map (
    headers TEXT NOT NULL,
    kind TEXT NOT NULL,
    columns TEXT NOT NULL,
    PRIMARY KEY (headers, kind)
);
"""

COST_COLUMNS: tuple[tuple[str, CostHead], ...] = (
    ("material", CostHead.MATERIAL),
    ("direct", CostHead.DIRECT),
    ("indirect", CostHead.INDIRECT),
    ("adjustment", CostHead.ADJUSTMENT),
    ("amortization", CostHead.AMORTIZATION),
    ("manufacturing", CostHead.MANUFACTURING),
    ("processing", CostHead.PROCESSING),
)
BOM_TABLES = ("item", "bom_line", "cost", "volume")
# 品目に付く属性（部品マスタの任意の列）。名前・見出し
ATTRIBUTES: tuple[tuple[str, str], ...] = (("model", "系列"), ("product_spec", "タイプ"), ("drawing", "図面"), ("stuff", "材料"))
# 原価の表から取り込む、計算の費目でない項目（品番ごとに属性と同じ辞書で読む）。
# 最終見積日のほかは、材料費の内訳（材料費 ＝ 自身 ＋ 自身以外。自身のうちの品番自身の費目）で、Excel の製品の列に出す
COST_TEXTS: tuple[tuple[str, str], ...] = (("quoted", "最終見積日"), ("own_other", "その他"), ("own_finish", "表面処理費"),
                                           ("own_packing", "包装費"), ("others_material", "材料費（自身以外）"),
                                           ("own_material", "材料費（自身）"), ("material_total", "材料費合計"))
SELF_HEADS = ("own_other", "own_finish", "own_packing")  # 品番自身の費目（自身の費目の全部ではない）
Attributes = dict[str, dict[str, str]]  # 品番 → 属性の名前 → 値（無い列は空文字）


def nfkc(text: str) -> str:
    """全角の英数字・記号を半角にそろえる（マイナス記号の − も - にする）。"""
    return unicodedata.normalize("NFKC", text).replace("−", "-")


def input_code(value: Any, *, name: str = "品番") -> str:
    """画面から来た品番。全角は半角にそろえる。読めなければ画面向けの文の ValueError。"""
    try:
        return to_code(nfkc(value) if isinstance(value, str) else value, name=name)
    except (TypeError, ValueError):
        if value is None or str(value).strip() == "":
            raise ValueError(f"{name}を入力してください") from None
        raise ValueError(f"{name}の形が違います（{value}）") from None


def known_code(value: Any, known: Container[str], *, name: str = "品番") -> str:
    """画面から来た品番。部品表に全角のまま入っている品番は、そのまま指せるようにする。"""
    if isinstance(value, str) and value.strip() in known:
        return value.strip()
    return input_code(value, name=name)


SlotKey = tuple[str | None, str]  # （風船番号, 品番）


class Placed(NamedTuple):
    """直下の箇所1つ（風船番号と品番ごとの数量）。"""

    balloon: str | None
    part: str
    quantity: Decimal


def direct_lines(bom: Version, code: str) -> dict[SlotKey, Decimal]:
    """直下の箇所ごとの数量。"""
    out: dict[SlotKey, Decimal] = {}
    for line in bom.children(code, by_balloon=True):
        key = (line.balloon, line.child)
        out[key] = out.get(key, Decimal(0)) + line.quantity
    return out


def placed(bom: Version, code: str) -> list[Placed]:
    """直下の箇所（部品表の並び）。"""
    return [Placed(balloon, part, quantity) for (balloon, part), quantity in direct_lines(bom, code).items()]


@dataclass
class Workspace:
    """Excel を作る時の部品表と品目の属性。"""

    bom: Version
    attributes: Attributes = field(default_factory=dict)

    def use_rates(self) -> settings.Rates:
        return settings.rates()

    def attribute(self, code: str, name: str) -> str:
        return self.attributes.get(code, {}).get(name, "")


def annual_of(ws: Workspace, product: str) -> Decimal | None:
    """製品の年間台数（部品表の値）。"""
    volume = ws.bom.volume(product)
    return None if volume is None else volume.annual


class Price(NamedTuple):
    value: Decimal | None  # 材料費。登録が無ければ None
    full: bool  # 材料費が分かるか


class Prices:
    """品番ごとの材料費。原価の表に登録された値だけを使い、空は子があっても足し上げない。"""

    def __init__(self, bom: Version) -> None:
        self._bom = bom

    def of(self, code: str) -> Price:
        value = self._bom.cost_value(code, CostHead.MATERIAL)
        return Price(value, value is not None)


def _dec(text: str | None) -> Decimal | None:
    return None if text is None else Decimal(text)


def _txt(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


class BomStore:
    """部品表の表（v2_*）。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        # 部品表の読み出しの控え（印, 部品表, 属性）。部品表は取り込みの時だけ変わるので、要求のたびに全部を読み直さない
        self._kept: tuple[int, Version, Attributes] | None = None
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        # 属性の列より前に作った表には列を足す
        present = {r[1] for r in conn.execute("PRAGMA table_info(v2_item)")}
        for name in (*(n for n, _ in ATTRIBUTES), "lifecycle"):
            if name not in present:
                conn.execute(f"ALTER TABLE v2_item ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        # 文字の項目の列を足す前に作った原価の表
        cost_columns = {r[1] for r in conn.execute("PRAGMA table_info(v2_cost)")}
        for name, _ in COST_TEXTS:
            if name not in cost_columns:
                conn.execute(f"ALTER TABLE v2_cost ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        conn.commit()

    def replace_bom(self, version: Version, tables: Iterable[str], attributes: Attributes | None = None) -> None:
        """tables（item・bom_line・cost・volume）の中身を version の物に入れ替える。attributes は品目の属性。"""
        tables = set(tables)
        attributes = attributes or {}
        c = self._conn
        with c:
            if "item" in tables:
                c.execute("DELETE FROM v2_item")
                c.executemany(
                    f"INSERT INTO v2_item (code, name, kind, specification, lifecycle, {', '.join(n for n, _ in ATTRIBUTES)}) "
                    f"VALUES ({', '.join('?' * (5 + len(ATTRIBUTES)))})",
                    [(i.code, i.name, i.kind, i.specification, i.lifecycle,
                      *(attributes.get(i.code, {}).get(n, "") for n, _ in ATTRIBUTES)) for i in version.items.values()])
            if "bom_line" in tables:
                c.execute("DELETE FROM v2_line")
                c.executemany("INSERT INTO v2_line VALUES (?, ?, ?, ?)",
                              [(l.parent, l.balloon, l.child, str(l.quantity)) for l in version.lines])
            if "cost" in tables:
                c.execute("DELETE FROM v2_cost")
                names = [*(n for n, _ in COST_COLUMNS), *(n for n, _ in COST_TEXTS)]
                c.executemany(f"INSERT INTO v2_cost (code, {', '.join(names)}) VALUES ({', '.join('?' * (1 + len(names)))})",
                              [(r.code, *(_txt(r.value(h)) for _, h in COST_COLUMNS),
                                *(attributes.get(r.code, {}).get(n, "") for n, _ in COST_TEXTS)) for r in version.cost_rows])
            if "volume" in tables:
                c.execute("DELETE FROM v2_volume")
                c.executemany("INSERT INTO v2_volume VALUES (?, ?)",
                              [(v.product, str(v.annual)) for v in version.volumes.values()])
            at = datetime.now().replace(microsecond=0).isoformat(sep=" ")
            c.executemany("INSERT OR REPLACE INTO v2_bom_imported VALUES (?, ?)", [(t, at) for t in BOM_TABLES if t in tables])
            self._bump_bom()

    def imported_at(self) -> dict[str, str]:
        """表（item・bom_line・cost・volume）→ 最後に取り込んだ日時（「2026-12-04 18:30:00」の形）。消した表と、まだ入れていない表は無い。"""
        return dict(self._conn.execute("SELECT kind, at FROM v2_bom_imported").fetchall())

    def clear_bom(self) -> None:
        """取り込んだ部品表（品目・構成・原価・年間台数）を全部消す。列の対応づけは残す。"""
        self.replace_bom(Version("empty"), BOM_TABLES)
        with self._conn:
            self._conn.execute("DELETE FROM v2_bom_imported")

    def save_columns(self, headers: Sequence[str], kind: str, columns: Mapping[str, str]) -> None:
        """取り込みの列の対応（項目 → 見出し）を、見出しの並びと表の種類ごとに残す。"""
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO v2_column_map VALUES (?, ?, ?)",
                               (json.dumps(list(headers), ensure_ascii=False), kind, json.dumps(dict(columns), ensure_ascii=False)))

    def find_columns(self, headers: Sequence[str], kind: str) -> dict[str, str] | None:
        row = self._conn.execute("SELECT columns FROM v2_column_map WHERE headers = ? AND kind = ?",
                                 (json.dumps(list(headers), ensure_ascii=False), kind)).fetchone()
        return None if row is None else json.loads(row[0])

    def drop_old_bom(self) -> bool:
        """前に見た設定と今の設定が違えば、取り込んだ部品表を消す（前の設定で読んだ値が残らないように）。違えば True。

        空の項目は比べない（設定の項目が増えた版に替えただけでは消さない）。全部空の時（settings.json の置き忘れ）も消さない。
        """
        values = {k: v for k, v in settings.current().to_json().items() if v}
        now = json.dumps(values, ensure_ascii=False, sort_keys=True)
        row = self._conn.execute("SELECT settings FROM v2_bom_settings").fetchone()
        if row is not None and not values:
            return False
        if row is not None and row[0] == now:
            return False
        with self._conn:
            if row is not None:
                for table in ("v2_item", "v2_line", "v2_cost", "v2_volume", "v2_bom_settings", "v2_column_map", "v2_bom_imported"):
                    self._conn.execute(f"DELETE FROM {table}")
                self._bump_bom()
            self._conn.execute("INSERT INTO v2_bom_settings VALUES (?)", (now,))
        return row is not None

    def _bump_bom(self) -> None:
        """部品表の表を書き換えた印を増やす（書き換えと同じトランザクションの中で呼ぶ）。"""
        if self._conn.execute("UPDATE v2_bom_stamp SET n = n + 1").rowcount == 0:
            self._conn.execute("INSERT INTO v2_bom_stamp VALUES (1)")

    def _kept_bom(self) -> tuple[Version, Attributes]:
        """控えた部品表と属性。印が変わっていれば（別の BomStore や接続が取り込んでも）読み直す。"""
        row = self._conn.execute("SELECT n FROM v2_bom_stamp").fetchone()
        stamp = 0 if row is None else row[0]
        if self._kept is None or self._kept[0] != stamp:
            bom = self._read_bom()
            bom._by_parent()  # 親ごとの子の索引を先に作り、写しと共有する
            self._kept = (stamp, bom, self._read_attributes())
        return self._kept[1], self._kept[2]

    def load_bom(self) -> Version:
        """部品表の写し。品目・原価・年間台数の辞書は写し。構成の行は控えと共有するので足さない。"""
        kept, _ = self._kept_bom()
        bom = replace(kept, items=dict(kept.items), _costs=dict(kept._costs), volumes=dict(kept.volumes))
        bom._children_index = kept._children_index
        return bom

    def load_attributes(self) -> Attributes:
        """品目の属性の写し（品番ごとの辞書も写すので、書き換えても控えに残らない）。"""
        return {code: dict(values) for code, values in self._kept_bom()[1].items()}

    def _read_bom(self) -> Version:
        v = Version("v2")
        q = self._conn.execute
        for code, name, kind, spec, life in q("SELECT code, name, kind, specification, lifecycle FROM v2_item ORDER BY rowid"):
            v.add_item(Item(code, name, kind, life, specification=spec))
        v.add_bom_lines(BomLine(p, b, ch, Decimal(qty))
                        for p, b, ch, qty in q("SELECT parent, balloon, child, quantity FROM v2_line ORDER BY rowid"))
        names = ", ".join(n for n, _ in COST_COLUMNS)
        for row in q(f"SELECT code, {names} FROM v2_cost ORDER BY rowid"):
            v.add_cost(CostRow(row[0], {h: _dec(t) for (_, h), t in zip(COST_COLUMNS, row[1:])}))
        for product, annual in q("SELECT product, annual FROM v2_volume ORDER BY rowid"):
            v.add_volume(Volume(product, Decimal(annual)))
        return v

    def _read_attributes(self) -> Attributes:
        names = [n for n, _ in ATTRIBUTES]
        texts = [n for n, _ in COST_TEXTS]
        rows = self._conn.execute(f"SELECT code, {', '.join(names)} FROM v2_item ORDER BY rowid")
        result = {row[0]: {**dict(zip(names, row[1:])), **dict.fromkeys(texts, "")} for row in rows}
        for row in self._conn.execute(f"SELECT code, {', '.join(texts)} FROM v2_cost ORDER BY rowid"):
            result.setdefault(row[0], {**dict.fromkeys(names, ""), **dict.fromkeys(texts, "")}).update(zip(texts, row[1:]))
        return result

    def bom_counts(self) -> dict[str, int]:
        q = self._conn.execute
        return {"item": q("SELECT COUNT(*) FROM v2_item").fetchone()[0],
                "bom_line": q("SELECT COUNT(*) FROM v2_line").fetchone()[0],
                "cost": q("SELECT COUNT(*) FROM v2_cost").fetchone()[0],
                "volume": q("SELECT COUNT(*) FROM v2_volume").fetchone()[0]}
