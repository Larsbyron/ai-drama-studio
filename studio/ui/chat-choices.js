// 聊天里的"选项按钮"：AI 回复带 choices（{question, options}）时，在气泡下面显示问题和一组按钮。
// app.js 的 renderChatLog() 每条消息调用一次 renderChatChoices(msgs, index)，返回要追加的节点或 null。
// 点选项 = 把选项文字当作这条聊天的用户消息发出去（走 app.js 的 sendChatText，带当前选的模型）。
"use strict";

const CHOICE_INPUT_HINT = "写你的想法……";

// 一条消息里的选项；服务器已经校验过，这里再挡一次坏数据、兼容旧对话
function choiceData(m) {
  const c = m && m.choices;
  if (!c || typeof c.question !== "string" || !Array.isArray(c.options)) return null;
  const options = c.options.filter((o) => typeof o === "string" && o.trim()).map((o) => o.trim());
  return options.length >= 2 ? { question: c.question, options } : null;
}

// 最新一条带选项的 AI 消息的下标；没有返回 -1
function latestChoiceIndex(msgs) {
  for (let i = msgs.length - 1; i >= 0; i -= 1) {
    if (msgs[i] && msgs[i].role === "assistant" && choiceData(msgs[i])) return i;
  }
  return -1;
}

// 这条 AI 消息之后用户实际发的第一句话；还没发过就是 null
function choiceAnswer(msgs, index) {
  for (let i = index + 1; i < msgs.length; i += 1) {
    if (msgs[i] && msgs[i].role === "user") return typeof msgs[i].text === "string" ? msgs[i].text : "";
  }
  return null;
}

function isTypingTarget(el) {
  return !!el && (el.isContentEditable === true || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName));
}

// 点"✎ 自己输入"：只把光标放进输入框，不发送
function focusChoiceInput() {
  const ta = document.querySelector("#viewer .chat-input textarea");
  if (!ta) return;
  ta.placeholder = CHOICE_INPUT_HINT;
  ta.focus();
}

async function sendChoice(text, buttons) {
  buttons.forEach((b) => { b.disabled = true; });
  try {
    await sendChatText(text);   // app.js：和输入框发送同一套接口
  } catch (err) {
    buttons.forEach((b) => { b.disabled = false; });
    uiAlert("选项没有发出去：" + err.message);
  }
}

window.renderChatChoices = function renderChatChoices(msgs, index) {
  const data = choiceData(msgs[index]);
  if (!data) return null;
  const answer = choiceAnswer(msgs, index);
  // 只有最新一条带选项、而且用户还没回过的那条可以点；发送中（busy）一律先禁用
  const active = !viewer.thread?.busy && index === latestChoiceIndex(msgs) && answer === null;
  const buttons = [];
  const optionButton = (option, i) => {
    const picked = answer !== null && answer.trim() === option;
    const btn = h("button", {
      class: "btn choice-btn" + (picked ? " picked" : ""),
      "data-choice": String(i + 1),
      title: active ? "按数字键 " + (i + 1) + " 也可以" : null,
      disabled: !active,
      onclick: () => { if (active) sendChoice(option, buttons); },
    }, [
      h("span", { class: "choice-no", text: (i + 1) + "." }),
      h("span", { class: "choice-text", text: option }),
      picked ? h("span", { class: "choice-picked", text: "✓ 已选" }) : null,
    ]);
    buttons.push(btn);
    return btn;
  };
  const inputBtn = h("button", {
    class: "btn choice-btn choice-input",
    text: "✎ 自己输入",
    disabled: !active,
    title: "把光标放进输入框，自己写",
    onclick: () => { if (active) focusChoiceInput(); },
  });
  buttons.push(inputBtn);   // 发送中也一起禁用
  return h("div", { class: "chat-choices" + (active ? " is-active" : "") }, [
    h("p", { class: "choice-question", text: data.question }),
    ...data.options.map(optionButton),
    inputBtn,
  ]);
};

// 键盘：聊天窗口开着、输入框为空且焦点不在输入框里时，数字键 1–4 = 点对应的选项
document.addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
  if (!/^[1-4]$/.test(e.key)) return;
  const box = document.querySelector("#viewer");
  if (!box || box.hidden) return;
  const ta = box.querySelector(".chat-input textarea");
  if (!ta || ta.value.trim() || document.activeElement === ta || isTypingTarget(document.activeElement)) return;
  const btn = box.querySelector(".chat-choices.is-active .choice-btn[data-choice=\"" + e.key + "\"]");
  if (!btn || btn.disabled) return;
  e.preventDefault();
  btn.click();
});
