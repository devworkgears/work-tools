"""積上げの確かめ: 製品ごとに、直下の部品から積み上げた原価と、原価の表に製品として登録された値を並べる。

データが足りているかを見るための試しの物（計算の決まりではない）。製品の直下の部品の単価（組立品は登録の単価）×
数量を材料費小計とし、製品自身の加工費・償却費・直接費と率で費目を出す。比べるのは製品だけ。
"""

from decimal import Decimal
from typing import Any

from .formula import Head, breakdown, registered_own
from .model import CostHead, Version
from .bomstore import Prices

# 比べる費目（積上げの費目, 登録の費目）
COMPARED = ((Head.MATERIAL, CostHead.MATERIAL), (Head.ADJUSTMENT, CostHead.ADJUSTMENT),
            (Head.INDIRECT, CostHead.INDIRECT), (Head.MANUFACTURING, CostHead.MANUFACTURING))
# 積上げに入れる製品自身の値（登録の値をそのまま使うので、並べるだけ）
OWN = (CostHead.PROCESSING, CostHead.AMORTIZATION, CostHead.DIRECT)
# 差がこれ未満なら合うとみる（円）
TOLERANCE = Decimal(1)

MATCH, MISMATCH, NO_REGISTERED, INCOMPLETE = "合う", "合わない", "登録なし", "積上げ不完全"


def products(bom: Version) -> list[str]:
    """製品: どこの子でもない親か、年間台数のある品目のうち、子を持つ物（品番検索と同じ見方）。"""
    children = {line.child for line in bom.lines}
    found = {p for p in bom.parents() if p not in children} | set(bom.volumes)
    return sorted(p for p in found if bom.children(p))


def rollup(bom: Version, product: str, prices: Prices) -> tuple[Decimal | None, bool]:
    """直下の部品の単価 × 数量の合計と、全部の単価が分かったか。"""
    total, full = Decimal(0), True
    for line in bom.children(product):
        price = prices.of(line.child)
        if price.value is None:
            full = False
            continue
        full = full and price.full
        total += price.value * line.quantity
    return total, full


def check_rows(bom: Version) -> tuple[list[str], list[list[Any]]]:
    """確かめの表（見出し, 行）。合わない製品を先に並べる。"""
    prices = Prices(bom)
    head = ["判定", "品番", "名称", "ずれた費目"]
    for h, _ in COMPARED:
        head += [f"{h.value}（積上げ）", f"{h.value}（登録）", f"{h.value}（差）"]
    head += [f"{c.value}（登録）" for c in OWN]
    rows = []
    for product in products(bom):
        material, full = rollup(bom, product, prices)
        built = breakdown(material, registered_own(bom, product), material_incomplete=not full)
        values: list[Any] = []
        off: list[str] = []
        registered_any = False
        for h, c in COMPARED:
            mine, theirs = built.value(h), bom.cost_value(product, c)
            registered_any = registered_any or theirs is not None
            diff = None if mine is None or theirs is None else mine - theirs
            if diff is not None and abs(diff) >= TOLERANCE:
                off.append(h.value)
            values += [mine, theirs, diff]
        values += [bom.cost_value(product, c) for c in OWN]
        verdict = (NO_REGISTERED if not registered_any else INCOMPLETE if not full
                   else MISMATCH if off else MATCH)
        item = bom.items.get(product)
        rows.append([verdict, product, item.name if item else None, "・".join(off) or None, *values])
    rows.sort(key=lambda r: (ORDER[r[0]], r[1]))
    return head, rows


ORDER = {MISMATCH: 0, INCOMPLETE: 1, NO_REGISTERED: 2, MATCH: 3}


def summary_rows(head: list[str], rows: list[list[Any]]) -> tuple[list[str], list[list[Any]]]:
    """集計: 判定ごとの件数と、合わない製品のずれた費目の組ごとの件数。製造原価の差の幅を添える。"""
    diff_at = head.index(f"{Head.MANUFACTURING.value}（差）")

    def line(kind: str, label: str, diffs: list[Decimal | None]) -> list[Any]:
        known = [d for d in diffs if d is not None]
        return [kind, label, len(diffs), min(known) if known else None, max(known) if known else None]

    out = [line("判定", verdict, [r[diff_at] for r in rows if r[0] == verdict]) for verdict in ORDER]
    combos: dict[str, list[Decimal | None]] = {}
    for r in rows:
        if r[0] == MISMATCH:
            combos.setdefault(r[3], []).append(r[diff_at])
    out += [line("ずれた費目", label, diffs) for label, diffs in sorted(combos.items(), key=lambda c: -len(c[1]))]
    return ["区分", "中身", "件数", "製造原価の差（最小）", "製造原価の差（最大）"], out
