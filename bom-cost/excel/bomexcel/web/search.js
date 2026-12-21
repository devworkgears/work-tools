"use strict";
// 品番検索の画面: 製品を探して選び、構成と原価の Excel を出す（本体の［品番から Excel］の窓を、そのまま画面にした物）。
// 右上の［取込］で部品表データ取込の窓を開く

function sheetName() {
  const t = new Date();
  const two = (n) => String(n).padStart(2, "0");
  return `構成原価_${t.getFullYear()}${two(t.getMonth() + 1)}${two(t.getDate())}-${two(t.getHours())}${two(t.getMinutes())}${two(t.getSeconds())}.xlsx`;
}

function searchScreen(main, top) {
  const code = el("input", { class: "in" });
  const name = el("input", { class: "in" });
  const model = el("input", { class: "in" });
  const spec = el("select", { class: "in" }, el("option", { value: "" }, "全て"));
  // 部品一覧は製品の直下の部品だけ。チェックを入れた時だけ、組立品の中の部品まで出す（組立品が多いと一覧が膨らむため）
  const deep = el("input", { type: "checkbox" });
  const list = el("div", { style: "max-height:calc(100vh - 260px);overflow:auto" }); // 一覧だけを送り、上の欄とボタンは残す
  let found = [];
  const checks = new Map();
  const search = async () => {
    try {
      const d = await api("GET", "/api/v2/products", { code: code.value, name: name.value, model: model.value, product_spec: spec.value });
      const chosen = spec.value;
      fill(spec, el("option", { value: "" }, "全て"), d.product_specs.map((s) => el("option", { value: s }, s)));
      spec.value = chosen;
      found = d.products;
      checks.clear();
      list.replaceChildren(el("table", { class: "list" },
        el("tr", {}, ["選", "品番", "名称", "系列", "タイプ", "年間台数"].map((t) => el("th", {}, t))),
        found.map((p) => {
          const box = el("input", { type: "checkbox" });
          checks.set(p.code, box);
          return el("tr", {}, el("td", {}, box), el("td", {}, p.code), el("td", {}, p.name), el("td", {}, p.model),
            el("td", {}, p.product_spec), el("td", { class: "r" }, fmt(p.annual)));
        })));
    } catch (e) {
      fail(e);
    }
  };
  // 貼り付けた品番（Excel の列のコピーなど。改行・タブ・カンマ・空白で区切る）を、全件を出し直した一覧でチェックする
  const pasted = el("textarea", { class: "in", rows: 3, style: "width:220px", placeholder: "品番を貼り付け" });
  const checkPasted = async () => {
    const want = [...new Set(pasted.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean))];
    if (!want.length) return alert("品番を貼り付けてください");
    code.value = name.value = model.value = spec.value = "";
    await search();
    const missing = want.filter((c) => !checks.has(c));
    want.forEach((c) => { if (checks.has(c)) checks.get(c).checked = true; });
    if (missing.length) alert(`一覧に無い品番（部品表に無いか、製品でない）:\n${missing.join("\n")}`);
  };
  const output = () => {
    const codes = found.filter((p) => checks.get(p.code)?.checked).map((p) => p.code);
    if (!codes.length) return alert("品番にチェックを入れてください");
    work("Excel を作っています", () => download("/api/v2/export/sheet", {}, sheetName(), { products: codes, all_parts: deep.checked })).catch(fail);
  };

  // 部品表が空の時だけ知らせる
  const bomNote = el("span", { class: "pill warn", style: "display:none" }, "部品表なし");
  const showBom = async () => {
    const { counts } = await api("GET", "/api/v2/bom");
    bomNote.style.display = counts.item || counts.bom_line ? "none" : "";
  };
  const imported = () => Promise.all([showBom(), search()]).catch(fail);
  top.append(el("span", { class: "sp" }), bomNote, el("button", { class: "btn", onclick: () => importDialog(imported) }, "取込"));

  main.append(el("div", { class: "card" },
    el("div", { class: "h" }, "品番検索"),
    el("div", { class: "b" },
      el("div", { class: "row" }, el("label", { class: "f" }, "品番", code), el("label", { class: "f" }, "名称", name),
        el("label", { class: "f" }, "系列", model), el("label", { class: "f" }, "タイプ", spec),
        el("button", { class: "btn", style: "align-self:flex-end", onclick: search }, "検索"),
        el("span", { class: "sp" }),
        el("label", { class: "f" }, "貼り付け", pasted),
        el("button", { class: "btn", style: "align-self:flex-end", onclick: () => checkPasted().catch(fail) }, "貼り付けた品番にチェック")),
      el("div", { class: "row", style: "margin:8px 0" },
        el("button", { class: "btn", onclick: () => checks.forEach((b) => { b.checked = true; }) }, "全選択"),
        el("label", { style: "align-self:center" }, deep, "組立品の中の部品も部品一覧に出す"),
        el("span", { class: "sp" }),
        el("button", { class: "btn pri", onclick: output }, "Excel を出す")),
      list)));
  for (const input of [code, name, model]) input.addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
  imported();
}
