# 見出しの推し量り。画面だけが使う。このファイルが無ければ、画面は列名の設定どおりに読む。

import unicodedata

# 表ごと・項目ごとの別名。列名の設定の名前が見出しに無い時に、この順で探す。
ALIASES = {
    "items": {"code": ("品番", "品目番号", "部品番号"), "name": ("名称", "品名", "品目名", "部品名"),
              "spec": ("規格", "仕様"), "stuff": ("材料", "材質"), "state": ("状態",)},
    "lines": {"parent": ("親品番",), "balloon": ("風船番号", "風船", "バルーン番号", "バルーンNo", "バルーン", "符号", "照合番号"),
              "branch": ("サブ番号",), "child": ("子品番",), "quantity": ("数量", "員数", "個数")},
    "costs": {"code": ("原価の品番", "品番"), "material": ("材料費小計", "材料費"), "other": ("その他",),
              "paint": ("塗料費", "表面処理費"), "pack": ("梱包費", "包装費"), "processing": ("加工費",),
              "amortization": ("償却費",), "overhead": ("諸経費",), "indirect": ("間接費",), "direct": ("直接費",),
              "manufacturing": ("製造原価",), "quoted": ("最終見積日", "見積日")},
    "volumes": {"product": ("製品の品番", "製品品番", "製品"), "annual": ("年間台数", "年間生産台数", "年間数量", "台数")},
}


# 全角半角・大文字小文字・空白の違いを無視して比べる形にする。
def fold(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


# columns（列名の設定と同じ形）の名前を、headers にある見出しに置き換えて返す。
#   1. 設定の名前か別名と同じ見出し（fold で比べる）を当てる。設定で None の項目も、別名が同じなら当てる。
#   2. 当たらず、設定に名前がある項目は、その名前を含む・その名前に含まれる見出しを当てる。
#   3. それでも当たらなければ、設定の名前のまま返す（読む側が見出しが無いとして止める）。
#   1つの見出しは1つの項目にだけ当てる。
def guess(table: str, columns: dict, headers: list[str]) -> dict:
    present = [h.strip() for h in headers if h and h.strip()]
    folded = {h: fold(h) for h in present}
    aliases = ALIASES.get(table, {})
    out, used = dict(columns), set()
    for key, name in columns.items():
        names = [fold(n) for n in ((name,) if name else ()) + aliases.get(key, ())]
        hit = next((h for n in names for h in present if h not in used and folded[h] == n), None)
        if hit is not None:
            out[key] = hit
            used.add(hit)
    for key, name in columns.items():
        if not name or out[key] in used:
            continue
        hit = next((h for h in present if h not in used and (fold(name) in folded[h] or folded[h] in fold(name))), None)
        if hit is not None:
            out[key] = hit
            used.add(hit)
    return out
