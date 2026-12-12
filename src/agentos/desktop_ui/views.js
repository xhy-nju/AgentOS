const S = {
  page: "home",
  overlay: "",
  id: null,
  data: null,
  draft: "",
  query: "",
  selected: "",
  files: [],
  board: [],
  exampleGroup: "notes",
  collapsedFolders: new Set(),
  file: null,
  reader: null,
  candidate: null,
  showDiff: false,
  fullProposal: false,
  working: false,
  missing: "",
};
const A = {
  model: "模型决策",
  list_files: "列出工作目录",
  read_file: "读取文件",
  edit_note: "修改笔记",
  write_note: "创建或追加笔记",
  search_workspace: "搜索工作目录",
  aggregate_csv: "统计表格",
  export_csv: "导出表格",
  show_note_lines: "查询原文",
  filter_csv: "筛选表格",
  finish_readonly: "交付只读结果",
  write_summary: "生成清单",
  list_tasks: "查询任务板",
  update_tasks: "更新待办",
  organize_files: "分类归档",
  pack_zip: "打包文件",
  list_zip: "查看压缩包",
  extract_zip: "提取压缩包成员",
  export_calendar: "导出日历",
  draft_email: "起草邮件",
  error: "执行异常",
  explain_failure: "说明原因",
  approved: "用户确认写入",
  reply_to_user: "回复消息",
  verified: "写入并重新读盘",
};
const titles = {
  queued: ["排队中", ""],
  running: ["执行中", "live"],
  completed: ["已完成", "ok"],
  cancelled: ["已取消", ""],
  needs_approval: ["等待确认", "wait"],
  needs_review: ["需要核查", "wait"],
  denied: ["已拒绝", "err"],
  failed: ["执行失败", "err"],
  stopped: ["已停止", ""],
  paused: ["已暂停", ""],
};
const stateOf = (r) =>
  ["needs_approval", "needs_review", "denied"].includes(r.stop_reason)
    ? r.stop_reason
    : r.status;
const stampOf = (r) => badge(...(titles[stateOf(r)] || [r.status]));
const folderLabel = () => esc(S.data.folder);
const basename = (p) =>
  String(p || "")
    .split(/[\\/]/)
    .pop();
const stem = (p) => basename(p).replace(/\.[^.]+$/, "");
const dateOf = (t) => new Date(t * 1000);
const timeOf = (t, seconds = false) =>
  t
    ? dateOf(t).toLocaleTimeString("zh-CN", {
        hour: "2-digit",
        minute: "2-digit",
        ...(seconds ? { second: "2-digit" } : {}),
        hour12: false,
      })
    : "";
const dayOf = (t) =>
  dateOf(t).toLocaleDateString("zh-CN", { month: "long", day: "numeric" });
const act = (name, icon, label, cls = "neutral", extra = "") =>
  '<button class="' +
  cls +
  '" data-act="' +
  name +
  '" ' +
  extra +
  ">" +
  I(icon) +
  esc(label) +
  "</button>";
const excerpt = (s, n = 22) => (s.length > n ? s.slice(0, n) + "…" : s);
function caption(r) {
  const match = exampleData.find((e) => e.prompt === r.task_id);
  if (match) return match.title;
  const file = r.output?.path || r.operation?.path;
  if (file && r.operation?.action === "write_summary")
    return "汇总" + stem(file);
  if (file && r.operation?.action === "edit_note") return "更新" + stem(file);
  return excerpt(r.task_id, 22);
}
function maximizeControl(maximized) {
  return maximized ? ["maximize", "restore", "还原"] : ["maximize", "square", "最大化"];
}
function header(crumb) {
  return (
    '<header class="topbar"><div class="crumb pywebview-drag-region">' +
    I("stack") +
    '<span>文件工作台</span><span class="sep">/</span><strong>' +
    crumb +
    '</strong></div><i class="fill pywebview-drag-region"></i>' +
    (S.data.trial
      ? link("files", I("folder") + folderLabel(), "workspace")
      : link("folder", I("folder") + folderLabel() + I("down"), "workspace")) +
    '<div class="win">' +
    [
      ["minimize", "minus", "最小化"],
      maximizeControl(S.data.maximized),
      ["close", "close", "关闭窗口"],
    ]
      .map(
        ([a, i, t]) =>
          '<button data-window="' +
          a +
          '" aria-label="' +
          t +
          '" title="' +
          t +
          '">' +
          I(i) +
          "</button>",
      )
      .join("") +
    "</div></header>"
  );
}
function sidebar() {
  const nav = [
    ["home", "home", "工作台"],
    ["files", "folder", "工作目录"],
    ["board", "checkBox", "任务板"],
    ["history", "history", "运行历史"],
  ]
    .map(([p, i, t]) =>
      link(p, I(i) + t, "navItem " + (S.page === p ? "on" : "")),
    )
    .join("");
  const rows = S.data.recent
    .map(
      (r) =>
        '<button data-run="' +
        esc(r.run_id) +
        '" class="' +
        (S.data.record?.conversation_id === r.conversation_id ? "on" : "") +
        '" title="' +
        esc(
          r.task_id + " · " + dayOf(r.updated_at) + " " + timeOf(r.updated_at),
        ) +
        '">' +
        I(exampleData.find((e) => e.prompt === r.task_id)?.icon || "note") +
        '<span class="cut">' +
        esc(caption(r)) +
        "</span><time>" +
        (new Date().toDateString() === dateOf(r.updated_at).toDateString()
          ? timeOf(r.updated_at)
          : dayOf(r.updated_at)) +
        "</time></button>",
    )
    .join("");
  const model = S.data.model;
  return (
    '<aside><div class="brand pywebview-drag-region">' +
    mark() +
    "<span>AgentOS</span></div>" +
    link(
      "home",
      I("plus") + '新建任务<span class="shortcut">Ctrl N</span>',
      "newtask",
    ) +
    '<nav class="nav">' +
    nav +
    '</nav><div class="recent"><div class="sidecaption">最近任务</div><div class="recent-scroll" aria-label="最近工作对话" tabindex="0">' +
    (rows || '<p class="side-empty">提交的任务会保存在这里。</p>') +
    '</div></div><div class="sidebottom"><div class="modelbox"><span class="mark">' +
    I("model") +
    "</span><div><b>" +
    esc(model.name === "deepseek-flash" ? "DeepSeek Flash" : model.name) +
    '</b><small><i class="dot ' +
    (model.configured ? "green" : "") +
    '"></i>' +
    (S.data.trial ? "预设步骤，无需密钥" : model.configured ? "已配置模型" : "尚未配置模型") +
    "</small></div></div></div></aside>"
  );
}
function composer(compact = false) {
  const tail = compact ? S.data.turns.at(-1) : null;
  const busy = tail && ["queued", "running", "paused"].includes(tail.status);
  const wrongFolder = compact && S.data.record.root !== S.data.root;
  const trialPrompt = S.data.trial && !busy && !wrongFolder
    ? (compact && S.data.record.output?.kind === "stats" ? "导出明细" : "统计报名")
    : "";
  const hint = wrongFolder
    ? "切换回此对话的工作目录后可继续"
    : busy
      ? tail.status === "paused"
        ? "处理本轮审批或核查后可继续发送"
        : "本轮结束后可继续发送"
      : "Ctrl + Enter";
  return (
    '<div class="composer"><textarea id="prompt" maxlength="4000" aria-label="任务指令" placeholder="' +
    (compact ? "继续这段对话…" : "描述你想交给 AgentOS 的任务…") +
    '">' +
    esc(S.draft) +
    '</textarea><div class="composeFoot">' +
    (compact
      ? '<span class="chat-folder">' +
        I("folder") +
        esc(basename(S.data.record.root)) +
        "</span>"
      : textButton("files", "folder", folderLabel(), "quiet")) +
    '<i class="fill"></i>' +
    (trialPrompt ? `<button class="neutral" data-trial="${trialPrompt}">填入“${trialPrompt}”</button>` : "") +
    '<span class="key">' +
    hint +
    '</span><button data-act="send" class="primary send" ' +
    (busy || wrongFolder ? "disabled" : "") +
    ">发送" +
    I("up") +
    '</button></div></div><p class="scope">' +
    I("shield") +
    (S.data.trial
      ? "只支持这两条演示指令。操作仅限本次报名样例，写入前由你确认。</p>"
      : "模型会读取所选文件，写入前由你确认。</p>")
  );
}
function pageHead(title, sub = "", r = null, type = "") {
  return (
    '<div class="pageHeader"><div>' +
    (type
      ? '<div class="kicker">' +
        I(type === "CSV 表格" ? "table" : "note") +
        type +
        "</div>"
      : "") +
    "<h1>" +
    esc(title) +
    "</h1><p>" +
    esc(sub) +
    "</p></div>" +
    (r ? stampOf(r) : "") +
    "</div>"
  );
}
function diffBody(diff, compact = false) {
  const lines = (diff || "").split("\n");
  if (!compact && lines.length > 180)
    return '<pre class="diffbody pretext">' + esc(diff) + "</pre>";
  const shortened = compact && lines.length > 60;
  let old = 1,
    next = 1,
    inHunk = false;
  const rows = [];
  for (const line of shortened ? lines.slice(0, 60) : lines) {
    const h = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)/);
    if (h) {
      old = +h[1];
      next = +h[2];
      inHunk = true;
      continue;
    }
    if (!inHunk) continue;
    const v = line.slice(1);
    if (line.startsWith("+"))
      rows.push({ change: true, html: diffLine(next++, "+", v, "add") });
    else if (line.startsWith("-"))
      rows.push({ change: true, html: diffLine(old++, "−", v, "drop") });
    else if (line.startsWith(" ")) {
      if (v.trim() || !compact)
        rows.push({ change: false, html: diffLine(next, "", v) });
      old++;
      next++;
    }
  }
  return (
    '<div class="diffbody">' +
    rows
      .filter(
        (r, i) =>
          !compact || r.change || rows[i + 1]?.change || rows[i - 1]?.change,
      )
      .map((r) => r.html)
      .join("") +
    (shortened
      ? '<p class="dim">差异较长，可切换到完整差异查看全部内容。</p>'
      : "") +
    "</div>"
  );
}
function notePreview(text, excerptOnly = false) {
  const lines = text.split(/\r?\n/);
  const items = lines
    .map((s, i) => {
      const extract = excerptOnly && s.match(/^第 (\d+) 行　(.*)$/);
      const row = extract ? extract[2] : s;
      const check = row.match(/^\s*[-*] \[([ xX])\]\s*(.*)$/);
      if (!row.trim() || (!excerptOnly && !check)) return "";
      return (
        '<div class="checkline">' +
        I(
          check ? (check[1] === " " ? "square" : "checkBox") : "note",
          check && check[1] !== " " ? "done" : "",
        ) +
        esc(check ? check[2] : row) +
        "<small>第 " +
        (extract ? extract[1] : i + 1) +
        " 行</small></div>"
      );
    })
    .join("");
  // Preserve headings and prose for non-checklist documents (including mixed-content notes).
  const plain = lines.filter(
    (s) => s.trim() && !/^\s*(?:#|[-*] \[[ xX]\])/.test(s),
  );
  if (!excerptOnly && (!items || plain.length))
    return '<div class="lines pretext">' + esc(text) + "</div>";
  return '<div class="lines">' + (items || "没有符合条件的行") + "</div>";
}
function approvalCard(p) {
  if (p.preview !== undefined) {
    const confirm = act("approve", "check", "确认" + p.title, "primary",
      'data-op="' + esc(p.op_id) + '" data-digest="' + esc(p.digest) + '"');
    const hint = p.action === "draft_email" ? "仅保存到工作目录，发送由你决定。" :
      p.action === "export_calendar" ? "在日历客户端导入后使用提醒。" : "请核对以下变更。";
    return head("shield", esc(p.title), hint, "wait") +
      fileBox(esc(p.path), "待确认", '<div class="lines pretext">' + esc(p.preview) + "</div>") +
      actions(confirm + link("cancel", "取消任务", "neutral"));
  }
  const create = p.original === null;
  const summary = p.action === "write_summary";
  const numNew = p.after
    .split(/\r?\n/)
    .filter((s) => s.startsWith("- [ ]")).length;
  const concise = summary && p.citations?.length && !S.fullProposal;
  const body = concise
    ? '<div class="diffbody">' +
      diffLine(1, "+", p.after.split("\n")[0], "add") +
      p.citations
        .map((c, i) =>
          diffLine(
            i + 3,
            "+",
            "- [ ] " + c.text + " ［" + c.source + " · L" + c.line + "］",
            "add",
          ),
        )
        .join("") +
      "</div>"
    : diffBody(p.diff, !S.fullProposal);
  const display = {
    export_csv: [
      "确认导出表格",
      p.metadata
        ? "从 " +
          esc(p.metadata.source) +
          " 的 " +
          p.metadata.total +
          " 条记录中导出 " +
          p.metadata.count +
          " 条，保留原列和所选顺序。"
        : "",
      "新 CSV",
    ],
    write_note: create
      ? ["确认创建笔记", "请核对新文件名和正文。", "新建文件"]
      : ["确认追加笔记", "以下文字将追加到现有笔记末尾。", "追加正文"],
    write_summary: [
      "确认创建这份清单",
      "将新增 1 个 Markdown 文件。请先核对行动项和来源。",
      "新建文件 · " + numNew + " 项行动",
    ],
    edit_note: [
      "确认这处笔记修改",
      "AgentOS 将替换 1 行。请核对差异，再决定是否写入。",
      "修改预览 · +1 / −1",
    ],
  }[p.action];
  const label = display[2] + " · " + (S.fullProposal ? "收起原文" : "完整差异");
  return (
    head("shield", display[0], display[1], "wait") +
    fileBox(
      esc(p.path),
      '<button class="diff-toggle" data-act="proposal">' + label + "</button>",
      body,
    ) +
    actions(
      act(
        "approve",
        "check",
        create ? "确认创建" : "确认写入",
        "primary",
        'data-op="' + esc(p.op_id) + '" data-digest="' + esc(p.digest) + '"',
      ) + link("cancel", "取消任务", "neutral"),
      "审批前磁盘文件保持原样",
    )
  );
}
function outputCard(out) {
  if (["tasks", "zip_list", "workspace_action"].includes(out.kind)) {
    const board = out.kind === "tasks" || out.action === "update_tasks";
    const button = board ? textButton("board", "checkBox", "打开任务板") :
      out.folder ? textButton("files", "folder", "查看工作目录") : act("result", "book", "预览文件");
    const capped = out.kind === "tasks" && out.count > out.items.length;
    return head(board ? "checkBox" : "folder", esc(out.title), esc(out.path || "任务板"), "ok") +
      '<div class="lines pretext">' + esc(out.preview || "没有符合条件的记录。") + '</div>' +
      actions(button, capped ? "对话中显示前 100 项" : "");
  }
  if (out.kind === "message")
    return '<div class="chat-answer">' + esc(out.text) + "</div>";
  if (out.kind === "search") {
    const coverage = [
      "范围 " + esc(out.folder),
      "已读 " + out.scanned + " 个文件",
    ];
    if (out.skipped) coverage.push(out.skipped + " 个文件无法读取");
    if (out.capped) coverage.push("已达 200 个候选文件上限");
    if (out.count > out.citations.length)
      coverage.push("显示前 " + out.citations.length + " 行");
    const hits = out.citations
      .map(
        (hit, i) =>
          '<div class="source"><span>' +
          esc(hit.text) +
          '</span><button class="ref" data-source="' +
          i +
          '">' +
          I("link") +
          esc(hit.source) +
          " · L" +
          hit.line +
          "</button></div>",
      )
      .join("");
    return (
      head(
        "search",
        "“" + esc(out.query) + "”匹配 " + out.count + " 行",
        coverage.join(" · "),
        "ok",
      ) +
      (hits
        ? '<div class="sourceList">' + hits + "</div>"
        : '<p class="dim">已读取的文件内没有匹配行。</p>')
    );
  }
  const name = esc(out.path),
    open = (txt, cls) => act("result", "open", txt, cls);
  if (out.kind === "stats") {
    const rows = out.groups
      .map(
        (g) =>
          "<tr><td>" +
          esc(g.label || "（空值）") +
          "</td><td>" +
          g.rows +
          "</td>" +
          (out.sum_column ? "<td>" + esc(g.sum) + "</td>" : "") +
          "</tr>",
      )
      .join("");
    const table =
      '<div class="tablewrap"><table><thead><tr><th>' +
      esc(out.group_by || "分组") +
      "</th><th>条数</th>" +
      (out.sum_column ? "<th>" + esc(out.sum_column) + "合计</th>" : "") +
      "</tr></thead><tbody>" +
      rows +
      "</tbody></table></div>";
    const filters = out.filters.map(
      (f) => esc(f.column) + " = " + esc(f.values.join(" / ")),
    );
    return (
      head(
        "table",
        "统计了 " + out.matched + " 条记录",
        ["源表共 " + out.total + " 条", ...filters].join(" · "),
        "ok",
      ) +
      fileBox(
        name,
        out.count +
          " 组" +
          (out.count > out.groups.length ? " · 显示前 100 组" : ""),
        table,
        "table",
      ) +
      actions(open("打开源表格", "neutral"))
    );
  }
  if (out.action === "write_note" || out.action === "export_csv") {
    const exported = out.action === "export_csv";
    const title = exported
      ? "已导出 " + out.metadata.count + " 条记录"
      : out.metadata.mode === "create"
        ? "笔记已创建"
        : "正文已追加";
    return (
      head(
        exported ? "table" : "note",
        title,
        "已重新读取磁盘文件，内容与审批方案一致。",
        "ok",
      ) +
      fileBox(
        name,
        exported ? "来源 · " + esc(out.metadata.source) : "笔记正文",
        '<div class="lines pretext">' + esc(out.preview) + "</div>",
      ) +
      actions(
        open("打开结果文件", "primary") +
          act("diff", "list", S.showDiff ? "收起差异" : "查看差异"),
      ) +
      (S.showDiff ? fileBox(name, "审批时的差异", diffBody(out.diff)) : "")
    );
  }
  if (out.kind === "table") {
    const desc =
      (Number.isInteger(out.total)
        ? "已从原表的 " + out.total + " 条记录中筛选"
        : "筛选已完成") +
      (out.sort_by
        ? "，按" +
          esc(out.sort_by) +
          (out.descending ? "降序" : "升序") +
          "排列。"
        : "。");
    const filters =
      out.filters
        .map(
          (x) =>
            '<span class="chip">' +
            I("filter") +
            esc(x.column) +
            " = " +
            esc(x.values.join(" / ")) +
            "</span>",
        )
        .join("") +
      (out.sort_by
        ? '<span class="chip">' +
          I("sort") +
          esc(out.sort_by) +
          (out.descending ? " ↓" : " ↑") +
          "</span>"
        : "");
    const cols = out.columns;
    const table =
      '<div class="tablewrap"><table><thead><tr>' +
      cols
        .map(
          (c) =>
            "<th>" +
            esc(c) +
            (c === out.sort_by ? (out.descending ? " ↓" : " ↑") : "") +
            "</th>",
        )
        .join("") +
      "</tr></thead><tbody>" +
      out.rows
        .map(
          (row) =>
            "<tr>" +
            cols
              .map(
                (c, i) =>
                  "<td" +
                  (c === out.sort_by ? ' class="mono"' : "") +
                  ">" +
                  (i === 0
                    ? "<b>" + esc(row[c]) + "</b>"
                    : c === "状态"
                      ? '<span class="cellStatus ' +
                        (row[c] === "待开始" ? "idle" : "") +
                        '"><i class="dot"></i>' +
                        esc(row[c]) +
                        "</span>"
                      : esc(row[c])) +
                  "</td>",
              )
              .join("") +
            "</tr>",
        )
        .join("") +
      "</tbody></table></div>";
    return (
      head("table", "找到 " + out.count + " 条匹配事项", desc, "ok") +
      '<div class="filters">' +
      filters +
      "</div>" +
      fileBox(
        name,
        "只读 · " +
          out.count +
          (out.total != null ? " / " + out.total : "") +
          " 行" +
          (out.rows.length < out.count
            ? " · 显示前 " + out.rows.length + " 行"
            : ""),
        table,
        "table",
      ) +
      actions(
        open("打开源表格", "neutral") +
          act(
            "edit",
            "pen",
            out.filters.some((f) => f.column === "负责人")
              ? "更换负责人"
              : "修改筛选条件",
            "quiet",
          ),
      )
    );
  }
  if (out.kind === "excerpt")
    return (
      head(
        "book",
        "找到 " + out.count + " 条匹配的原文",
        "按原文行号摘录，查询完成后文件保持原样。",
        "ok",
      ) +
      fileBox(name, "只读 · 原文摘录", notePreview(out.preview, true)) +
      actions(open("打开原笔记", "neutral"))
    );
  if (out.citations?.length) {
    const lines = out.citations
      .map(
        (c, i) =>
          '<div class="source">' +
          I("square") +
          "<span>" +
          esc(c.text) +
          '</span><button class="ref" data-source="' +
          i +
          '">' +
          I("link") +
          esc(basename(c.source)) +
          " · L" +
          Number(c.line) +
          "</button></div>",
      )
      .join("");
    return (
      head(
        "check",
        esc(stem(out.path)) + "清单已生成",
        "从 " +
          new Set(out.citations.map((c) => c.source)).size +
          " 份纪要中整理出 " +
          out.citations.length +
          " 项行动，已写入工作目录。",
        "ok",
      ) +
      fileBox(
        name,
        out.citations.length + " 项行动 · 原文可追溯",
        '<div class="sourceList">' + lines + "</div>",
      ) +
      actions(
        open("打开结果文件", "primary"),
        "输出位置　" + esc(basename(S.data.record.root)) + " / " + name,
      )
    );
  }
  return (
    head(
      "check",
      "修改已写入",
      "已重新读取磁盘文件，写入内容与审批方案一致。",
      "ok",
    ) +
    fileBox(name, "文件内容预览", notePreview(out.preview)) +
    actions(
      open("打开结果文件", "primary") +
        act("diff", "list", S.showDiff ? "收起差异" : "查看差异"),
    ) +
    (S.showDiff ? fileBox(name, "审批时的差异", diffBody(out.diff)) : "")
  );
}
function timeline(r, short = false) {
  const events = [
    [
      "done",
      "已接收指令",
      "已生成运行 ID，任务已保存。",
      timeOf(r.queued_at, true),
    ],
  ];
  if (r.claimed_at)
    events.push([
      "done",
      "已领取任务",
      "工作进程已领取这次运行。",
      timeOf(r.claimed_at, true),
    ]);
  for (const e of r.events)
    events.push([
      "done",
      esc(A[e.action] || e.action),
      esc(e.detail || e.action),
      esc(e.at),
    ]);
  if (r.status === "queued")
    events.push([
      "active",
      "等待可用工作进程",
      r.queue_position
        ? "前方还有 " + (r.queue_position - 1) + " 个任务。"
        : "等待调度。",
      "排队中",
    ]);
  else if (r.status === "running")
    events.push([
      "active",
      r.cancel_requested_at ? "正在取消" : "执行中",
      "等待工作进程返回下一项结果。",
      "",
    ]);
  else
    events.push([
      r.status === "completed" ? "done" : "active",
      esc((titles[stateOf(r)] || [r.status])[0]),
      esc(r.stop_reason || ""),
      timeOf(r.finished_at, true),
    ]);
  return toolsTimeline(short ? events.slice(-3) : events);
}
function terminal(r) {
  const reason = r.stop_reason,
    op = r.operation;
  const prior = r.proposal || op;
  const step = r.events.filter((e) => e.action !== "model").at(-1);
  const detail =
    r.result?.detail ||
    r.events.filter((e) => e.action === "error").at(-1)?.detail ||
    reason ||
    "";
  const isBudget = [
    "step_budget",
    "tool_budget",
    "time_budget",
    "token_budget",
  ].includes(reason);
  let data;
  if (r.status === "cancelled")
    data = [
      "cancel",
      "任务已取消",
      op?.state === "pending"
        ? "本次在审批前取消，未执行本次文件写入。"
        : "运行已停止，可在执行记录中核对已执行的步骤。",
      "mute",
      "取消位置",
      op?.state === "pending" ? "等待用户确认" : "任务队列",
      "目标文件",
      prior?.path || "未记录",
      "edit",
      "重新编辑指令",
    ];
  else if (reason === "needs_review")
    data = [
      "scan",
      "需要人工核查",
      "写入结果暂时无法验证。请先打开目标文件，核对当前内容。",
      "wait",
      "待核查环节",
      detail,
      "目标文件",
      prior?.path || "见执行记录",
      prior?.action === "update_tasks" ? "board" :
        prior && !["organize_files", "extract_zip"].includes(prior.action) ? "target" : "files",
      "查看目标",
    ];
  else if (reason === "denied")
    data = [
      "lock",
      "工具访问已被拒绝",
      detail,
      "err",
      "停止原因",
      reason,
      "权限范围",
      "当前工作目录内的已注册工具",
      "files",
      "查看允许使用的文件",
    ];
  else if (isBudget)
    data = [
      "clock",
      {
        step_budget: "已达到模型决策上限",
        tool_budget: "已达到工具调用上限",
        time_budget: "已达到时间上限",
        token_budget: "已达到 token 上限",
      }[reason],
      "本次运行已停止。可缩小任务范围后重新提交。",
      "mute",
      "停止原因",
      reason,
      "已用预算",
      String(r.result?.stats?.model_calls ?? 0) +
        " 次模型决策 / " +
        String(r.result?.stats?.tool_calls ?? 0) +
        " 次工具调用",
      "edit",
      "调整指令",
    ];
  else
    data = [
      "warning",
      op ? "写入已停止" : "任务已停止",
      reason === "model_error"
        ? r.events.filter((e) => e.action === "error").at(-1)?.detail || detail
        : detail,
      "err",
      "出错步骤",
      step ? A[step.action] || step.action : reason,
      "目标文件",
      prior?.path || "见执行记录",
      "files",
      "查看工作目录",
    ];
  const [icon, title, desc, tone, l1, v1, l2, v2, to, btn] = data;
  return (
    head(icon, title, esc(desc), tone) +
    '<dl class="detailkv"><dt>' +
    l1 +
    "</dt><dd>" +
    esc(v1) +
    "</dd><dt>" +
    l2 +
    "</dt><dd>" +
    esc(v2) +
    "</dd></dl>" +
    actions(
      act(to, to === "edit" ? "pen" : "folder", btn, "primary") +
        (r.status === "paused" ? act("cancel", "cancel", "结束本轮") : "") +
        act("logs", "log", "查看执行记录"),
    )
  );
}
function currentResponse(r) {
  const state = stateOf(r);
  let card;
  if (r.proposal) card = approvalCard(r.proposal);
  else if (state === "completed" && r.output) card = outputCard(r.output);
  else if (["queued", "running"].includes(state))
    card =
      head(
        state === "queued" ? "clock" : "model",
        state === "queued" ? "任务已进入队列" : "正在处理你的指令",
        state === "queued"
          ? "工作进程空闲后，会自动开始处理。"
          : "工具进度来自当前任务的执行记录。",
      ) +
      timeline(r, true) +
      actions(act("cancel", "cancel", "取消任务"));
  else card = terminal(r);
  return (
    '<section class="' +
    (r.output?.kind === "message" ? "plain-response" : "card pad") +
    '">' +
    card +
    '</section><div class="metaStrip">' +
    act("logs", "log", "执行记录", "quiet") +
    '<button class="quiet" data-act="copy"><span class="mono">Run ' +
    esc(r.run_id.slice(0, 8)) +
    "</span>" +
    I("copy") +
    "</button></div>"
  );
}

function task(r) {
  const turns = S.data.turns;
  const messages = turns
    .map((turn) => {
      const selected = turn.run_id === r.run_id;
      const summary =
        turn.status === "completed" && turn.reply
          ? turn.reply
          : (titles[stateOf(turn)] || [turn.status])[0];
      const response = selected
        ? currentResponse(r)
        : '<div class="chat-answer past-answer">' +
          esc(summary) +
          '</div><button class="quiet past-detail" data-run="' +
          esc(turn.run_id) +
          '">查看本轮详情 ' +
          I("chev") +
          "</button>";
      return (
        '<article class="chat-turn" data-turn="' +
        esc(turn.run_id) +
        '"><div class="ask"><span>' +
        esc(turn.task_id) +
        '</span></div><div class="speaker">' +
        mark() +
        "<b>AgentOS</b><time>" +
        timeOf(turn.queued_at) +
        "</time></div>" +
        response +
        "</article>"
      );
    })
    .join("");
  return (
    '<div class="conversation"><div class="chat-heading"><div class="inner"><h1 title="' +
    esc(turns[0].task_id) +
    '">' +
    esc(caption(turns[0])) +
    "</h1><span>" +
    turns.length +
    ' 轮对话</span></div></div><div class="chat-scroll" aria-label="工作对话消息"><div class="inner transcript">' +
    messages +
    '</div></div><div class="taskDock"><div class="inner">' +
    composer(true) +
    "</div></div></div>"
  );
}
