// 镜头卡片上的"分镜画面"一排：做法标签 + 已生成的画面 + 参考图/已有场景首帧 + 待生成的图。
// 只调用 app.js / shots.js 里已有的全局函数（h / api / render / mediaUrl / openViewer /
// openShotChat / sendShotMessage / renderFrameCard …），不拼接 HTML。
"use strict";

const refBaseName = (path) => String(path || "").split("/").pop();
const isCharacterMaster = (path) => /(^|\/)characters\/[^/]+\/母版[^/]*\.(png|jpe?g|webp)$/i.test(String(path || ""));

// ---------- 用户选定的参考图（写进 project.json 的 refs，最多 4 张） ----------
const MAX_SHOT_REFS = 4;   // Seedance 一次最多 4 张参考图（首帧/尾帧不算在这 4 张里）

const shotRefsOf = (seg) => (Array.isArray(seg?.refs) ? seg.refs : []);
const refSelected = (seg, path) => shotRefsOf(seg).includes(path);
// 在第几张（1 开始）；0 = 没选
const refSelectedIndex = (seg, path) => shotRefsOf(seg).indexOf(path) + 1;
const shotHasRefs = (seg) => shotRefsOf(seg).length > 0;

// 当前选定（和服务器 chat_context.selection 一致）：refs + 首尾帧的完整路径
function currentSelection(seg) {
  return {
    refs: shotRefsOf(seg),
    first: seg?.first_frame ? framePath(seg.id, seg.first_frame) : null,
    last: seg?.last_frame ? framePath(seg.id, seg.last_frame) : null,
  };
}

function sameSelection(a, b) {
  const refs = (sel) => [...(sel?.refs || [])].sort().join("|");
  return refs(a) === refs(b)
    && (a?.first || null) === (b?.first || null)
    && (a?.last || null) === (b?.last || null);
}

// 视频方案存下来时的选定和现在的选定不一样 = 过期；旧方案没有快照，当作没过期
function planIsStale(seg, plan) {
  const snap = plan?.refs_snapshot;
  if (!snap || !seg) return false;
  return !sameSelection(snap, currentSelection(seg));
}

function shotRefSelectButton(seg, path) {
  const selected = refSelected(seg, path);
  const disabled = !selected && shotRefsOf(seg).length >= MAX_SHOT_REFS;
  return h("button", {
    class: `btn small select-ref${selected ? " is-selected" : ""}`,
    text: selected ? "☑ 已选参考" : "☐ 选为参考",
    disabled,
    title: disabled ? "最多 4 张" : selected ? "再点一次取消" : "写视频提示词时用这张图",
    onclick: () => chooseRef(seg, path),
  });
}

// 选中卡片左上角的序号角标（"已选 1/4"）
function shotRefOrderBadge(seg, path) {
  const at = refSelectedIndex(seg, path);
  if (!at) return null;
  return h("span", { class: "ref-order", text: `已选 ${at}/${MAX_SHOT_REFS}` });
}

// 标题旁的说明：一眼看到这一镜到底用哪些图
function shotRefsHint(seg) {
  const count = shotRefsOf(seg).length;
  const first = seg?.first_frame ? frameLabel(seg.first_frame) : "未选";
  const base = `已选参考 ${count}/${MAX_SHOT_REFS} · 首帧：${first}`;
  // 从来没选过（project.json 里没有 refs）就不自动帮他选，只提示先选
  const never = !seg?.refs_updated && !count;
  return never ? `${base} · 先选参考图（最多 4 张），再写视频提示词` : base;
}

// 换一批镜头数据后，把打开着的聊天窗口里的 seg 也换成新的
function syncViewerSegments() {
  if (typeof viewer === "undefined" || !state.project || !viewer) return;
  viewer.items.forEach((it) => {
    if (!it.seg?.id || it.kind !== "shot") return;
    const fresh = (state.project.segments || []).find((s) => s.id === it.seg.id);
    if (!fresh) return;
    it.seg = fresh;
    it.chat_status = fresh.chat_status;
  });
}

async function chooseRef(seg, path) {
  const sid = seg?.id;
  if (!sid) return;
  const current = shotRefsOf(seg);
  const next = current.includes(path) ? current.filter((p) => p !== path) : [...current, path];
  if (next.length > MAX_SHOT_REFS) {
    uiAlert("参考图最多 4 张，先取消一张");
    return;
  }
  try {
    const saved = await api(`${shotApi()}/refs`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ segment: sid, refs: next }),
    });
    seg.refs = saved.refs || [];
    seg.refs_updated = saved.refs_updated || null;
    // 选定一变，方案过没过期、标题旁的说明都要跟着变：马上重新拉项目数据，不用等轮询
    await refreshProjectData();
    syncViewerSegments();
    if (!$("#viewer").hidden) renderViewer();
    rerenderKeepScroll();
  } catch (err) {
    uiAlert(`参考图没有保存成功：${err.message}`);
  }
}

// ---------- 写视频提示词前的确认 ----------
function scrollToShotVisuals(sid) {
  const row = document.querySelector(`.shot-visuals[data-seg="${sid}"]`);
  if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
}

function askShotDialog(question, options) {
  const close = () => overlay.remove();
  const overlay = h("div", { class: "ask-overlay", onclick: (e) => { if (e.target === overlay) close(); } }, [
    h("div", { class: "ask-box", role: "dialog", "aria-modal": "true", "aria-label": question }, [
      h("p", { class: "ask-question", text: question }),
      h("div", { class: "ask-actions" }, options.map(([label, fn, primary]) => h("button", {
        class: `btn${primary ? " primary" : ""}`, text: label,
        onclick: () => { close(); fn(); },
      }))),
    ]),
  ]);
  document.body.append(overlay);
  overlay.querySelector(".ask-actions .btn")?.focus();
}

// "写视频提示词"按钮：没选参考图、也没有首帧时先问一句；"去选参考图"滚到分镜画面那一排
function askWriteVideo(seg, shot) {
  const sid = seg?.id || shot?.id;
  if (!sid) return;
  if (shotHasRefs(seg) || seg?.first_frame) {
    // 选了参考图就说明用户要按"只用参考图"（或已有首帧）写，不再多问一句
    sendShotMessage(seg, shot, "video");
    return;
  }
  askShotDialog("还没选参考图，确定让 Claude 自己挑吗？", [
    ["去选参考图", () => scrollToShotVisuals(sid)],
    ["让 Claude 自己挑", () => sendShotMessage(seg, shot, "video"), true],
  ]);
}

// 已经点了"确认生成"、还在等的图：key → {sid, plan}。
// 方案一开生成状态就不是 pending 了（不在 pending_plans 里），所以在本地留一张"生成中…"的卡。
const refGenerating = new Map();
const planKey = (segId, plan) => `${segId}|${plan.index}|${plan.plan_index}`;

function rerenderKeepScroll() {
  const y = window.scrollY;
  render();
  window.scrollTo(0, y);
}

// 占位卡片那个 9:16 空白框用哪张图当背景：优先首帧（已选的画面 → role=first 的参考图）
function shotPosterPath(seg) {
  const frames = seg?.frames || [];
  const refs = seg?.ref_images || [];
  const picked = seg?.first_frame ? frames.find((f) => f.name === seg.first_frame) : null;
  if (picked) return picked.path;
  const refFirst = refs.find((r) => r.role === "first");
  if (refFirst) return refFirst.path;
  if (frames.length) return frames[0].path;
  if (refs.length) return refs[0].path;
  return null;
}

// ---------- 第 1 类：做法标签（大字） ----------
function shotApproachCard(seg, shot) {
  const approach = seg?.approach;
  return h("article", { class: `approach-card${approach ? "" : " empty"}` }, [
    h("span", { class: "approach-label", text: "这一镜怎么做" }),
    h("strong", { class: "approach-text", text: approach || "还没准备画面" }),
    approach ? null : h("button", {
      class: "btn small", text: "准备画面",
      title: "让 Claude 判断这个镜头怎么做，需要的话给出首帧/尾帧方案（你确认才花钱）",
      onclick: () => sendShotMessage(seg, shot, "prepare"),
    }),
  ]);
}

// ---------- 第 3 类：参考图 / 已有场景首帧 ----------
function shotRefCard(seg, shot, ref) {
  const name = refBaseName(ref.path);
  const master = isCharacterMaster(ref.path);
  const isFirst = !master && ref.role === "first";
  const isNew = ref.role === "new";  // 后来在聊天里新生成的图（例如新做的母版、参考图的新版本）
  const badge = isNew ? (master ? "新母版" : "新生成") : master ? "人物母版" : isFirst ? "首帧" : "参考";
  // 人物母版的文件名都叫"母版-5.0.png"，改用人物名区分（例如"主角 母版"）
  const who = master ? (String(ref.path).match(/characters\/([^/]+)\//) || [])[1] : null;
  const shown = who ? `${who} 母版` : frameLabel(name);
  const item = { path: ref.path, label: shown, kind: "image" };
  const open = () => openViewer([item], 0, `${seg?.id || shot?.id || ""} ${badge}`.trim());
  const picked = refSelected(seg, ref.path);
  return h("article", { class: `frame-card ref-card${picked ? " is-ref" : ""}` }, [
    h("button", { class: "frame-thumb ref-thumb", title: `${badge} · 点开看大图`, onclick: open }, [
      h("img", { src: mediaUrl(ref.path), alt: name, loading: "lazy" }),
      h("span", { class: `ref-badge${isFirst ? " first" : ""}${isNew ? " new" : ""}`, text: badge,
        title: ref.from ? `在"${refBaseName(ref.from)}"的聊天里生成的新版本` : undefined }),
      shotRefOrderBadge(seg, ref.path),
    ]),
    h("div", { class: "ref-name", title: ref.path, text: shown }),
    shotRefSelectButton(seg, ref.path),
    h("div", { class: "frame-actions" }, [
      h("button", { class: "btn small", text: "放大看", onclick: open }),
      h("button", { class: "btn small chat-btn", text: "聊天",
        title: "和 AI 单独聊这张图（只改这张图，不动别的）", onclick: open }),
    ]),
  ]);
}

// ---------- 第 4 类：待生成的图（点确认才花钱） ----------
function shotPendingCard(seg, shot, plan) {
  const sid = seg?.id || shot?.id;
  const name = refBaseName(plan.out);
  const key = planKey(sid, plan);
  const generating = refGenerating.has(key);
  const cost = plan.cost === null || plan.cost === undefined ? 0.2 : plan.cost;
  const btn = h("button", {
    class: "btn primary small", text: generating ? "生成中…" : `确认生成（约 ${cost} 元）`,
    disabled: generating, title: "生成这张图要花钱，点了会先问你一次",
    onclick: () => confirmShotPlan(seg, shot, plan, key),
  });
  return h("article", { class: `frame-card pending-card${generating ? " generating" : ""}` }, [
    h("div", { class: "pending-preview" }, [
      h("span", { class: "pending-title", text: `待生成：${name}`, title: plan.out || "" }),
      generating ? h("span", { class: "pending-state", text: "生成中…" }) : null,
    ]),
    h("p", { class: "pending-prompt", text: (plan.prompt || "").slice(0, 40) }),
    h("div", { class: "frame-actions" }, [
      btn,
      h("button", { class: "btn small", text: "聊天", title: "打开这个镜头的聊天",
        onclick: () => openShotChat(seg, shot) }),
    ]),
  ]);
}

async function confirmShotPlan(seg, shot, plan, key) {
  const sid = seg?.id || shot?.id;
  if (!sid) return;
  const cost = plan.cost === null || plan.cost === undefined ? 0.2 : plan.cost;
  if (!(await uiConfirm(`生成这张图约 ${cost} 元，确定吗？`, "确认生成"))) return;
  refGenerating.set(key, { sid, plan });
  rerenderKeepScroll();
  try {
    await api(`${shotApi()}/generate`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target: shotTarget(sid), index: plan.index, plan_index: plan.plan_index }),
    });
    state.dirty = true;
  } catch (err) {
    refGenerating.delete(key);
    rerenderKeepScroll();
    uiAlert(`没有开始生成：${err.message}`);
    return;
  }
  waitPlanGenerated(sid, plan.out, key);
}

// 生成要几分钟：隔几秒重新拉一次项目数据，图片好了它就出现在"已生成的画面"里
async function waitPlanGenerated(sid, out, key, tick = 0) {
  await new Promise((resolve) => setTimeout(resolve, tick ? 4000 : 2500));
  try {
    await refreshProjectData();
  } catch (err) {
    console.warn("刷新项目失败", err);
  }
  const seg = (state.project?.segments || []).find((s) => s.id === sid);
  const done = (seg?.frames || []).some((f) => f.path === out);
  const pending = (seg?.pending_plans || []).some((p) => p.out === out);
  const running = seg?.chat_status?.state === "generating";   // 这个镜头还在生成（成功或失败都会结束）
  const finished = done || !(pending || running);
  if (finished) refGenerating.delete(key);
  rerenderKeepScroll();
  if (finished || tick >= 60) return;   // 约 4 分钟还没好就停，用户可以手动刷新
  return waitPlanGenerated(sid, out, key, tick + 1);
}

// ---------- 一排"分镜画面" ----------
function shotVisualsHint(frames, refs, plans) {
  const parts = [`已生成 ${frames} 张`, `参考 ${refs} 张`];
  if (plans) parts.push(`待生成 ${plans} 张`);
  return `${parts.join(" · ")} · 从左到右：做法 / 画面 / 参考图 / 待生成的图`;
}

// 视频方案写好了还没确认：不过期 = 可以直接去确认；过期 = 参考图改过了，建议按新的重写
function shotVideoPlanCard(seg, shot, plan) {
  const name = refBaseName(plan.out);
  const stale = !!plan.stale;
  const count = plan.refs_count || 0;
  return h("article", { class: `plan-hint-card${stale ? " stale" : ""}` }, [
    h("span", { class: "plan-hint-label", text: stale ? "参考图改过了" : "视频方案已写好" }),
    h("p", {
      class: "plan-hint-text",
      text: stale
        ? "参考图改过了，这个方案还是按旧的写的"
        : `${name}${count ? ` · 用的是你选的 ${count} 张参考图` : " · 没有用参考图"}`,
    }),
    h("div", { class: "form-row" }, [
      h("button", {
        class: `btn small${stale ? " primary" : ""}`,
        text: stale ? "按新参考图重写提示词" : "去确认生成",
        title: stale ? "按你新选的参考图重新写一遍视频提示词（不花钱）" : "打开镜头聊天确认生成",
        onclick: () => (stale ? sendShotMessage(seg, shot, "video") : openShotChat(seg, shot)),
      }),
    ]),
  ]);
}

function shotVisualsRow(seg, shot) {
  const post = !!shot?.post;
  const sid = seg?.id || shot?.id;
  const frames = seg?.frames || [];
  const refs = seg?.ref_images || [];
  const allPlans = seg?.pending_plans || [];
  const plans = allPlans.filter((p) => p.kind === "image");
  const videoPlan = [...allPlans].reverse().find((p) => p.kind === "video");
  // 刚点了确认、还在生成的图：方案已经不是 pending 了，本地留一张"生成中…"的卡
  const known = new Set(plans.map((p) => planKey(sid, p)));
  const running = [...refGenerating.values()]
    .filter((x) => x.sid === sid && !known.has(planKey(sid, x.plan)))
    .map((x) => x.plan);
  const nothing = !frames.length && !refs.length && !plans.length && !running.length && !videoPlan;
  // "后期做"的镜头不准备画面，没有图就不占地方
  if (post && nothing) return null;
  // 已经有视频、当初是直接拍的（没走"准备画面"）：不显示"还没准备画面"，免得误以为没做完
  const hasVideo = (seg?.candidates || []).length > 0;
  const deciding = seg?.chat_status?.state === "decide";
  if (hasVideo && !seg?.approach && nothing && !deciding) return null;
  const cards = [];
  if (!post && !(hasVideo && !seg?.approach)) cards.push(shotApproachCard(seg, shot));
  frames.forEach((f) => cards.push(renderFrameCard(seg, f)));
  refs.forEach((r) => cards.push(shotRefCard(seg, shot, r)));
  plans.forEach((p) => cards.push(shotPendingCard(seg, shot, p)));
  running.forEach((p) => cards.push(shotPendingCard(seg, shot, p)));
  if (videoPlan) cards.push(shotVideoPlanCard(seg, shot, videoPlan));
  if (!post && seg?.chat_status?.state === "decide") {
    cards.push(h("button", {
      class: "decide-hint", text: "Claude 在等你回答 →",
      title: "打开镜头聊天回答它的问题",
      onclick: () => openShotChat(seg, shot),
    }));
  }
  const pendingCount = plans.length + running.length;
  return h("div", { class: "frame-section shot-visuals", "data-seg": sid || "" }, [
    h("div", { class: "frame-head" }, [
      h("h4", { text: "分镜画面" }),
      h("span", {
        class: "hint", text: shotRefsHint(seg),
        title: shotVisualsHint(frames.length, refs.length, pendingCount),
      }),
    ]),
    h("div", { class: "frame-list" }, cards),
  ]);
}
