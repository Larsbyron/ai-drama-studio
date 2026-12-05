// Studio"一键成片 / 剪辑台"前端。原生 JS，只调用 app.js 里的全局函数（h / api / mediaUrl / timecode…）。
// 本文件管状态、保存、撤销、合成、版本、检查和"剪辑台"整体布局；
// 四条轨道的画法、拖动和属性栏在 editor-tracks.js。
"use strict";

const editorUI = {
  slug: null,
  episode: null,
  edit: {},          // {集数: 剪辑单或 null}（服务器最后一次给的）
  info: {},          // {集数: {media, durations, layout, versions}}
  sessions: {},      // {集数: {data, saved, history, future, dirty}} 浏览器里的可编辑副本
  auto: { running: false, episode: null, step: null, error: null, edit: null, output: null },
  render: { running: false, episode: null, error: null, output: null },
  timer: null,
  syncSoon: null,
  busy: false,
  nodes: null,       // 底部面板里的按钮 / 进度 / 报告位置
  panel: null,       // 底部面板本体 {panel, top, stage, episode}
  studio: null,      // 剪辑台 DOM 和播放器引用
  studioEp: null,
  px: 80,            // 时间轴缩放：每秒多少像素
  selection: null,   // {type, index}
  error: null,
  errorTarget: null, // 后端报错对应的高亮项 {type, index}
  inlineSub: null,   // 正在原地改字的字幕下标
  version: {},       // {集数: 当前播放的成片路径}
  reportOpen: false,
  headTime: 0,       // 播放头时间（没有成片可播时也能点刻度、加字幕）
};

const EDITOR_TRANS_LABEL = { cut: "硬切", dissolve: "叠化", black: "黑场", white: "白闪" };
const EDITOR_SUB_LABEL = { dialogue: "对白", place: "地点卡", name: "姓名牌", title: "剧名", ai: "AI 标识" };
const EDITOR_PX_MIN = 20;
const EDITOR_PX_MAX = 200;

const editorApi = () => `/api/projects/${encodeURIComponent(state.slug)}`;
const editorDeep = (obj) => JSON.parse(JSON.stringify(obj));
const editorRound = (v, n = 1) => Math.round(v * 10 ** n) / 10 ** n;
const editorClamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function editorStatusFor(kind, episode) {
  const st = editorUI[kind] || {};
  return Number(st.episode) === Number(episode) ? st : null;
}

function editorRunning(episode) {
  const auto = editorStatusFor("auto", episode);
  const render = editorStatusFor("render", episode);
  return !!((auto && auto.running) || (render && render.running));
}

function editorOutput(episode) {
  const auto = editorStatusFor("auto", episode);
  const render = editorStatusFor("render", episode);
  return (auto && auto.output) || (render && render.output) || null;
}

function editorReport(episode) {
  const session = editorSession(episode);
  return (session && session.data.report) || "";
}

function editorInfo(episode) {
  return editorUI.info[Number(episode)] || { media: { music: [], sfx: [] }, durations: {}, versions: [] };
}

function editorSession(episode, create = true) {
  const n = Number(episode);
  let session = editorUI.sessions[n];
  if (session) return session;
  const data = editorUI.edit[n];
  if (!data || !create) return null;
  session = {
    data: editorDeep(data),
    saved: JSON.stringify(data),
    history: [],
    future: [],
    dirty: false,
  };
  editorUI.sessions[n] = session;
  return session;
}

function editorCurrentVersion(episode) {
  const n = Number(episode);
  const versions = editorInfo(n).versions || [];
  let pick = editorUI.version[n];
  if (!pick || !versions.includes(pick)) {
    pick = versions[versions.length - 1] || "";
    editorUI.version[n] = pick;
  }
  return pick;
}

function editorAnyDirty() {
  return Object.values(editorUI.sessions).some((s) => s && s.dirty);
}

// ---------- 读状态 ----------
function editorSyncSoon(episode) {
  clearTimeout(editorUI.syncSoon);
  editorUI.syncSoon = setTimeout(() => editorSync(episode), 0);
}

async function editorSync(episode) {
  if (!state.slug || !episode) return;
  const n = Number(episode);
  if (editorUI.slug !== state.slug) {
    // 换了项目：上一项目的状态、撤销记录和轮询都作废
    clearTimeout(editorUI.timer);
    clearTimeout(editorUI.syncSoon);
    editorUI.timer = null;
    editorUI.slug = state.slug;
    editorUI.edit = {};
    editorUI.info = {};
    editorUI.sessions = {};
    editorUI.selection = null;
    editorUI.inlineSub = null;
    editorUI.error = null;
    editorUI.errorTarget = null;
    editorUI.version = {};
    editorUI.panel = null;
    editorUI.studio?.video?.pause();
    editorUI.studio = null;
    editorUI.studioEp = null;
    editorUI.auto = { running: false, episode: null, step: null, error: null, edit: null, output: null };
    editorUI.render = { running: false, episode: null, error: null, output: null };
  }
  editorUI.episode = n;
  const wasRunning = editorRunning(n);
  try {
    const [editInfo, auto, renderStatus] = await Promise.all([
      api(`${editorApi()}/edit?episode=${n}`),
      api(`${editorApi()}/autocut`),
      api(`${editorApi()}/render`),
    ]);
    editorUI.info[n] = editInfo || {};
    editorUI.edit[n] = editInfo?.edit || null;
    const serverEdit = editInfo?.edit || null;
    let session = editorUI.sessions[n];
    if (!serverEdit) {
      if (session && !session.dirty) delete editorUI.sessions[n];
    } else {
      const text = JSON.stringify(serverEdit);
      if (!session) {
        editorUI.sessions[n] = { data: editorDeep(serverEdit), saved: text, history: [], future: [], dirty: false };
      } else if (!session.dirty && session.saved !== text) {
        // 服务器那边变了（例如刚跑完一键成片）：没有未保存改动就换成新版本
        session.data = editorDeep(serverEdit);
        session.saved = text;
        session.history = [];
        session.future = [];
        editorUI.selection = null;
        editorUI.inlineSub = null;
      }
    }
    editorUI.auto = auto;
    editorUI.render = renderStatus;
    const versions = editorInfo(n).versions || [];
    const latest = versions[versions.length - 1] || "";
    if (wasRunning && !editorRunning(n)) editorUI.version[n] = latest; // 合成完自动播放新版本
  } catch (err) {
    // 读状态失败不打扰用户；按钮照旧能用
    return;
  }
  editorRefresh();
  editorRenderStudio();
  if (editorRunning(n)) editorSchedule();
  else if (wasRunning) setTimeout(() => loadProject(state.slug), 60); // 跑完了：刷新成片列表
}

function editorSchedule() {
  clearTimeout(editorUI.timer);
  editorUI.timer = null;
  editorUI.timer = setTimeout(() => editorSync(editorUI.episode), 3000);
}

// ---------- 一键成片 / 重新合成 ----------
async function editorStartAutocut(episode) {
  if (editorUI.busy) return;
  editorUI.busy = true;
  editorRefresh();
  try {
    editorUI.auto = await api(`${editorApi()}/autocut`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ episode: Number(episode) }),
    });
    editorSchedule();
  } catch (err) {
    editorUI.auto = { running: false, episode: Number(episode), step: null, error: err.message,
      edit: null, output: null };
  } finally {
    editorUI.busy = false;
    editorRefresh();
  }
}

async function editorStartRender(episode) {
  if (editorUI.busy) return;
  editorUI.busy = true;
  editorRefresh();
  try {
    editorUI.render = await api(`${editorApi()}/render`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ episode: Number(episode) }),
    });
    editorSchedule();
  } catch (err) {
    editorUI.render = { running: false, episode: Number(episode), error: err.message, output: null };
  } finally {
    editorUI.busy = false;
    editorRefresh();
    editorRenderStudio();
  }
}

async function editorRegenerate(episode) {
  const session = editorSession(episode);
  if (!session) return;
  editorUI.error = null;
  editorUI.errorTarget = null;
  if (session.dirty && !(await editorSave(episode))) return; // 有改动先自动保存，保存失败就停下
  editorUI.version[Number(episode)] = null; // 合成完换成最新版本
  await editorStartRender(episode);
}

function editorPlay(output) {
  editorUI.studio?.video?.pause();
  openViewer([{ path: output, label: stem(output.split("/").pop()), kind: "video" }], 0, "成片");
}

// 切到别的标签页时把剪辑台的成片暂停，别在后台继续响
function editorPause() {
  editorUI.studio?.video?.pause();
}

// ---------- 保存 / 撤销 / 重做 ----------
function editorSnapshot(session) {
  session.history.push(JSON.stringify(session.data));
  if (session.history.length > 50) session.history.shift();
  session.future = [];
}

function editorChange(episode, mutate) {
  const session = editorSession(episode);
  if (!session) return;
  editorSnapshot(session);
  mutate(session.data);
  editorAfterChange(episode);
}

function editorBeginDrag(episode) {
  const session = editorSession(episode);
  const node = editorUI.studio?.node;
  if (node && !node.contains(document.activeElement)) node.focus({ preventScroll: true });
  return session ? JSON.stringify(session.data) : null;
}

function editorEndDrag(episode, before) {
  const session = editorSession(episode);
  if (!session) return;
  const now = JSON.stringify(session.data);
  if (before && before !== now) {
    session.history.push(before);
    if (session.history.length > 50) session.history.shift();
    session.future = [];
  }
  editorAfterChange(episode);
}

function editorAfterChange(episode) {
  const session = editorSession(episode);
  if (!session) return;
  session.dirty = JSON.stringify(session.data) !== session.saved;
  editorUI.error = null;
  editorUI.errorTarget = null;
  editorRenderStudio();
  editorRefresh();
}

async function editorSave(episode) {
  const session = editorSession(episode);
  if (!session) return false;
  const n = Number(episode);
  editorUI.busy = true;
  editorUI.error = null;
  editorUI.errorTarget = null;
  editorRenderStudio();
  try {
    const payload = editorDeep(session.data);
    payload.episode = n;
    payload.source = "user";
    const saved = await api(`${editorApi()}/edit`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    session.data = editorDeep(saved);
    session.saved = JSON.stringify(saved);
    session.dirty = false;
    session.future = [];
    editorUI.edit[n] = saved;
    try {
      const info = await api(`${editorApi()}/edit?episode=${n}`);
      editorUI.info[n] = info;
      editorUI.edit[n] = info.edit || saved;
    } catch (err) { /* 保存已经成功，刷新素材失败不影响 */ }
    return true;
  } catch (err) {
    editorUI.error = err.message;
    editorUI.errorTarget = editorErrorTarget(err.message);
    return false;
  } finally {
    editorUI.busy = false;
    editorRenderStudio();
    editorRefresh();
  }
}

function editorUndo(episode) {
  const session = editorSession(episode);
  if (!session || !session.history.length) return;
  session.future.push(JSON.stringify(session.data));
  session.data = JSON.parse(session.history.pop());
  editorUI.selection = null;
  editorUI.inlineSub = null;
  session.dirty = JSON.stringify(session.data) !== session.saved;
  editorUI.error = null;
  editorUI.errorTarget = null;
  editorRenderStudio();
  editorRefresh();
}

function editorRedo(episode) {
  const session = editorSession(episode);
  if (!session || !session.future.length) return;
  session.history.push(JSON.stringify(session.data));
  if (session.history.length > 50) session.history.shift();
  session.data = JSON.parse(session.future.pop());
  editorUI.selection = null;
  editorUI.inlineSub = null;
  session.dirty = JSON.stringify(session.data) !== session.saved;
  editorRenderStudio();
  editorRefresh();
}

// 后端中文错误 → 要高亮的轨道项
function editorErrorTarget(message) {
  const rules = [
    [/视频第\s*(\d+)\s*段/, "video"], [/字卡第\s*(\d+)\s*张/, "card"],
    [/静帧第\s*(\d+)\s*张/, "still"], [/音乐第\s*(\d+)\s*段/, "music"],
    [/音效第\s*(\d+)\s*条/, "sfx"], [/字幕第\s*(\d+)\s*条/, "sub"],
  ];
  for (const [re, type] of rules) {
    const m = message.match(re);
    if (m) return { type, index: Number(m[1]) - 1 };
  }
  return null;
}
// ---------- 底部面板：预览选片 / 剪辑台 ----------
function editorPane() {
  return localStorage.getItem("studio.editorPane") === "tracks" ? "tracks" : "studio";
}

function editorSetPane(mode) {
  localStorage.setItem("studio.editorPane", mode);
  if (mode === "studio") {
    if (typeof pauseTrack === "function") pauseTrack();
    if (typeof trackExpanded === "function" && !trackExpanded()) setTrackExpanded(true);
  }
  editorApplyPane();
}

function editorPaneSwitch() {
  const mode = editorPane();
  return h("div", { class: "editor-pane-switch", role: "group", "aria-label": "底部面板切换" }, [
    h("button", { class: "btn small", "aria-pressed": String(mode === "tracks"), text: "预览选片",
      onclick: () => editorSetPane("tracks") }),
    h("button", { class: "btn small", "aria-pressed": String(mode === "studio"), text: "剪辑台",
      onclick: () => editorSetPane("studio") }),
  ]);
}

function editorApplyPane() {
  const panel = editorUI.panel;
  if (!panel) return;
  const n = Number(panel.episode);
  const hasEdit = !!editorSession(n, false) || !!editorUI.edit[n];
  const oldSwitch = panel.top.querySelector(".editor-pane-switch");
  const heading = panel.top.querySelector(".track-heading");
  const restoreHeading = () => {
    if (heading && typeof trackTitleText === "function") heading.textContent = trackTitleText();
  };
  if (!hasEdit) {
    oldSwitch?.remove();
    if (panel.stage) panel.stage.hidden = false;
    panel.panel.classList.remove("editor-pane");
    editorUI.studio?.video?.pause();
    if (editorUI.studio?.node) editorUI.studio.node.remove();
    editorUI.studio = null;
    editorUI.studioEp = null;
    restoreHeading();
    updateTrackSpace();
    return;
  }
  if (!oldSwitch) {
    const spacer = panel.top.querySelector(".spacer");
    panel.top.insertBefore(editorPaneSwitch(), spacer || null);
  } else {
    oldSwitch.replaceWith(editorPaneSwitch());
  }
  const mode = editorPane();
  if (mode === "tracks") {
    if (panel.stage) panel.stage.hidden = false;
    panel.panel.classList.remove("editor-pane");
    editorUI.studio?.video?.pause();
    if (editorUI.studio?.node) editorUI.studio.node.remove();
    editorUI.studio = null;
    editorUI.studioEp = null;
    restoreHeading();
  } else {
    if (heading) heading.textContent = `第${n}集 剪辑台`;
    if (panel.stage) panel.stage.hidden = true;
    panel.panel.classList.add("editor-pane");
    const needsBuild = !editorUI.studio || editorUI.studioEp !== n || !editorUI.studio.node.isConnected;
    if (needsBuild) {
      editorUI.studio?.video?.pause();
      panel.panel.querySelector(".editor-studio")?.remove();
      const studio = editorBuildStudio(n);
      panel.panel.append(studio.node);
      editorUI.studio = studio;
      editorUI.studioEp = n;
      editorRenderStudio();
    }
  }
  updateTrackSpace();
}

// 有剪辑单的集，底部面板顶部多一个切换
function editorDecoratePanel(_p, episode, parts) {
  const n = Number(episode);
  const nodes = editorUI.nodes;
  if (!nodes || Number(nodes.episode) !== n) return;
  Object.assign(nodes, parts);
  editorUI.panel = nodes;
  editorApplyPane();
  editorSyncSoon(n);
}

// ---------- 剪辑台骨架 ----------
function editorBuildStudio(episode) {
  editorUI.headTime = 0;
  const toolbar = h("div", { class: "editor-toolbar" });
  const playerFrame = h("div", { class: "editor-player-frame" });
  const side = h("div", { class: "editor-side" });
  const playerHint = h("div", { class: "editor-player-empty", text: "还没合成" });
  const video = h("video", {
    class: "editor-video", controls: true, playsinline: true, preload: "metadata",
    "aria-label": `第${episode}集成片`,
  });
  video.addEventListener("timeupdate", () => editorUpdatePlayhead());
  video.addEventListener("loadedmetadata", () => editorUpdatePlayhead());
  playerFrame.append(video, playerHint);
  const body = h("div", { class: "editor-main" }, [playerFrame, side]);
  const timeline = h("div", { class: "editor-timeline-host" });
  const props = h("div", { class: "editor-props" });
  const node = h("div", { class: "editor-studio", tabindex: "0", "aria-label": `第${episode}集剪辑台` }, [
    toolbar, body, timeline, props,
  ]);
  node.addEventListener("pointerdown", (e) => {
    if (!e.target.closest("input, textarea, select, button, video")) node.focus({ preventScroll: true });
  });
  return { node, ep: Number(episode), toolbar, playerFrame, side, video, playerHint, timeline, props, playhead: null };
}

function editorVideoTime() {
  const studio = editorUI.studio;
  if (studio?.video && studio.video.dataset.path) {
    const t = studio.video.currentTime;
    if (Number.isFinite(t)) return t;
  }
  return Math.max(0, Number(editorUI.headTime) || 0);
}

function editorSeekTo(seconds) {
  const ep = editorUI.episode;
  const total = editorEstimateTotal(ep);
  const t = editorClamp(Number(seconds) || 0, 0, Math.max(0, total));
  const video = editorUI.studio?.video;
  if (video?.dataset.path) {
    try { video.currentTime = Math.min(t, Math.max(0, (video.duration || total) - 0.02)); } catch (err) { /* 还没准备好 */ }
  }
  editorUpdatePlayhead(t);
}

function editorUpdatePlayhead(forceTime) {
  const studio = editorUI.studio;
  if (!studio) return;
  const t = forceTime !== undefined ? forceTime : editorVideoTime();
  const px = editorUI.px || 80;
  const shown = editorClamp(t, 0, Math.max(0, editorEstimateTotal(editorUI.episode)));
  editorUI.headTime = shown;
  if (studio.playhead) studio.playhead.style.left = `${shown * px}px`;
  if (studio.timeLabel) studio.timeLabel.textContent = `${timecode(shown)} / ${timecode(editorEstimateTotal(editorUI.episode))}`;
}

function editorPlayerVersion(episode) {
  const versions = editorInfo(episode).versions || [];
  const path = editorCurrentVersion(episode);
  return { path, versions };
}

function editorRenderPlayer() {
  const studio = editorUI.studio;
  if (!studio) return;
  const { path } = editorPlayerVersion(studio.ep);
  if (path) {
    if (studio.video.dataset.path !== path) {
      studio.video.dataset.path = path;
      studio.video.src = mediaUrl(path);
      studio.video.load();
      editorUI.headTime = 0;
    }
    studio.video.hidden = false;
    studio.playerHint.hidden = true;
  } else {
    studio.video.hidden = true;
    studio.video.pause();
    studio.video.removeAttribute("src");
    studio.video.dataset.path = "";
    studio.playerHint.hidden = false;
    studio.playerHint.textContent = "还没合成";
  }
}
function editorToolbar() {
  const studio = editorUI.studio;
  const n = studio.ep;
  const session = editorSession(n);
  if (!session) return [];
  const versions = editorInfo(n).versions || [];
  const running = editorRunning(n);
  const pick = editorCurrentVersion(n);
  const versionSelect = h("select", { class: "editor-version", "aria-label": "成片版本",
    onchange: (e) => { editorUI.version[n] = e.target.value; editorRenderPlayer(); } },
    versions.length
      ? versions.map((v) => h("option", { value: v, text: v.split("/").pop(), selected: v === pick }))
      : [h("option", { value: "", text: "还没有版本" })]);
  const timeLabel = h("span", { class: "editor-time-label", text: `${timecode(0)} / ${timecode(editorEstimateTotal(n))}` });
  const statusError = editorStatusFor("render", n)?.error || editorStatusFor("auto", n)?.error;
  const message = editorUI.error || statusError;
  const alert = message ? h("p", { class: "editor-alert", role: "alert", text: message }) : null;
  const toolbar = h("div", { class: "editor-toolbar-row" }, [
    h("span", { class: "editor-state" + (session.dirty ? " dirty" : ""),
      text: session.dirty ? "有改动未保存" : "已保存" }),
    timeLabel,
    h("span", { class: "spacer" }),
    h("button", { class: "btn small", text: "保存", disabled: !session.dirty || editorUI.busy,
      title: "保存剪辑单（PUT /edit，后端会校验）", onclick: () => editorSave(n) }),
    h("button", { class: "btn small", text: "撤销", disabled: !session.history.length,
      title: "撤销（Cmd+Z）", onclick: () => editorUndo(n) }),
    h("button", { class: "btn small", text: "重做", disabled: !session.future.length,
      title: "重做（Shift+Cmd+Z）", onclick: () => editorRedo(n) }),
    h("button", { class: "btn small primary", text: running ? "正在做…" : "重新合成",
      disabled: running || editorUI.busy,
      title: "有改动会先自动保存，再用本机合成一版新成片（不花钱）",
      onclick: () => editorRegenerate(n) }),
    versionSelect,
    h("button", { class: "btn small" + (editorUI.reportOpen ? " chosen" : ""), text: "检查",
      "aria-pressed": String(editorUI.reportOpen), title: "看剪辑报告和自动检查项",
      onclick: () => { editorUI.reportOpen = !editorUI.reportOpen; editorRenderStudio(); } }),
  ]);
  if (editorUI.studio) editorUI.studio.timeLabel = timeLabel;
  return alert ? [toolbar, alert] : [toolbar];
}

function editorRenderSide() {
  const studio = editorUI.studio;
  if (!studio) return;
  studio.side.replaceChildren();
  if (!editorUI.reportOpen) {
    studio.side.append(h("p", { class: "editor-side-hint",
      text: "点“检查”看剪辑报告，以及成片时长、待配乐、漏字幕、AI 标识这几项自动检查。" }));
    return;
  }
  studio.side.append(editorCheckPanel(studio.ep));
}

function editorCheckPanel(episode) {
  const session = editorSession(episode);
  const n = Number(episode);
  const total = editorEstimateTotal(n);
  const pending = (session?.data.music || []).filter((m) => !m.file);
  const missing = editorMissingDialogue(n);
  const ai = editorAiCoverage(n);
  const item = (label, value) => h("li", {}, [h("b", { text: label }), document.createTextNode(value)]);
  return h("div", { class: "editor-check" }, [
    h("h4", { text: "检查" }),
    h("p", { class: "editor-report-text", text: session?.data.report || "剪辑单里没有写报告。" }),
    h("ul", {}, [
      item("成片总时长：", `${total.toFixed(1)} 秒（${timecode(total)}）`),
      item("待配乐：", pending.length
        ? `${pending.length} 块（${pending.map((m) => m.label || "未写说明").join("、")}）`
        : "没有"),
      item("没有字幕的对白段：", missing.length ? missing.join("、") : "都有对白字幕"),
      item("AI 标识：", ai.text),
    ]),
  ]);
}

// 分镜里写了台词、但字幕轨在这段时间里没有对白字幕的镜头
function editorMissingDialogue(episode) {
  const session = editorSession(episode);
  if (!session || typeof storyboardShots !== "function") return [];
  const shots = storyboardShots(state.project, Number(episode));
  const subs = session.data.subs || [];
  const missing = [];
  editorLayout(session.data).forEach((entry) => {
    if (entry.kind !== "video") return;
    const shot = shots.find((s) => String(s.id) === String(entry.item.segment));
    if (!shot) return;
    const m = String(shot.text || "").match(/\*\*台词\*\*\s*[：:]\s*([^\n]*)/);
    if (!m) return;
    const line = m[1].trim();
    if (!line || /^[（(]?\s*无/.test(line)) return;
    const start = entry.start;
    const end = entry.start + entry.length;
    const covered = subs.some((s) => s.kind === "dialogue" && s.start < end - 0.05 && s.end > start + 0.05);
    if (!covered && !missing.includes(entry.item.segment)) missing.push(entry.item.segment);
  });
  return missing;
}

function editorAiCoverage(episode) {
  const session = editorSession(episode);
  const total = editorEstimateTotal(episode);
  const badges = (session?.data.subs || []).filter((s) => s.kind === "ai");
  if (!badges.length) return { ok: false, text: "没有 AI 标识（法规要求每集都要有）" };
  const full = badges.some((s) => s.start <= 0.5 && s.end >= total - 0.5);
  if (full) return { ok: true, text: "覆盖全片" };
  const ranges = badges.map((s) => `${s.start.toFixed(1)}–${s.end.toFixed(1)} 秒`).join("、");
  return { ok: false, text: `没有覆盖全片（现在只有 ${ranges}）` };
}

// ---------- 整体重绘 ----------
function editorRenderStudio() {
  const studio = editorUI.studio;
  if (!studio || !studio.node.isConnected) return;
  const n = studio.ep;
  const session = editorSession(n);
  if (!session) return;
  studio.toolbar.replaceChildren(...editorToolbar());
  editorRenderPlayer();
  editorRenderSide();
  if (typeof editorRenderTimeline === "function") editorRenderTimeline(studio.timeline, n);
  if (typeof editorRenderProps === "function") editorRenderProps(studio.props, n);
  editorUpdatePlayhead();
}

function editorSelect(selection) {
  editorUI.selection = selection;
  editorUI.inlineSub = null;
  const studio = editorUI.studio;
  if (studio && typeof editorRenderTimeline === "function") editorRenderTimeline(studio.timeline, studio.ep);
  if (studio && typeof editorRenderProps === "function") editorRenderProps(studio.props, studio.ep);
}

// 选用了、却不在剪辑单里的镜头（剪辑单是上次"一键成片"时排的，之后新选的片段不会自己进去）
function editorMissingShots(n) {
  const edit = editorSession(n, false)?.data || editorUI.edit[Number(n)];
  if (!edit || !state.project) return [];
  const inEdit = new Set((edit.video || []).map((v) => String(v.segment)));
  return (state.project.segments || [])
    .filter((s) => Number(s.episode) === Number(n) && s.chosen && (s.candidates || []).length && !inEdit.has(String(s.id)))
    .map((s) => s.id);
}

// ---------- 按钮区（沿用一键成片的入口） ----------
function editorRefresh() {
  const nodes = editorUI.nodes;
  if (!nodes) { editorApplyPane(); return; }
  const n = nodes.episode;
  const auto = editorStatusFor("auto", n);
  const render = editorStatusFor("render", n);
  const running = editorRunning(n);
  const hasEdit = !!editorUI.edit[Number(n)] || !!editorSession(n, false) || !!auto || !!render;
  const output = editorOutput(n);
  const error = (auto && auto.error) || (render && render.error);

  const missing = hasEdit ? editorMissingShots(n) : [];
  // 两个按钮分清楚：按最新选片重新剪（Claude 重排全部，字幕/转场/配乐一起）；只重新合成（保留手改，不重排）
  const recut = h("button", {
    class: `btn small ${!hasEdit || missing.length ? "primary" : ""} editor-action`,
    text: running ? "正在做…" : hasEdit ? "按最新选片重新剪" : "一键成片",
    disabled: running || editorUI.busy,
    title: "让 Claude 按这一集现在选用的全部片段重新粗剪：顺序、剪头尾、转场、字幕、字卡、配乐一次做完，再本机合成。只花 Claude 订阅额度；会覆盖剪辑台里的手改（旧剪辑单自动备份）",
    onclick: () => editorStartAutocut(n),
  });
  const rerender = hasEdit ? h("button", {
    class: `btn small ${missing.length ? "" : "primary"}`,
    text: "只重新合成",
    disabled: running || editorUI.busy,
    title: "不重新排，按现在的剪辑单（包括你在剪辑台里的手改）在本机再合成一次，不花钱",
    onclick: () => editorRegenerate(n),
  }) : null;
  const play = output
    ? h("button", { class: "btn small", text: "▶ 播放", title: output, onclick: () => editorPlay(output) })
    : null;
  nodes.buttons.replaceChildren(...[recut, rerender, play].filter(Boolean));

  let line = "";
  if (running) {
    if (auto && auto.running) line = `一键成片：${auto.step || "排队"}…（只用 Claude 订阅额度；合成本机做，不花钱）`;
    else line = "本机合成中…（不花钱，改完剪辑单随时可以再来）";
  } else if (missing.length) {
    line = `剪辑单里少了 ${missing.length} 段（${missing.slice(0, 6).join("、")}${missing.length > 6 ? "…" : ""}）：这些是上次一键成片之后才选用的。点"按最新选片重新剪"把它们排进去。`;
  } else if (error) {
    line = `出错了：${error}`;
  } else if (output) {
    line = `成片：${output}`;
  } else {
    line = "把这一集选中的片段自动剪成一条片子：Claude 选音乐、配字幕，本机合成。";
  }
  nodes.progress.textContent = line;
  nodes.progress.className = `editor-progress hint${(error || missing.length) && !running ? " error" : ""}`;

  const report = editorReport(n);
  if (report) {
    const text = h("p", { text: report });
    const box = h("details", { class: "editor-report" }, [
      h("summary", { text: "剪辑报告（开头钩子 / 结尾悬念 / 还缺什么）" }),
      text,
    ]);
    nodes.report.replaceChildren(box);
  } else {
    nodes.report.replaceChildren();
  }
  editorApplyPane();
}

function editorTrackButtons(p, episode) {
  const n = Number(episode);
  if (!Number.isInteger(n) || n <= 0) return null;
  if (editorUI.slug !== state.slug) {
    editorUI.slug = state.slug;
    editorUI.episode = null;
    editorUI.edit = {};
    editorUI.info = {};
    editorUI.sessions = {};
    editorUI.nodes = null;
    editorUI.panel = null;
    editorUI.studio = null;
    editorUI.studioEp = null;
    editorUI.selection = null;
  }
  const changedEpisode = editorUI.episode !== n;
  editorUI.episode = n;
  const buttons = h("div", { class: "editor-buttons" });
  const progress = h("span", { class: "editor-progress hint", role: "status" });
  const report = h("div", { class: "editor-report-host" });
  const wrap = h("div", { class: "editor-actions", "aria-label": `第${n}集 一键成片` },
    [buttons, progress, report]);
  editorUI.nodes = { episode: n, buttons, progress, report };
  editorUI.panel = null;
  editorRefresh();
  if (changedEpisode) editorSyncSoon(n);
  return wrap;
}

// ---------- 快捷键 / 离开提示 ----------
document.addEventListener("keydown", (e) => {
  if (!(e.metaKey || e.ctrlKey) || String(e.key).toLowerCase() !== "z") return;
  const studio = editorUI.studio;
  if (!studio || !studio.node.isConnected) return;
  if (!studio.node.contains(document.activeElement)) return;
  if (document.activeElement.matches("input, textarea, select")) return; // 输入框里用浏览器自己的撤销
  e.preventDefault();
  if (e.shiftKey) editorRedo(studio.ep);
  else editorUndo(studio.ep);
});

window.addEventListener("beforeunload", (e) => {
  if (!editorAnyDirty()) return;
  e.preventDefault();
  e.returnValue = "";
});

// 切集 / 换项目时，剪辑台有未保存改动先确认
function editorLeaveCheck(e) {
  if (!editorAnyDirty()) return;
  const target = e.target.closest?.(".episode-bar button[data-episode], #project-select");
  if (!target) return;
  if (e.type === "click" && target.id === "project-select") return; // 选项目在 change 时再问
  if (target.dataset.episode && Number(target.dataset.episode) === Number(editorUI.episode)) return;
  // 浏览器自带的 confirm 在有些环境里不显示，改用页面里的确认框：先拦下这次点击，确认后再点一次
  e.preventDefault();
  e.stopImmediatePropagation();
  uiConfirm("剪辑台里还有改动没有保存，确定要离开吗？", "离开，不保存").then((ok) => {
    if (!ok) return;
    editorUI.sessions = {}; // 用户确认离开：丢掉没保存的改动，别再反复提示
    editorUI.selection = null;
    editorUI.inlineSub = null;
    if (target.id === "project-select") target.dispatchEvent(new Event("change", { bubbles: true }));
    else target.click();
  });
}
document.addEventListener("click", editorLeaveCheck, true);
document.addEventListener("change", editorLeaveCheck, true);

// 缩放：20–200 像素/秒
function editorZoom(px) {
  editorUI.px = editorClamp(Math.round(px), EDITOR_PX_MIN, EDITOR_PX_MAX);
  const studio = editorUI.studio;
  if (studio && typeof editorRenderTimeline === "function") editorRenderTimeline(studio.timeline, studio.ep);
  editorUpdatePlayhead();
}
