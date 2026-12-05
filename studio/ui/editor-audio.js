// 剪辑台里的声音部分：音乐 / 音效（含旁白）属性栏、视频段的"声音延续 / 声音起点"和声音尾巴画法。
// editor-tracks.js 已经 800 行，新代码都放这里（index.html 里在 editor-tracks.js 之后引入）。
"use strict";

// ---------- 视频段：声音跨镜（L-cut / J-cut） ----------
function editorAudioVideoFields(item, episode) {
  const duration = editorInfo(episode).durations?.[item.file];
  const tailMax = duration ? Math.max(0, Math.min(4, duration - Number(item.out))) : 4;
  const inMax = Math.max(0, Number(item.out) - 0.1);
  return [
    editorField("声音延续 audio_tail（秒）", editorNumber(item.audio_tail || 0, 0.1, 0, 4, (v) => {
      editorChange(episode, () => { item.audio_tail = editorRound(editorClamp(v, 0, tailMax), 3); });
    }), "画面切走后声音再继续（0–4 秒，盖在下一段画面上）"),
    editorField("声音起点 audio_in（秒）", editorNumber(item.audio_in ?? item.in, 0.1, 0, null, (v) => {
      editorChange(episode, () => { item.audio_in = editorRound(editorClamp(v, 0, inMax), 3); });
    }), "默认等于 in；比 in 早就是 J-cut（声音提前进来）"),
  ];
}

// 视频轨方块上的浅色"声音尾巴"：从这一段末尾延伸到下一段上面，一眼看出跨镜了
function editorRenderAudioTail(row, entry, px) {
  if (entry.kind !== "video") return;
  const tail = Number(entry.item.audio_tail) || 0;
  if (tail <= 0.001) return;
  const left = (entry.start + entry.length) * px;
  row.append(h("div", {
    class: "editor-audio-tail",
    style: `left:${left}px;width:${Math.max(tail * px, 4)}px`,
    title: `${entry.item.segment} 的声音还在延续 ${tail.toFixed(1)} 秒（L-cut：画面先切，话说完）`,
    "aria-hidden": "true",
  }));
}

// ---------- 音乐 ----------
function editorMediaSelect(value, media, pendingText, onCommit) {
  const options = [h("option", { value: "", text: pendingText, selected: !value }),
    ...(media || []).map((path) => h("option", { value: path, text: stem(path.split("/").pop()), selected: path === value }))];
  const select = h("select", { "aria-label": "选择文件" }, options);
  select.addEventListener("change", () => onCommit(select.value || null));
  return select;
}

function editorToggle(checked, text, onCommit) {
  const input = h("input", { type: "checkbox", checked: !!checked });
  input.addEventListener("change", () => onCommit(input.checked));
  return h("span", { class: "editor-toggle" }, [input, h("span", { text })]);
}

function editorMusicProps(item, index, episode) {
  if (!item) return null;
  const info = editorInfo(episode);
  const media = info.media?.music || [];
  const fileDur = info.audio_durations?.[item.file];
  return [
    editorPropTitle(`音乐第 ${index + 1} 段`, item.file || "（待配乐）"),
    editorField("文件", editorMediaSelect(item.file, media, "（待配乐）", (v) => {
      editorChange(episode, () => { item.file = v; if (!v && !item.label) item.label = "待配乐"; });
    })),
    editorField("开始 start（秒）", editorNumber(item.start, 0.1, 0, null, (v) => {
      editorChange(episode, () => { item.start = editorRound(Math.max(0, v), 3); });
    })),
    editorField("时长 duration（秒）", editorNumber(item.duration, 0.1, 0.1, null, (v) => {
      editorChange(episode, () => { item.duration = editorRound(Math.max(0.1, v), 3); });
    })),
    editorField("从第几秒开始取 src_start（秒）", editorNumber(item.src_start || 0, 0.1, 0, fileDur || null, (v) => {
      editorChange(episode, () => { item.src_start = editorRound(Math.max(0, v), 3); });
    }), fileDur ? `文件 ${fileDur.toFixed(1)} 秒` : null),
    editorField("循环 loop", editorToggle(!!item.loop, "块比文件长时循环补足", (v) => {
      editorChange(episode, () => { item.loop = v; });
    }), "接缝做 0.5 秒交叉淡化"),
    editorField("音量 gain_db", editorNumber(item.gain_db, 0.5, -60, 24, (v) => {
      editorChange(episode, () => { item.gain_db = editorRound(editorClamp(v, -60, 24), 2); });
    })),
    editorField("淡入（秒）", editorNumber(item.fade_in || 0, 0.1, 0, Number(item.duration) || 0, (v) => {
      editorChange(episode, () => { item.fade_in = editorRound(editorClamp(v, 0, Number(item.duration)), 3); });
    })),
    editorField("淡出（秒）", editorNumber(item.fade_out || 0, 0.1, 0, Number(item.duration) || 0, (v) => {
      editorChange(episode, () => { item.fade_out = editorRound(editorClamp(v, 0, Number(item.duration)), 3); });
    })),
    editorField("说明 label", editorTextInput(item.label || "", (v) => {
      const text = v.trim();
      editorChange(episode, () => { item.label = text || (item.file ? "" : "待配乐"); });
    }, 80)),
    h("button", { class: "btn small editor-delete", text: "删除这段音乐",
      onclick: () => { editorUI.selection = null; editorChange(episode, (d) => { d.music.splice(index, 1); }); } }),
  ];
}

// ---------- 音效 / 旁白 ----------
function editorSfxProps(item, index, episode) {
  if (!item) return null;
  const media = editorInfo(episode).media?.sfx || [];
  const kind = item.kind === "voice" ? "voice" : "sfx";
  const kindSelect = h("select", { "aria-label": "音效类型",
    onchange: (e) => {
      const value = e.target.value;
      editorChange(episode, () => { item.kind = value; });
    } },
    [h("option", { value: "sfx", text: "音效", selected: kind === "sfx" }),
      h("option", { value: "voice", text: "旁白", selected: kind === "voice" })]);
  return [
    editorPropTitle(`音效第 ${index + 1} 条`, item.file || "（待配音效）"),
    editorField("文件", editorMediaSelect(item.file, media, "（待配音效）", (v) => {
      editorChange(episode, () => { item.file = v; if (!v && !item.label) item.label = "待配音效"; });
    })),
    editorField("类型", kindSelect, "旁白（画外音）出现时，音乐自动再压低 8 dB"),
    editorField("开始 start（秒）", editorNumber(item.start, 0.1, 0, null, (v) => {
      editorChange(episode, () => { item.start = editorRound(Math.max(0, v), 3); });
    })),
    editorField("时长 duration（秒，可选）", editorNumber(item.duration ?? 0, 0.1, 0, null, (v) => {
      editorChange(episode, () => {
        if (v > 0) item.duration = editorRound(v, 3);
        else delete item.duration;
      });
    }), "0 表示用到文件结束"),
    editorField("音量 gain_db", editorNumber(item.gain_db, 0.5, -60, 24, (v) => {
      editorChange(episode, () => { item.gain_db = editorRound(editorClamp(v, -60, 24), 2); });
    })),
    editorField("淡入（秒）", editorNumber(item.fade_in || 0, 0.1, 0, null, (v) => {
      editorChange(episode, () => { item.fade_in = editorRound(Math.max(0, v), 3); });
    })),
    editorField("淡出（秒）", editorNumber(item.fade_out || 0, 0.1, 0, null, (v) => {
      editorChange(episode, () => { item.fade_out = editorRound(Math.max(0, v), 3); });
    })),
    editorField("说明 label", editorTextInput(item.label || "", (v) => {
      const text = v.trim();
      editorChange(episode, () => { item.label = text || (item.file ? "" : "待配音效"); });
    }, 80)),
    h("button", { class: "btn small editor-delete", text: "删除这条音效",
      onclick: () => { editorUI.selection = null; editorChange(episode, (d) => { d.sfx.splice(index, 1); }); } }),
  ];
}
