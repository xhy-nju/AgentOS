const iconPaths = {
  plus: "M12 5v14M5 12h14",
  home: "m3 10 9-7 9 7v10H3z M9 20v-7h6v7",
  folder: "M3 7V5h7l2 2h9v13H3z",
  history: "M3 11a9 9 0 1 1 2 7 M3 4v7h7 M12 7v5l3 2",
  note: "M5 3h10l4 4v14H5z M14 3v5h5 M8 12h8 M8 16h6",
  table: "M3 4h18v16H3z M3 10h18 M9 10v10 M3 15h18",
  stack: "m12 3 9 5-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5",
  chev: "m9 6 6 6-6 6",
  down: "m6 9 6 6 6-6",
  up: "M12 19V5m-6 6 6-6 6 6",
  arrow: "M4 12h15m-6-6 6 6-6 6",
  open: "M14 3h7v7m0-7-11 11 M10 5H4v15h15v-7",
  corner: "M7 17 17 7 M7 7h10v10",
  check: "m4 12 5 5L20 6",
  model: "m12 3 8 4v10l-8 4-8-4V7z M4 7l8 5 8-5 M12 12v9",
  shield: "m12 3 8 3v5c0 5-4 8-8 10-4-2-8-5-8-10V6z M8 12l3 3 5-6",
  pen: "m4 16-1 5 5-1L20 8l-4-4z M13 7l4 4",
  search: "M16 16l5 5 M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0",
  tree: "M5 4v13h6 M5 9h7 M13 7h7v4h-7z M13 15h7v4h-7z",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 7v6l4 2",
  stop: "M7 7h10v10H7z",
  close: "M5 5l14 14M19 5 5 19",
  minus: "M4 12h16",
  square: "M5 5h14v14H5z",
  list: "M9 6h12 M9 12h12 M9 18h12 M3 6h1 M3 12h1 M3 18h1",
  dots: "M4 12h2m5 0h2m5 0h2",
  link: "m9 15 6-6 M8 16l-1 1a4 4 0 0 1-6-6l5-5a4 4 0 0 1 6 0 M16 8l1-1a4 4 0 1 1 6 6l-5 5a4 4 0 0 1-6 0",
  copy: "M8 8h12v13H8z M16 8V3H3v13h5",
  filter: "M3 6h18 M6 12h12 M9 18h6",
  sort: "M7 4v16m-4-4 4 4 4-4 M14 6h7 M14 11h5 M14 16h3",
  msg: "M4 4h16v12H9l-5 4z",
  checkBox: "M4 4h16v16H4z M7 12l3 3 7-7",
  book: "M3 5h7l2 2 2-2h7v13h-7l-2 2-2-2H3z M12 7v13",
  play: "m8 5 11 7-11 7z",
  warning: "m12 3 10 18H2z M12 9v5 M12 17v1",
  lock: "M5 10h14v11H5z M8 10V7a4 4 0 1 1 8 0v3",
  cancel: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M8 12h8",
  scan: "M4 9V4h5 M15 4h5v5 M20 15v5h-5 M9 20H4v-5 M7 12h10",
  chip: "M6 6h12v12H6z M9 2v4m6-4v4M9 18v4m6-4v4M2 9h4m-4 6h4m12-6h4m-4 6h4",
  path: "M5 4v12h14m-4-4 4 4-4 4",
  swap: "M3 7h15l-3-3m6 13H6l3 3",
  log: "M5 3h14v18H5z M8 7h2m3 0h3 M8 12h8 M8 16h6",
  refresh:
    "M4 11a8 8 0 0 1 14-5l2 3 M20 3v6h-6 M20 13a8 8 0 0 1-14 5l-2-3 M4 21v-6h6",
};
const I = (name, cls = "") =>
  '<svg class="ico ' +
  cls +
  '" viewBox="0 0 24 24" aria-hidden="true"><path d="' +
  iconPaths[name] +
  '"/></svg>';
const esc = (s) =>
  String(s).replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const link = (to, body, cls = "") =>
  '<button class="' + cls + '" data-go="' + to + '">' + body + "</button>";
const textButton = (to, ico, label, cls = "neutral") =>
  link(to, I(ico) + label, cls);
const badge = (text, tone = "") =>
  '<span class="badge ' + tone + '"><i class="dot"></i>' + text + "</span>";
const exampleData = [
  {
    icon: "note",
    color: "",
    title: "更新购物清单",
    desc: "把牛奶标记为已购买，保留其他条目。",
    type: ".md",
    prompt: "把购物清单里的牛奶标记为已购买，其他条目保持原样。",
  },
  {
    icon: "table",
    color: "csv",
    title: "筛选项目待办",
    desc: "按负责人和完成状态筛选，再按截止日期排序。",
    type: ".csv",
    prompt: "找出项目待办表中徐航宇还没完成的事项，按截止日期升序排列。",
  },
  {
    icon: "stack",
    color: "doc",
    title: "汇总会议纪要",
    desc: "提取下周行动项，为每项保留原文出处。",
    type: ".md",
    prompt: "把会议纪要里的下周行动整理成下周行动.md，每项注明出处。",
  },
  {
    icon: "search",
    color: "",
    title: "搜索工作目录",
    desc: "按关键词找原文，点击出处定位到行。",
    type: "搜索",
    prompt: "在会议纪要目录的所有文件中搜索“下周行动”，列出匹配行和出处。",
  },
  {
    icon: "table",
    color: "csv",
    title: "按负责人统计",
    desc: "按条件分组计数，也可对数值列求和。",
    type: ".csv",
    prompt: "把项目待办.csv 中未完成的事项按负责人分组，统计每人有几项。",
  },
  {
    icon: "filter",
    color: "csv",
    title: "导出筛选结果",
    desc: "将匹配的全部明细另存为新的 CSV。",
    type: ".csv",
    prompt:
      "从项目待办.csv 中导出所有未完成事项，按截止日期升序，另存为未完成事项.csv。",
  },
  {
    icon: "note",
    color: "doc",
    title: "创建或追加笔记",
    desc: "写一份新笔记，后续消息可继续补充。",
    type: ".md / .txt",
    prompt: "新建一份演示备忘.md，正文为“演示前检查投影和样例文件。”",
  },
];

function mark() {
  return '<img class="brand-prism" src="assets/prism.png" alt="">';
}

function home() {
  const examples = exampleData.map(
    (e, i) =>
      '<button class="example" data-example="' +
      i +
      '"><span class="tile ' +
      e.color +
      '">' +
      I(e.icon) +
      "</span><span><b>" +
      e.title +
      "</b><small>" +
      e.desc +
      '</small></span><span class="fill"></span><span class="filetype">' +
      e.type +
      "</span>" +
      I("corner") +
      "</button>",
  );
  return (
    '<div class="inner homeInner"><section class="hero"><div class="heroCopy"><h1>今天想处理<br><em>什么任务？</em></h1><p>用一句话，整理工作目录里的笔记、表格和纪要。</p></div><div class="art" aria-hidden="true"><i class="orbit"></i><i class="orbit alt"></i><img src="assets/prism.png" alt=""></div></section>' +
    composer() +
    '<section class="starters"><div class="sectionTitle"><h2>从示例开始</h2><small>选择后可修改指令</small></div><div class="examplelist">' +
    examples.slice(0, 3).join("") +
    '</div><details class="more-examples"><summary>更多文件与表格操作</summary><div class="examplelist">' +
    examples.slice(3).join("") +
    "</div></details></section></div>"
  );
}

function head(icon, title, desc, tone = "") {
  return (
    '<div class="cardHead"><span class="stamp ' +
    tone +
    '">' +
    I(icon) +
    "</span><div><h2>" +
    title +
    "</h2><p>" +
    desc +
    "</p></div></div>"
  );
}
function fileBox(name, desc, html, icon = "note") {
  return (
    '<div class="document"><div class="filehead">' +
    I(icon) +
    name +
    "<small>" +
    desc +
    "</small></div>" +
    html +
    "</div>"
  );
}
function diffLine(n, sign, body, cls = "") {
  return (
    '<div class="diffline ' +
    cls +
    '"><em>' +
    n +
    "</em><b>" +
    sign +
    "</b><span>" +
    esc(body) +
    "</span></div>"
  );
}

function actions(body, hint = "") {
  return (
    '<div class="actions">' +
    body +
    (hint ? '<span class="hint">' + hint + "</span>" : "") +
    "</div>"
  );
}
function toolsTimeline(events) {
  return (
    '<div class="timeline">' +
    events
      .map(
        ([state, title, sub, time]) =>
          '<div class="event ' +
          state +
          '"><i>' +
          I(
            state === "done" ? "check" : state === "active" ? "play" : "clock",
          ) +
          "</i><div><b>" +
          title +
          "</b><small>" +
          sub +
          "</small></div><time>" +
          time +
          "</time></div>",
      )
      .join("") +
    "</div>"
  );
}

function toast(msg) {
  let t = document.querySelector(".toast");
  if (t) t.remove();
  t = document.createElement("div");
  t.className = "toast";
  t.textContent = msg;
  document.body.append(t);
  setTimeout(() => t.remove(), 2300);
}
