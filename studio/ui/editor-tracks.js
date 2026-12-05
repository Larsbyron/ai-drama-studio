// 剪辑台：四条轨道（视频 / 音乐 / 音效 / 字幕）的画法、拖动和属性栏。
// 时间都是成片时间轴上的秒数；video[].in/out 是素材内的秒数（和 studio/edits.py 一致）。
// 音乐 / 音效 / 声音跨镜（L-cut）的属性栏和声音尾巴画法在 editor-audio.js。
"use strict";
const EDITOR_SUB_COLORS = {
  dialogue: "editor-sub-dialogue", place: "editor-sub-place", name: "editor-sub-name",
  title: "editor-sub-title", ai: "editor-sub-ai",
};
const EDITOR_ROW_LABEL = { video: "视频", music: "音乐", sfx: "音效", sub: "字幕" };
const EDITOR_MAX_SUB = 40;
function editorOrderedItems(edit) {
  const videos = edit.video || [];
  const cards = (edit.cards || []).map((item, index) => ({ kind: "card", item, index }));
  const stills = (edit.stills || []).map((item, index) => ({ kind: "still", item, index }));
  const afterCards = new Map();
  const afterStills = new Map();
  const items = [];
  cards.forEach((entry) => {
    if (entry.item.after) {
      if (!afterCards.has(entry.item.after)) afterCards.set(entry.item.after, []);
      afterCards.get(entry.item.after).push(entry);
    } else items.push(entry);
  });
  stills.forEach((entry) => {
    if (entry.item.after) {
      if (!afterStills.has(entry.item.after)) afterStills.set(entry.item.after, []);
      afterStills.get(entry.item.after).push(entry);
    } else items.push(entry);
  });
  const used = new Set();
  videos.forEach((video, index) => {
    items.push({ kind: "video", item: video, index });
    used.add(video.segment);
    items.push(...(afterCards.get(video.segment) || []), ...(afterStills.get(video.segment) || []));
  });
  afterCards.forEach((entries, segment) => { if (!used.has(segment)) items.push(...entries); });
  afterStills.forEach((entries, segment) => { if (!used.has(segment)) items.push(...entries); });
  return items;
}
// 和 edits.timeline_layout 一样：dissolve / black / white 和上一段重叠 transition.duration 秒
function editorLayout(edit) {
  const layout = [];
  let end = 0;
  editorOrderedItems(edit).forEach((entry, i) => {
    let length;
    let transition;
    if (entry.kind === "video") {
      length = Math.max(0, Number(entry.item.out) - Number(entry.item.in));
      transition = entry.item.transition || { type: "cut", duration: 0 };
    } else {
      length = Math.max(0, Number(entry.item.seconds) || 0);
      transition = { type: "cut", duration: 0 };
    }
    if (i === 0 || entry.kind !== "video") transition = { type: "cut", duration: 0 };
    const type = transition.type || "cut";
    let overlap = type !== "cut" ? Number(transition.duration) || 0 : 0;
    overlap = Math.max(0, Math.min(overlap, end, Math.max(0, length - 0.05)));
    const start = Math.max(0, end - overlap);
    layout.push({ kind: entry.kind, item: entry.item, index: entry.index, start, length, overlap, transition });
    end = start + length;
  });
  return layout;
}
function editorTotal(edit) {
  let total = 0;
  editorLayout(edit).forEach((entry) => { total = Math.max(total, entry.start + entry.length); });
  (edit.music || []).forEach((m) => { total = Math.max(total, (Number(m.start) || 0) + (Number(m.duration) || 0)); });
  (edit.sfx || []).forEach((s) => { total = Math.max(total, Number(s.start) || 0); });
  (edit.subs || []).forEach((s) => { total = Math.max(total, Number(s.end) || 0); });
  return Math.max(0, total);
}
function editorEstimateTotal(episode) {
  const session = typeof editorSession === "function" ? editorSession(episode) : null;
  return session ? editorTotal(session.data) : 0;
}
function editorIsError(type, index) {
  const target = editorUI.errorTarget;
  return !!target && target.type === type && target.index === index;
}
function editorSeekAtPointer(e, canvas, px, total) {
  const rect = canvas.getBoundingClientRect();
  const t = (e.clientX - rect.left) / px;
  editorSeekTo(Math.max(0, Math.min(t, total)));
}
function editorTickStep(px) {
  const steps = [1, 2, 5, 10, 15, 30, 60];
  return steps.find((s) => s * px >= 46) || 60;
}
function editorRenderTimeline(host, episode) {
  const session = editorSession(episode);
  if (!session) return;
  const oldScroll = host.querySelector(".editor-scroll")?.scrollLeft || 0;
  const edit = session.data;
  const px = editorUI.px || 80;
  const total = Math.max(editorTotal(edit), 1);
  const width = Math.max(total * px + 120, 360);
  host.replaceChildren();
  const canvas = h("div", { class: "editor-canvas", style: `width:${width}px` });
  const labels = h("div", { class: "editor-labels" }, [h("div", { class: "editor-label-spacer" })]);
  Object.keys(EDITOR_ROW_LABEL).forEach((kind) => {
    labels.append(h("div", { class: `editor-row-label editor-row-${kind}`, text: EDITOR_ROW_LABEL[kind] }));
  });
  const scroll = h("div", { class: "editor-scroll" });
  scroll.append(canvas);
  const ruler = h("div", { class: "editor-ruler", "aria-label": "时间刻度：点或拖动跳到对应时间" });
  const step = editorTickStep(px);
  for (let t = 0; t <= total + 0.001; t += step) {
    ruler.append(h("div", { class: "editor-tick", style: `left:${t * px}px` }, [
      h("span", { class: "editor-tick-label", text: t >= 60 ? timecode(t) : `${Math.round(t)}s` }),
    ]));
  }
  let rulerDrag = false;
  ruler.addEventListener("pointerdown", (e) => {
    rulerDrag = true;
    ruler.setPointerCapture?.(e.pointerId);
    editorSeekAtPointer(e, canvas, px, total);
    e.preventDefault();
  });
  ruler.addEventListener("pointermove", (e) => { if (rulerDrag) editorSeekAtPointer(e, canvas, px, total); });
  ruler.addEventListener("pointerup", () => { rulerDrag = false; });
  ruler.addEventListener("pointercancel", () => { rulerDrag = false; });
  canvas.append(ruler);
  const makeRow = (kind) => {
    const row = h("div", { class: `editor-track-row editor-row-${kind}` });
    row.addEventListener("pointerdown", (e) => {
      if (e.target.closest(".editor-block, .editor-diamond, .editor-add")) return;
      editorSeekAtPointer(e, canvas, px, total);
    });
    canvas.append(row);
    return row;
  };
  const videoRow = makeRow("video");
  const musicRow = makeRow("music");
  const sfxRow = makeRow("sfx");
  const subRow = makeRow("sub");
  editorRenderVideoTrack(videoRow, edit, px, total);
  editorRenderClipTrack(musicRow, edit, "music", px, total);
  editorRenderClipTrack(sfxRow, edit, "sfx", px, total);
  editorRenderSubTrack(subRow, edit, px, total);
  const playhead = h("div", { class: "editor-playhead", "aria-hidden": "true" });
  canvas.append(playhead);
  if (editorUI.studio) editorUI.studio.playhead = playhead;
  const zoomLabel = h("span", { class: "editor-zoom-label", text: `缩放：每秒 ${px} 像素` });
  const zoom = h("div", { class: "editor-zoom" }, [
    h("span", { text: "时间轴缩放" }),
    h("input", { type: "range", min: String(EDITOR_PX_MIN), max: String(EDITOR_PX_MAX), step: "5",
      value: String(px), "aria-label": "时间轴缩放：每秒多少像素",
      oninput: (e) => { zoomLabel.textContent = `缩放：每秒 ${e.target.value} 像素`; },
      onchange: (e) => editorZoom(Number(e.target.value)) }),
    zoomLabel,
  ]);
  host.append(h("div", { class: "editor-timeline" }, [labels, scroll]), zoom);
  scroll.scrollLeft = oldScroll;
  editorUpdatePlayhead();
}
function editorRenderVideoTrack(row, edit, px, total) {
  const layout = editorLayout(edit);
  layout.forEach((entry) => {
    const width = Math.max(entry.length * px, 18);
    const type = entry.kind === "video" ? "video" : entry.kind;
    const block = h("div", {
      class: `editor-block ev-${entry.kind}${editorIsError(type, entry.index) ? " editor-error" : ""}` +
        (editorUI.selection?.type === type && editorUI.selection?.index === entry.index ? " selected" : ""),
      style: `left:${entry.start * px}px;width:${width}px`,
      title: `${entry.item.segment} · ${entry.length.toFixed(1)} 秒（点一下编辑）`,
      "data-kind": type, "data-index": String(entry.index),
    });
    const sub = entry.kind === "video" ? `${entry.length.toFixed(1)}s`
      : entry.kind === "card" ? (entry.item.lines || [])[0] || "字卡" : "静帧";
    block.append(h("span", { class: "editor-block-label", text: entry.item.segment }),
      h("span", { class: "editor-block-sub", text: sub }));
    block.addEventListener("click", (e) => {
      if (e.target.closest(".editor-edge, .editor-diamond")) return;
      editorSelect({ type, index: entry.index });
    });
    if (entry.kind === "video") {
      block.append(editorEdge("left"), editorEdge("right"));
      editorBindVideoTrim(block, entry, px);
      editorBindVideoReorder(block, entry);
    } else {
      block.append(editorEdge("right"));
      editorBindSecondsResize(block, entry, px);
    }
    row.append(block);
    if (typeof editorRenderAudioTail === "function") editorRenderAudioTail(row, entry, px);
  });
  // 转场小菱形：画在这一段视频和上一段的交界处
  layout.forEach((entry, i) => {
    if (entry.kind !== "video" || i === 0) return;
    const type = entry.transition?.type || "cut";
    const diamond = h("button", {
      class: `editor-diamond${type !== "cut" ? " active" : ""}` +
        (editorIsError("transition", entry.index) ? " editor-error" : ""),
      style: `left:${entry.start * px - 7}px`,
      title: `转场：${EDITOR_TRANS_LABEL[type] || type}${type === "cut" ? "" : `（${Number(entry.transition.duration).toFixed(1)} 秒）`}`,
      "aria-label": `编辑 ${entry.item.segment} 前的转场`,
      onclick: (e) => { e.stopPropagation(); editorSelect({ type: "transition", index: entry.index }); },
    });
    row.append(diamond);
  });
}
function editorEdge(side) {
  return h("span", { class: `editor-edge ${side}`, draggable: "false", "aria-hidden": "true" });
}
function editorBindVideoTrim(block, entry, px) {
  const session = editorSession(editorUI.episode);
  const item = entry.item;
  block.querySelectorAll(".editor-edge").forEach((handle) => {
    handle.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const side = handle.classList.contains("left") ? "left" : "right";
      const before = editorBeginDrag(editorUI.episode);
      const x0 = e.clientX;
      const in0 = Number(item.in);
      const out0 = Number(item.out);
      const duration = Number(editorInfo(editorUI.episode).durations?.[item.file]) || Infinity;
      handle.setPointerCapture?.(e.pointerId);
      const tip = h("span", { class: "editor-drag-tip" });
      block.append(tip);
      const move = (ev) => {
        const delta = (ev.clientX - x0) / px;
        if (side === "left") item.in = editorRound(editorClamp(in0 + delta, 0, out0 - 0.1), 3);
        else item.out = editorRound(editorClamp(out0 + delta, in0 + 0.1, duration), 3);
        const len = Math.max(0.1, item.out - item.in);
        if (side === "left") block.style.left = `${(entry.start + (item.in - in0)) * px}px`;
        block.style.width = `${Math.max(len * px, 18)}px`;
        tip.textContent = `in ${item.in.toFixed(1)} / out ${item.out.toFixed(1)}`;
      };
      const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        tip.remove();
        editorEndDrag(editorUI.episode, before);
        if (session) editorSelect({ type: "video", index: entry.index });
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", up);
      move(e);
    });
  });
}
function editorBindSecondsResize(block, entry, px) {
  const handle = block.querySelector(".editor-edge.right");
  if (!handle) return;
  handle.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const before = editorBeginDrag(editorUI.episode);
    const x0 = e.clientX;
    const seconds0 = Number(entry.item.seconds) || 1;
    handle.setPointerCapture?.(e.pointerId);
    const tip = h("span", { class: "editor-drag-tip" });
    block.append(tip);
    const move = (ev) => {
      const delta = (ev.clientX - x0) / px;
      entry.item.seconds = editorRound(editorClamp(seconds0 + delta, 0.1, 600), 3);
      block.style.width = `${Math.max(entry.item.seconds * px, 18)}px`;
      tip.textContent = `${entry.item.seconds.toFixed(1)} 秒`;
    };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
      tip.remove();
      editorEndDrag(editorUI.episode, before);
      editorSelect({ type: entry.kind, index: entry.index });
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
    move(e);
  });
}
function editorBindVideoReorder(block, entry) {
  block.draggable = true;
  block.addEventListener("dragstart", (e) => {
    if (e.target.closest(".editor-edge")) { e.preventDefault(); return; }
    editorUI.dragVideo = entry.item.segment;
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", entry.item.segment); } catch (err) { /* 忽略 */ }
    block.classList.add("dragging");
  });
  block.addEventListener("dragover", (e) => {
    if (!editorUI.dragVideo || editorUI.dragVideo === entry.item.segment) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const rect = block.getBoundingClientRect();
    block.classList.toggle("drop-after", e.clientX > rect.left + rect.width / 2);
  });
  block.addEventListener("dragleave", () => block.classList.remove("drop-after"));
  block.addEventListener("drop", (e) => {
    if (!editorUI.dragVideo) return;
    e.preventDefault();
    e.stopPropagation();
    const moving = editorUI.dragVideo;
    const rect = block.getBoundingClientRect();
    const after = e.clientX > rect.left + rect.width / 2;
    editorClearVideoDrag();
    if (moving === entry.item.segment) return;
    editorUI.selection = null;
    editorChange(editorUI.episode, (data) => {
      const from = data.video.findIndex((v) => v.segment === moving);
      if (from < 0) return;
      const [moved] = data.video.splice(from, 1);
      let to = data.video.findIndex((v) => v.segment === entry.item.segment);
      if (to < 0) data.video.push(moved);
      else { if (after) to += 1; data.video.splice(to, 0, moved); }
    });
  });
  block.addEventListener("dragend", editorClearVideoDrag);
}
function editorClearVideoDrag() {
  editorUI.dragVideo = null;
  document.querySelectorAll(".editor-block.dragging, .editor-block.drop-after")
    .forEach((el) => el.classList.remove("dragging", "drop-after"));
}
function editorRenderClipTrack(row, edit, kind, px, total) {
  const list = edit[kind] || [];
  const label = kind === "music" ? "音乐" : "音效";
  list.forEach((item, index) => {
    const isMusic = kind === "music";
    const length = isMusic ? Math.max(Number(item.duration) || 0.1, 0.1) : Math.max(0.8, 46 / px);
    const file = item.file || null;
    const name = file ? stem(String(file).split("/").pop()) : `待配${label}：${item.label || "未写说明"}`;
    const block = h("div", {
      class: `editor-block e${isMusic ? "m-music" : "m-sfx"}${file ? "" : " pending"}` +
        (editorIsError(kind, index) ? " editor-error" : "") +
        (editorUI.selection?.type === kind && editorUI.selection?.index === index ? " selected" : ""),
      style: `left:${(Number(item.start) || 0) * px}px;width:${Math.max(length * px, isMusic ? 22 : 46)}px`,
      title: `${name}${isMusic ? `（${length.toFixed(1)} 秒）` : ""}${file ? "" : "·合成时静音，报告里会列为待配"}`,
      "data-kind": kind, "data-index": String(index),
    }, [h("span", { class: "editor-block-label", text: name })]);
    if (isMusic) {
      block.append(h("span", { class: "editor-block-sub", text: `${length.toFixed(1)}s` }), editorEdge("right"));
      editorBindMusicResize(block, item, px, index);
    }
    editorBindClipDrag(block, kind, index, item, px);
    row.append(block);
  });
  row.append(editorAddButton(kind === "music" ? "＋ 加音乐" : "＋ 加音效", total * px + 12,
    () => (kind === "music" ? editorAddMusic(editorUI.episode) : editorAddSfx(editorUI.episode))));
}
function editorBindClipDrag(block, kind, index, item, px) {
  block.addEventListener("pointerdown", (e) => {
    if (e.target.closest(".editor-edge")) return;
    e.preventDefault();
    e.stopPropagation();
    const before = editorBeginDrag(editorUI.episode);
    const x0 = e.clientX;
    const start0 = Number(item.start) || 0;
    let moved = false;
    block.setPointerCapture?.(e.pointerId);
    const tip = h("span", { class: "editor-drag-tip" });
    block.append(tip);
    const move = (ev) => {
      const delta = (ev.clientX - x0) / px;
      if (!moved && Math.abs(ev.clientX - x0) < 3) return;
      moved = true;
      item.start = editorRound(Math.max(0, start0 + delta), 3);
      block.style.left = `${item.start * px}px`;
      tip.textContent = `${item.start.toFixed(1)} 秒`;
    };
    const up = () => {
      block.removeEventListener("pointermove", move);
      block.removeEventListener("pointerup", up);
      block.removeEventListener("pointercancel", up);
      tip.remove();
      if (moved) editorEndDrag(editorUI.episode, before);
      else editorSelect({ type: kind, index });
    };
    block.addEventListener("pointermove", move);
    block.addEventListener("pointerup", up);
    block.addEventListener("pointercancel", up);
  });
}
function editorBindMusicResize(block, item, px, index) {
  const handle = block.querySelector(".editor-edge.right");
  if (!handle) return;
  handle.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const before = editorBeginDrag(editorUI.episode);
    const x0 = e.clientX;
    const duration0 = Number(item.duration) || 0.1;
    handle.setPointerCapture?.(e.pointerId);
    const tip = h("span", { class: "editor-drag-tip" });
    block.append(tip);
    const move = (ev) => {
      const delta = (ev.clientX - x0) / px;
      item.duration = editorRound(Math.max(0.1, duration0 + delta), 3);
      block.style.width = `${Math.max(item.duration * px, 22)}px`;
      tip.textContent = `${item.duration.toFixed(1)} 秒`;
    };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
      tip.remove();
      editorEndDrag(editorUI.episode, before);
      editorSelect({ type: "music", index });
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
    move(e);
  });
}
function editorAddButton(text, left, onclick) {
  return h("button", { class: "editor-add", style: `left:${left}px`, text, onclick });
}
function editorAddMusic(episode) {
  const session = editorSession(episode);
  if (!session) return;
  const index = (session.data.music || []).length;
  const start = editorRound(Math.max(0, editorVideoTime()), 2);
  editorUI.selection = { type: "music", index };
  editorChange(episode, (data) => {
    data.music = data.music || [];
    data.music.push({ file: null, start, duration: 5, gain_db: -14, label: "待配乐", fade_in: 0, fade_out: 0 });
  });
}
function editorAddSfx(episode) {
  const session = editorSession(episode);
  if (!session) return;
  const index = (session.data.sfx || []).length;
  const start = editorRound(Math.max(0, editorVideoTime()), 2);
  editorUI.selection = { type: "sfx", index };
  editorChange(episode, (data) => {
    data.sfx = data.sfx || [];
    data.sfx.push({ file: null, start, gain_db: -6, label: "待配音效" });
  });
}
function editorRenderSubTrack(row, edit, px, total) {
  (edit.subs || []).forEach((item, index) => {
    const start = Number(item.start) || 0;
    const end = Math.max(start + 0.1, Number(item.end) || start + 0.1);
    const kind = EDITOR_SUB_LABEL[item.kind] ? item.kind : "dialogue";
    const block = h("div", {
      class: `editor-block es-sub ${EDITOR_SUB_COLORS[kind]}` +
        (editorIsError("sub", index) ? " editor-error" : "") +
        (editorUI.selection?.type === "sub" && editorUI.selection?.index === index ? " selected" : ""),
      style: `left:${start * px}px;width:${Math.max((end - start) * px, 24)}px`,
      title: `${EDITOR_SUB_LABEL[kind]}：${item.text}（双击直接改字；拖两边改开始 / 结束）`,
      "data-kind": "sub", "data-index": String(index),
    });
    if (editorUI.inlineSub === index) editorInlineSub(block, item, index);
    else block.append(h("span", { class: "editor-block-label", text: item.text }));
    block.append(editorEdge("left"), editorEdge("right"));
    editorBindSubDrag(block, item, index, px);
    editorBindSubEdges(block, item, index, px, start, end);
    block.addEventListener("dblclick", (e) => {
      e.preventDefault();
      e.stopPropagation();
      editorUI.selection = { type: "sub", index };
      editorUI.inlineSub = index;
      const studio = editorUI.studio;
      if (!studio) return;
      if (typeof editorRenderTimeline === "function") editorRenderTimeline(studio.timeline, studio.ep);
      if (typeof editorRenderProps === "function") editorRenderProps(studio.props, studio.ep);
    });
    row.append(block);
  });
  row.append(editorAddButton("＋ 加字幕", total * px + 12, () => editorAddSub(editorUI.episode)));
}
function editorInlineSub(block, item, index) {
  const input = h("input", { class: "editor-inline", type: "text", value: item.text,
    maxlength: String(EDITOR_MAX_SUB), "aria-label": "字幕文字" });
  block.append(input);
  let done = false;
  const finish = (commit) => {
    if (done) return;
    done = true;
    const value = input.value.trim();
    editorUI.inlineSub = null;
    if (commit && value && value !== item.text) editorChange(editorUI.episode, () => { item.text = value; });
    else {
      const studio = editorUI.studio;
      if (studio && typeof editorRenderTimeline === "function") editorRenderTimeline(studio.timeline, studio.ep);
    }
  };
  input.addEventListener("keydown", (e) => {
    e.stopPropagation();
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.preventDefault(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
  input.addEventListener("pointerdown", (e) => e.stopPropagation());
  input.addEventListener("dblclick", (e) => e.stopPropagation());
  setTimeout(() => { input.focus(); input.select(); }, 0);
}
function editorBindSubDrag(block, item, index, px) {
  block.addEventListener("pointerdown", (e) => {
    if (e.target.closest(".editor-edge, input")) return;
    e.preventDefault();
    e.stopPropagation();
    const before = editorBeginDrag(editorUI.episode);
    const x0 = e.clientX;
    const start0 = Number(item.start) || 0;
    const length0 = Math.max(0.1, (Number(item.end) || 0) - start0);
    let moved = false;
    block.setPointerCapture?.(e.pointerId);
    const tip = h("span", { class: "editor-drag-tip" });
    block.append(tip);
    const move = (ev) => {
      const delta = (ev.clientX - x0) / px;
      if (!moved && Math.abs(ev.clientX - x0) < 3) return;
      moved = true;
      item.start = editorRound(Math.max(0, start0 + delta), 3);
      item.end = editorRound(item.start + length0, 3);
      block.style.left = `${item.start * px}px`;
      tip.textContent = `${item.start.toFixed(1)}–${item.end.toFixed(1)} 秒`;
    };
    const up = () => {
      block.removeEventListener("pointermove", move);
      block.removeEventListener("pointerup", up);
      block.removeEventListener("pointercancel", up);
      tip.remove();
      if (moved) editorEndDrag(editorUI.episode, before);
      else editorSelect({ type: "sub", index });
    };
    block.addEventListener("pointermove", move);
    block.addEventListener("pointerup", up);
    block.addEventListener("pointercancel", up);
  });
}
function editorBindSubEdges(block, item, index, px, start, end) {
  block.querySelectorAll(".editor-edge").forEach((handle) => {
    handle.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const side = handle.classList.contains("left") ? "left" : "right";
      const before = editorBeginDrag(editorUI.episode);
      const x0 = e.clientX;
      handle.setPointerCapture?.(e.pointerId);
      const tip = h("span", { class: "editor-drag-tip" });
      block.append(tip);
      const move = (ev) => {
        const delta = (ev.clientX - x0) / px;
        if (side === "left") {
          item.start = editorRound(editorClamp(start + delta, 0, end - 0.1), 3);
          block.style.left = `${item.start * px}px`;
        } else item.end = editorRound(Math.max(item.start + 0.1, end + delta), 3);
        block.style.width = `${Math.max((item.end - item.start) * px, 16)}px`;
        tip.textContent = `${item.start.toFixed(1)}–${item.end.toFixed(1)} 秒`;
      };
      const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        tip.remove();
        editorEndDrag(editorUI.episode, before);
        editorSelect({ type: "sub", index });
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", up);
      move(e);
    });
  });
}
function editorAddSub(episode) {
  const session = editorSession(episode);
  if (!session) return;
  const index = (session.data.subs || []).length;
  const start = editorRound(Math.max(0, editorVideoTime()), 2);
  editorUI.selection = { type: "sub", index };
  editorUI.inlineSub = index;
  editorChange(episode, (data) => {
    data.subs = data.subs || [];
    data.subs.push({ start, end: editorRound(start + 2, 2), text: "新字幕", kind: "dialogue" });
  });
}
function editorNumber(value, step, min, max, onCommit) {
  const input = h("input", { type: "number", value: String(editorRound(Number(value) || 0, 3)) });
  input.step = String(step);
  if (min !== null) input.min = String(min);
  if (max !== null) input.max = String(max);
  const reset = () => { input.value = String(editorRound(Number(value) || 0, 3)); };
  input.addEventListener("change", () => {
    const v = parseFloat(input.value);
    if (!Number.isFinite(v)) return reset();
    onCommit(v);
  });
  return input;
}
function editorTextInput(value, onCommit, maxLength) {
  const input = h("input", { type: "text", value: value || "" });
  if (maxLength) input.maxLength = maxLength;
  input.addEventListener("change", () => onCommit(input.value));
  return input;
}
function editorField(label, node, hintText) {
  return h("label", { class: "editor-field" }, [
    h("span", { class: "editor-field-label", text: label }), node,
    hintText ? h("span", { class: "editor-field-hint", text: hintText }) : null,
  ]);
}
function editorPropTitle(text, hintText) {
  return h("div", { class: "editor-prop-title" }, [
    h("b", { text }),
    hintText ? h("span", { class: "editor-field-hint", text: hintText }) : null,
  ]);
}
function editorRenderProps(host, episode) {
  const session = editorSession(episode);
  if (!session) return;
  host.replaceChildren();
  const sel = editorUI.selection;
  const data = session.data;
  if (!sel) {
    host.append(h("p", { class: "editor-prop-empty",
      text: "点方块编辑；点两块之间的菱形改转场；双击字幕直接改字。" }));
    return;
  }
  const n = Number(episode);
  let fields;
  if (sel.type === "video") fields = editorVideoProps(data.video?.[sel.index], n);
  else if (sel.type === "card") fields = editorCardProps(data.cards?.[sel.index], n);
  else if (sel.type === "still") fields = editorStillProps(data.stills?.[sel.index], n);
  else if (sel.type === "transition") fields = editorTransitionProps(data.video?.[sel.index], n);
  else if (sel.type === "music") fields = editorMusicProps(data.music?.[sel.index], sel.index, n);
  else if (sel.type === "sfx") fields = editorSfxProps(data.sfx?.[sel.index], sel.index, n);
  else if (sel.type === "sub") fields = editorSubProps(data.subs?.[sel.index], sel.index, n);
  if (!fields) {
    host.append(h("p", { class: "editor-prop-empty", text: "这一项已经不在了。" }));
    return;
  }
  const error = editorIsError(sel.type, sel.index);
  host.append(h("div", { class: `editor-prop-row${error ? " editor-error" : ""}` }, fields));
}
function editorVideoProps(item, episode) {
  if (!item) return null;
  const duration = editorInfo(episode).durations?.[item.file];
  return [
    editorPropTitle(`视频 ${item.segment}`, `${item.file}${duration ? ` · 素材 ${duration.toFixed(2)} 秒` : ""}`),
    editorField("in（素材内秒数）", editorNumber(item.in, 0.1, 0, null, (v) => {
      const value = editorClamp(v, 0, Number(item.out) - 0.1);
      editorChange(episode, () => { item.in = editorRound(value, 3); });
    })),
    editorField("out（素材内秒数）", editorNumber(item.out, 0.1, null, duration || null, (v) => {
      const value = editorClamp(v, Number(item.in) + 0.1, duration || v);
      editorChange(episode, () => { item.out = editorRound(value, 3); });
    }), duration ? `素材只有 ${duration.toFixed(2)} 秒` : null),
    editorField("音量 gain_db", editorNumber(item.gain_db, 0.5, -60, 24, (v) => {
      editorChange(episode, () => { item.gain_db = editorRound(editorClamp(v, -60, 24), 2); });
    })),
    editorField("声音提前 audio_lead（秒）", editorNumber(item.audio_lead, 0.1, 0, 30, (v) => {
      editorChange(episode, () => { item.audio_lead = editorRound(editorClamp(v, 0, 30), 3); });
    })),
    ...(typeof editorAudioVideoFields === "function" ? editorAudioVideoFields(item, episode) : []),
    editorField("转场（和上一段之间）", h("span", { class: "editor-field-text",
      text: `${EDITOR_TRANS_LABEL[item.transition?.type || "cut"] || "硬切"}` +
        `${item.transition && item.transition.type !== "cut" ? ` ${Number(item.transition.duration || 0).toFixed(1)} 秒` : ""}（点菱形改）` })),
  ];
}
function editorCardProps(item, episode) {
  if (!item) return null;
  const lines = h("textarea", { class: "editor-lines", rows: "2", "aria-label": "字卡文字（每行一句）" });
  lines.value = (item.lines || []).join("\n");
  lines.addEventListener("change", () => {
    const value = lines.value.split("\n").map((s) => s.trim().slice(0, 40)).filter(Boolean).slice(0, 8);
    editorChange(episode, () => { item.lines = value; });
  });
  return [
    editorPropTitle(`字卡 ${item.segment}`, item.after ? `插在 ${item.after} 后面` : "放在片头"),
    editorField("秒数", editorNumber(item.seconds, 0.1, 0.1, 600, (v) => {
      editorChange(episode, () => { item.seconds = editorRound(editorClamp(v, 0.1, 600), 3); });
    })),
    editorField("文字（每行一句，最多 8 行）", lines),
    editorField("小字 sub", editorTextInput(item.sub || "", (v) => {
      editorChange(episode, () => { const text = v.trim(); if (text) item.sub = text; else delete item.sub; });
    }, 60)),
  ];
}
function editorStillProps(item, episode) {
  if (!item) return null;
  return [
    editorPropTitle(`静帧 ${item.segment}`, `${item.image}${item.after ? ` · 插在 ${item.after} 后面` : ""}`),
    editorField("秒数", editorNumber(item.seconds, 0.1, 0.1, 600, (v) => {
      editorChange(episode, () => { item.seconds = editorRound(editorClamp(v, 0.1, 600), 3); });
    })),
    editorField("推镜 zoom_to", editorNumber(item.zoom_to ?? 1, 0.01, 1, 2, (v) => {
      editorChange(episode, () => { item.zoom_to = editorRound(editorClamp(v, 1, 2), 3); });
    })),
  ];
}
function editorTransitionProps(item, episode) {
  if (!item) return null;
  const transition = item.transition || { type: "cut", duration: 0 };
  const select = h("select", { "aria-label": "转场类型",
    onchange: (e) => {
      const type = e.target.value;
      editorChange(episode, () => {
        item.transition = { type, duration: type === "cut" ? 0 : (Number(transition.duration) || 0.4) };
      });
    } },
    Object.entries(EDITOR_TRANS_LABEL).map(([value, text]) =>
      h("option", { value, text, selected: value === (transition.type || "cut") })));
  return [
    editorPropTitle(`转场：${item.segment} 之前`, "第一段前面不需要转场"),
    editorField("类型", select),
    editorField("时长（秒）", editorNumber(transition.duration || 0, 0.1, 0, 1.5, (v) => {
      editorChange(episode, () => {
        if ((item.transition?.type || "cut") === "cut") item.transition = { type: "cut", duration: 0 };
        else item.transition = { type: item.transition.type, duration: editorRound(editorClamp(v, 0, 1.5), 3) };
      });
    }), "0–1.5 秒；硬切没有时长"),
  ];
}
function editorSubProps(item, index, episode) {
  if (!item) return null;
  const kindSelect = h("select", { "aria-label": "字幕类型",
    onchange: (e) => {
      const kind = e.target.value;
      editorChange(episode, () => { item.kind = kind; });
    } },
    Object.entries(EDITOR_SUB_LABEL).map(([value, text]) =>
      h("option", { value, text, selected: value === item.kind })));
  const isAi = item.kind === "ai";
  if (isAi) { kindSelect.disabled = true; kindSelect.title = "法规要求每集都要有 AI 标识"; }
  return [
    editorPropTitle(`字幕第 ${index + 1} 条`, `${Number(item.start).toFixed(1)}–${Number(item.end).toFixed(1)} 秒`),
    editorField("类型", kindSelect),
    editorField("文字", editorTextInput(item.text, (v) => {
      const text = v.trim();
      if (!text || text === item.text) return;
      editorChange(episode, () => { item.text = text.slice(0, EDITOR_MAX_SUB); });
    }, EDITOR_MAX_SUB), "最多 40 字"),
    editorField("开始（秒）", editorNumber(item.start, 0.1, 0, null, (v) => {
      editorChange(episode, () => { item.start = editorRound(editorClamp(v, 0, Number(item.end) - 0.1), 3); });
    })),
    editorField("结束（秒）", editorNumber(item.end, 0.1, null, null, (v) => {
      editorChange(episode, () => { item.end = editorRound(Math.max(Number(item.start) + 0.1, v), 3); });
    })),
    h("button", { class: "btn small editor-delete", text: "删除这条字幕", disabled: isAi,
      title: isAi ? "法规要求每集都要有 AI 标识" : "",
      onclick: () => { editorUI.selection = null; editorChange(episode, (d) => { d.subs.splice(index, 1); }); } }),
    isAi ? h("span", { class: "editor-field-hint", text: "法规要求每集都要有 AI 标识，不能删。" }) : null,
  ].filter(Boolean);
}
