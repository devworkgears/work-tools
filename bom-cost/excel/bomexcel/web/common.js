// 画面の共通の道具（要素を作る・通信・処理中の表示・窓・語の読み替え）。画面は search.js、取り込みの窓は import.js、起動は boot.js。
"use strict";

// 語の読み替え（画面の語 → 使う語）。起動の時にサーバーから受け取る。語がまるごと同じか、後ろに「（…）」が付いた物だけ替える
const LABELS = {};
function label(text) {
  if (Object.hasOwn(LABELS, text)) return LABELS[text];
  const at = text.indexOf("（");
  const head = at < 0 ? text.trimEnd() : text.slice(0, at);
  return Object.hasOwn(LABELS, head) ? LABELS[head] + text.slice(head.length) : text;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "value") node.value = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(label(String(child))));
  }
  return node;
}

// 中身を入れ替える。replaceChildren は配列を "[object …]" の文字に、null を "null" の文字にするので、平らにして空を落とす
function fill(node, ...children) {
  node.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

function query(params) {
  const pairs = Object.entries(params).filter(([, v]) => v !== null && v !== undefined && v !== "");
  return pairs.length ? "?" + new URLSearchParams(pairs).toString() : "";
}

// 処理中の表示。通信でも work でも、長引いた時だけ上に帯を出し、3秒を超えたら経過の秒も出す
const busy = {
  texts: [], // 動いている処理の文（後から始めた物が後ろ）
  shown: 0, // 帯を出している間、始めた時刻（出していなければ 0）
  timer: null,
  start(text) {
    const job = { text };
    this.texts.push(job);
    if (!this.timer) {
      const from = Date.now();
      this.timer = setInterval(() => {
        this.shown = from;
        this.draw();
      }, 300);
    } else if (this.shown) this.draw();
    return () => {
      this.texts.splice(this.texts.indexOf(job), 1);
      if (this.texts.length) return this.shown ? this.draw() : undefined;
      clearInterval(this.timer);
      this.timer = null;
      this.shown = 0;
      document.getElementById("busy").hidden = true;
    };
  },
  draw() {
    const box = document.getElementById("busy");
    const named = this.texts.findLast((t) => t.text);
    const sec = Math.floor((Date.now() - this.shown) / 1000);
    box.querySelector("span").textContent = `${named ? named.text : "処理中"}…${sec >= 3 ? ` ${sec}秒` : ""}`;
    box.hidden = false;
  },
};

// 時間のかかる操作。終わるまで画面を押せなくする（二重に押すと、2回取り込むため）
let working = 0;
async function work(text, run) {
  const end = busy.start(text);
  const focused = document.activeElement;
  const lock = (on) => {
    for (const node of document.body.children) if (node.id !== "busy") node.inert = on;
  };
  working += 1;
  lock(true);
  try {
    return await run();
  } finally {
    working -= 1;
    if (!working) {
      lock(false);
      if (focused && focused.isConnected && document.activeElement === document.body) focused.focus({ preventScroll: true });
    }
    end();
  }
}

// 通信はどれも処理中に数える（帯は長引いた時だけ出る）
async function request(path, options) {
  const end = busy.start("");
  try {
    return await fetch(path, options);
  } finally {
    end();
  }
}

async function api(method, path, params = {}, body) {
  const res = await request(path + query(params), {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      message = (await res.json()).error || message;
    } catch (_) {
      // JSON でない失敗はそのままの文
    }
    throw new Error(message);
  }
  return res.json();
}

// body を渡すと POST（JSON）で頼む
async function download(path, params, name, body) {
  const res = await request(path + query(params), body === undefined ? undefined
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!res.ok) throw new Error((await res.json()).error);
  // ファイルでなく JSON が返った時は、落とさずにその中身を返す
  if ((res.headers.get("Content-Type") || "").includes("json")) return res.json();
  const url = URL.createObjectURL(await res.blob());
  const a = el("a", { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function fail(e) {
  alert(e && e.message ? e.message : String(e));
}

function fmt(text) {
  if (text === null || text === undefined || text === "") return "";
  const n = Number(text);
  if (!Number.isFinite(n)) return String(text);
  return n.toLocaleString("ja-JP", { maximumFractionDigits: 2 });
}

function dialog(title, body, buttons = []) {
  const overlay = el("div", { class: "overlay" });
  const close = () => overlay.remove();
  overlay.append(
    el("div", { class: "dialog" },
      el("div", { class: "h" }, title, el("span", { class: "sp" }), el("button", { class: "close", onclick: close }, "×")),
      el("div", { class: "b" }, body, buttons.length ? el("div", { class: "row", style: "margin:8px 0 0" }, buttons) : null)),
  );
  document.body.append(overlay);
  return { overlay, close };
}

function done(text) {
  const t = new Date();
  const hm = `${String(t.getHours()).padStart(2, "0")}:${String(t.getMinutes()).padStart(2, "0")}`;
  document.getElementById("status").textContent = `${text} ${hm}`;
}

const NO_BALLOON = "なし"; // 風船番号の無い箇所の見せ方
// サブ番号は風船番号の下の番号。サーバは「風船番号#サブ番号」の1つの文字で持つ。見せる時だけ分ける
const BRANCH_SEP = "#";

function splitBalloon(b) {
  if (b === null || b === undefined) return [null, ""];
  const at = b.indexOf(BRANCH_SEP);
  return at < 0 ? [b, ""] : [b.slice(0, at), b.slice(at + 1)];
}

// 風船番号の列とサブ番号の列のセル
const balloonText = (b) => splitBalloon(b)[0] ?? NO_BALLOON;
const branchText = (b) => splitBalloon(b)[1];
