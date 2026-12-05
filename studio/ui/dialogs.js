// 页面内的提示框和确认框，代替浏览器自带的 alert / confirm。
// 原因：在 Claude 桌面应用的浏览器面板等环境里，浏览器自带的弹窗不会显示、直接当成"取消"，
// 用户点了按钮却什么反应都没有。这里画在页面上，任何浏览器都能看到。

function uiDialog({ message, okText = "好的", cancelText = null, danger = false }) {
  return new Promise((resolve) => {
    const prev = document.activeElement;
    const close = (value) => {
      overlay.remove();
      document.removeEventListener("keydown", onKey, true);
      if (prev && prev.focus) prev.focus();
      resolve(value);
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(false); }
      if (e.key === "Enter") { e.preventDefault(); e.stopPropagation(); close(true); }
    };
    const ok = document.createElement("button");
    ok.className = `btn ${danger ? "primary" : "primary"}`;
    ok.textContent = okText;
    ok.addEventListener("click", () => close(true));
    const buttons = document.createElement("div");
    buttons.className = "ui-dialog-buttons";
    if (cancelText) {
      const cancel = document.createElement("button");
      cancel.className = "btn";
      cancel.textContent = cancelText;
      cancel.addEventListener("click", () => close(false));
      buttons.append(cancel);
    }
    buttons.append(ok);
    const text = document.createElement("p");
    text.className = "ui-dialog-text";
    text.textContent = message;
    const box = document.createElement("div");
    box.className = "ui-dialog";
    box.setAttribute("role", cancelText ? "alertdialog" : "dialog");
    box.setAttribute("aria-modal", "true");
    box.append(text, buttons);
    const overlay = document.createElement("div");
    overlay.className = "ui-dialog-overlay";
    overlay.addEventListener("click", (e) => { if (e.target === overlay) close(false); });
    overlay.append(box);
    document.body.append(overlay);
    document.addEventListener("keydown", onKey, true);
    ok.focus();
  });
}

// 提示：只有"好的"一个按钮。不用等它返回。
function uiAlert(message) {
  return uiDialog({ message: String(message), okText: "好的" });
}

// 确认：返回 Promise<true/false>，用 `if (!(await uiConfirm("…"))) return;`
function uiConfirm(message, okText = "确定", cancelText = "取消") {
  return uiDialog({ message: String(message), okText, cancelText });
}
