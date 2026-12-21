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
        el("button", { class: "btn", style: "align-self:flex-end", onclick: search }, "検索")),
      el("div", { class: "row", style: "margin:8px 0" },
        el("button", { class: "btn", onclick: () => checks.forEach((b) => { b.checked = true; }) }, "全選択"),
        el("button", { class: "btn", onclick: () => checks.forEach((b) => { b.checked = false; }) }, "選択解除"),
        el("label", { style: "align-self:center", title: "チェックを入れると、組立品の中の部品まで部品一覧に出す" }, deep, "部品一覧（多段）"),
        el("button", { class: "btn pri", onclick: output }, "Excel 出力")),
      list)));
  for (const input of [code, name, model]) input.addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
  imported();
}
