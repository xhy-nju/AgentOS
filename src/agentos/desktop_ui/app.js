const app = document.getElementById("app");
const api = () => window.pywebview.api;
let epoch = 0,
  polling = false,
  signature = "",
  lastError = "",
  lastFocus = null,
  pollTimer = null;
function historyRows() {
  const q = S.query.trim().toLowerCase();
  return (
    S.data.rows
      .filter(
        (r) =>
          !q || r.run_id.startsWith(q) || r.task_id.toLowerCase().includes(q),
      )
      .map(
        (r) =>
          '<button data-run="' +
          esc(r.run_id) +
          '"><span class="tile">' +
          I("note") +
          "</span><span><b>" +
          esc(caption(r)) +
          "</b><small>" +
          dayOf(r.queued_at) +
          " " +
          timeOf(r.queued_at) +
          '<span class="mono">　·　' +
          esc(r.run_id.slice(0, 8)) +
          "</span></small></span>" +
          stampOf(r) +
          I("chev") +
          "</button>",
      )
      .join("") ||
    '<div class="pad dim">' +
      (q
        ? "未找到匹配记录。输入完整运行 ID 后按回车可跨目录查找。"
        : "还没有运行记录。") +
      "</div>"
  );
}
function historyView() {
  return (
    '<div class="inner page">' +
    pageHead("运行历史", "按指令或完整运行 ID，找回任务、结果与执行记录。") +
    '<label class="search">' +
    I("search") +
    '<input id="search" value="' +
    esc(S.query) +
    '" placeholder="搜索指令或运行 ID" aria-label="搜索运行"></label><div class="summarymeta"><b>' +
    esc(S.data.folder) +
    '</b><span>按提交时间排序</span></div><div class="card historyList">' +
    historyRows() +
    "</div></div>"
  );
}
function filesView() {
  const seen = new Set(),
    tree = [];
  for (const name of S.files) {
    const parts = name.split("/");
    for (let i = 1; i < parts.length; i++) {
      const d = parts.slice(0, i).join("/");
      if (!seen.has(d)) {
        seen.add(d);
        tree.push(
          '<div class="filerow sub">' +
            I("down") +
            I("folder") +
            "<b>" +
            esc(d) +
            "</b></div>",
        );
      }
    }
    tree.push(
      '<button data-select="' +
        esc(name) +
        '" class="filerow ' +
        (S.selected === name ? "on " : "") +
        (parts.length > 1 ? "sub" : "") +
        '">' +
        I(name.endsWith(".csv") ? "table" : "note") +
        "<b>" +
        esc(basename(name)) +
        '</b><i class="fill"></i>' +
        I("chev") +
        "</button>",
    );
  }
  return (
    '<div class="inner page">' +
    pageHead("工作目录", "查看当前任务可以使用的笔记、表格与会议记录。") +
    '<div class="card pad dirbar"><span class="tile">' +
    I("folder") +
    "</span><div><b>" +
    folderLabel() +
    '</b><p class="small dim mono">' +
    esc(S.data.root) +
    "</p></div>" +
    textButton("folder", "swap", "切换目录", "neutral right") +
    '</div><div class="card filesgrid"><div><div class="filehead">' +
    I("tree") +
    "文件<small>" +
    S.files.length +
    " 个文件</small></div>" +
    (tree.join("") || '<p class="pad dim">此目录内没有可读取的文件。</p>') +
    '</div><div class="preview"><div class="kicker">' +
    I("book") +
    "原文预览</div><h3>" +
    esc(S.selected || "选择文件") +
    '</h3><p>UTF-8　·　只读</p><div class="pretext">' +
    esc(S.file?.text || S.missing || "") +
    "</div></div></div>" +
    actions(textButton("home", "pen", "使用此目录新建任务", "primary")) +
    "</div>"
  );
}
function layer() {
  const close =
    '<button class="circleBtn" data-act="dismiss" aria-label="关闭">' +
    I("close") +
    "</button>";
  if (S.overlay === "folder") {
    const path = S.candidate || S.data.root;
    return (
      '<div class="modalLayer"><section class="modal" role="dialog" aria-modal="true" aria-label="选择工作目录"><div class="modaltop"><span class="stamp">' +
      I("folder") +
      "</span>" +
      close +
      '</div><h2>选择工作目录</h2><p class="subtitle">AgentOS 将在选定目录内读取文件，并在你确认后写入。</p><div class="folderpick"><span class="tile">' +
      I("folder") +
      "</span><div><b>" +
      esc(basename(path)) +
      "</b><small>" +
      esc(path) +
      "</small></div>" +
      I("check") +
      '</div><div class="modalfoot">' +
      act("pick", "folder", "浏览其他目录…") +
      link("use", "使用此目录", "primary") +
      "</div></section></div>"
    );
  }
  if (!S.overlay) return "";
  const r = S.data.record;
  if (S.overlay === "logs")
    return (
      '<div class="drawerLayer"><section class="drawer" role="dialog" aria-label="执行记录"><header><h2>执行记录</h2>' +
      close +
      '</header><div class="idbox"><b>运行 ID</b><br><span class="mono">' +
      esc(r.run_id) +
      '</span></div><div class="sectionTitle"><h3>' +
      esc(caption(r)) +
      "</h3>" +
      stampOf(r) +
      "</div>" +
      timeline(r) +
      act("copy", "copy", "复制运行 ID") +
      "</section></div>"
    );
  const f = S.reader;
  const row = S.overlay === "source" && !f.changed ? f.line : null;
  return (
    '<div class="drawerLayer"><section class="drawer reader" role="dialog" aria-label="文件预览"><header><h2>' +
    (S.overlay === "source" ? "来源原文" : "结果文件") +
    "</h2>" +
    close +
    '</header><div class="readername"><span class="tile">' +
    I(f.path.endsWith(".csv") ? "table" : "note") +
    "</span><div><b>" +
    esc(basename(f.path)) +
    "</b><small>" +
    esc(basename(f.root) + " / " + f.path) +
    "</small></div></div>" +
    (f.changed
      ? '<p class="subtitle">磁盘文件已变更，当前显示最新内容。' +
        (S.overlay === "source" ? "原引用行号需要重新核对。" : "") +
        "</p>"
      : "") +
    '<div class="filehead">' +
    I("book") +
    "原始文件内容<small>" +
    (row ? "已定位到第 " + row + " 行" : "UTF-8") +
    '</small></div><div class="codebody">' +
    f.text
      .split(/\r\n|\r|\n/)
      .map(
        (s, i) =>
          '<div class="coderow ' +
          (row === i + 1 ? "highlight" : "") +
          '"><em>' +
          (i + 1) +
          "</em><span>" +
          esc(s || " ") +
          "</span></div>",
      )
      .join("") +
    "</div>" +
    act("external", "open", "打开原文件") +
    "</section></div>"
  );
}
function render(alignRun = null) {
  if (!S.data) return;
  const active = document.activeElement,
    focusId = active?.id,
    start = active?.selectionStart,
    end = active?.selectionEnd;
  const top = window.scrollY,
    drawerScroll = document.querySelector(".drawer")?.scrollTop;
  const recentTop = document.querySelector(".recent-scroll")?.scrollTop || 0;
  const expandedExamples = document.querySelector(".more-examples")?.open;
  const oldChat = document.querySelector(".chat-scroll");
  const chatTop = oldChat?.scrollTop || 0;
  const following =
    !oldChat || oldChat.scrollHeight - oldChat.clientHeight - chatTop < 40;
  const isHome = S.page === "home";
  const page =
    S.page === "task" && S.data.record
      ? task(S.data.record)
      : S.page === "files"
        ? filesView()
        : S.page === "history"
          ? historyView()
          : home();
  app.innerHTML =
    '<div class="shell">' +
    sidebar() +
    '<main class="' +
    (isHome ? "home" : "") +
    '">' +
    header(
      {
        task: "工作对话",
        files: "工作目录",
        history: "运行历史",
        home: "新建任务",
      }[S.page],
    ) +
    page +
    "</main></div>" +
    layer();
  if (isHome && expandedExamples)
    document.querySelector(".more-examples").open = true;
  if (focusId) {
    const el = document.getElementById(focusId);
    if (el && !S.overlay) {
      el.focus({ preventScroll: true });
      if (start != null) el.setSelectionRange(start, end);
    }
  }
  if (drawerScroll != null && S.overlay)
    document.querySelector(".drawer")?.scrollTo(0, drawerScroll);
  document.querySelector(".recent-scroll").scrollTop = recentTop;
  const chat = document.querySelector(".chat-scroll");
  if (chat) {
    if (alignRun && alignRun !== S.data.turns.at(-1).run_id)
      chat
        .querySelector('[data-turn="' + CSS.escape(alignRun) + '"]')
        ?.scrollIntoView({ block: "start" });
    else chat.scrollTop = following || alignRun ? chat.scrollHeight : chatTop;
  }
  window.scrollTo(0, top);
}
async function load(id = S.id) {
  const version = ++epoch,
    data = await api().snapshot(id);
  if (version !== epoch) return false;
  signature = JSON.stringify(data);
  S.data = data;
  S.id = id;
  return true;
}
async function navigate(page, id = null, keepDraft = false) {
  const previousConversation = S.data?.record?.conversation_id;
  if (!(await load(id))) return;
  S.page = page;
  S.overlay = "";
  S.reader = null;
  S.showDiff = false;
  S.fullProposal = false;
  if (!keepDraft || previousConversation !== S.data.record?.conversation_id)
    S.draft = "";
  S.query = "";
  S.candidate = null;
  if (page === "files") {
    const version = epoch;
    const names = await api().files();
    if (version !== epoch) return;
    S.files = names;
    S.selected = names.includes(S.selected) ? S.selected : names[0] || "";
    await selectFile(S.selected);
    return;
  }
  render(id);
  if (page === "task") {
    document
      .querySelector(".recent-scroll .on")
      ?.scrollIntoView({ block: "nearest" });
    if (!keepDraft)
      document.querySelector("#prompt").focus({ preventScroll: true });
  } else if (page === "home") {
    document.querySelector(".recent-scroll").scrollTop = 0;
    document.querySelector("#prompt").focus({ preventScroll: true });
  }
  window.scrollTo(0, 0);
}
async function selectFile(name) {
  const token = epoch;
  S.selected = name;
  S.file = null;
  S.missing = "";
  if (name) {
    try {
      const file = await api().read(name, null);
      if (token !== epoch || name !== S.selected) return;
      S.file = file;
    } catch (err) {
      if (token !== epoch) return;
      S.missing = err.message || String(err);
    }
  }
  render();
}
async function reader(name, line = 0, digest = null) {
  const token = epoch,
    r = await api().read(name, S.id);
  if (epoch !== token) return;
  S.reader = { ...r, line, changed: !!digest && digest !== r.sha256 };
  S.overlay = line ? "source" : "output";
  render();
  if (line)
    document
      .querySelector(".coderow.highlight")
      ?.scrollIntoView({ block: "nearest" });
}
async function poll() {
  if (!S.data || S.working || polling) return;
  polling = true;
  try {
    const token = epoch;
    const data = await api().snapshot(S.id);
    if (token !== epoch || S.working) return;
    const sig = JSON.stringify(data);
    if (sig !== signature) {
      S.data = data;
      signature = sig;
      render();
    }
    if (data.error && data.error !== lastError) toast(data.error);
    lastError = data.error;
  } catch (err) {
    if (!lastError) {
      lastError = err.message || String(err);
      toast(lastError);
    }
  } finally {
    polling = false;
  }
}
async function dispatch(b) {
  const d = b.dataset,
    r = S.data.record;
  if (d.window) {
    if (d.window === "close") clearInterval(pollTimer);
    await api().window_action(d.window);
    return;
  }
  if (d.example !== undefined) {
    S.draft = exampleData[Number(d.example)].prompt;
    render();
    document.getElementById("prompt").focus();
    return;
  }
  if (d.run) {
    await navigate("task", d.run, true);
    return;
  }
  if (d.select !== undefined) {
    await selectFile(d.select);
    return;
  }
  if (d.source !== undefined) {
    const c = r.output.citations[Number(d.source)];
    await reader(c.source, c.line, c.sha256);
    return;
  }
  switch (d.go || d.act) {
    case "home":
    case "files":
    case "history":
      await navigate(d.go || d.act);
      break;
    case "send": {
      const v = S.draft.trim();
      if (!v) {
        toast("请输入任务指令");
        document.getElementById("prompt").focus();
        break;
      }
      const parent = S.page === "task" ? S.data.turns.at(-1).run_id : null;
      const id = await api().submit(v, S.data.root, parent);
      await navigate("task", id);
      break;
    }
    case "approve":
      await api().confirm(S.id, d.op, d.digest);
      if (await load()) render();
      break;
    case "cancel":
      await api().cancel(S.id);
      if (await load()) render();
      break;
    case "folder":
      S.candidate = null;
      S.overlay = "folder";
      render();
      break;
    case "pick": {
      const chosen = await api().pick_folder();
      if (chosen) S.candidate = chosen;
      render();
      break;
    }
    case "use":
      await api().use_folder(S.candidate);
      S.selected = "";
      await navigate("files");
      break;
    case "diff":
      S.showDiff = !S.showDiff;
      render();
      break;
    case "proposal":
      S.fullProposal = !S.fullProposal;
      render();
      break;
    case "logs":
      S.overlay = "logs";
      render();
      break;
    case "dismiss":
      S.overlay = "";
      render();
      if (lastFocus)
        document.querySelector(lastFocus)?.focus({ preventScroll: true });
      break;
    case "copy": {
      try {
        await navigator.clipboard.writeText(r.run_id);
      } catch {
        const field = document.createElement("textarea");
        field.value = r.run_id;
        document.body.append(field);
        field.select();
        const ok = document.execCommand("copy");
        field.remove();
        if (!ok) throw Error("复制失败，请在执行记录中选中完整运行 ID");
      }
      toast("已复制完整运行 ID");
      break;
    }
    case "edit": {
      const prompt = r.task_id;
      S.draft = prompt;
      render();
      const el = document.getElementById("prompt");
      el.focus();
      const owner = r.output?.filters?.find((f) => f.column === "负责人")
          ?.values?.[0],
        at = owner ? prompt.indexOf(owner) : -1;
      if (at >= 0) el.setSelectionRange(at, at + owner.length);
      break;
    }
    case "result":
      await reader(r.output.path, 0, r.output.sha256);
      break;
    case "target":
      await reader(r.operation.path);
      break;
    case "external":
      await api().open_file(S.reader.path, S.id);
      break;
  }
}
async function click(b) {
  if (S.working) return;
  S.working = true;
  b.disabled = true;
  if (!S.overlay && b.dataset.act)
    lastFocus = '[data-act="' + b.dataset.act + '"]';
  try {
    await dispatch(b);
  } catch (err) {
    toast(err.message || String(err));
    if (S.data && (await load())) render();
  } finally {
    b.disabled = false;
    S.working = false;
  }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (b) click(b);
});
document.addEventListener("input", (e) => {
  if (e.target.id === "prompt") S.draft = e.target.value;
  if (e.target.id === "search") {
    S.query = e.target.value;
    document.querySelector(".historyList").innerHTML = historyRows();
  }
});
document.addEventListener("keydown", async (e) => {
  if (S.working) return;
  if (e.key === "Escape" && S.overlay) {
    e.preventDefault();
    document.querySelector('[data-act="dismiss"]')?.click();
    return;
  }
  if (S.overlay) return;
  if (e.ctrlKey && e.key === "Enter" && e.target.id === "prompt") {
    e.preventDefault();
    document.querySelector(".send").click();
  }
  if (e.ctrlKey && e.key.toLowerCase() === "n") {
    e.preventDefault();
    document.querySelector(".newtask").click();
  }
  if (e.key === "Enter" && e.target.id === "search") {
    const q = S.query.trim();
    try {
      if (/^[0-9a-f]{32}$/i.test(q)) await navigate("task", q.toLowerCase());
      else document.querySelector(".historyList button")?.click();
    } catch (err) {
      toast(err.message || String(err));
    }
  }
});
async function start() {
  try {
    await navigate("home");
    pollTimer = setInterval(poll, 420);
  } catch (err) {
    app.textContent = "工作台初始化失败：" + (err.message || String(err));
  }
}
window.addEventListener("pywebviewready", start, { once: true });
