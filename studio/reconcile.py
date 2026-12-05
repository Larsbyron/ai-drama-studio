"""补记"卡在生成中"的方案状态。

确认生成后，服务器在后台线程里调用 tools/ark.py；如果这时服务器被重启（例如更新了代码），
ark.py 子进程通常会继续跑完并把文件存好，但更新聊天记录的那个线程已经没了，
聊天里就一直显示"生成中"。这里在每次读项目时检查一遍：
- 方案的输出文件已经存在 → 标成 done，并补一条"已生成"的系统消息；
- 文件还不存在、而且已经超过生成超时 + 10 分钟 → 标成 failed，提示重新确认生成。
"""
from datetime import datetime
from pathlib import Path

import chat

GRACE_SECONDS = chat.GEN_TIMEOUT + 600
# 服务器这次启动的时间：在这之前就标着"正在回复"的对话，回复线程已经随旧服务器没了
SERVER_STARTED = datetime.now().isoformat(timespec="seconds")


def _set_status(message, plan_index, status):
    if isinstance(message.get("plan_statuses"), list):
        message["plan_statuses"][plan_index] = status
    else:
        message["plan_status"] = status


def _started_at(messages, after, out):
    """"开始生成 <out>" 那条系统消息的时间。"""
    for m in messages[after + 1:]:
        if m.get("role") == "system" and out in (m.get("text") or "") and "开始生成" in (m.get("text") or ""):
            try:
                return datetime.fromisoformat(m.get("time"))
            except (TypeError, ValueError):
                return None
    return None


def reconcile_thread(project_dir, path):
    """检查一个对话文件；有改动就写回。返回补记了几处。"""
    import json
    try:
        thread = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    target = thread.get("target")
    if not target:
        return 0
    if thread.get("busy") and str(thread.get("busy_since") or "") < SERVER_STARTED:
        def unstick(t):
            if t.get("busy") and str(t.get("busy_since") or "") < SERVER_STARTED:
                t["busy"] = False
                t["messages"].append({"role": "error", "time": chat.now(),
                                      "text": "上一句的回复被 Studio 重启打断了（不是你的问题），请把那句话再发一次。"})
        chat._update(project_dir, target, unstick)
        return 1
    if not any(st == "running" for m in thread.get("messages") or [] for _i, _p, st in chat.message_plans(m)):
        return 0
    fixed = {"n": 0}

    def fix(t):
        msgs = t["messages"]
        for idx, m in enumerate(list(msgs)):
            for plan_index, plan, st in chat.message_plans(m):
                if st != "running":
                    continue
                out = plan.get("out") or ""
                if out and (Path(project_dir) / out).is_file():
                    _set_status(m, plan_index, "done")
                    # 用文件真正生成好的时间，不用"现在"：否则旧视频会被当成刚好的新视频
                    made = datetime.fromtimestamp((Path(project_dir) / out).stat().st_mtime).isoformat(timespec="seconds")
                    msgs.append({"role": "system", "time": made, "file": out,
                                 "text": f"已生成：{out}（服务器中途重启过，状态是事后补记的）"})
                    fixed["n"] += 1
                    continue
                started = _started_at(msgs, idx, out)
                if started and (datetime.now() - started).total_seconds() > GRACE_SECONDS:
                    _set_status(m, plan_index, "failed")
                    msgs.append({"role": "error", "time": chat.now(),
                                 "text": f"{out} 生成中断了（服务器中途重启过），没有拿到文件。可以重新确认生成。"})
                    fixed["n"] += 1

    chat._update(project_dir, target, fix)
    return fixed["n"]


def reconcile_project(project_dir):
    chats = Path(project_dir) / "chats"
    if not chats.is_dir():
        return 0
    return sum(reconcile_thread(project_dir, p) for p in chats.glob("*.json"))
