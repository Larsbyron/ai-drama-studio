// AI 短剧 Studio 前端。所有数据文本都用 textContent 写入，不拼接 HTML。
"use strict";

const STATUS = {
  todo: "待生成",
  generating: "生成中",
  review: "待挑片",
  done: "已选定",
};
const ASSET_LABELS = { characters: "人物", scenes: "场景", props: "道具", voices: "声音" };
const POLL_MS = 8000;

const state = { slug: null, project: null, raw: "", tab: "overview", cut: null, doc: null };
const $ = (sel) => document.querySelector(sel);

// ---------- 小工具 ----------
function h(tag, attrs = {}, children = []) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of [].concat(children)) if (c) el.append(c);
  return el;
}

function mediaUrl(path) {
  return `/media/${encodeURIComponent(state.slug)}/${path.split("/").map(encodeURIComponent).join("/")}`;
}

function timecode(sec) {
  const m = Math.floor(sec / 60);
  const s = (sec % 60).toFixed(1).padStart(4, "0");
  return `${String(m).padStart(2, "0")}:${s}`;
}

function statusChip(status) {
  return h("span", { class: `status ${status in STATUS ? status : "todo"}`, text: STATUS[status] || status });
}

function empty(text) {
  return h("p", { class: "empty", text });
}

// episodes.js 里的函数（新代码放那边，加载顺序在 shots.js 之后）；还没加载时返回 null
function modFn(name, ...args) {
  return typeof window[name] === "function" ? window[name](...args) : null;
}

// ---------- 聊天状态标记 ----------
// 服务器给每个能聊天的文件算了 chat_status：{state, updated, file, pending, count}
const CHAT_ATTENTION = ["failed", "ready", "decide"];   // 要用户处理的三种
const CHAT_URGENCY = { failed: 3, ready: 2, decide: 1 }; // 镜头标题行取最紧急的一个
const CHAT_TEXT = {
  thinking: "AI 正在回复…",
  generating: "生成中…",
  failed: "出错了，去看看",
  decide: "等你决定",
};

function chatInfo(item) {
  return item?.chat_status || { state: "idle", updated: null, file: null, pending: false, count: item?.chats || 0 };
}

function chatSeenMap() {
  if (!state.slug) return {};
  try {
    return JSON.parse(localStorage.getItem(`studio.chatSeen.${state.slug}`)) || {};
  } catch (err) {
    return {};
  }
}

function chatSeen(target, info) {
  // 服务器记的"已看过"（换浏览器也认）或"选用之后算处理过了"优先；浏览器里的记录作补充
  if (info?.seen || info?.handled) return true;
  const updated = info?.updated;
  if (updated === null || updated === undefined) return false;
  return chatSeenMap()[target] === updated;
}

// 记下"看到哪里了"：值是打开窗口时最后一条消息的 time；之后没新消息就算已看过
function markChatSeen(target, time) {
  if (!state.slug || !target || time === null || time === undefined) return false;
  const map = chatSeenMap();
  if (map[target] === time) return false;
  map[target] = time;
  localStorage.setItem(`studio.chatSeen.${state.slug}`, JSON.stringify(map));
  // 同时记到服务器上，换浏览器打开也算看过
  fetch(`/api/projects/${encodeURIComponent(state.slug)}/chat-seen`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ target }),
  }).catch(() => {});
  return true;
}

function readyText(file) {
  return /\.(png|jpe?g|webp|gif|bmp)$/i.test(file || "") ? "新图好了" : "新视频好了";
}

// 卡片 / 标题行上要显示的标签；没有要显示的返回 null
function chatDisplay(item) {
  const info = chatInfo(item);
  const st = info.state;
  if (!(st in CHAT_TEXT) && st !== "ready") return null;
  // 有待确认方案的"等你决定"永远不降级；其他三种看过以后显示灰色"已看过"
  const pending = st === "decide" && info.pending;
  // 选用了这一段之后，之前的聊天动态（包括没确认的旧方案）都算处理过了
  if (CHAT_ATTENTION.includes(st) && (info.handled || (!pending && chatSeen(item?.path, info)))) {
    return { kind: "seen", state: st, text: "已看过" };
  }
  return { kind: st, state: st, text: st === "ready" ? readyText(info.file) : CHAT_TEXT[st] };
}

const chatNeedsAttention = (item) => CHAT_ATTENTION.includes(chatDisplay(item)?.kind);

function chatTag(display) {
  if (!display) return null;
  const cls = display.kind === "seen" ? "chat-status seen" : `chat-status ${display.state}`;
  return h("span", { class: cls }, [
    h("span", { class: "chat-status-dot", "aria-hidden": "true" }),
    h("span", { class: "chat-status-text", text: display.text }),
  ]);
}

// 一个镜头里最紧急的那条（failed > ready > decide），只看"要用户处理且未看过"的
function segmentChatDisplay(seg) {
  let best = null;
  (seg?.candidates || []).forEach((c) => {
    const d = chatDisplay(c);
    if (!d || !CHAT_ATTENTION.includes(d.kind)) return;
    if (!best || CHAT_URGENCY[d.kind] > CHAT_URGENCY[best.kind]) best = d;
  });
  return best;
}

const segmentNeedsAttention = (seg) => !!segmentChatDisplay(seg);

function attentionCount(segments) {
  let n = 0;
  segments.forEach((s) => (s.candidates || []).forEach((c) => { if (chatNeedsAttention(c)) n += 1; }));
  return n;
}

async function api(path, options) {
  const resp = await fetch(path, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `请求失败（${resp.status}）`);
  return data;
}

// 在访达里打开项目里的文件夹 / 文件（文件会被选中）
function revealButton(path, label = "在访达中打开") {
  const btn = h("button", { class: "btn small reveal-btn", type: "button", text: `📂 ${label}`, title: path });
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      await api(`/api/projects/${encodeURIComponent(state.slug)}/reveal`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path }),
      });
    } catch (err) {
      alert(err.message);
    } finally {
      btn.disabled = false;
    }
  });
  return btn;
}

// ---------- 灯箱 ----------
function openLightbox(path) {
  const box = $("#lightbox");
  box.querySelector("img").src = mediaUrl(path);
  box.querySelector(".lightbox-caption").textContent = path;
  box.hidden = false;
  box.querySelector(".lightbox-close").focus();
}
function closeLightbox() {
  $("#lightbox").hidden = true;
}

function thumb(file) {
  return h("button", { class: "thumb", title: file.name, onclick: () => openLightbox(file.path) }, [
    h("img", { src: mediaUrl(file.path), alt: file.name, loading: "lazy" }),
  ]);
}

// ---------- 总览 ----------
function renderOverview(p) {
  const counts = { done: 0, review: 0, generating: 0, todo: 0 };
  p.segments.forEach((s) => (counts[s.status in counts ? s.status : "todo"] += 1));
  const total = p.segments.length;
  const openFeedback = p.feedback.filter((f) => f.status === "open").length;
  const colors = { done: "var(--green)", review: "var(--amber)", generating: "var(--blue)", todo: "var(--gray)" };

  const bar = h("div", { class: "progress-bar", role: "img", "aria-label": `分段进度：${counts.done}/${total} 已选定` },
    Object.keys(counts).map((k) => h("span", { style: `flex-grow:${counts[k]};background:${colors[k]}` })));

  const docView = h("pre", { class: "doc-view" });
  const docButtons = p.docs.map((d) =>
    h("button", { "aria-pressed": String(state.doc === d.path), text: d.name, onclick: () => { state.doc = d.path; render(); } }));
  if (state.doc) {
    docView.textContent = "读取中…";
    fetch(mediaUrl(state.doc)).then((r) => r.text()).then((t) => (docView.textContent = t))
      .catch((e) => (docView.textContent = `读取失败：${e.message}`));
  }

  return h("div", { class: "overview" }, [
    h("section", {}, [
      h("div", { class: "stat-row" }, [
        h("div", {}, [h("h3", { text: "分段进度" }),
          h("div", { class: "big-number", text: `${counts.done}` }, [h("small", { text: `/ ${total} 段已选定` })])]),
        h("div", {}, [h("h3", { text: "待处理意见" }),
          h("div", { class: "big-number", text: `${openFeedback}` }, [h("small", { text: "条" })])]),
        h("div", {}, [h("h3", { text: "成片版本" }),
          h("div", { class: "big-number", text: `${p.cuts.length}` }, [h("small", { text: "版" })])]),
      ]),
      total ? bar : empty("还没有分段。"),
      total ? h("div", { class: "legend" }, Object.keys(counts).map((k) =>
        h("span", {}, [statusChip(k), document.createTextNode(` ${counts[k]}`)]))) : null,
      h("h3", { text: "文档" }),
      state.doc ? docView : empty(p.docs.length ? "在右侧选一份文档查看。" : "还没有文档。"),
    ]),
    h("aside", {}, [h("h3", { text: "文档列表" }),
      p.docs.length ? h("ul", { class: "doc-list" }, docButtons.map((b) => h("li", {}, [b]))) : empty("—")]),
  ]);
}

// ---------- 素材库 ----------
function renderAssetCard(item) {
  const images = item.files.filter((f) => f.kind === "image");
  const audios = item.files.filter((f) => f.kind === "audio");
  const videos = item.files.filter((f) => f.kind === "video");
  return h("article", { class: "asset-card" }, [
    h("h4", { text: item.name }),
    images.length ? h("div", { class: `thumbs ${images.length === 1 ? "single" : ""}` }, images.map(thumb)) : null,
    ...audios.map((a) => h("div", {}, [h("audio", { src: mediaUrl(a.path), controls: true, preload: "none" }),
      h("div", { class: "file-name", text: a.name })])),
    ...videos.map((v) => {
      const display = chatDisplay(v);
      return h("div", { class: "asset-video-row" }, [
        h("button", { class: "btn small", title: chatButtonTitle(v, display),
          onclick: () => openViewer([{ path: v.path, label: stem(v.name), kind: "video", chat_status: v.chat_status }],
            0, item.name) }, [
          document.createTextNode("▶ 放大看 / 聊天"), chatTag(display),
        ]),
        h("span", { class: "file-name", text: v.name })]);
    }),
  ]);
}

function renderAssets(p) {
  return h("div", {}, Object.entries(ASSET_LABELS).map(([key, label]) => {
    const items = p.assets[key] || [];
    return h("section", {}, [
      h("h3", { text: `${label} · ${items.length}` }),
      items.length ? h("div", { class: "asset-grid" }, items.map(renderAssetCard)) : empty(`还没有${label}素材。`),
    ]);
  }));
}

// ---------- 分段 ----------
const stem = (name) => name.replace(/\.[^.]+$/, "");
const isChosen = (seg, c) => !!seg.chosen && (seg.chosen === c.name || seg.chosen === stem(c.name));

function naturalCompare(a, b) {
  const ta = String(a).match(/\d+|\D+/g) || [];
  const tb = String(b).match(/\d+|\D+/g) || [];
  for (let i = 0; i < Math.min(ta.length, tb.length); i += 1) {
    const x = ta[i];
    const y = tb[i];
    const nx = /^\d+$/.test(x);
    const ny = /^\d+$/.test(y);
    if (nx && ny) {
      const d = Number(x) - Number(y);
      if (d) return d;
    } else if (nx !== ny) {
      return nx ? -1 : 1;
    } else {
      const d = x.toLowerCase().localeCompare(y.toLowerCase());
      if (d) return d;
    }
  }
  return ta.length - tb.length;
}

// 段落属于哪一集：数字集数返回数字，没有 episode（母版测试之类）算"测试"
function segmentEpisode(seg) {
  return typeof seg.episode === "number" && Number.isInteger(seg.episode) && seg.episode > 0 ? seg.episode : null;
}

function chosenCandidate(seg) {
  if (!seg.chosen) return null;
  return seg.candidates.find((c) => isChosen(seg, c)) || null;
}

function timelineOf(p, episode) {
  const raw = (p.timelines || {})[String(episode)] || {};
  return {
    order: Array.isArray(raw.order) ? raw.order : [],
    hidden: Array.isArray(raw.hidden) ? raw.hidden : [],
  };
}

// 分镜清单：p.storyboard = {"1": [{id, time, title, scene, summary, post, ...}]}
function storyboardShots(p, episode) {
  const list = (p.storyboard || {})[String(episode)];
  return Array.isArray(list) ? list : [];
}

function storyboardEpisodes(p) {
  return Object.keys(p.storyboard || {})
    .filter((k) => /^\d+$/.test(k) && Array.isArray(p.storyboard[k]) && p.storyboard[k].length)
    .map(Number)
    .filter((n) => n > 0);
}

// 集数按钮 = 文档里的集数 ∪ segments 里出现过的 episode ∪ 有镜头的分镜集数
function episodeNumbers(p) {
  const numbers = new Set((p.episodes || []).map((e) => Number(e.n))
    .filter((n) => Number.isInteger(n) && n > 0));
  p.segments.map(segmentEpisode).filter((n) => n !== null).forEach((n) => numbers.add(n));
  storyboardEpisodes(p).forEach((n) => numbers.add(n));
  return [...numbers].sort((a, b) => a - b);
}

const hasVideos = (seg) => !!seg && seg.candidates.length > 0;

// 这一集轨道上的段落：只算视频、只算已选中的；分镜里有的按分镜顺序，没有的按 ID 自然顺序补在后面
function trackItems(p, episode) {
  const shotOrder = new Map(storyboardShots(p, episode).map((s, i) => [s.id, i]));
  const segments = p.segments
    .filter((s) => segmentEpisode(s) === episode)
    .sort((a, b) => {
      const ia = shotOrder.has(a.id) ? shotOrder.get(a.id) : Infinity;
      const ib = shotOrder.has(b.id) ? shotOrder.get(b.id) : Infinity;
      if (ia !== ib) {
        if (ia === Infinity) return 1;
        if (ib === Infinity) return -1;
        return ia - ib;
      }
      return naturalCompare(a.id, b.id);
    });
  const byId = new Map(segments.map((s) => [s.id, s]));
  const { order, hidden } = timelineOf(p, episode);
  const hiddenSet = new Set(hidden);
  const seen = new Set();
  const items = [];
  const push = (seg) => {
    if (!seg || seen.has(seg.id) || hiddenSet.has(seg.id)) return;
    const cand = chosenCandidate(seg);
    if (!cand) return;
    seen.add(seg.id);
    items.push({ segId: seg.id, path: cand.path, name: cand.name, label: stem(cand.name), title: seg.title || "" });
  };
  order.forEach((id) => push(byId.get(id)));
  segments.forEach(push);
  return items;
}

async function choose(seg, c) {
  const file = isChosen(seg, c) ? null : c.name;
  try {
    const saved = await api(`/api/projects/${encodeURIComponent(state.slug)}/choose`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ segment: seg.id, file }),
    });
    seg.chosen = saved.chosen || null;
    seg.status = saved.status;
    state.raw = JSON.stringify(state.project);
    if (!$("#viewer").hidden) renderViewer();
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
  } catch (err) {
    uiAlert(`没有保存成功：${err.message}`);
  }
}

function segmentItems(seg) {
  return seg.candidates.map((c) => ({ path: c.path, label: stem(c.name), kind: "video", seg, cand: c,
    chat_status: c.chat_status }));
}

function toggleInline(video) {
  if (video.paused) {
    // 同一时间只播一条；整片预览也让位
    document.querySelectorAll(".cand-poster video").forEach((v) => { if (v !== video) v.pause(); });
    if (track.el && !track.el.paused) pauseTrack();
    const playing = video.play();
    if (playing) playing.catch(() => {});
  } else {
    video.pause();
  }
}

// ---------- 每条视频的提示词（看 + 改） ----------
const REROLL_PREFIX = "请按我改好的提示词重拍这一条（首帧、参考图、时长沿用原来的；如果我改得有问题，先指出来再给方案）：\n\n";

function genMetaRows(gen) {
  const dur = gen.duration === null || gen.duration === undefined || gen.duration === ""
    ? "—" : `${gen.duration} 秒`;
  const rows = [
    ["模型", gen.model || "—"],
    ["时长", dur],
    ["分辨率", gen.resolution || "—"],
    ["生成时间", gen.time ? String(gen.time).replace("T", " ") : "—"],
  ];
  return h("dl", { class: "gen-meta" },
    rows.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: String(v) })]));
}

function promptBody(seg, c, index) {
  const gen = c.gen;
  const body = h("div", { class: "gen-body" });
  if (!gen) {
    body.append(h("p", { class: "gen-empty", text: "没有找到这条的生成记录" }));
    return body;
  }
  const promptText = gen.prompt || "";

  function showView() {
    body.replaceChildren(genMetaRows(gen), h("div", { class: "gen-view" }, [
      h("pre", { class: "gen-prompt", text: promptText }),
      h("button", { class: "btn small", text: "改这段提示词", onclick: showEdit }),
    ]));
  }

  function showEdit() {
    const ta = h("textarea", { class: "gen-edit", maxlength: "5000", "aria-label": "改这段提示词" });
    ta.value = promptText;
    const msg = h("span", { class: "hint" });
    const reroll = h("button", { class: "btn primary small", text: "用改好的提示词重拍（先让 AI 检查）" });
    reroll.addEventListener("click", () => {
      const text = ta.value.trim();
      if (text === promptText.trim()) {
        msg.textContent = "提示词没有改动";
        msg.style.color = "var(--red)";
        return;
      }
      showView();
      // 不直接花钱：打开放大看 + 聊天，并自动把改好的提示词发过去，之后走已有的检查 / 确认流程
      openViewer(segmentItems(seg), index, `${seg.id} ${seg.title || ""}`.trim(),
        { message: `${REROLL_PREFIX}${text}` });
    });
    body.replaceChildren(genMetaRows(gen), h("div", { class: "gen-edit-box" }, [
      ta,
      h("div", { class: "form-row" }, [
        reroll,
        h("button", { class: "btn small", text: "取消", onclick: showView }),
      ]),
      msg,
    ]));
    ta.focus();
  }

  showView();
  return body;
}

function promptDetails(seg, c, index, final) {
  const summary = final ? `最终用的提示词（${c.name}）▾` : "提示词 ▾";
  return h("details", { class: "gen-details" }, [
    h("summary", { text: summary }),
    promptBody(seg, c, index),
  ]);
}

// ---------- 候选视频的横向滑动条 ----------
const candObservers = [];

function stopCandObservers() {
  candObservers.splice(0).forEach((ro) => ro.disconnect());
}

function setupCandScroller(shell) {
  const list = shell.querySelector(".candidates");
  const prev = shell.querySelector(".cand-arrow.prev");
  const next = shell.querySelector(".cand-arrow.next");
  if (!list || !prev || !next) return;
  const step = () => {
    const card = list.querySelector(".candidate");
    const gap = parseFloat(getComputedStyle(list).columnGap) || 18;
    return (card ? card.offsetWidth : 236) + gap;
  };
  prev.addEventListener("click", () => list.scrollBy({ left: -step(), behavior: "smooth" }));
  next.addEventListener("click", () => list.scrollBy({ left: step(), behavior: "smooth" }));

  const update = () => {
    const max = list.scrollWidth - list.clientWidth;
    const overflow = max > 2;
    prev.hidden = !overflow;
    next.hidden = !overflow;
    prev.disabled = !overflow || list.scrollLeft <= 2;
    next.disabled = !overflow || list.scrollLeft >= max - 2;
  };
  // 这里不监听 wheel：竖向滚轮照常滚整个页面，触控板左右滑动走浏览器默认的横向滚动
  list.addEventListener("scroll", update, { passive: true });
  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(update);
    ro.observe(list);
    ro.observe(shell);
    candObservers.push(ro);
  }

  // 页面打开时，把已选用的那条滚到这一排里看得见的位置（只滚这一排，不动整页）
  requestAnimationFrame(() => {
    const chosen = list.querySelector(".candidate.chosen");
    if (chosen) {
      const listRect = list.getBoundingClientRect();
      const cardRect = chosen.getBoundingClientRect();
      if (cardRect.left < listRect.left || cardRect.right > listRect.right) {
        list.scrollLeft += cardRect.left - listRect.left - 12;
      }
    }
    update();
  });
}

function chatButtonTitle(item, display) {
  const count = chatInfo(item).count;
  const parts = ["全屏播放，并和 AI 聊这条"];
  if (display) parts.push(display.text);
  if (count) parts.push(`聊天记录 ${count} 条`);
  return parts.join(" · ");
}

function renderCandidate(seg, c, index) {
  const chosen = isChosen(seg, c);
  const open = () => openViewer(segmentItems(seg), index, `${seg.id} ${seg.title || ""}`.trim());
  const display = chatDisplay(c);
  const hint = h("span", { class: "play", text: "▶ 播放" });
  // #t=0.1 让浏览器把第一帧当封面
  const video = h("video", { src: `${mediaUrl(c.path)}#t=0.1`, preload: "metadata", playsinline: true });
  const poster = h("div", {
    class: "cand-poster", role: "button", tabindex: "0", title: "点一下原地播放 / 暂停",
    "aria-label": `播放 ${stem(c.name)}`,
    onclick: () => toggleInline(video),
    onkeydown: (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleInline(video); }
    },
  }, [video, hint]);
  video.addEventListener("play", () => { poster.classList.add("playing"); hint.textContent = "❚❚ 暂停"; });
  video.addEventListener("pause", () => { poster.classList.remove("playing"); hint.textContent = "▶ 播放"; });
  video.addEventListener("ended", () => { poster.classList.remove("playing"); hint.textContent = "▶ 播放"; });
  return h("article", { class: `candidate ${chosen ? "chosen" : ""}` }, [
    h("div", { class: "cand-label" }, [
      h("span", { class: "name", text: stem(c.name), title: c.name }),
      chosen ? h("span", { class: "chosen-badge", text: "已选用" }) : null,
    ]),
    poster,
    h("div", { class: "cand-actions" }, [
      h("button", { class: `btn choose ${chosen ? "chosen" : "primary"}`, text: chosen ? "✓ 已选用" : "选用这条",
        title: chosen ? "再点一次取消选用" : "选这条进成片", onclick: () => choose(seg, c) }),
      h("button", { class: "btn", text: "放大看", title: "全屏播放，并和 AI 聊这条", onclick: open }),
      h("button", { class: `btn chat-btn${display ? " has-status" : ""}`,
        title: chatButtonTitle(c, display), "aria-label": `聊天${display ? `（${display.text}）` : ""}`,
        onclick: open }, display ? chatTag(display) : document.createTextNode("聊天")),
    ]),
    promptDetails(seg, c, index, false),
  ]);
}

// 页面顶部集数按钮：segments 里出现过的集数 + 分镜里有的集数，升序，最后是"测试"
function episodeValue(p) {
  const values = [...episodeNumbers(p).map(String), "test"];
  const key = `studio.episode.${p.slug}`;
  const saved = localStorage.getItem(key);
  const value = values.includes(saved) ? saved : values[0];
  localStorage.setItem(key, value);
  return value;
}

// 分镜里的内容说明：太长就折两行，点"展开"看全
function summaryBlock(text) {
  if (!text) return null;
  const p = h("p", { class: "shot-summary", text });
  if (text.length <= 70) return h("div", { class: "shot-summary-row" }, [p]);
  p.classList.add("collapsed");
  const btn = h("button", {
    class: "link-btn", text: "展开",
    onclick: () => {
      const folded = p.classList.toggle("collapsed");
      btn.textContent = folded ? "展开" : "收起";
    },
  });
  return h("div", { class: "shot-summary-row" }, [p, btn]);
}

function renderSegmentSection(seg, shot) {
  const chosen = chosenCandidate(seg);
  const chosenIndex = chosen ? seg.candidates.indexOf(chosen) : -1;
  const list = h("div", { class: "candidates" }, seg.candidates.map((c, i) => renderCandidate(seg, c, i)));
  const shell = h("div", { class: "cand-scroll" }, [
    h("button", { class: "cand-arrow prev", type: "button", text: "‹", title: "向左看更多候选",
      "aria-label": "向左看更多候选", hidden: true }),
    list,
    h("button", { class: "cand-arrow next", type: "button", text: "›", title: "向右看更多候选",
      "aria-label": "向右看更多候选", hidden: true }),
  ]);
  setupCandScroller(shell);
  return h("section", { class: "segment", id: `seg-${seg.id}` }, [
    h("div", { class: "segment-head" }, [
      h("span", { class: "seg-id", text: seg.id }),
      shot ? h("span", { class: "seg-time", text: shot.time }) : null,
      h("span", { class: "seg-title", text: (shot && shot.title) || seg.title || "" }),
      selectedFrameThumbs(seg),
      chatTag(segmentChatDisplay(seg)),
      statusChip(seg.status),
      h("span", { class: "seg-count", text: `共 ${seg.candidates.length} 条` }),
      revealButton(`segments/${seg.id}`, "打开镜头文件夹"),
    ]),
    chosen ? promptDetails(seg, chosen, chosenIndex, true) : null,
    shot ? summaryBlock(shot.summary) : null,
    seg.note ? h("p", { class: "segment-note", text: seg.note }) : null,
    shotActionsRow(seg, shot),
    shotVisualsRow(seg, shot),
    shell,
  ]);
}

// 还没拍 / 后期做的镜头：虚线卡片 + 9:16 空白框，版面和有视频的候选卡对齐。
// 这一镜已经有画面（已生成的图 / 参考图）时，拿第一张当空白框的背景，一眼看到大概长什么样。
function renderPlaceholder(shot, seg) {
  const post = !!shot.post;
  const poster = shotPosterPath(seg);
  const frame = h("div", { class: "placeholder-frame" }, [h("span", { text: post ? "后期做" : "还没有视频" })]);
  if (poster) {
    frame.classList.add("has-poster");
    frame.style.backgroundImage = `url("${mediaUrl(poster)}")`;
  }
  return h("section", { class: `segment placeholder${post ? " post" : ""}` }, [
    h("div", { class: "segment-head" }, [
      h("span", { class: "seg-id", text: shot.id }),
      h("span", { class: "seg-time", text: shot.time }),
      h("span", { class: "seg-title", text: shot.title }),
      selectedFrameThumbs(seg),
      h("span", { class: `shot-tag ${post ? "post" : "missing"}`, text: post ? "后期做（不用生成视频）" : "还没拍" }),
    ]),
    h("div", { class: "placeholder-body" }, [
      frame,
      h("div", { class: "placeholder-info" }, [summaryBlock(shot.summary)]),
    ]),
    post ? null : shotActionsRow(seg, shot),
    shotVisualsRow(seg, shot),
  ]);
}

function storyboardProgressText(shots, segments, episode) {
  const byId = new Map(segments.map((s) => [s.id, s]));
  let withVideo = 0;
  let chosen = 0;
  let missing = 0;
  let post = 0;
  shots.forEach((shot) => {
    if (shot.post) { post += 1; return; }
    const seg = byId.get(shot.id);
    if (hasVideos(seg)) {
      withVideo += 1;
      if (chosenCandidate(seg)) chosen += 1;
    } else {
      missing += 1;
    }
  });
  return `第${episode}集：分镜 ${shots.length} 个镜头 · 有视频 ${withVideo} · 已选定 ${chosen} · `
    + `还没拍 ${missing} · 后期做 ${post}`;
}

// AI 正在回复 / 正在生成：这个镜头的镜头聊天、任何一条视频或画面的聊天处于 thinking / generating
const BUSY_STATES = new Set(["thinking", "generating"]);
function segmentBusy(seg) {
  if (!seg) return false;
  const busy = (x) => BUSY_STATES.has(x?.chat_status?.state);
  return busy(seg) || (seg.candidates || []).some(busy) || (seg.frames || []).some(busy);
}

function renderStoryboardSegments(p, episode, inEpisode) {
  const shots = storyboardShots(p, episode);
  const segments = p.segments.filter(inEpisode);
  const byId = new Map(segments.map((s) => [s.id, s]));
  const shotIds = new Set(shots.map((s) => s.id));
  const extras = segments.filter((s) => !shotIds.has(s.id)).sort((a, b) => naturalCompare(a.id, b.id));
  const filter = state.segFilter;
  const out = [];

  if (filter === "all" || filter === "unshot" || filter === "mine" || filter === "busy") {
    const groups = [];
    let group = null;
    shots.forEach((shot) => {
      const seg = byId.get(shot.id);
      const video = hasVideos(seg);
      if (filter === "unshot" && (shot.post || video)) return;
      if (filter === "mine" && !(video && segmentNeedsAttention(seg))) return;
      if (filter === "busy" && !segmentBusy(seg)) return;
      const scene = shot.scene || "未标注场次";
      if (!group || group.scene !== scene) {
        group = { scene, units: [] };
        groups.push(group);
      }
      group.units.push({ shot, seg, video });
    });
    groups.forEach((g) => {
      out.push(h("h3", { class: "scene-heading", text: g.scene }));
      g.units.forEach((u) => out.push(u.video ? renderSegmentSection(u.seg, u.shot) : renderPlaceholder(u.shot, u.seg)));
    });
    const extraShown = filter === "mine" ? extras.filter(segmentNeedsAttention)
      : filter === "busy" ? extras.filter(segmentBusy) : filter === "all" ? extras : [];
    if (extraShown.length) {
      out.push(h("h3", { class: "scene-heading", text: "分镜外的镜头" }));
      extraShown.forEach((seg) => out.push(renderSegmentSection(seg, null)));
    }
    if (!out.length) {
      const text = filter === "unshot" ? "这一集没有还没拍的镜头。"
        : filter === "mine" ? "这一集没有等你处理的镜头。"
        : filter === "busy" ? "这一集现在没有 AI 正在回复或生成的镜头。" : `第${episode}集这个筛选下没有分段。`;
      out.push(empty(text));
    }
    return out;
  }

  // 待挑片 / 已选定：只列已经有视频、状态对得上的镜头，按分镜顺序
  shots.forEach((shot) => {
    const seg = byId.get(shot.id);
    if (hasVideos(seg) && seg.status === filter) out.push(renderSegmentSection(seg, shot));
  });
  extras.filter((s) => hasVideos(s) && s.status === filter).forEach((seg) => out.push(renderSegmentSection(seg, null)));
  if (!out.length) out.push(empty(`第${episode}集这个筛选下没有分段。`));
  return out;
}

function renderSegments(p) {
  const numbers = episodeNumbers(p);
  if (!p.segments.length && !numbers.length) return empty("还没有分段。拆完剧本后，分段表会出现在这里。");
  const episode = episodeValue(p);
  state.segEpisode = episode;
  const inEpisode = (s) => (episode === "test" ? segmentEpisode(s) === null : segmentEpisode(s) === Number(episode));

  const episodeBar = h("div", { class: "episode-bar", role: "group", "aria-label": "选集" }, [
    ...[...numbers.map(String), "test"].map((value) => h("button", {
      class: "btn episode", "aria-pressed": String(episode === value), "data-episode": value,
      text: value === "test" ? "测试" : `第${value}集`,
      onclick: () => {
        localStorage.setItem(`studio.episode.${p.slug}`, value);
        stopTrack();
        render();
      },
    })),
    modFn("newEpisodeButton", p),
    h("span", { class: "episode-bar-spacer" }),
    batchEpisodeButton(p, episode),
  ]);
  const episodeExtras = [modFn("newEpisodeForm", p), modFn("episodeChatBar", p, episode)].filter(Boolean);

  const filters = { all: "全部", mine: "等我处理", busy: "AI 在处理", review: "待挑片", done: "已选定", unshot: "还没拍" };
  state.segFilter = state.segFilter || "all";
  const shots = episode === "test" ? [] : storyboardShots(p, episode);
  const segments = p.segments.filter(inEpisode).sort((a, b) => naturalCompare(a.id, b.id));
  const attention = attentionCount(segments);
  const bar = h("div", { class: "seg-filter", role: "group", "aria-label": "筛选分段" },
    Object.entries(filters).map(([k, label]) => {
      // "AI 在处理"按钮带上当前数量，有的时候加一个蓝色呼吸点
      const busyCount = k === "busy" ? p.segments.filter(inEpisode).filter(segmentBusy).length : 0;
      return h("button", { class: `btn small${k === "busy" && busyCount ? " has-busy" : ""}`,
        "aria-pressed": String(state.segFilter === k),
        title: k === "busy" ? "只看 AI 正在回复或正在生成的镜头" : undefined,
        text: k === "busy" && busyCount ? `${label} · ${busyCount}` : label,
        onclick: () => { state.segFilter = k; render(); } });
    }));

  let body;
  if (shots.length) {
    body = renderStoryboardSegments(p, episode, inEpisode);
  } else {
    const shown = segments.filter((s) => {
      if (!s.candidates.length) return false;
      if (state.segFilter === "all") return true;
      if (state.segFilter === "mine") return segmentNeedsAttention(s);
      if (state.segFilter === "busy") return segmentBusy(s);
      return s.status === state.segFilter;
    });
    const emptyText = state.segFilter === "mine"
      ? (episode === "test" ? "测试镜头下没有等你处理的候选。" : `第${episode}集没有等你处理的候选。`)
      : (episode === "test" ? "测试镜头下没有可挑的候选。" : `第${episode}集这个筛选下没有分段。`);
    body = [
      shown.length ? null : empty(emptyText),
      ...shown.map((s) => renderSegmentSection(s, null)),
    ];
  }

  // 文档里有、但还没有分镜的集：显示说明块，不显示轨道
  const docEpisode = episode === "test" ? null
    : (p.episodes || []).find((e) => Number(e.n) === Number(episode)) || null;
  const noStoryboard = !!docEpisode && !shots.length;
  if (noStoryboard) {
    body = [
      modFn("renderNoStoryboard", p, episode),
      ...segments.filter((s) => s.candidates.length).map((s) => renderSegmentSection(s, null)),
    ].filter(Boolean);
  }

  const panel = episode === "test" || !shots.length ? null : renderTrackPanel(p, Number(episode));
  const progress = shots.length ? h("p", { class: "episode-progress" }, [
    document.createTextNode(storyboardProgressText(shots, segments, episode)),
    attention ? h("button", { class: "link-btn episode-attention", text: `· 等你处理 ${attention} 条`,
      onclick: () => { state.segFilter = "mine"; render(); } }) : null,
  ]) : null;
  return h("div", { class: "segments-view" }, [
    episodeBar,
    ...episodeExtras,
    progress,
    noStoryboard || episode === "test" ? null
      : h("div", { class: "batch-panel-host" }, [renderBatchPanel(p, Number(episode))]),
    noStoryboard ? null : bar,
    ...body,
    panel,
  ]);
}

// ---------- 轨道（时间线预览） ----------
const track = {
  el: null, key: "", episode: null, items: [], index: 0, offsets: [], total: 0,
  durations: {}, playing: false, pendingTime: null, pendingPlay: false,
  head: null, timeLabel: null, playBtn: null, titleEl: null, blocks: null, blockEls: [],
  scrub: null, scrubFill: null, dragId: null,
};

function trackDur(item) {
  const d = track.durations[item.path];
  return Number.isFinite(d) && d > 0 ? d : 5; // 读不到时长先按 5 秒估
}

function trackLayout() {
  const offsets = [];
  let total = 0;
  track.items.forEach((item) => {
    offsets.push(total);
    total += trackDur(item);
  });
  track.offsets = offsets;
  track.total = total;
  return total;
}

function durationText(sec) {
  const total = Math.max(0, Math.round(sec));
  return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
}

function trackTitleText() {
  return `第${track.episode}集 成片预览 · 共 ${track.items.length} 段 · 约 ${durationText(track.total)}`;
}

function trackTime() {
  const v = track.el;
  if (!v || !track.items.length) return 0;
  const index = Math.min(track.index, track.items.length - 1);
  const within = v.dataset.path === track.items[index].path ? v.currentTime || 0 : 0;
  return (track.offsets[index] || 0) + within;
}

function updateTrackHead() {
  const total = track.total || 0;
  const time = Math.min(trackTime(), total);
  const pct = total ? (time / total) * 100 : 0;
  if (track.head) track.head.style.left = `${pct}%`;
  if (track.scrubFill) track.scrubFill.style.width = `${pct}%`;
  if (track.scrub) {
    track.scrub.setAttribute("aria-valuemin", "0");
    track.scrub.setAttribute("aria-valuemax", total.toFixed(1));
    track.scrub.setAttribute("aria-valuenow", time.toFixed(1));
  }
  if (track.timeLabel) track.timeLabel.textContent = `${timecode(time)} / ${timecode(total)}`;
}

function syncTrackButtons() {
  if (!track.playBtn) return;
  const playing = !!track.el && !track.el.paused && !!track.el.dataset.path;
  const atEnd = track.total > 0 && trackTime() >= track.total - 0.1;
  const atStart = trackTime() < 0.05;
  track.playBtn.textContent = playing ? "❚❚ 暂停" : atEnd ? "↻ 从头播放" : atStart ? "▶ 播放整片" : "▶ 继续";
}

function updateTrackWidths() {
  if (track.titleEl && track.episode !== null && !document.querySelector(".track-panel.editor-pane")) {
    track.titleEl.textContent = trackTitleText();
  }
  track.blockEls.forEach((el, i) => {
    const item = track.items[i];
    if (!item) return;
    const dur = trackDur(item);
    el.style.flexGrow = String(dur);
    el.title = `${item.segId} ${item.name} · 约 ${dur.toFixed(1)} 秒（点一下跳到这段开头）`;
  });
  updateTrackHead();
  syncTrackButtons();
}

function onTrackMeta() {
  const v = track.el;
  const path = v.dataset.path;
  if (path && Number.isFinite(v.duration) && v.duration > 0) {
    track.durations[path] = v.duration;
    trackLayout();
    updateTrackWidths();
  }
  if (track.pendingTime !== null) {
    const t = track.pendingTime;
    track.pendingTime = null;
    const max = Number.isFinite(v.duration) && v.duration > 0 ? v.duration - 0.02 : t;
    try { v.currentTime = Math.max(0, Math.min(t, max)); } catch (err) { /* 浏览器可能还没准备好 */ }
  }
  if (track.pendingPlay) {
    track.pendingPlay = false;
    v.play().catch(() => {});
  }
  updateTrackHead();
}

function onTrackEnded() {
  if (track.index + 1 < track.items.length) {
    track.playing = true;
    loadTrackItem(track.index + 1, 0, true);
  } else {
    track.playing = false;
    syncTrackButtons();
    updateTrackHead();
  }
}

function trackVideoEl() {
  if (track.el) return track.el;
  const v = h("video", { class: "track-video", playsinline: true, preload: "metadata", "aria-label": "整片预览" });
  v.addEventListener("timeupdate", updateTrackHead);
  v.addEventListener("play", syncTrackButtons);
  v.addEventListener("pause", syncTrackButtons);
  v.addEventListener("loadedmetadata", onTrackMeta);
  v.addEventListener("ended", onTrackEnded);
  v.addEventListener("click", () => (v.paused ? playTrack() : pauseTrack()));
  track.el = v;
  return v;
}

function loadTrackItem(index, within, autoplay) {
  const item = track.items[index];
  if (!item) return;
  track.index = index;
  const v = trackVideoEl();
  if (v.dataset.path === item.path) {
    const dur = Number.isFinite(v.duration) && v.duration > 0 ? v.duration : trackDur(item);
    v.currentTime = Math.max(0, Math.min(within, Math.max(0, dur - 0.02)));
    if (autoplay && v.paused) v.play().catch(() => {});
    updateTrackHead();
    return;
  }
  track.pendingTime = within;
  track.pendingPlay = !!autoplay;
  v.dataset.path = item.path;
  v.src = mediaUrl(item.path);
  v.load();
}

function seekTrack(time) {
  if (!track.items.length) return;
  trackLayout();
  const t = Math.max(0, Math.min(time, Math.max(0, track.total - 0.02)));
  let index = 0;
  for (let i = 0; i < track.items.length; i += 1) if (track.offsets[i] <= t) index = i;
  loadTrackItem(index, t - track.offsets[index], track.playing);
  updateTrackHead();
  syncTrackButtons();
}

function playTrack() {
  if (!trackExpanded()) setTrackExpanded(true);
  if (!track.items.length) return;
  document.querySelectorAll(".cand-poster video").forEach((v) => v.pause());
  trackLayout();
  const v = trackVideoEl();
  const atEnd = track.total > 0 && trackTime() >= track.total - 0.1;
  track.playing = true;
  if (atEnd || !v.dataset.path) loadTrackItem(0, 0, true);
  else if (v.dataset.path === track.items[track.index]?.path) v.play().catch(() => {});
  else loadTrackItem(track.index, 0, true);
  syncTrackButtons();
}

function pauseTrack() {
  track.playing = false;
  track.el?.pause();
  syncTrackButtons();
}

function stopTrack() {
  track.playing = false;
  track.el?.pause();
  track.index = 0;
  track.pendingTime = 0;
  track.pendingPlay = false;
  track.key = "";
  syncTrackButtons();
}

function syncTrackItems(items, episode) {
  const key = `${episode}|${items.map((i) => `${i.segId}:${i.path}`).join(",")}`;
  track.episode = episode;
  if (key === track.key) {
    track.items = items;
    trackLayout();
    return;
  }
  track.playing = false;
  track.el?.pause();
  track.key = key;
  track.items = items;
  track.index = 0;
  track.pendingTime = 0;
  track.pendingPlay = false;
  trackLayout();
  const v = trackVideoEl();
  if (!items.length) {
    v.pause();
    v.removeAttribute("src");
    v.dataset.path = "";
    v.load();
  } else {
    loadTrackItem(0, 0, false); // 先摆出第一段第一帧
  }
}

async function saveTimeline(episode, order, hidden) {
  const p = state.project;
  try {
    const saved = await api(`/api/projects/${encodeURIComponent(state.slug)}/timeline`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ episode, order, hidden }),
    });
    p.timelines = p.timelines || {};
    p.timelines[String(episode)] = { order: saved.order, hidden: saved.hidden };
    state.raw = JSON.stringify(p);
    track.key = "";
    stopTrack();
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
  } catch (err) {
    uiAlert(`轨道没有保存成功：${err.message}`);
  }
}

function saveTimelineOrder(episode, order) {
  const { hidden } = timelineOf(state.project, episode);
  return saveTimeline(episode, order, hidden);
}

function reorderTrack(dragId, targetId, after) {
  const ids = track.items.map((i) => i.segId).filter((id) => id !== dragId);
  if (targetId === null) {
    ids.push(dragId);
  } else {
    const at = ids.indexOf(targetId);
    if (at < 0) return;
    ids.splice(after ? at + 1 : at, 0, dragId);
  }
  saveTimelineOrder(track.episode, ids);
}

function cleanupTrackDrag() {
  track.dragId = null;
  document.querySelectorAll(".track-block.dragging, .track-block.drop-after")
    .forEach((el) => el.classList.remove("dragging", "drop-after"));
}

function hideTrackItem(episode, segId) {
  const order = track.items.map((i) => i.segId).filter((id) => id !== segId);
  const hidden = [...new Set([...timelineOf(state.project, episode).hidden, segId])];
  saveTimeline(episode, order, hidden);
}

function bindScrub(scrub, blocksEl) {
  let dragging = false;
  const seekAt = (e) => {
    if (!track.items.length) return;
    const rect = blocksEl.getBoundingClientRect();
    const width = blocksEl.scrollWidth || rect.width || 1;
    const x = e.clientX - rect.left + blocksEl.scrollLeft;
    seekTrack(Math.min(1, Math.max(0, x / width)) * (track.total || 0));
  };
  scrub.addEventListener("pointerdown", (e) => {
    dragging = true;
    scrub.setPointerCapture?.(e.pointerId);
    seekAt(e);
    e.preventDefault();
  });
  scrub.addEventListener("pointermove", (e) => { if (dragging) seekAt(e); });
  scrub.addEventListener("pointerup", () => { dragging = false; });
  scrub.addEventListener("pointercancel", () => { dragging = false; });
  scrub.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    seekTrack(trackTime() + (e.key === "ArrowLeft" ? -1 : 1));
  });
}

function renderTrackBlock(episode, item, index) {
  const dur = trackDur(item);
  const thumb = h("video", {
    class: "track-block-thumb", src: `${mediaUrl(item.path)}#t=0.1`, draggable: "false",
    preload: "metadata", muted: true, playsinline: true, "aria-hidden": "true",
  });
  thumb.addEventListener("loadedmetadata", () => {
    if (Number.isFinite(thumb.duration) && thumb.duration > 0) {
      track.durations[item.path] = thumb.duration;
      trackLayout();
      updateTrackWidths();
    }
  });
  const block = h("div", {
    class: "track-block", draggable: "true", "data-seg": item.segId,
    style: `flex-grow:${dur}`,
    title: `${item.segId} ${item.name} · 约 ${dur.toFixed(1)} 秒（点一下跳到这段开头）`,
    onclick: () => seekTrack(track.offsets[index] || 0),
  }, [
    thumb,
    h("div", { class: "track-block-text" }, [
      h("span", { class: "track-block-id", text: item.segId }),
      h("span", { class: "track-block-name", text: item.label }),
    ]),
    h("button", {
      class: "track-block-x", text: "✕", draggable: "false", title: "移出轨道（不改选用、不删文件）",
      "aria-label": `把 ${item.segId} 移出轨道`,
      onclick: (e) => { e.stopPropagation(); hideTrackItem(episode, item.segId); },
    }),
  ]);
  block.addEventListener("dragstart", (e) => {
    track.dragId = item.segId;
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", item.segId); } catch (err) { /* 忽略 */ }
    block.classList.add("dragging");
  });
  block.addEventListener("dragover", (e) => {
    if (!track.dragId || track.dragId === item.segId) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const rect = block.getBoundingClientRect();
    block.classList.toggle("drop-after", e.clientX > rect.left + rect.width / 2);
  });
  block.addEventListener("dragleave", () => block.classList.remove("drop-after"));
  block.addEventListener("drop", (e) => {
    if (!track.dragId) return;
    e.preventDefault();
    e.stopPropagation();
    const rect = block.getBoundingClientRect();
    const after = e.clientX > rect.left + rect.width / 2;
    const dragId = track.dragId;
    cleanupTrackDrag();
    if (dragId !== item.segId) reorderTrack(dragId, item.segId, after);
  });
  block.addEventListener("dragend", cleanupTrackDrag);
  return block;
}

function renderTrackPanel(p, episode) {
  const items = trackItems(p, episode);
  syncTrackItems(items, episode);
  trackLayout();

  const video = trackVideoEl();
  track.titleEl = h("div", { class: "track-heading", text: trackTitleText() });
  track.timeLabel = h("span", { class: "track-timecode",
    text: `${timecode(trackTime())} / ${timecode(track.total)}` });
  track.playBtn = h("button", { class: "btn primary track-play-btn", text: "▶ 播放整片",
    onclick: () => (track.playing && track.el && !track.el.paused ? pauseTrack() : playTrack()) });
  syncTrackButtons();

  const blocksEl = h("div", { class: "track-blocks" });
  track.scrubFill = h("div", { class: "track-scrub-fill", "aria-hidden": "true" });
  const scrub = h("div", { class: "track-scrub", role: "slider", tabindex: "0",
    "aria-label": "播放进度：点或拖动跳转" }, [track.scrubFill]);
  track.scrub = scrub;
  bindScrub(scrub, blocksEl);

  track.head = h("div", { class: "track-head", "aria-hidden": "true" });
  track.blockEls = [];
  const blocks = items.map((item, i) => {
    const block = renderTrackBlock(episode, item, i);
    track.blockEls.push(block);
    return block;
  });
  track.blocks = blocksEl;
  const trackLine = h("div", { class: "track-track" }, items.length
    ? [track.head, ...blocks]
    : [h("p", { class: "track-empty", text: "这一集还没有已选中的视频。在卡片的“选用这条”上选好，就会出现在轨道里。" })]);
  blocksEl.append(trackLine);
  blocksEl.addEventListener("dragover", (e) => { if (track.dragId) e.preventDefault(); });
  blocksEl.addEventListener("drop", (e) => {
    if (!track.dragId) return;
    e.preventDefault();
    const dragId = track.dragId;
    cleanupTrackDrag();
    reorderTrack(dragId, null, true);
  });

  const top = h("div", { class: "track-top" }, [
    track.titleEl,
    track.timeLabel,
    h("span", { class: "spacer" }),
    track.playBtn,
    h("button", { class: "btn small", text: "恢复默认顺序",
      title: "按分镜顺序排回去（没有分镜的按镜头 ID），并显示所有移出的段落",
      onclick: () => saveTimeline(episode, [], []) }),
  ]);

  track.expandBtn = h("button", { class: "btn small", text: trackExpanded() ? "收起画面" : "展开画面",
    onclick: () => setTrackExpanded(!trackExpanded()) });
  top.insertBefore(track.expandBtn, track.playBtn);
  // 一键成片 / 重新合成 / 剪辑台入口（具体逻辑在 editor.js 和 editor-tracks.js）
  const editorNode = modFn("editorTrackButtons", p, episode);
  if (editorNode) top.insertBefore(editorNode, track.playBtn);
  const stage = h("div", { class: "track-stage" }, [
    h("div", { class: "track-player-frame" }, [video]),
    h("div", { class: "track-timeline" }, [scrub, blocksEl]),
  ]);
  const panel = h("section", { class: `track-panel${trackExpanded() ? "" : " collapsed"}`, "aria-label": `第${episode}集轨道预览` }, [
    top,
    stage,
  ]);
  // 有剪辑单时，editor.js 会在这里插"预览选片 / 剪辑台"切换，并把剪辑台接在同一个面板里
  modFn("editorDecoratePanel", p, episode, { panel, top, stage });
  return panel;
}

// ---------- 放大看 + 聊天 ----------
const viewer = { items: [], index: 0, title: "", thread: null, timer: null, drafts: {}, pendingMessage: null, pendingModel: null };

function openViewer(items, index, title, options = {}) {
  const item = items[index];
  Object.assign(viewer, {
    items, index, title,
    pendingMessage: options.message && item ? { path: item.path, text: options.message } : null,
    pendingModel: options.model || null,
  });
  $("#viewer").hidden = false;
  document.body.classList.add("modal-open");
  renderViewer();
  loadChat();
}

function closeViewer() {
  const box = $("#viewer");
  if (box.hidden) return;
  box.querySelector("video")?.pause();
  box.hidden = true;
  document.body.classList.remove("modal-open");
  clearTimeout(viewer.timer);
  if (state.dirty) { state.dirty = false; loadProject(state.slug); }
}

function moveViewer(step) {
  if (viewer.items.length < 2) return;
  saveDraft();
  viewer.index = (viewer.index + step + viewer.items.length) % viewer.items.length;
  renderViewer();
  loadChat();
}

function currentItem() { return viewer.items[viewer.index]; }

function markItemSeen(item) {
  return markChatSeen(item?.path, chatInfo(item).updated);
}

function renderViewer() {
  const box = $("#viewer");
  const it = currentItem();
  // 打开 / 切换到这条就记下"看到哪里了"；关窗口时按这个刷新卡片标签
  if (markItemSeen(it)) state.dirty = true;
  const chosen = !!(it.seg && it.cand && isChosen(it.seg, it.cand));
  const media = it.kind === "episode"
    ? renderEpisodeStage(it)
    : it.kind === "shot"
      ? renderShotStage(it)
      : it.kind === "image"
        ? h("img", { src: mediaUrl(it.path), alt: it.label })
        : h("video", { src: mediaUrl(it.path), controls: true, autoplay: true, playsinline: true });
  box.replaceChildren(
    h("div", { class: "viewer-stage" }, [
      h("div", { class: "viewer-top" }, [
        h("span", { class: "viewer-title", text: it.label }),
        viewer.title ? h("span", { class: "viewer-sub", text: viewer.title }) : null,
        h("span", { class: "spacer" }),
        it.seg && it.cand ? h("button", { class: `btn ${chosen ? "chosen" : "primary"}`, text: chosen ? "✓ 已选用（再点取消）" : "选用这条",
          onclick: () => choose(it.seg, it.cand) }) : null,
        h("button", { class: "btn", text: "关闭 ✕", onclick: closeViewer }),
      ]),
      h("div", { class: `viewer-video${it.kind === "shot" ? " shot" : it.kind === "episode" ? " episode" : ""}` }, [media]),
      viewer.items.length > 1 ? h("div", { class: "viewer-nav" }, [
        h("button", { class: "btn small", text: "← 上一条", onclick: () => moveViewer(-1) }),
        ...viewer.items.map((x, i) => h("button", {
          class: `btn small ${x.seg && x.cand && isChosen(x.seg, x.cand) ? "is-chosen" : ""}`, "aria-current": String(i === viewer.index),
          text: x.label, onclick: () => { saveDraft(); viewer.index = i; renderViewer(); loadChat(); } })),
        h("button", { class: "btn small", text: "下一条 →", onclick: () => moveViewer(1) }),
      ]) : null,
    ]),
    h("aside", { class: "chat" }, [
      h("div", { class: "chat-head" }, [
        h("h2", { text: it.kind === "shot" ? `聊这个镜头：${it.label}`
          : it.kind === "episode" ? `本集聊天：第${it.episode?.n}集《${it.episode?.title || ""}》`
            : `聊这条：${it.label}` }),
        h("div", { class: "model-switch", role: "group", "aria-label": "聊天用的模型" }),
        h("p", { text: it.kind === "shot"
          ? "这是镜头聊天：可以准备画面、写视频提示词。AI 写完方案，你点确认才会花钱。"
          : it.kind === "episode"
            ? "先和 Claude 聊剧本，剧本定了再聊分镜。它先说怎么改，你同意后才会写进这一集的文档；本集聊天不生成视频、不花钱。"
            : "说你看到的问题或想怎么改。要重拍时，AI 会在原提示词上改好方案，你点确认才会花钱。" })]),
      h("div", { class: "chat-log", "aria-live": "polite" }),
      renderChatInput(),
    ]),
  );
  renderChatLog();
}

const MODEL_LABEL = { deepseek: "DeepSeek", claude: "Claude" };

function chatModel() {
  return viewer.model || viewer.thread?.model || "deepseek";
}

function renderModelSwitch() {
  const box = $("#viewer .model-switch");
  if (!box) return;
  const cur = chatModel();
  const claudeLabel = currentItem()?.kind === "episode" ? "Claude（写剧本 / 分镜）" : "Claude（难的镜头）";
  box.replaceChildren(
    h("span", { class: "hint", text: "用谁来聊：" }),
    ...[["deepseek", "DeepSeek（省钱）"], ["claude", claudeLabel]].map(([key, label]) => h("button", {
      class: `btn small ${cur === key ? "is-chosen" : ""}`, "aria-pressed": String(cur === key), text: label,
      onclick: () => { viewer.model = key; renderModelSwitch(); },
    })),
  );
}

async function reviewPlan(index, planIndex, btn) {
  btn.disabled = true;
  try {
    viewer.thread = await api(`/api/projects/${encodeURIComponent(state.slug)}/review`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target: currentItem().path, index, plan_index: planIndex || 0 }),
    });
    renderChatLog();
    schedulePoll();
  } catch (err) {
    btn.disabled = false;
    uiAlert(err.message);
  }
}

function renderChatInput() {
  const it = currentItem();
  const placeholder = it.kind === "episode"
    ? "例如：开头 3 秒的钩子再狠一点，先说你想怎么改"
    : "例如：汽车好像在往前开，能不能让它停在路边？";
  const ta = h("textarea", { placeholder, maxlength: 4000 });
  ta.value = viewer.drafts[it.path] || "";
  const send = h("button", { class: "btn primary", text: "发送" });
  const msg = h("span", { class: "hint", text: "Enter 发送，Shift+Enter 换行" });
  const submit = async () => {
    const text = ta.value.trim();
    if (!text || send.disabled) return;
    send.disabled = true;
    try {
      await sendChatText(text);
    } catch (err) {
      msg.textContent = err.message; msg.style.color = "var(--red)";
    } finally {
      send.disabled = false;
    }
  };
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
  });
  ta.addEventListener("input", () => (viewer.drafts[it.path] = ta.value));
  send.addEventListener("click", submit);
  return h("div", { class: "chat-input" }, [ta, h("div", { class: "form-row" }, [msg, send])]);
}

// 把一段文字当作这条聊天的用户消息发出去（输入框发送和选项按钮都走这里），带当前选的模型
async function sendChatText(text) {
  const it = currentItem();
  if (!it) throw new Error("找不到要聊的素材");
  viewer.thread = await api(`/api/projects/${encodeURIComponent(state.slug)}/chat`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target: it.path, message: text, model: chatModel() }),
  });
  viewer.drafts[it.path] = "";
  const ta = $("#viewer .chat-input textarea");
  if (ta) ta.value = "";
  state.dirty = true;
  renderChatLog();
  schedulePoll();
  return viewer.thread;
}

function saveDraft() {
  const ta = $("#viewer .chat-input textarea");
  if (ta && currentItem()) viewer.drafts[currentItem().path] = ta.value;
}

async function loadChat() {
  const target = currentItem().path;
  clearTimeout(viewer.timer);
  try {
    const thread = await api(`/api/projects/${encodeURIComponent(state.slug)}/chat?target=${encodeURIComponent(target)}`);
    if (currentItem()?.path !== target) return;
    if (viewer.thread?.target !== thread.target) viewer.model = null;
    viewer.thread = thread;
    // 窗口开着时后台来了新消息，也更新"看到哪里了"
    const msgs = thread.messages || [];
    if (markChatSeen(target, msgs.length ? msgs[msgs.length - 1].time : null)) state.dirty = true;
    renderModelSwitch();
    renderChatLog();
    schedulePoll();
    flushPendingMessage();
  } catch (err) {
    console.warn("读取聊天失败", err);
  }
}

// 从"改好的提示词"进来时，自动把改动后的提示词发到这条视频的聊天里（不直接花钱）
async function flushPendingMessage() {
  const pending = viewer.pendingMessage;
  if (!pending) return;
  viewer.pendingMessage = null;
  const model = viewer.pendingModel || chatModel();
  viewer.pendingModel = null;
  if (currentItem()?.path !== pending.path) return;
  try {
    viewer.thread = await api(`/api/projects/${encodeURIComponent(state.slug)}/chat`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target: pending.path, message: pending.text, model }),
    });
    state.dirty = true;
    renderChatLog();
    schedulePoll();
  } catch (err) {
    uiAlert(`改好的提示词没有发出去：${err.message}`);
  }
}

function waiting(thread) {
  return thread && (thread.busy
    || (thread.messages || []).some((m) => messagePlans(m).some((x) => x.status === "running")));
}

function schedulePoll() {
  clearTimeout(viewer.timer);
  if (waiting(viewer.thread) && !$("#viewer").hidden) viewer.timer = setTimeout(loadChat, 2500);
}

function renderPlan(m, index, planIndex = 0) {
  const p = m.plan;
  const rows = [["类型", p.kind === "video" ? `视频 ${p.duration} 秒` : "图片"], ["存成", p.out]];
  if (p.first) rows.push(["首帧", p.first]);
  if (p.last) rows.push(["尾帧", p.last]);
  if (p.ref?.length) rows.push(["参考图", p.ref.join("、")]);
  rows.push(["预计花费", `约 ${p.cost} 元`]);
  const states = { running: "生成中，需要几分钟…", done: "✓ 已生成", failed: "✗ 生成失败" };
  const btn = h("button", { class: "btn primary", text: `确认生成（约 ${p.cost} 元）`, onclick: async () => {
    btn.disabled = true;
    try {
      viewer.thread = await api(`/api/projects/${encodeURIComponent(state.slug)}/generate`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target: currentItem().path, index, plan_index: planIndex }),
      });
      state.dirty = true;
      renderChatLog();
      schedulePoll();
    } catch (err) {
      btn.disabled = false;
      uiAlert(err.message);
    }
  } });
  const review = h("button", { class: "btn small", text: m.reviewed ? "再让 Claude 看一眼" : "让 Claude 看一眼",
    title: "花钱前请 Claude 复核这个方案（只看这一段，省额度）", onclick: () => reviewPlan(index, planIndex, review) });
  const warnings = m.plan_warnings?.length ? h("div", { class: "plan-warn" }, [
    h("strong", { text: "⚠ 程序检查还有问题（已自动打回重写过，仍没改好）：" }),
    h("ul", {}, m.plan_warnings.map((w) => h("li", { text: w }))),
  ]) : null;
  const notes = [];
  if (p.rewrite) notes.push("这是整条重写，不是只改一栏");
  if (m.fix_rounds) notes.push(`程序检查打回过 ${m.fix_rounds} 次，已改好`);
  // 参考图改过之后，旧方案还是按旧的写的：在“确认生成”旁提示，但不禁止确认
  const it = currentItem();
  const stale = p.kind === "video" && it?.kind === "shot"
    && typeof planIsStale === "function" && planIsStale(it.seg, p);
  return h("div", { class: "plan" }, [
    warnings,
    notes.length ? h("p", { class: "hint", text: notes.join("；") }) : null,
    h("dl", {}, rows.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])),
    h("details", {}, [h("summary", { text: "看完整提示词" }), h("p", { text: p.prompt })]),
    // 本集聊天只写剧本、分镜，不生成视频：不显示“确认生成”按钮
    currentItem()?.kind === "episode"
      ? h("p", { class: "hint", text: "本集聊天不生成视频，所以没有“确认生成”按钮；生成素材请去镜头聊天。" })
      : m.plan_status === "pending"
        ? h("div", { class: "form-row" }, [
          stale ? h("span", { class: "plan-stale", text: "参考图已改，建议重写" }) : null,
          review, btn])
        : h("span", { class: "plan-state", text: states[m.plan_status] || "" }),
  ]);
}

function renderChatLog() {
  const log = $("#viewer .chat-log");
  if (!log) return;
  const t = viewer.thread;
  const msgs = t?.messages || [];
  log.replaceChildren();
  if (!msgs.length) {
    const prompts = currentItem()?.kind === "episode"
      ? ["先帮我看看这一集的剧本，哪里要改？", "开头 3 秒的钩子够不够？", "剧本这样定了，帮我拆成分镜"]
      : ["这条和另一条比，哪条更好？", "第 3 秒那个爆炸太假了，怎么改？", "帮我改成从左往右跑，重拍一条"];
    log.append(h("div", { class: "chat-empty" }, [
      h("p", { text: "还没有聊过。可以这样问：" }),
      h("ul", {}, prompts.map((x) => h("li", { text: x }))),
    ]));
  }
  msgs.forEach((m, i) => {
    const bubble = h("div", { class: `msg ${m.role}` }, [
      // 加模型开关之前的旧回复都是 Claude 回的，没有 model 字段
      m.role === "assistant" ? h("span", { class: "who", text: m.review_of != null ? "Claude 复核" : MODEL_LABEL[m.model || "claude"] || m.model }) : null,
      document.createTextNode(m.text || "")]);
    // 一条回复可以带多个方案（首帧 + 尾帧），每个方案单独确认
    messagePlans(m).forEach(({ plan, status, planIndex }) => {
      bubble.append(renderPlan({ ...m, plan, plan_status: status, plan_warnings: planIndex === 0 ? m.plan_warnings : null },
        i, planIndex));
    });
    if (m.plan_error) bubble.append(h("div", { class: "plan", text: `方案有问题，没法执行：${m.plan_error}` }));
    // 让用户选的问题和选项按钮（chat-choices.js；旧消息没有 choices 就是 null）
    const choiceBox = modFn("renderChatChoices", msgs, i);
    if (choiceBox) bubble.append(choiceBox);
    // Codex 检查结果：意见全文折叠显示
    if (m.review_file) bubble.append(h("details", { class: "review-detail" }, [
      h("summary", { text: "看 Codex 意见全文" }),
      h("pre", { class: "review-text", text: m.detail || "" }),
    ]));
    if (m.file) bubble.append(h("div", {}, [h("button", { class: "btn small", text: "关掉窗口去看新视频",
      onclick: () => { state.dirty = true; closeViewer(); } })]));
    if (m.time) bubble.append(h("span", { class: "time", text: m.time.replace("T", " ") }));
    log.append(bubble);
  });
  if (t?.busy) log.append(h("div", { class: "typing", text: `${MODEL_LABEL[t.model] || "AI"} 正在看、在想`
    + (currentItem()?.kind === "episode"
      ? "（会先说要改什么，等你同意才写进文档）"
      : "（方案没过检查会自动重写，可能要多等一会）") }));
  log.scrollTop = log.scrollHeight;
}

// ---------- 成片与意见 ----------
function renderFeedbackItem(f, player) {
  const hasTime = typeof f.time === "number";
  const tc = hasTime
    ? h("button", { class: "tc", text: timecode(f.time), title: "跳到这里",
      onclick: () => { player.currentTime = f.time; player.play(); } })
    : h("span", { class: "tc general", text: "整体" });
  return h("li", { class: `feedback-item ${f.status === "done" ? "done" : ""}` }, [
    tc, document.createTextNode(f.note || ""),
    h("span", { class: "when", text: `${f.created || ""}${f.status === "done" ? " · 已处理" : ""}` }),
  ]);
}

function renderCuts(p) {
  if (!p.cuts.length) return empty("还没有成片。第一版剪好后会出现在这里，你可以边看边打标记。");
  if (!p.cuts.some((c) => c.path === state.cut)) state.cut = p.cuts[p.cuts.length - 1].path;

  const player = h("video", { class: "player", src: mediaUrl(state.cut), controls: true, preload: "metadata" });
  const currentCut = p.cuts.find((c) => c.path === state.cut);
  const cutDisplay = currentCut ? chatDisplay(currentCut) : null;
  const versions = h("div", { class: "versions", role: "group", "aria-label": "成片版本" },
    p.cuts.map((c) => h("button", { class: "version", "aria-pressed": String(c.path === state.cut),
      text: c.name.replace(/\.[^.]+$/, ""), onclick: () => { state.cut = c.path; render(); } })).concat([
      h("button", { class: "btn small primary", title: currentCut ? chatButtonTitle(currentCut, cutDisplay) : undefined,
        onclick: () => openViewer(p.cuts.map((c) => ({ path: c.path, label: stem(c.name), kind: "video",
          chat_status: c.chat_status })), p.cuts.findIndex((c) => c.path === state.cut), "成片") }, [
        document.createTextNode("放大看 / 聊这一版"), chatTag(cutDisplay),
      ]),
      revealButton(state.cut, "在访达中显示这一版")]));

  const list = h("ul", { class: "feedback-list" });
  const items = p.feedback.filter((f) => f.target === state.cut).sort((a, b) => (a.time ?? -1) - (b.time ?? -1));
  if (items.length) items.forEach((f) => list.append(renderFeedbackItem(f, player)));
  else list.append(h("li", { class: "feedback-item empty-hint", text: "这一版还没有意见。" }));

  const textarea = h("textarea", { placeholder: "说你看到了什么，不用说怎么改。\n例如：人物和背景像在两个图层。", maxlength: 2000 });
  const useTime = h("input", { type: "checkbox", checked: true });
  const timeLabel = h("span", { text: "关联当前时间 00:00.0" });
  const msg = h("div", { class: "form-msg", role: "status" });
  const submit = h("button", { class: "btn", type: "submit", text: "记下" });
  player.addEventListener("timeupdate", () => (timeLabel.textContent = `关联当前时间 ${timecode(player.currentTime)}`));
  player.addEventListener("seeked", () => (timeLabel.textContent = `关联当前时间 ${timecode(player.currentTime)}`));

  const form = h("form", { class: "feedback-form", onsubmit: async (e) => {
    e.preventDefault();
    const note = textarea.value.trim();
    if (!note) { msg.textContent = "先写下你看到的问题。"; msg.className = "form-msg error"; return; }
    submit.disabled = true;
    try {
      const item = await api(`/api/projects/${encodeURIComponent(state.slug)}/feedback`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target: state.cut, note, time: useTime.checked ? player.currentTime : null }),
      });
      p.feedback.push(item);
      textarea.value = "";
      msg.textContent = "已记下。"; msg.className = "form-msg";
      list.querySelector(".empty-hint")?.remove();
      list.append(renderFeedbackItem(item, player));
    } catch (err) {
      msg.textContent = err.message; msg.className = "form-msg error";
    } finally {
      submit.disabled = false;
    }
  } }, [textarea, h("div", { class: "form-row" }, [h("label", {}, [useTime, timeLabel]), submit]), msg]);

  return h("div", {}, [
    versions,
    h("div", { class: "screening" }, [
      player,
      h("aside", { class: "feedback-panel" }, [h("h3", { text: "看片意见" }), form, list]),
    ]),
  ]);
}

// ---------- 渲染与刷新 ----------
const VIEWS = { overview: renderOverview, assets: renderAssets, segments: renderSegments, cuts: renderCuts };

function render() {
  const p = state.project;
  $("#project-title").textContent = p ? p.title : "没有项目";
  $("#project-format").textContent = p ? p.format : "";
  document.title = p ? `${p.title} · Studio` : "Studio";
  document.querySelectorAll(".tab").forEach((t) => {
    t.setAttribute("aria-current", t.dataset.tab === state.tab ? "page" : "false");
    t.querySelector(".count")?.remove();
  });
  stopCandObservers();
  const view = $("#view");
  view.replaceChildren();
  if (!p) { view.append(empty("projects/ 文件夹里还没有项目。")); return; }
  if (p.error) view.append(h("p", { class: "error", text: p.error }));

  const open = p.feedback.filter((f) => f.status === "open").length;
  const attention = attentionCount(p.segments);
  if (open) $('.tab[data-tab="cuts"]').append(h("span", { class: "count", text: String(open) }));
  if (attention) $('.tab[data-tab="segments"]').append(h("span", { class: "count", text: String(attention) }));

  view.append(VIEWS[state.tab](p));
  if (!view.querySelector(".track-panel")) { stopTrack(); modFn("editorPause"); }
  updateTrackSpace();
}

// 轨道默认收起（只留标题和片段条），免得挡住上面的卡片；播放整片时自动展开
function trackExpanded() { return localStorage.getItem("studio.trackExpanded") === "1"; }

function setTrackExpanded(on) {
  localStorage.setItem("studio.trackExpanded", on ? "1" : "0");
  if (!on) { if (track.playing) pauseTrack(); modFn("editorPause"); }
  const panel = document.querySelector(".track-panel");
  if (panel) panel.classList.toggle("collapsed", !on);
  if (track.expandBtn) track.expandBtn.textContent = on ? "收起画面" : "展开画面";
  updateTrackSpace();
}

// 底部固定轨道的等高留白，免得挡住最后一张卡片
function updateTrackSpace() {
  const panel = document.querySelector(".track-panel");
  document.body.classList.toggle("track-open", !!panel);
  if (panel) document.documentElement.style.setProperty("--track-h", `${panel.offsetHeight}px`);
}

async function loadProject(slug) {
  if (state.slug !== slug) {
    stopTrack();
    // 换项目时把上一项目的 Codex 状态、新增集表单清掉
    if (typeof resetCodexStatus === "function") resetCodexStatus();
  }
  state.slug = slug;
  localStorage.setItem("studio.project", slug);
  state.raw = JSON.stringify(await api(`/api/projects/${encodeURIComponent(slug)}`));
  state.project = JSON.parse(state.raw);
  $("#refresh-pill").hidden = true;
  render();
  // 页面刚打开时，如果后台正在跑 Codex 检查，按钮上要显示“Codex 检查中…”
  if (typeof syncCodexStatus === "function") syncCodexStatus();
}

async function poll() {
  if (!state.slug || document.hidden) return;
  try {
    const raw = JSON.stringify(await api(`/api/projects/${encodeURIComponent(state.slug)}`));
    // 不自动重绘，免得打断正在播放的视频；只提示有新内容
    const current = JSON.stringify(state.project);
    if (raw !== state.raw && raw !== current) {
      // 聊天窗口开着时后台状态会变（回复完、生成好、出错），关窗口时统一重新加载，刷新卡片标签
      if (!$("#viewer").hidden) state.dirty = true;
      else $("#refresh-pill").hidden = false;
    }
    state.raw = raw;
  } catch (err) {
    console.warn("刷新失败", err);
  }
}

function setTab(tab) {
  state.tab = tab;
  history.replaceState(null, "", `#${tab}`);
  render();
  $("#view").focus({ preventScroll: true });
}

async function init() {
  document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => setTab(t.dataset.tab)));
  $("#lightbox").addEventListener("click", (e) => { if (e.target.closest("img") === null) closeLightbox(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeLightbox(); closeViewer(); }
    if ($("#viewer").hidden || e.target.closest("textarea")) return;
    if (e.key === "ArrowLeft") moveViewer(-1);
    if (e.key === "ArrowRight") moveViewer(1);
  });
  $("#refresh-pill").addEventListener("click", () => loadProject(state.slug));
  $("#project-select").addEventListener("change", (e) => { state.cut = null; state.doc = null; loadProject(e.target.value); });
  window.addEventListener("resize", updateTrackSpace);

  const hashTab = location.hash.slice(1);
  if (hashTab in VIEWS) state.tab = hashTab;

  try {
    const projects = await api("/api/projects");
    const select = $("#project-select");
    projects.forEach((p) => select.append(h("option", { value: p.slug, text: p.title })));
    select.hidden = projects.length < 2;
    // 默认打开上次看的项目；第一次打开时选最近改过的
    const last = localStorage.getItem("studio.project");
    const pick = projects.find((p) => p.slug === last) || [...projects].sort((a, b) => b.updated - a.updated)[0];
    if (pick) { select.value = pick.slug; await loadProject(pick.slug); }
    else render();
  } catch (err) {
    $("#view").replaceChildren(h("p", { class: "error", text: `Studio 加载失败：${err.message}` }));
  }
  setInterval(poll, POLL_MS);
}

init();
