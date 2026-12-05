// Studio 的“集”：新增一集、本集聊天（剧本 / 分镜）、让 Codex 检查。
// 只调用 app.js 里已有的全局函数（h / api / render / openViewer / chatTag …），不拼接 HTML。
"use strict";

const newEpisodeUI = { open: false, n: 1, title: "", msg: "", busy: false };
const codexUI = {
  status: { running: false, episode: null, started: null, file: null, error: null },
  timer: null,
};

const episodeApiBase = () => `/api/projects/${encodeURIComponent(state.slug)}`;

function episodeInfo(p, n) {
  const list = (p || state.project || {}).episodes || [];
  return list.find((e) => Number(e.n) === Number(n)) || null;
}

function episodeLabel(info) {
  if (!info) return "这一集";
  return info.title ? `第${info.n}集《${info.title}》` : `第${info.n}集`;
}

function episodeStamp(value) {
  if (!value) return "—";
  const date = new Date(Number(value) * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("zh-CN", { hour12: false });
}

// ---------- 新增一集 ----------
function newEpisodeButton(p) {
  return h("button", {
    class: "btn episode new-episode", type: "button", "aria-pressed": String(newEpisodeUI.open),
    text: newEpisodeUI.open ? "取消新增" : "＋ 新增一集",
    title: "在 projects/<项目>/docs/ 下新建一份这一集的文档",
    onclick: () => {
      if (!newEpisodeUI.open) {
        newEpisodeUI.n = Math.max(0, ...episodeNumbers(p)) + 1;
        newEpisodeUI.title = "";
        newEpisodeUI.msg = "";
        newEpisodeUI.busy = false;
      }
      newEpisodeUI.open = !newEpisodeUI.open;
      const y = window.scrollY;
      render();
      window.scrollTo(0, y);
    },
  });
}

function newEpisodeForm(p) {
  if (!newEpisodeUI.open) return null;
  const nInput = h("input", {
    type: "number", min: "1", max: "999", step: "1", inputmode: "numeric",
    "aria-label": "集数", value: String(newEpisodeUI.n),
  });
  nInput.value = String(newEpisodeUI.n);
  const titleInput = h("input", {
    type: "text", maxlength: "20", "aria-label": "集名",
    placeholder: "例如：意外的访客（1–20 个字）",
  });
  titleInput.value = newEpisodeUI.title;
  const msg = h("span", { class: "hint", role: "status" });
  msg.textContent = newEpisodeUI.msg;
  const submit = h("button", {
    class: "btn primary", text: newEpisodeUI.busy ? "正在新建…" : "新建这一集",
    disabled: newEpisodeUI.busy,
  });
  const fail = (text) => {
    newEpisodeUI.msg = text;
    msg.textContent = text;
    msg.style.color = "var(--red)";
  };
  const doSubmit = async () => {
    if (newEpisodeUI.busy) return;
    const title = titleInput.value.trim();
    const n = Number(nInput.value);
    if (!title) return fail("先写集名。");
    if (title.length > 20) return fail("集名最多 20 个字。");
    if (/[\/\\:*?"<>|]/.test(title) || title.includes("..")) {
      return fail("集名里不能有 / \\ : * ? \" < > | 或 ..");
    }
    if (!Number.isInteger(n) || n < 1 || n > 999) return fail("集数要写 1–999 的整数。");
    if (episodeNumbers(p).includes(n)) return fail(`第${n}集已经有了，换个集数。`);
    newEpisodeUI.busy = true;
    submit.disabled = true;
    submit.textContent = "正在新建…";
    msg.textContent = "";
    try {
      const item = await api(`${episodeApiBase()}/episode`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ n, title }),
      });
      newEpisodeUI.open = false;
      newEpisodeUI.busy = false;
      newEpisodeUI.msg = "";
      localStorage.setItem(`studio.episode.${p.slug}`, String(item.n));
      state.raw = JSON.stringify(await api(episodeApiBase()));
      state.project = JSON.parse(state.raw);
      render();
      openEpisodeChat(item.n);
    } catch (err) {
      newEpisodeUI.busy = false;
      submit.disabled = false;
      submit.textContent = "新建这一集";
      fail(err.message);
    }
  };
  submit.addEventListener("click", doSubmit);
  nInput.addEventListener("input", () => (newEpisodeUI.n = nInput.value));
  titleInput.addEventListener("input", () => (newEpisodeUI.title = titleInput.value));
  titleInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); doSubmit(); }
  });
  return h("section", { class: "new-episode-form", "aria-label": "新增一集" }, [
    h("label", { class: "field" }, [h("span", { text: "集数" }), nInput]),
    h("label", { class: "field grow" }, [h("span", { text: "集名" }), titleInput]),
    h("div", { class: "form-row" }, [msg, h("span", { class: "spacer" }), submit]),
    h("p", { class: "hint", text: "新建后会自动切到这一集，并打开本集聊天。已有的文件不会被覆盖。" }),
  ]);
}

// ---------- 分段页上的“本集聊天 / 让 Codex 检查” ----------
function episodeChatButton(p, episode) {
  const info = episodeInfo(p, episode);
  if (!info) return null;
  const hasDoc = !!info.doc;
  const display = hasDoc ? chatDisplay({ path: info.doc, chat_status: info.chat_status }) : null;
  const count = info.chat_status?.count || 0;
  const title = hasDoc
    ? `和 Claude 聊这一集的剧本和分镜${display ? ` · ${display.text}` : ""}${count ? ` · 聊天记录 ${count} 条` : ""}`
    : "这一集还没有 docs/第N集-*.md 文档";
  return h("button", {
    class: `btn chat-btn${display ? " has-status" : ""}`, title,
    onclick: () => openEpisodeChat(Number(info.n)),
  }, [
    document.createTextNode(hasDoc ? "本集聊天（剧本 / 分镜）" : "本集聊天（还没有文档）"),
    display ? chatTag(display) : null,
  ]);
}

function codexRunning(info) {
  return !!(codexUI.status && codexUI.status.running
    && Number(codexUI.status.episode) === Number(info && info.n));
}

function codexButton(info) {
  if (!info || !info.n) return null;
  const running = codexRunning(info);
  return h("button", {
    class: "btn small codex-review-btn", "data-codex-episode": String(info.n),
    text: running ? "Codex 检查中…" : "让 Codex 检查本集",
    disabled: running,
    title: running ? "Codex 只读检查进行中，不会产生额外费用"
      : "用 ChatGPT 订阅里的 Codex 只读检查这一集的剧本和分镜（可选，不会额外付费）",
    onclick: () => askCodexReview(Number(info.n)),
  });
}

function codexHint(info) {
  const st = codexUI.status || {};
  if (!info || Number(st.episode) !== Number(info.n)) return null;
  if (st.running) return h("span", { class: "hint codex-hint", text: "Codex 只读检查中，大约几分钟；不会额外付费。" });
  if (st.error) return h("span", { class: "hint codex-hint error", text: st.error });
  if (st.file) return h("span", { class: "hint codex-hint", text: `意见已存到 ${st.file}` });
  return null;
}

function episodeChatBar(p, episode) {
  if (episode === "test" || !Number(episode)) return null;
  const info = episodeInfo(p, episode);
  if (!info) return null;
  return h("div", { class: "episode-actions" }, [
    episodeChatButton(p, episode),
    info.doc ? codexButton(info) : null,
    info.doc ? codexHint(info) : null,
  ]);
}

function renderNoStoryboard(p, episode) {
  const info = episodeInfo(p, episode);
  return h("section", { class: "empty-storyboard" }, [
    h("h3", { text: `${episodeLabel(info || { n: episode })}还没有分镜` }),
    h("p", { text: "这一集还没有分镜。打开“本集聊天”，先和 Claude 定剧本，再让它拆成镜头。" }),
  ]);
}

// ---------- 打开本集聊天 ----------
function openEpisodeChat(n) {
  const info = episodeInfo(state.project, n);
  if (!info) {
    uiAlert(`没有第${n}集，先刷新一下页面。`);
    return;
  }
  if (!info.doc) {
    uiAlert(`第${n}集还没有文档。先点“＋ 新增一集”，或在 projects/${state.slug}/docs/ 里建一份第${n}集-*.md。`);
    return;
  }
  const item = {
    path: info.doc, label: episodeLabel(info), kind: "episode", episode: info,
    chat_status: info.chat_status,
  };
  openViewer([item], 0, episodeLabel(info));
}

// ---------- 聊天窗口左边：这一集的概况 ----------
function renderEpisodeStage(it) {
  const info = it.episode || episodeInfo(state.project, it.episode && it.episode.n) || {
    n: 0, title: "", doc: "", scenes: [], shots: 0, updated: null, chat_status: null,
  };
  const scenes = info.scenes || [];
  return h("div", { class: "episode-stage" }, [
    h("div", { class: "episode-stage-head" }, [
      h("h2", { text: episodeLabel(info) }),
      h("p", { class: "episode-stage-doc", text: info.doc ? `文档：${info.doc}` : "还没有文档" }),
    ]),
    h("dl", { class: "episode-meta" }, [
      h("dt", { text: "已有镜头" }), h("dd", { text: `${info.shots || 0} 个` }),
      h("dt", { text: "最后修改" }), h("dd", { text: episodeStamp(info.updated) }),
      h("dt", { text: "本集聊天" }), h("dd", { text: `${info.chat_status?.count || 0} 条记录` }),
    ]),
    h("div", { class: "episode-scenes" }, [
      h("h3", { text: "文档里的场" }),
      scenes.length
        ? h("ul", {}, scenes.map((scene) => h("li", { text: scene })))
        : h("p", { class: "hint", text: "文档里还没有场标题（### / ####）。" }),
    ]),
    h("div", { class: "episode-actions" }, [
      codexButton(info),
      codexHint(info),
    ]),
    h("p", { class: "hint", text: "右边先和 Claude 定剧本，再拆分镜。分镜写进文档后，分段页会自动出现这一集的镜头占位卡。" }),
  ]);
}

// ---------- 让 Codex 检查（只读、可选、不产生费用） ----------
async function askCodexReview(n) {
  const ok = await uiConfirm(`用 ChatGPT 订阅里的 Codex 只读检查第 ${n} 集的剧本和分镜，大约几分钟，不会额外付费。开始吗？`, "开始检查");
  if (!ok) return;
  try {
    codexUI.status = await api(`${episodeApiBase()}/codex-review`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ episode: Number(n) }),
    });
    refreshCodexButtons();
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
    if (!$("#viewer").hidden) renderViewer();
    scheduleCodexPoll();
  } catch (err) {
    uiAlert(`Codex 检查没有开始：${err.message}`);
  }
}

function refreshCodexButtons() {
  document.querySelectorAll(".codex-review-btn").forEach((btn) => {
    const n = Number(btn.dataset.codexEpisode);
    const running = !!(codexUI.status && codexUI.status.running
      && Number(codexUI.status.episode) === n);
    btn.disabled = running;
    btn.textContent = running ? "Codex 检查中…" : "让 Codex 检查本集";
  });
}

function scheduleCodexPoll() {
  clearTimeout(codexUI.timer);
  codexUI.timer = null;
  if (!codexUI.status || !codexUI.status.running) return;
  codexUI.timer = setTimeout(pollCodexStatus, 3000);
}

async function pollCodexStatus() {
  codexUI.timer = null;
  if (!state.slug) return;
  try {
    codexUI.status = await api(`${episodeApiBase()}/codex-review`);
    refreshCodexButtons();
    if (codexUI.status.running) {
      // 检查在跑：聊天窗口开着就顺便刷新，能看到“已存到评审”之后 Claude 的逐条说明
      if (!$("#viewer").hidden && currentItem()?.kind === "episode") loadChat();
      codexUI.timer = setTimeout(pollCodexStatus, 3000);
      return;
    }
    // 检查结束：重新拉项目（文档修改时间、镜头数、聊天状态），窗口里也刷新意见
    state.raw = JSON.stringify(await api(episodeApiBase()));
    state.project = JSON.parse(state.raw);
    if (!$("#viewer").hidden && currentItem()?.kind === "episode") {
      const n = currentItem()?.episode?.n;
      const fresh = episodeInfo(state.project, n);
      if (fresh) viewer.items[viewer.index] = { ...currentItem(), episode: fresh, chat_status: fresh.chat_status };
      renderViewer();
      loadChat();
    }
    const y = window.scrollY;
    render();
    window.scrollTo(0, y);
  } catch (err) {
    codexUI.timer = setTimeout(pollCodexStatus, 5000);
  }
}

function resetCodexStatus() {
  clearTimeout(codexUI.timer);
  codexUI.timer = null;
  codexUI.status = { running: false, episode: null, started: null, file: null, error: null };
  newEpisodeUI.open = false;
  newEpisodeUI.busy = false;
  newEpisodeUI.msg = "";
}

async function syncCodexStatus() {
  if (!state.slug) return;
  try {
    codexUI.status = await api(`${episodeApiBase()}/codex-review`);
    refreshCodexButtons();
    if (codexUI.status.running) scheduleCodexPoll();
  } catch (err) {
    // 刷新失败不打扰用户，下一次打开页面或点按钮时再说
  }
}

// 页面打开时如果后台正在检查，按钮要显示“Codex 检查中…”
setTimeout(() => syncCodexStatus(), 1200);
