"""入力のデータの形（品目・構成行・原価・年間台数）と、取り込み1回分を持つ版。

型の揺れ（int の品番・"1,600" の金額・"1" のフラグ・float の数量）は各クラスの作成時に
normalize の関数で1回だけそろえる。引数で品番を受ける Version のメソッドも同じ関数を通す。
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Iterable, Mapping

from . import settings
from .normalize import (
    to_code,
    to_decimal,
    to_flag,
    to_optional_code,
    to_optional_decimal,
    to_symbol,
)


class CostHead(Enum):
    MATERIAL = "材料費"
    DIRECT = "直接費"
    INDIRECT = "間接費"
    ADJUSTMENT = "諸経費"
    AMORTIZATION = "償却費"
    MANUFACTURING = "製造原価"
    PROCESSING = "加工費"


class Source(Enum):
    IMPORTED = "取り込み"


Code = str | int


def base_code(code: Code) -> str:
    """後ろの番号が全部 0 の品番は、後ろの番号を外した基本の品番にする。それ以外（桁の設定が空の時も）はそのまま。"""
    code = to_code(code)
    s = settings.current()
    if s.code_base and s.code_branch and len(code) == s.code_base + s.code_branch and not code[s.code_base:].strip("0"):
        return code[:s.code_base]
    return code


def mbom_to_ebom(mbom_code: Code) -> str:
    """原価の表の品番を、設定の桁で 設計の品番（基本、または基本＋後ろの番号）に戻す。設定が空ならそのまま返す。

    桁数が違う品番・後ろを埋める桁が 0 でない品番は ValueError。
    """
    code = to_code(mbom_code, name="原価の品番")
    s = settings.current()
    if not (s.code_total and s.code_base and s.code_branch):
        return code
    used = s.code_base + s.code_branch
    if len(code) != s.code_total or code[used:].strip("0"):
        raise ValueError(f"原価の品番が設定の桁（{s.code_total}桁）に合わない: {mbom_code!r}")
    return base_code(code[:used])


@dataclass(frozen=True)
class Item:
    """品目。区分（製品／部品）と状態（量産／廃止）は元の記号のまま文字列で持つ（計算には使わない）。"""

    code: str
    name: str
    kind: str = ""
    lifecycle: str = ""
    has_children: bool = False
    source: Source = Source.IMPORTED
    specification: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", to_code(self.code))
        object.__setattr__(self, "name", "" if self.name is None else str(self.name).strip())
        object.__setattr__(self, "specification", "" if self.specification is None else str(self.specification).strip())
        object.__setattr__(self, "kind", to_symbol(self.kind, name="区分"))
        object.__setattr__(self, "lifecycle", to_symbol(self.lifecycle, name="状態"))
        object.__setattr__(self, "has_children", to_flag(self.has_children, name="子部品の有無"))


# サブ番号は風船番号の下の番号で、風船番号と同じく箇所を見分ける。中では「風船番号#サブ番号」の1つの文字で持ち（同じかの比べ・まとめはそのまま効く）、
# 見せる時と並べる時だけ分ける。風船番号の無い箇所のサブ番号は持たない
BRANCH_SEP = "#"


def join_balloon(balloon: str | None, branch: str | None) -> str | None:
    return balloon if balloon is None or not branch else f"{balloon}{BRANCH_SEP}{branch}"


def split_balloon(balloon: str | None) -> tuple[str | None, str | None]:
    if balloon is None or BRANCH_SEP not in balloon:
        return balloon, None
    head, branch = balloon.split(BRANCH_SEP, 1)
    return head, branch


@dataclass(frozen=True)
class BomLine:
    """構成行。数量がマイナスの行は抜く部品として扱う。"""

    parent: str
    balloon: str | None
    child: str
    quantity: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "parent", to_code(self.parent, name="親品番"))
        object.__setattr__(self, "balloon", to_optional_code(self.balloon, name="風船番号"))
        object.__setattr__(self, "child", to_code(self.child, name="子品番"))
        object.__setattr__(self, "quantity", to_decimal(self.quantity, name="数量"))

    @property
    def key(self) -> tuple[str, str | None, str]:
        return (self.parent, self.balloon, self.child)


@dataclass(frozen=True)
class CostRow:
    """原価の1行。code は 設計の品番、mbom_code は元の 原価の品番。値の None は未登録（0 円ではない）。"""

    code: str
    values: Mapping[CostHead, Decimal | None]
    mbom_code: str | None = None
    source: Source = Source.IMPORTED

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", to_code(self.code))
        object.__setattr__(self, "mbom_code", to_optional_code(self.mbom_code, name="原価の品番"))
        normalized = {
            head: to_optional_decimal(self.values.get(head), name=head.value) for head in CostHead
        }
        object.__setattr__(self, "values", normalized)

    def value(self, head: CostHead) -> Decimal | None:
        return self.values[head]


@dataclass(frozen=True)
class Volume:
    """製品の年間台数。"""

    product: str
    annual: Decimal
    source: Source = Source.IMPORTED

    def __post_init__(self) -> None:
        object.__setattr__(self, "product", to_code(self.product, name="製品の品番"))
        object.__setattr__(self, "annual", to_decimal(self.annual, name="年間台数"))


@dataclass(frozen=True)
class BomConflict:
    """同じ「親品番＋風船番号＋子品番」で数量が食い違う重複。計算には最初に読んだ数量を使う。"""

    key: tuple[str, str | None, str]
    quantities: tuple[Decimal, ...]


@dataclass(frozen=True)
class ImportWarning:
    file: str
    row: int | None  # ファイルの行番号（見出しが1行目）
    message: str


@dataclass
class Version:
    """品目・構成・原価・年間台数をまとめた部品表1つ。"""

    version_id: str
    imported_at: datetime | None = None
    note: str = ""
    source_name: str = ""
    items: dict[str, Item] = field(default_factory=dict)
    _lines: dict[tuple[str, str | None, str], BomLine] = field(default_factory=dict, repr=False)
    _conflicts: dict[tuple[str, str | None, str], list[Decimal]] = field(default_factory=dict, repr=False)
    _costs: dict[str, CostRow] = field(default_factory=dict, repr=False)
    volumes: dict[str, Volume] = field(default_factory=dict)
    warnings: tuple[ImportWarning, ...] = ()  # 最後の取り込みの検証の結果（保存と読み戻しで残す）
    dev_number: str = ""  # グループの案件番号
    dev_name: str = ""  # グループの名称
    _children_index: tuple[tuple[int, int], dict[str, tuple[BomLine, ...]]] | None = field(
        default=None, init=False, repr=False, compare=False)

    def add_item(self, item: Item) -> None:
        self.items[item.code] = item

    def add_bom_lines(self, lines: Iterable[BomLine]) -> None:
        """重複行は1つに畳む。何回読み込ませても結果は同じ。数量の食い違いは conflicts に残す。"""
        for line in lines:
            kept = self._lines.get(line.key)
            if kept is None:
                self._lines[line.key] = line
                continue
            if kept.quantity == line.quantity:
                continue
            seen = self._conflicts.setdefault(line.key, [kept.quantity])
            if line.quantity not in seen:
                seen.append(line.quantity)

    def add_cost(self, row: CostRow) -> None:
        self._costs[row.code] = row

    def add_volume(self, volume: Volume) -> None:
        self.volumes[volume.product] = volume

    @property
    def lines(self) -> tuple[BomLine, ...]:
        return tuple(self._lines.values())

    @property
    def cost_rows(self) -> tuple[CostRow, ...]:
        return tuple(self._costs.values())

    @property
    def conflicts(self) -> tuple[BomConflict, ...]:
        return tuple(BomConflict(key, tuple(qs)) for key, qs in self._conflicts.items())

    def children(self, parent: Code, by_balloon: bool = False) -> tuple[BomLine, ...]:
        """子の行。by_balloon=False なら同じ子品番の数量を合算し、風船番号は None にする。"""
        parent = to_code(parent)
        own = self._by_parent().get(parent, ())
        if by_balloon:
            return tuple(own)
        merged: dict[str, Decimal] = {}
        for line in own:
            merged[line.child] = merged.get(line.child, Decimal(0)) + line.quantity
        return tuple(BomLine(parent, None, child, qty) for child, qty in merged.items())

    def _by_parent(self) -> dict[str, tuple[BomLine, ...]]:
        # 全行を毎回なめると足し上げ・使用数のたどりが「行の数 × 親の数」になる。行は足すだけなので、辞書と行の数が変わったら作り直す
        key = (id(self._lines), len(self._lines))
        if self._children_index is None or self._children_index[0] != key:
            grouped: dict[str, list[BomLine]] = {}
            for line in self._lines.values():
                grouped.setdefault(line.parent, []).append(line)
            self._children_index = (key, {p: tuple(lines) for p, lines in grouped.items()})
        return self._children_index[1]

    def parents(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(line.parent for line in self._lines.values()))

    def cost_row(self, code: Code) -> CostRow | None:
        return self._costs.get(to_code(code))

    def cost_value(self, code: Code, head: CostHead) -> Decimal | None:
        row = self.cost_row(code)
        return None if row is None else row.value(head)

    def volume(self, product: Code) -> Volume | None:
        return self.volumes.get(to_code(product))
