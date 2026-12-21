"use strict";
// 起動: 語の読み替えを受け取ってから品番検索の画面を描く（受け取れなくても元の語で開く）。ほかのファイルの後に読む

api("GET", "/api/v2/labels")
  .then((d) => Object.assign(LABELS, d.labels), fail)
  .finally(() => searchScreen(document.getElementById("screen"), document.getElementById("top")));
