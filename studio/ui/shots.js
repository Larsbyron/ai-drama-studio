// Studio"准备画面 → 写视频提示词 → 生成视频"（单个镜头 + 整集批量）的前端。
// 只调用 app.js 里已有的全局函数（h / api / render / openViewer / chatTag …），不拼接 HTML。
"use strict";

const shotTarget = (id) => `segments/${id}`;
const shotApi = () => `/api/projects/${encodeURIComponent(state.slug)}`;

function shotById(p, id) {
  for (const list of Object.values(p?.storyboard || {})) {
    const found = (list || []).find((s) => s.id === id);
    if (found) return found;
  }
  return null;
}

const framePath = (segId, name) => `segments/${segId}/画面/${name}`;
const frameLabel = (name) => name.replace(/\.[^.]+$/, "");

// ---------- 一条消息里的方案（新的数组格式 + 旧的单方案格式） ----------
function messagePlans(m) {
  if (Array.isArray(m?.plans)) {
    return m.plans.map((plan, i) => ({
      plan, planIndex: i, status: (m.plan_statuses || [])[i] || "pending",
    }));
  }
  if (m?.plan) return [{ plan: m.plan, planIndex: 0, status: m.plan_status }];
  return [];
}

// ---------- 镜头聊天 ----------
function shotChatDisplay(seg) {
  if (!seg) return null;
  return chatDisplay({ path: shotTarget(seg.id), chat_status: seg.chat_status });
}

function openShotChat(seg, shot) {
  const id = seg?.id || shot?.id;
  if (!id) return;
  const existing = (state.project?.segments || []).find((s) => s.id === id);
  const actualSeg = seg || existing || { id, title: shot?.title || "", frames: [], chat_status: null };
  const actualShot = shot || shotById(state.project, id);
  const item = {
    path: shotTarget(id), label: id, kind: "shot", seg: actualSeg, shot: actualShot,
    chat_status: actualSeg.chat_status,
  };
  openViewer([item], 0, `${id} ${(actualShot && actualShot.title) || actualSeg.title || ""}`.trim());
}

async function sendShotMessage(seg, shot, action) {
  const id = seg?.id || shot?.id;
  if (!id) return;
  const what = action === "prepare" ? "准备画面" : "写视频提示词";
  try {
    await api(`${shotApi()}/shot`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ segment: id, action }),
    });
    state.dirty = true;
    openShotChat(seg, shot);
  } catch (err) {
    uiAlert(`${what}没有发出去：${err.message}`);
  }
}

// 每个镜头（有视频的和占位卡都算）的一排按钮；后期做的不显示
function shotActionsRow(seg, shot) {
  const id = seg?.id || shot?.id;
  if (!id || shot?.post) return null;
  const display = shotChatDisplay(seg);
  const open = () => openShotChat(seg, shot);
  const prepare = h("button", {
    class: "btn small", text: "准备画面",
    title: "让 Claude 判断这个镜头怎么做，需要的话给出首帧/尾帧方案（你确认才花钱）",
    onclick: () => sendShotMessage(seg, shot, "prepare"),
  });
  const video = h("button", {
    class: "btn small", text: "写视频提示词",
    title: "按你选定的参考图和首帧/尾帧，让 Claude 按八栏写视频方案",
    onclick: () => askWriteVideo(seg, shot),
  });
  const chat = h("button", {
    class: `btn small chat-btn${display ? " has-status" : ""}`,
    title: `和 AI 聊这个镜头${display ? ` · ${display.text}` : ""}${seg?.chat_status?.count ? ` · 聊天记录 ${seg.chat_status.count} 条` : ""}`,
    onclick: open,
  }, [document.createTextNode("镜头聊天"), display ? chatTag(display) : null]);
  return h("div", { class: "shot-actions" }, [prepare, video, chat]);
}

// 镜头标题行 / 占位卡上的已选定首尾帧缩略图
function selectedFrameThumbs(seg) {
  if (!seg) return null;
  const items = [];
  if (seg.first_frame) items.push(["首帧", seg.first_frame]);
  if (seg.last_frame) items.push(["尾帧", seg.last_frame]);
  if (!items.length) return null;
  return h("span", { class: "frame-selected" }, items.map(([label, name]) => h("button", {
    class: "frame-selected-item", title: `${label} ${name}（点开看大图）`,
    onclick: () => openLightbox(framePath(seg.id, name)),
  }, [
    h("img", { src: mediaUrl(framePath(seg.id, name)), alt: name }),
    h("span", { class: "frame-selected-label", text: label }),
  ])));
}

// ---------- 每个镜头里的"画面"一排 ----------
const FRAME_REROLL_PREFIX = "请按我改好的提示词重做这张画面（还是给这个镜头准备的画面）。给一个图片方案，"
  + "out 换一个新文件名，提示词按 docs/创作方法.md 7.2 的七栏写；画面里不要出现任何文字。\n\n";

function framePromptDetails(frame, item) {
  const gen = frame.gen;
  const body = h("div", { class: "gen-body" });
  if (!gen) {
    body.append(h("p", { class: "gen-empty", text: "没有找到这张图的生成记录" }));
    return h("details", { class: "gen-details" }, [h("summary", { text: "提示词 ▾" }), body]);
  }
  const promptText = gen.prompt || "";

  function showView() {
    body.replaceChildren(genMetaRows(gen), h("div", { class: "gen-view" }, [
      h("pre", { class: "gen-prompt", text: promptText }),
      h("button", { class: "btn small", text: "改这段提示词", onclick: showEdit }),
    ]));
  }

  function showEdit() {
    const ta = h("textarea", { class: "gen-edit", maxlength: "5000", "aria-label": "改这张画面的提示词" });
    ta.value = promptText;
    const msg = h("span", { class: "hint" });
    const reroll = h("button", { class: "btn primary small", text: "用改好的提示词重做（先让 AI 检查）" });
    reroll.addEventListener("click", () => {
      const text = ta.value.trim();
      if (text === promptText.trim()) {
        msg.textContent = "提示词没有改动";
        msg.style.color = "var(--red)";
        return;
      }
      showView();
      // 不直接花钱：打开这张画面的聊天，自动把改好的提示词发过去，之后走"出方案 → 你确认"
      openViewer([item], 0, `${item.label} 画面`, { message: `${FRAME_REROLL_PREFIX}${text}`, model: "claude" });
    });
    body.replaceChildren(genMetaRows(gen), h("div", { class: "gen-edit-box" }, [
      ta,
      h("div", { class: "form-row" }, [reroll, h("button", { class: "btn small", text: "取消", onclick: showView })]),
      msg,
    ]));
    ta.focus();
  }

  showView();
  return h("details", { class: "gen-details" }, [h("summary", { text: "提示词 ▾" }), body]);
}

async function chooseFrame(seg, role, name) {
  const current = role === "first" ? seg.first_frame : seg.last_frame;
  const file = current === name ? null : name;
  try {
    const saved = await api(`${shotApi()}/frame`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ segment: seg.id, role, file }),
    });
    seg.first_frame = saved.first_frame || null;
    seg.last_frame = saved.last_frame || null;
    // 首尾帧一改，视频方案是否过期、首帧提示都要跟着变：马上重新拉项目数据，不用等轮询
    await refreshProjectData();
    syncViewerSegments();
    if (!$("#viewer").hidden) renderViewer();
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
  } catch (err) {
    uiAlert(`没有保存成功：${err.message}`);
  }
}

function renderFrameCard(seg, frame) {
  const isFirst = seg.first_frame === frame.name;
  const isLast = seg.last_frame === frame.name;
  const picked = refSelected(seg, frame.path);
  const item = { path: frame.path, label: frameLabel(frame.name), kind: "image", chat_status: frame.chat_status };
  const display = chatDisplay(item);
  const open = (index) => openViewer([item], 0, `${seg.id} 画面`);
  return h("article", { class: `frame-card${isFirst ? " is-first" : ""}${isLast ? " is-last" : ""}${picked ? " is-ref" : ""}` }, [
    h("div", { class: "frame-label" }, [
      h("span", { class: "name", text: frameLabel(frame.name), title: frame.name }),
      isFirst ? h("span", { class: "frame-badge first", text: "首帧" }) : null,
      isLast ? h("span", { class: "frame-badge last", text: "尾帧" }) : null,
    ]),
    h("button", { class: "frame-thumb", title: "放大看", onclick: () => openLightbox(frame.path) }, [
      h("img", { src: mediaUrl(frame.path), alt: frame.name, loading: "lazy" }),
      shotRefOrderBadge(seg, frame.path),
    ]),
    shotRefSelectButton(seg, frame.path),
    h("div", { class: "frame-actions" }, [
      h("button", { class: `btn small ${isFirst ? "chosen" : ""}`, text: isFirst ? "✓ 首帧" : "选为首帧",
        title: isFirst ? "再点一次取消" : "视频从这张图开始", onclick: () => chooseFrame(seg, "first", frame.name) }),
      h("button", { class: `btn small ${isLast ? "chosen" : ""}`, text: isLast ? "✓ 尾帧" : "选为尾帧",
        title: isLast ? "再点一次取消" : "只在要和下一镜接上时用", onclick: () => chooseFrame(seg, "last", frame.name) }),
      h("button", { class: "btn small", text: "放大看", onclick: () => open(0) }),
      h("button", {
        class: `btn small chat-btn${display ? " has-status" : ""}`,
        title: `和 AI 聊这张画面${display ? ` · ${display.text}` : ""}`,
        onclick: () => open(0),
      }, [document.createTextNode("聊天"), display ? chatTag(display) : null]),
    ]),
    framePromptDetails(frame, item),
  ]);
}

// ---------- 放大看窗口里，镜头文件夹的左边（没有视频时） ----------
function renderShotStage(it) {
  const seg = it.seg || {};
  const shot = it.shot || shotById(state.project, seg.id) || {};
  const frames = seg.frames || [];
  const selected = [];
  if (seg.first_frame) selected.push(`首帧 ${seg.first_frame}`);
  if (seg.last_frame) selected.push(`尾帧 ${seg.last_frame}`);
  return h("div", { class: "shot-stage" }, [
    h("div", { class: "shot-stage-body" }, [
      h("p", { class: "shot-stage-title", text: [shot.title || seg.title || "", shot.time || ""].filter(Boolean).join(" · ") }),
      shot.text
        ? h("pre", { class: "shot-text", text: shot.text })
        : h("p", { class: "hint", text: "分镜里没有找到这一镜的原文。" }),
      h("p", { class: "shot-stage-label", text: `已选定：${selected.length ? selected.join(" · ") : "还没有"}` }),
    ]),
    h("div", { class: "shot-stage-frames" }, [
      h("p", { class: "shot-stage-label", text: frames.length ? "镜头里的画面（点开看大图）" : "镜头文件夹里还没有画面。" }),
      frames.length ? h("div", { class: "shot-stage-thumbs" }, frames.map((f) => h("button", {
        class: "thumb shot-thumb", title: f.name, onclick: () => openLightbox(f.path),
      }, [h("img", { src: mediaUrl(f.path), alt: f.name, loading: "lazy" })]))) : null,
    ]),
  ]);
}

// ---------- 整集批量 ----------
// mode：video = 原来四步；image = "生成剩余图片"，只显示第 1、2 步，打开就自动推进（详见 autoAdvanceImage）
const batchUI = {
  open: false, mode: "video", last: null,
  checked: { image: {}, video: {} }, dry: { image: null, video: null }, timer: null,
  auto: { start: false, dry: false },
};

const episodeSegments = (p, episode) => p.segments.filter((s) => segmentEpisode(s) === Number(episode));
const episodeShots = (p, episode) => storyboardShots(p, String(episode));

// 和 shots.batch_segments 的 prepare 规则一致：有视频、有画面、有待确认方案、已定"只用参考图"的都算准备过
function shotPrepared(seg) {
  return !!seg && !!((seg.candidates || []).length || (seg.frames || []).length
    || (seg.pending_plans || []).length || seg.only_ref);
}

function batchPrepareCount(p, episode) {
  const byId = new Map(p.segments.map((s) => [s.id, s]));
  return episodeShots(p, episode).filter((shot) => !shot.post && !shotPrepared(byId.get(shot.id))).length;
}

function batchWriteCount(p, episode) {
  const byId = new Map(p.segments.map((s) => [s.id, s]));
  return episodeShots(p, episode).filter((shot) => {
    const seg = byId.get(shot.id);
    return !shot.post && seg && (seg.first_frame || (seg.refs || []).length || seg.only_ref)
      && !seg.video_planned;
  }).length;
}

function pendingItems(p, episode, kind) {
  const items = [];
  episodeSegments(p, episode).forEach((seg) => {
    (seg.pending_plans || []).forEach((pl) => {
      if (pl.kind !== kind || typeof pl.index !== "number") return;
      items.push({
        key: `${seg.id}|${pl.index}|${pl.plan_index}`, segment: seg.id, target: shotTarget(seg.id),
        index: pl.index, plan_index: pl.plan_index, out: pl.out, cost: pl.cost || 0, prompt: pl.prompt || "",
      });
    });
  });
  return items;
}

function checkedMap(kind, items) {
  const map = batchUI.checked[kind];
  items.forEach((item) => { if (!(item.key in map)) map[item.key] = true; });
  return map;
}

function batchTaskStep(step) {
  const task = batchUI.last;
  return task && task.running && task.step === step ? task : null;
}

function batchProgressText(step, mode) {
  const task = batchTaskStep(step);
  if (!task) return "";
  if (step === "prepare" && mode === "image") {
    return `Claude 正在准备画面 ${task.done} / ${task.total}`;
  }
  return `已完成 ${task.done} / ${task.total}${task.current ? `（正在做 ${task.current}）` : ""}`;
}

function batchButtonsDisabled() {
  return !!(batchUI.last && batchUI.last.running);
}

async function startBatchStep(episode, step, quiet) {
  if (step === "prepare") {
    // 准备完会出现新方案，之前算好的图片总价作废；做完后要重新 dry_run 一次
    batchUI.dry.image = null;
    batchUI.auto.dry = false;
  }
  try {
    batchUI.last = await api(`${shotApi()}/batch`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ episode: Number(episode), step }),
    });
    refreshBatchPanel();
    scheduleBatchPoll();
  } catch (err) {
    if (quiet) console.warn("自动开始批量失败", err);
    else uiAlert(err.message);
  }
}

async function runBatchGenerate(p, episode, kind, quiet) {
  const all = pendingItems(p, episode, kind);
  const map = checkedMap(kind, all);
  const items = all.filter((it) => map[it.key] !== false);
  if (!items.length) {
    if (!quiet) uiAlert("没有勾选的方案。");
    return;
  }
  const body = {
    episode: Number(episode), kind,
    items: items.map((it) => ({ target: it.target, index: it.index, plan_index: it.plan_index })),
  };
  try {
    if (!batchUI.dry[kind]) {
      // 先 dry_run：只校验、算出总价，不花钱
      batchUI.dry[kind] = await api(`${shotApi()}/batch-generate`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, dry_run: true }),
      });
      refreshBatchPanel();
      return;
    }
    batchUI.dry[kind] = null;
    batchUI.last = await api(`${shotApi()}/batch-generate`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, dry_run: false }),
    });
    refreshBatchPanel();
    scheduleBatchPoll();
  } catch (err) {
    if (quiet) console.warn("自动算价失败", err);
    else uiAlert(err.message);
  }
}

function scheduleBatchPoll() {
  clearTimeout(batchUI.timer);
  if (!batchUI.open) return;
  batchUI.timer = setTimeout(pollBatch, 2500);
}

async function refreshProjectData() {
  try {
    state.raw = JSON.stringify(await api(shotApi()));
    state.project = JSON.parse(state.raw);
  } catch (err) {
    console.warn("刷新项目失败", err);
  }
}

async function pollBatch() {
  if (!batchUI.open || !state.slug) return;
  try {
    batchUI.last = await api(`${shotApi()}/batch`);
    refreshBatchPanel();
    if (batchUI.last.running) {
      batchUI.timer = setTimeout(pollBatch, 2500);
      return;
    }
    // 批量做完了（任务也可能在第一次轮询前就结束）：重新拉项目数据，新画面/新视频就出现在卡片上
    await refreshProjectData();
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
    // "生成剩余图片"：第 1 步做完自动算一次总价（dry_run，不花钱），停在那里等用户确认
    if (batchUI.mode === "image") autoAdvanceImage();
  } catch (err) {
    batchUI.timer = setTimeout(pollBatch, 5000);
  }
}

function batchStep(step) {
  return batchUI.last && batchUI.last.step === step ? batchUI.last : null;
}

function batchErrors() {
  const errors = (batchUI.last?.errors || []).filter(Boolean);
  if (!errors.length) return null;
  return h("div", { class: "batch-errors" }, [
    h("strong", { text: "有几步出错了：" }),
    h("ul", {}, errors.map((e) => h("li", { text: e }))),
  ]);
}

function itemRow(kind, item) {
  const map = checkedMap(kind, [item]);
  const box = h("input", { type: "checkbox", checked: map[item.key] !== false });
  box.addEventListener("change", () => {
    map[item.key] = box.checked;
    batchUI.dry[kind] = null;   // 勾选变了，总价要重新算
    refreshBatchPanel();
  });
  return h("li", { class: "batch-item" }, [
    h("label", { class: "batch-check" }, [box, h("span", { class: "batch-item-target", text: item.segment })]),
    h("span", { class: "batch-item-file", text: item.out }),
    h("span", { class: "batch-item-prompt", text: (item.prompt || "").slice(0, 60) }),
  ]);
}

function generateStep(kind, p, episode) {
  const items = pendingItems(p, episode, kind);
  const map = checkedMap(kind, items);
  const picked = items.filter((it) => map[it.key] !== false);
  const localTotal = Math.round(picked.reduce((sum, it) => sum + it.cost, 0) * 10) / 10;
  const dry = batchUI.dry[kind];
  const total = dry ? dry.total : localTotal;
  const count = dry ? dry.count : picked.length;
  const label = kind === "image" ? "生成勾选的画面" : "生成勾选的视频";
  const taskStep = `generate_${kind}`;
  const running = batchTaskStep(taskStep);
  const emptyHint = kind === "image" && batchUI.mode === "image"
    ? "没有待生成的图片。还没准备过画面的镜头会先让 Claude 准备。"
    : "先做上一步，等 Claude 给出方案后这里就会出现。";
  const btn = h("button", {
    class: "btn primary", disabled: batchButtonsDisabled() || !items.length || !picked.length,
    text: dry ? `确认生成（约 ${total} 元）` : label,
    onclick: () => runBatchGenerate(p, episode, kind),
  });
  return h("li", { class: "batch-step", "data-step": taskStep }, [
    h("div", { class: "batch-step-head" }, [
      h("span", { class: "batch-num", text: kind === "image" ? "2" : "4" }),
      h("strong", { text: label }),
      h("span", { class: "batch-meta", text: items.length ? `共 ${count} 张 / 条` : "还没有待生成的方案" }),
    ]),
    items.length ? h("ul", { class: "batch-items" }, items.map((it) => itemRow(kind, it))) : h("p", { class: "hint", text: emptyHint }),
    h("div", { class: "form-row" }, [
      h("span", { class: "batch-live" }, [
        h("span", { text: items.length ? `共 ${count} ${kind === "image" ? "张" : "条"}，约 ${total} 元` : "" }),
        running ? h("span", { class: "batch-progress", text: ` · ${batchProgressText(taskStep)}` }) : null,
      ]),
      btn,
    ]),
  ]);
}

function batchStepNode({ num, title, meta, hint, actionText, step, disabled, progress }) {
  return h("li", { class: "batch-step", "data-step": step }, [
    h("div", { class: "batch-step-head" }, [
      h("span", { class: "batch-num", text: num }),
      h("strong", { text: title }),
      h("span", { class: "batch-meta", text: meta }),
    ]),
    hint ? h("p", { class: "hint", text: hint }) : null,
    h("div", { class: "form-row" }, [
      h("span", { class: "batch-live", text: progress || "" }),
      h("button", { class: "btn", text: actionText, disabled, onclick: () => startBatchStep(state.segEpisode, step) }),
    ]),
  ]);
}

// 第 1 步里 Claude 判断不用出图的镜头：只用参考图 / 用已有场景图 / 后期做
const NO_IMAGE_APPROACH_RE = /只用参考图|用已有场景图|后期做/;

function noImageShots(p, episode) {
  const byId = new Map(p.segments.map((s) => [s.id, s]));
  const out = [];
  episodeShots(p, episode).forEach((shot) => {
    const approach = shot.post ? "后期做" : (byId.get(shot.id)?.approach || "");
    if (approach && NO_IMAGE_APPROACH_RE.test(approach)) out.push(`${shot.id} ${approach}`);
  });
  return out;
}

function noImageLine(p, episode) {
  if (batchTaskStep("prepare")) return null;   // 还在准备，等做完再列，免得信息不全
  const shots = noImageShots(p, episode);
  if (!shots.length) return null;
  return h("p", { class: "hint batch-no-image", text: `这些镜头不用出图：${shots.join("；")}` });
}

// mode："video" 四步；"image" 只有第 1、2 步，标题是"生成剩余图片"
function batchPanelNode(p, episode, mode = batchUI.mode) {
  if (!batchUI.open || !episode) return null;
  mode = mode === "image" ? "image" : "video";
  const imageMode = mode === "image";
  const title = `${imageMode ? "生成剩余图片" : "生成剩余视频"} · 第${episode}集`;
  const nPrepare = batchPrepareCount(p, episode);
  const nWrite = batchWriteCount(p, episode);
  const busy = batchButtonsDisabled();
  const close = h("button", { class: "btn small", text: "关闭面板", onclick: () => {
    batchUI.open = false;
    clearTimeout(batchUI.timer);
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
  } });
  const prepareStep = batchStepNode({
    num: "1", title: "让 Claude 准备画面", meta: `${nPrepare} 个镜头`, step: "prepare",
    hint: imageMode
      ? "打开面板就自动开始：按分镜顺序一个一个判断做法（只用 Claude 订阅额度，不花钱）。"
      : "按分镜顺序，一个一个判断做法、给出首帧/尾帧方案（不并发）。",
    actionText: `让 Claude 准备画面（${nPrepare} 个镜头）`,
    disabled: busy || !nPrepare, progress: batchProgressText("prepare", mode),
  });
  const imageStep = generateStep("image", p, episode);
  const steps = imageMode ? [prepareStep, imageStep] : [
    prepareStep,
    imageStep,
    batchStepNode({
      num: "3", title: "让 Claude 写视频提示词", meta: `${nWrite} 个镜头`, step: "write_video",
      hint: "已选定参考图/首帧、或准备画面时按“只用参考图”的镜头；一个一个写，还不花钱。",
      actionText: `让 Claude 写视频提示词（${nWrite} 个镜头）`,
      disabled: busy || !nWrite, progress: batchProgressText("write_video"),
    }),
    generateStep("video", p, episode),
  ];
  return h("section", { class: "batch-panel", "data-mode": mode, "aria-label": title }, [
    h("div", { class: "batch-head" }, [
      h("h3", { text: title }),
      h("span", { class: "hint", text: imageMode
        ? "两步：先让 Claude 准备画面（不花钱），再确认生成图片（要花钱）。"
        : "按顺序来：每一步都有按钮，花钱前会先让你看总价。" }),
      h("span", { class: "spacer" }),
      close,
    ]),
    h("ol", { class: "batch-steps" }, steps),
    imageMode ? noImageLine(p, episode) : null,
    batchErrors(),
  ]);
}

function renderBatchPanel(p, episode) {
  return batchPanelNode(p, episode, batchUI.mode);
}

// 打开 / 收起某个面板：video 和 image 同时只开一个
function toggleBatchPanel(mode) {
  const same = batchUI.open && batchUI.mode === mode;
  if (same) {
    batchUI.open = false;
    clearTimeout(batchUI.timer);
  } else {
    batchUI.open = true;
    batchUI.mode = mode;
    batchUI.auto = { start: false, dry: false };
    // 打开"生成剩余图片"就重新算一次总价（方案可能变过），不会重复用旧价格
    if (mode === "image") batchUI.dry.image = null;
  }
  const y = window.scrollY;
  render();
  window.scrollTo(0, y);
  if (batchUI.open) loadBatchOnce();
}

function batchButton(mode, p, episode) {
  const open = batchUI.open && batchUI.mode === mode;
  const imageMode = mode === "image";
  const label = `${open ? "收起 · " : ""}生成剩余${imageMode ? "图片" : "视频"}`;
  return h("button", {
    class: "btn batch-open", "data-mode": mode, "aria-pressed": String(open),
    title: imageMode
      ? "给这一集还没准备画面的镜头让 Claude 准备画面，然后列出所有待生成的图片（确认才花钱）"
      : "整集批量：准备画面 → 生成画面 → 写视频提示词 → 生成视频",
    onclick: () => toggleBatchPanel(mode),
  }, imageMode ? [h("span", { class: "batch-icon", "aria-hidden": "true" }), h("span", { text: label })] : [document.createTextNode(label)]);
}

function batchEpisodeButton(p, episode) {
  if (!p || episode === "test" || !Number(episode)) return null;
  return h("span", { class: "episode-batch-buttons" }, [
    batchButton("image", p, episode),
    batchButton("video", p, episode),
  ]);
}

// "生成剩余图片"打开后的自动推进：
// 第 1 步有镜头要准备就马上开始（不花钱）；没有或已经做完，就 dry_run 第 2 步算出总价，等用户确认。
async function autoAdvanceImage() {
  if (!batchUI.open || batchUI.mode !== "image" || !state.project) return;
  const episode = Number(state.segEpisode);
  if (!episode) return;
  if (batchUI.last && batchUI.last.running) return;   // 有任务在跑，等轮询回来看
  if (!batchUI.auto.start) {
    batchUI.auto.start = true;
    if (batchPrepareCount(state.project, episode) > 0) {
      await startBatchStep(episode, "prepare", true);
      return;
    }
  }
  if (batchUI.auto.dry || batchUI.dry.image) return;
  if (!pendingItems(state.project, episode, "image").length) return;
  batchUI.auto.dry = true;
  await runBatchGenerate(state.project, episode, "image", true);   // 第一次点只会 dry_run，不花钱
}

async function loadBatchOnce() {
  try {
    batchUI.last = await api(`${shotApi()}/batch`);
    refreshBatchPanel();
    if (batchUI.last.running) {
      scheduleBatchPoll();
      return;
    }
    if (batchUI.mode === "image") autoAdvanceImage();
  } catch (err) {
    console.warn("读取批量进度失败", err);
  }
}

function refreshBatchPanel() {
  const host = document.querySelector(".batch-panel-host");
  if (!host || !state.project) return;
  host.replaceChildren(batchPanelNode(state.project, Number(state.segEpisode), batchUI.mode));
}

