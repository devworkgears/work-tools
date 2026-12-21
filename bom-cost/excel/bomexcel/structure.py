"""構成の箇所: 製品の直下と、その下にある組立品の中（全階層）を部品表のまま並べる。"""

from typing import NamedTuple, Sequence

from .bomstore import Placed, placed
from .model import Version


class Structure(NamedTuple):
    direct: dict[str, list[Placed]]  # 製品 → 直下の箇所
    inside: dict[str, list[Placed]]  # 組立品 → 中の箇所


def structure(bom: Version, products: Sequence[str]) -> Structure:
    """products の直下と、その下にある組立品の中（全階層）。数量 0 の箇所は出さない。"""
    direct = {product: [p for p in placed(bom, product) if p.quantity] for product in products}
    inside: dict[str, list[Placed]] = {}
    stack = [p.part for found in direct.values() for p in found]
    seen: set[str] = set()
    while stack:
        code = stack.pop()
        if code in seen:
            continue
        seen.add(code)
        found = [p for p in placed(bom, code) if p.quantity]
        if found:
            inside[code] = found
            stack += [p.part for p in found]
    return Structure(direct, inside)
