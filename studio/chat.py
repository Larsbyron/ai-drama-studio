"""Studio 里"每条视频单独聊天"的后端。

- 每个被聊的文件（target，例如 segments/S03/take1.mp4）一个对话，存在 projects/<项目>/chats/<名字>.json。
- 用户发一句话，后台调用本机的 `claude -p`，用 --resume 接着同一个对话。背后的模型可选：
  DeepSeek（默认，省钱；密钥在 .env 的 DEEPSEEK_API_KEY）或 Claude（用户自己的订阅）。
- 聊天会自动带上这条素材当初的完整提示词和分镜原文；写出的生成方案先过程序检查（chat_context.check_plan），
  不合格就自动打回重写，最多 2 次。方案卡片上可以点"让 Claude 看一眼"复核。
- 聊天里的 Claude **不能运行命令、不能花钱**（禁用 Bash）。要重拍/重生成时，它只写一个生成方案，
  Studio 显示"确认生成"按钮，用户点了，服务器才调用 tools/ark.py。
"""
import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

import chat_context

ROOT = Path(__file__).resolve().parent.parent
ARK = ROOT / "tools" / "ark.py"
MAX_MESSAGE = 4000
CLAUDE_TIMEOUT = 900
GEN_TIMEOUT = 1200
PLAN_RE = re.compile(r"```generate\s*\n(.*?)\n```", re.S)
CHOICES_RE = re.compile(r"```choices\s*\n(.*?)\n```", re.S)
VIDEO_PRICE_PER_SEC = 0.68   # Seedance 2.5 标准版 480p，按日志估算（5 秒约 3.39 元）
IMAGE_PRICE = 0.2
REF_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
CHARACTER_IMAGE_MODEL = "doubao-seedream-5-0-pro-260628"  # 人物图专用（见 build_ark_cmd）
MODELS = ("deepseek", "claude")
DEFAULT_MODEL = "deepseek"
MODEL_NAMES = {"deepseek": "DeepSeek", "claude": "Claude"}
MAX_FIX_ROUNDS = 2          # 方案没过检查时，自动打回重写的次数
HISTORY_FOR_SWITCH = 12     # 换模型时，把最近几条聊天记录带给新模型
HISTORY_CHARS = 3000        # 每条记录最多带多少字（太短会把问题截掉）
MAX_PLANS = 4               # 一条回复里最多几个方案（首帧 + 尾帧）
MIN_CHOICES = 2             # 让用户选的时候，选项最少、最多个数
MAX_CHOICES = 4
MAX_CHOICES_QUESTION = 80   # choices 里的问题最长多少字
MAX_CHOICE_LEN = 40         # 每个选项最长多少字（提示词里要求模型写 30 字以内，这里放宽一点）

_locks = {}
_locks_guard = threading.Lock()

# 所有聊天（视频/图片、镜头、本集）共用的"让用户选"规则；episodes.py 也用这一条
CHOICES_RULE = (
    "需要用户在几个方案里选一个、或回答“要不要”时，在回复最后附一个 ```choices 代码块（JSON）："
    '{"question": "一句话的问题", "options": ["选项 1 的完整说法", "选项 2 ……"]}。'
    "选项 2–4 个，每个不超过 30 个字，写成用户可以直接说出口的完整一句"
    "（例如“做主角母版，约 0.2 元”而不是“A”）；不要自己加“其他/自己输入”，界面会自动加。"
    "一条回复最多一个 choices 块；不需要用户选择时不要加。正文里照常把问题和各选项的区别解释清楚。"
)


class PlanList(list):
    """extract_plan 的返回值：一律是方案列表。

    `.multi` 表示回复里写的是数组（多个方案）；单个 JSON 对象照旧存成 plan/plan_status 字段。
    按老代码的写法 plan["out"] 取第一个方案的字段也还能用。
    """

    multi = False

    def __getitem__(self, key):
        if isinstance(key, str):
            return list.__getitem__(self, 0)[key]
        return list.__getitem__(self, key)


def now():
    return datetime.now().isoformat(timespec="seconds")


def _lock(path):
    with _locks_guard:
        return _locks.setdefault(str(path), threading.Lock())


def _stale(since):
    """忙碌标记超过时限就当作已失效（例如服务器中途重启过）。"""
    try:
        return (datetime.now() - datetime.fromisoformat(since)).total_seconds() > CLAUDE_TIMEOUT + 60
    except (TypeError, ValueError):
        return True


# ---------- 一条消息里的方案（兼容旧格式） ----------
def message_plans(message):
    """一条消息里的方案：[(第几个, 方案, 状态)]。

    新格式是 plans/plan_statuses 两个列表（一条回复给首帧 + 尾帧）；
    旧对话文件里是单个 plan/plan_status，读的时候统一成列表，不要求改写磁盘上的旧文件。
    """
    plans = message.get("plans")
    if isinstance(plans, list):
        statuses = message.get("plan_statuses")
        if not isinstance(statuses, list):
            statuses = []
        out = []
        for i, plan in enumerate(plans):
            if not isinstance(plan, dict):
                continue
            status = statuses[i] if i < len(statuses) and isinstance(statuses[i], str) else "pending"
            out.append((i, plan, status))
        return out
    if isinstance(message.get("plan"), dict):
        return [(0, message["plan"], message.get("plan_status"))]
    return []


def set_plan_status(message, plan_index, status):
    """改一个方案的状态；写回这条消息本来的格式（新的列表或旧的单方案字段）。"""
    if isinstance(message.get("plans"), list):
        statuses = message.get("plan_statuses")
        if not isinstance(statuses, list):
            statuses = ["pending"] * len(message["plans"])
            message["plan_statuses"] = statuses
        while len(statuses) < len(message["plans"]):
            statuses.append("pending")
        statuses[plan_index] = status
    elif isinstance(message.get("plan"), dict):
        message["plan_status"] = status


def latest_plans(thread):
    """最新一条助手回复里的方案：[(第几个, 方案, 状态)]。"""
    for message in reversed(thread.get("messages") or []):
        if message.get("role") == "assistant" and message_plans(message):
            return message_plans(message)
    return []


def plan_at(message, plan_index):
    """取一条消息里的第 plan_index 个方案；没有返回 (None, None)。"""
    for i, plan, status in message_plans(message):
        if i == plan_index:
            return plan, status
    return None, None


def thread_status(thread):
    """这条聊天处理到哪一步了，给 Studio 的卡片显示状态标记用。

    返回 {"state", "updated", "file", "pending"}：
    - state：thinking 正在回复 / generating 生成中 / failed 出错 / ready 新文件好了 /
      decide 等用户决定 / idle 没有要显示的。
    - updated：最后一条消息的 time。
    - file：ready 时是生成好的文件路径，其他状态为 None。
    - pending：decide 是不是因为有还没确认的生成方案（这种永远不降级成"已看过"）。
    判断顺序按优先级从上往下，前面的状态优先。
    """
    messages = thread.get("messages") or []
    updated = messages[-1].get("time") if messages else None
    idle = {"state": "idle", "updated": updated, "file": None, "pending": False}

    if thread.get("busy") and not _stale(thread.get("busy_since")):
        return {**idle, "state": "thinking"}
    if any(status == "running" for m in messages for _i, _p, status in message_plans(m)):
        return {**idle, "state": "generating"}

    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    last_non_user = next((m for m in reversed(messages) if m.get("role") != "user"), None)
    if last_non_user is not None and last_non_user.get("role") == "error":
        return {**idle, "state": "failed"}

    # 最后一次生成的结果：system 消息里带 file（成功是文件路径，失败是 None）
    results = [m for m in messages[last_user + 1:] if m.get("role") == "system" and "file" in m]
    if results:
        latest = results[-1]
        if latest.get("file") is None:
            return {**idle, "state": "failed"}
        return {**idle, "state": "ready", "file": latest["file"]}

    pending = any(status == "pending" for m in messages for _i, _p, status in message_plans(m))
    # 最后一条是助手回复（包括带未回答 choices 的）就是"等你决定"；用户回话后最后一条是 user，自然降级
    if pending or (messages and messages[-1].get("role") == "assistant"):
        return {**idle, "state": "decide", "pending": pending}
    return idle


def chat_path(project_dir, target):
    name = re.sub(r"[^\w\-]+", "_", target).strip("_")[:120] or "chat"
    return Path(project_dir) / "chats" / f"{name}.json"


def episode_number(project_dir, target):
    """target 是本集文档（docs/第N集-*.md）时返回 N；其他素材返回 None。

    episodes 在顶层会 import chat，所以这里延迟 import，避免循环。
    """
    try:
        import episodes
    except ImportError:
        return None
    return episodes.episode_number(project_dir, target)


def default_model(project_dir, target):
    """这条聊天默认用谁：本集聊天（剧本/分镜）用 Claude，其他素材照旧 DeepSeek。"""
    return "claude" if episode_number(project_dir, target) else DEFAULT_MODEL


def load_thread(project_dir, target):
    path = chat_path(project_dir, target)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"target": target, "sessions": {}, "model": default_model(project_dir, target),
            "busy": False, "messages": []}


def _sessions(thread):
    """每个模型各自一条 claude 会话；兼容旧文件里的 session_id（旧的都是 Claude）。"""
    sessions = thread.setdefault("sessions", {})
    if thread.get("session_id") and "claude" not in sessions:
        sessions["claude"] = thread["session_id"]
    thread.pop("session_id", None)
    return sessions


def save_thread(project_dir, thread):
    path = chat_path(project_dir, thread["target"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(thread, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _update(project_dir, target, fn):
    """在锁里读-改-写对话文件，返回改完的对话。"""
    with _lock(chat_path(project_dir, target)):
        thread = load_thread(project_dir, target)
        fn(thread)
        save_thread(project_dir, thread)
        return thread


def append_message(project_dir, target, message):
    """往这条聊天里追加一条系统消息（例如 Codex 检查结果），返回改完的对话。"""
    return _update(project_dir, target, lambda thread: thread["messages"].append(message))


# ---------- 生成方案校验 ----------
def _inside(project_dir, rel, must_exist):
    if not isinstance(rel, str) or not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return None
    p = (Path(project_dir) / rel).resolve()
    try:
        p.relative_to(Path(project_dir).resolve())
    except ValueError:
        return None
    if must_exist and not p.is_file():
        # 镜头文件夹单独放行（只认 segments/<已登记的镜头编号>，不放宽到任意目录）
        if not p.is_dir() or not shot_dir_id(project_dir, rel):
            return None
    return p


def shot_dir_id(project_dir, target):
    """target 是允许聊天的镜头文件夹（segments/<镜头编号>）时返回编号，否则 None。

    只放行"segments/ 下一层"的文件夹，编号不许带 /、..，而且必须在 project.json 的
    segments 或分镜清单里出现过；别的目录一律不放宽。
    """
    if not isinstance(target, str) or not target:
        return None
    parts = Path(target).parts
    if len(parts) != 2 or parts[0] != "segments":
        return None
    sid = parts[1]
    if sid in ("", ".", "..") or "/" in sid or "\\" in sid:
        return None
    return sid if sid in chat_context.shot_ids(project_dir) else None


def chat_target(project_dir, target):
    """能聊天的对象：已存在的文件，或允许的镜头文件夹（文件夹不存在时第一次用会创建）。"""
    path = _inside(project_dir, target, must_exist=False)
    if not path:
        return None
    if path.is_file():
        return path
    return path if shot_dir_id(project_dir, target) else None


def validate_plan(project_dir, plan):
    """检查聊天里 Claude 写的生成方案。返回 (规范化后的方案, 错误信息)。"""
    if not isinstance(plan, dict):
        return None, "方案不是 JSON 对象"
    kind = plan.get("kind")
    if kind not in ("video", "image"):
        return None, "kind 只能是 video 或 image"
    prompt = plan.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 5000:
        return None, "prompt 不能为空，也不能超过 5000 字"
    out = plan.get("out")
    want_ext = ".mp4" if kind == "video" else ".png"
    out_p = _inside(project_dir, out, must_exist=False)
    if not out_p or not out.startswith(("segments/", "assets/")) or out_p.suffix.lower() != want_ext:
        return None, f"out 必须是 segments/ 或 assets/ 下的 {want_ext} 文件"
    if out_p.exists():
        return None, f"{out} 已经存在，换个文件名"
    refs = plan.get("ref") or []
    if not isinstance(refs, list) or len(refs) > 4:
        return None, "ref 最多 4 张"
    for r in refs:
        p = _inside(project_dir, r, must_exist=True)
        if not p or p.suffix.lower() not in REF_EXTS:
            return None, f"参考图不存在或不是图片：{r}"
    clean = {"kind": kind, "prompt": prompt.strip(), "out": out, "ref": refs}
    if kind == "video":
        for key, label in (("first", "首帧图"), ("last", "尾帧图")):
            value = plan.get(key)
            if not value:
                continue
            p = _inside(project_dir, value, must_exist=True)
            if not p or p.suffix.lower() not in REF_EXTS:
                return None, f"{label}不存在：{value}"
            clean[key] = value
        duration = plan.get("duration", 5)
        if not isinstance(duration, int) or isinstance(duration, bool) or not 4 <= duration <= 15:
            return None, "duration 必须是 4 到 15 的整数（秒）"
        clean["duration"] = duration
        clean["audio"] = plan.get("audio", True) is not False
        clean["cost"] = round(duration * VIDEO_PRICE_PER_SEC, 1)
    else:
        clean["cost"] = IMAGE_PRICE
    if plan.get("rewrite") is True:
        clean["rewrite"] = True
    return clean, None


def extract_plan(project_dir, text):
    """从回复里拿出 ```generate``` 方案；返回 (去掉方案后的文字, 方案列表或 None, 错误或 None)。

    代码块里可以是一个 JSON 对象（旧的单方案写法），也可以是一个 JSON 数组（最多 MAX_PLANS 个，
    用来一次给首帧 + 尾帧）。每个方案都会单独校验；有不合格的就把所有问题一起返回。
    """
    m = PLAN_RE.search(text or "")
    if not m:
        return text, None, None
    rest = (text[:m.start()] + text[m.end():]).strip()
    try:
        raw = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        return rest, None, f"生成方案格式错误：{exc}"
    multi = isinstance(raw, list)
    raws = raw if multi else [raw]
    if multi and not raws:
        return rest, None, "generate 代码块里至少要有一个方案"
    if multi and len(raws) > MAX_PLANS:
        return rest, None, f"一次最多 {MAX_PLANS} 个方案"
    plans = PlanList()
    plans.multi = multi
    problems = []
    for i, item in enumerate(raws):
        plan, err = validate_plan(project_dir, item)
        if err:
            problems.append(f"方案 {i + 1}：{err}" if multi else err)
        else:
            plans.append(plan)
    if problems:
        return rest, None, "；".join(problems)
    return rest, plans, None


# ---------- 一条消息里的选项（让用户点的按钮） ----------
def message_choices(message):
    """一条消息里可用的选项 {"question", "options"}；没有或格式不完整返回 None。

    旧对话文件没有 choices 字段，照常返回 None，不影响显示。
    """
    choices = message.get("choices")
    if not isinstance(choices, dict):
        return None
    question = choices.get("question")
    options = choices.get("options")
    if not isinstance(question, str) or not question.strip() or not isinstance(options, list):
        return None
    options = [o.strip() for o in options if isinstance(o, str) and o.strip()]
    if not MIN_CHOICES <= len(options) <= MAX_CHOICES:
        return None
    return {"question": question.strip(), "options": options}


def extract_choices(text):
    """从回复里拿出 ```choices``` 选项块；返回 (去掉这个块后的文字, 选项或 None, 错误或 None)。

    选项块格式：{"question": "一句话的问题", "options": ["选项 1 的完整说法", "选项 2"]}。
    格式不对就整个忽略（正文里模型写的解释照常保留，不给用户报错），把原因返回，
    上层记在消息的 choices_error 上方便排查。
    """
    text = text or ""
    blocks = list(CHOICES_RE.finditer(text))
    if not blocks:
        return text, None, None
    # 从后往前删，前面块的位置不受影响
    rest = text
    for m in reversed(blocks):
        rest = rest[:m.start()] + rest[m.end():]
    rest = rest.strip()
    if len(blocks) > 1:
        return rest, None, "一条回复里最多一个 choices 块"
    try:
        raw = json.loads(blocks[0].group(1))
    except json.JSONDecodeError as exc:
        return rest, None, f"choices 格式错误：{exc}"
    if not isinstance(raw, dict):
        return rest, None, "choices 里要放一个 JSON 对象"
    question = raw.get("question")
    if not isinstance(question, str) or not question.strip():
        return rest, None, "choices 的 question 不能为空"
    question = question.strip()
    if len(question) > MAX_CHOICES_QUESTION:
        return rest, None, f"choices 的 question 不能超过 {MAX_CHOICES_QUESTION} 字"
    options = raw.get("options")
    if not isinstance(options, list) or not MIN_CHOICES <= len(options) <= MAX_CHOICES:
        return rest, None, f"choices 的 options 要有 {MIN_CHOICES}–{MAX_CHOICES} 个选项"
    clean = []
    for opt in options:
        if not isinstance(opt, str) or not opt.strip():
            return rest, None, "choices 的每个选项都要是非空文字"
        opt = opt.strip()
        if len(opt) > MAX_CHOICE_LEN:
            return rest, None, f"choices 的选项不能超过 {MAX_CHOICE_LEN} 字"
        if opt not in clean:
            clean.append(opt)
    if len(clean) < MIN_CHOICES:
        return rest, None, f"choices 的选项去重后不到 {MIN_CHOICES} 个"
    return rest, {"question": question, "options": clean}, None


# ---------- 调用 claude ----------
def frame_sheet(project_dir, target):
    """给视频做一张抽帧拼图（每秒 2 帧），让聊天里的 Claude 能"看"视频。返回相对路径或 None。

    镜头文件夹、图片都没有抽帧拼图，直接返回 None。
    """
    src = Path(project_dir) / target
    if src.suffix.lower() not in (".mp4", ".mov", ".webm") or not src.is_file():
        return None
    out = chat_path(project_dir, target).with_suffix(".frames.jpg")
    if not out.is_file() or out.stat().st_mtime < src.stat().st_mtime:
        out.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vf",
                              "fps=2,scale=240:-1,tile=8x4", "-frames:v", "1", str(out)],
                             capture_output=True, text=True)
        if res.returncode != 0:
            return None
    return out.relative_to(project_dir).as_posix()


def latest_pending_plan(project_dir, target):
    """这段聊天里最近一个还没生成的方案（用户还在讨论它）。没有就返回 None。"""
    for m in reversed(load_thread(project_dir, target)["messages"]):
        for _i, plan, status in message_plans(m):
            if status == "pending":
                return plan
    return None


def baseline_prompt(project_dir, target):
    """改提示词的底稿：有还没生成的上一版方案就接着它改，否则用这条素材当初的提示词。"""
    plan = latest_pending_plan(project_dir, target)
    if plan:
        return plan["prompt"]
    rec = chat_context.original_generation(project_dir, target)
    return rec["prompt"] if rec else None


def context_lines(project_dir, target):
    """这条素材当初的提示词 + 分镜原文 + 上一版还没生成的方案，给模型"在原稿上改"用。"""
    lines = []
    rec = chat_context.original_generation(project_dir, target)
    if rec:
        extra = "、".join(f"{k}={rec[k]}" for k in ("model", "duration", "resolution") if rec.get(k))
        lines += [f"【这条素材当初生成用的完整提示词】（{extra}）", rec["prompt"], "【原提示词结束】"]
    unit = chat_context.storyboard_unit(project_dir, target)
    if unit:
        lines += [f"【分镜里这一镜的原文，出自 {unit['doc']}】", unit["text"], "【分镜原文结束】"]
    plan = latest_pending_plan(project_dir, target)
    if plan:
        lines += ["【这段聊天里上一版还没生成的方案】（用户正在讨论它；用户回答你的问题或补充要求时，**以它为底稿接着改**，"
                  "不要退回到上面的原提示词重写；out 换一个新文件名）",
                  json.dumps({k: v for k, v in plan.items() if k != "cost"}, ensure_ascii=False, indent=1),
                  "【上一版方案结束】"]
    return lines


def is_shot_folder(target):
    """target 是不是镜头文件夹（segments/<镜头编号>）。"""
    parts = Path(target).parts
    return len(parts) == 2 and parts[0] == "segments"


def _shot_context_lines(project_dir, target):
    """镜头文件夹聊天：已有的画面和视频、已选定的首尾帧、可用的场景图和人物母版。"""
    if not is_shot_folder(target):
        return []
    sid = chat_context.segment_id(target)
    info = chat_context.shot_assets(project_dir, sid)
    lines = [f"【这个镜头文件夹 {target}】"]
    lines.append("已有画面（画面/ 下的图片）：" + ("、".join(info["frames"]) if info["frames"] else "还没有")
                 + "。这些图片可以单独打开看和聊天；要用哪张，写清文件名。")
    lines.append("已有视频：" + ("、".join(info["videos"]) if info["videos"] else "还没有") + "。")
    if info["first_frame"]:
        lines.append(f"已选定的首帧：{target}/画面/{info['first_frame']}")
    else:
        lines.append("还没有选定首帧。")
    if info["last_frame"]:
        lines.append(f"已选定的尾帧：{target}/画面/{info['last_frame']}")
    else:
        lines.append("还没有选定尾帧。")
    if info["episode"]:
        lines.append(f"【第{info['episode']}集可用的场景图（assets/scenes/第{info['episode']}集/）】"
                     + ("、".join(info["scenes"]) if info["scenes"] else "这个文件夹里还没有场景图")
                     + "。能直接用已有场景图当首帧的，不要重新生成，直接说用哪一张。")
    else:
        lines.append("【场景图】assets/scenes/ 下按集分文件夹，这个镜头没查到自己属于第几集，用之前先在分镜里确认。")
    lines.append("【人物母版】（人物参考只能用这些原图）"
                 + ("、".join(info["characters"]) if info["characters"] else "还没有母版")
                 + "。有人脸的画面不要做首帧（过不了平台真人检测），用母版 + 场景图当参考。")
    if info["refs"]:
        lines.append("【用户选定的参考图】（视频方案的 ref 必须正好是这几张，不能增删、不能换成别的图）"
                     + "、".join(info["refs"]))
    else:
        lines.append("【用户选定的参考图】还没有选。")
    return lines


def system_prompt(project_dir, target, sheet):
    if episode_number(project_dir, target):
        # 本集聊天：和用户一起写这一集的剧本、分镜（说明放在 episodes.py）
        import episodes
        return episodes.system_prompt(project_dir, target)
    rel_project = Path(project_dir).relative_to(ROOT).as_posix() if Path(project_dir).is_relative_to(ROOT) else str(project_dir)
    is_shot = is_shot_folder(target)
    lines = [
        "你现在在 AI 短剧 Studio 网页的聊天窗口里，和用户讨论一个具体的素材文件。" if not is_shot else
        "你现在在 AI 短剧 Studio 网页的聊天窗口里，和用户讨论分镜里的一个镜头。",
        f"项目文件夹：{rel_project}/（项目说明先看 docs/项目总览.md；每一集的剧本和分镜在 {rel_project}/docs/第N集-标题.md）。",
        f"用户正在看的镜头：{rel_project}/{target}/" if is_shot else f"用户正在看的文件：{rel_project}/{target}",
    ]
    if sheet:
        lines.append(f"这条视频每 0.5 秒一帧的抽帧拼图（从左到右、从上到下）：{rel_project}/{sheet}。回答关于画面的问题前先用 Read 看这张图。")
    lines += [
        "规则：",
        "1. 用中文，简短、口语、不用术语；用户技术背景有限。",
        "2. 你不能运行命令，也不能直接花钱生成。用户要重拍、重生成、出新图时，只写一个生成方案，放在 ```generate 代码块里（JSON），Studio 会显示按钮让用户确认后才执行。格式：",
        '   视频：{"kind":"video","prompt":"完整提示词","out":"segments/<段号>/<新文件名>.mp4","first":"可选，首帧图相对项目的路径","ref":["可选，参考图路径"],"duration":5,"audio":true}',
        '   图片：{"kind":"image","prompt":"完整提示词","out":"assets/scenes/<新文件名>.png","ref":[]}',
        "   路径都相对项目文件夹；out 不能和已有文件重名；duration 4–15 秒；在方案外面用一句话说清改了什么、预计花多少钱（视频约每秒 0.68 元，图片约 0.2 元）。"
        "一次一般只给一个方案；准备一个镜头的画面需要同时给首帧和尾帧时，在一个 ```generate 代码块里放 JSON 数组（最多 4 个方案），Studio 会给每个方案单独的确认按钮。",
        "3. 写提示词必须遵守 docs/创作方法.md 第 7 节的提示词框架（视频八栏、图片七栏、开拍前检查、控制抽卡规则：重拍时先诊断是哪一栏没写清，只改那一栏）。视频提示词沿用分镜里该单元的写法（固定开头、光线、限制）。人物参考只用 characters/<人物>/母版-5.0.png 原图。画面里不要任何文字，字幕都是后期加。",
        "4. 改文档（分镜、剧本等）之前，先在回复里说清要改哪一处、改成什么，等用户明确说可以再用 Edit 改；改完告诉用户改了哪里。不要擅自推翻 docs/项目总览.md 第 4 节的决定。",
        "5. 除非用户要求，不另外找别的 AI 审核。",
        "6. 重拍时**在底稿上改，不要重写**（底稿 = 这段聊天里上一版还没生成的方案；没有的话才用这条素材当初的提示词）：先写一行“诊断：第 X 栏（栏名）……”说清哪里出错、为什么；"
        "然后只改那一栏，其余句子**逐字照抄**原提示词（固定开头、光线句、禁止项一个字都不改）。"
        "写好的方案会被程序自动检查：丢了禁止项、改掉光线句、照抄不到一半，都会被打回。"
        "确实需要整条重写（例如换机位、拆镜头）时，在方案 JSON 里加 \"rewrite\": true 并说明原因。"
        "如果 docs/创作方法.md 里有范例，照范例写。",
        "7. " + CHOICES_RULE,
    ]
    lines += context_lines(project_dir, target)
    lines += _shot_context_lines(project_dir, target)
    return "\n".join(lines)


def run_claude(project_dir, target, message, session_id, model="claude"):
    """真正调用 claude 命令行。返回 (回复文字, 新 session_id, 错误)。测试时会被替换。
    model="deepseek" 时同一个命令行改连 DeepSeek 的接口（--bare：不读本机 CLAUDE.md、不用 Claude 登录）。"""
    sheet = frame_sheet(project_dir, target)
    cmd = ["claude", "-p", message, "--output-format", "json", "--permission-mode", "acceptEdits",
           "--append-system-prompt", system_prompt(project_dir, target, sheet)]
    blocked = ["Bash"]
    env = None
    if model == "deepseek":
        env, err = chat_context.deepseek_env(os.environ)
        if err:
            return None, session_id, err
        cmd += ["--bare"]
        blocked += ["Read(./.env)", "WebFetch", "WebSearch"]
    elif os.environ.get("STUDIO_CHAT_MODEL"):
        cmd += ["--model", os.environ["STUDIO_CHAT_MODEL"]]
    cmd += ["--disallowedTools", *blocked]
    if session_id:
        cmd += ["--resume", session_id]
    try:
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=CLAUDE_TIMEOUT,
                             env=env, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return None, session_id, "这台电脑上找不到 claude 命令行。"
    except subprocess.TimeoutExpired:
        return None, session_id, f"{MODEL_NAMES.get(model, model)} 超过 15 分钟没回复，已停止。"
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return None, session_id, f"{MODEL_NAMES.get(model, model)} 没有正常回复：{(res.stderr or res.stdout)[-300:]}"
    text = data.get("result") or ""
    if data.get("is_error"):
        if model == "claude" and ("authenticate" in text or "OAuth" in text or "login" in text.lower()):
            return None, session_id, "Claude 命令行没登录：在终端运行 claude，然后输入 /login 登录一次。"
        return None, data.get("session_id") or session_id, f"{MODEL_NAMES.get(model, model)} 出错：{text[:300]}"
    return text, data.get("session_id") or session_id, None


def _history_text(messages):
    """换了模型、新模型没有这段会话时，把最近的聊天记录当文字带给它。"""
    picked = [m for m in messages if m.get("role") in ("user", "assistant")][-HISTORY_FOR_SWITCH:]
    if not picked:
        return ""
    rows = [f"{'用户' if m['role'] == 'user' else '助手'}：{m.get('text', '')[:HISTORY_CHARS]}" for m in picked]
    return "【之前在这个镜头下的聊天记录】\n" + "\n".join(rows) + "\n【记录结束】\n\n"


def _fix_request(problems):
    return ("程序检查没通过你刚才的生成方案，问题：\n" + "\n".join(f"- {p}" for p in problems) +
            "\n请只修这些问题，在底稿（上一版方案，没有就是原提示词）基础上改，重新给出完整的 ```generate 方案"
            "（原来给了几个就照旧给几个，首帧、尾帧都要写全）。"
            "\n注意：方案外面的文字是直接给用户看的，只说这一版相对用户看到的上一版改了什么、为什么；"
            "不要提\u201c程序检查\u201d\u201c被打回\u201d\u201c改回原样\u201d这类内部过程。")


def shot_selection(project_dir, target):
    """镜头聊天当前选定的参考图/首尾帧；不是镜头文件夹时返回 None。"""
    sid = chat_context.segment_id(target) if is_shot_folder(target) else None
    return chat_context.selection(project_dir, sid) if sid else None


def _ask_with_checks(project_dir, target, message, sid, model, runner):
    """问一次；如果回复里的方案没过检查，自动打回重写（最多 MAX_FIX_ROUNDS 次）。
    返回 (文字, 方案列表, 方案格式错误, 检查问题, session_id, 错误, 打回次数)。"""
    original = baseline_prompt(project_dir, target)
    selection = shot_selection(project_dir, target)
    text, sid, err = runner(project_dir, target, message, sid, model)
    rounds = 0
    while True:
        if err:
            return None, None, None, [], sid, err, rounds
        rest, plans, plan_err = extract_plan(project_dir, text)
        problems = []
        for i, plan in enumerate(plans or []):
            found = check_plan_problems(plan, original, selection)
            prefix = f"方案 {i + 1}：" if getattr(plans, "multi", False) else ""
            problems += [prefix + p for p in found]
        if plan_err:
            problems = [plan_err]
        if not problems or rounds >= MAX_FIX_ROUNDS or not (plans or plan_err):
            return rest, plans, plan_err, problems, sid, None, rounds
        rounds += 1
        text, sid, err = runner(project_dir, target, _fix_request(problems), sid, model)


def check_plan_problems(plan, original, selection=None):
    return chat_context.check_plan(plan, original, selection)


def _reply_worker(project_dir, target, message, sid, model, runner, extra=None):
    # 视频方案要记下"写的时候用户选的是哪几张参考图"，之后选定变了才知道该不该提示重写
    snapshot = shot_selection(project_dir, target)
    rest, plans, plan_err, problems, sid, err, rounds = _ask_with_checks(project_dir, target, message, sid, model, runner)
    if plans and snapshot is not None:
        for plan in plans:
            if isinstance(plan, dict) and plan.get("kind") == "video":
                plan["refs_snapshot"] = {"refs": list(snapshot["refs"]),
                                         "first": snapshot["first"], "last": snapshot["last"]}
    choices = choices_err = None
    if not err:
        # 选项块和方案块可以同时存在；选项只给界面用，正文里不留代码块
        rest, choices, choices_err = extract_choices(rest)

    def finish(thread):
        thread["busy"] = False
        _sessions(thread)[model] = sid
        if err:
            thread["messages"].append({"role": "error", "text": err, "time": now(), "model": model})
            return
        msg = {"role": "assistant", "text": rest, "time": now(), "model": model, **(extra or {})}
        if choices:
            msg["choices"] = choices
        elif choices_err:
            msg["choices_error"] = choices_err
        if plans:
            if getattr(plans, "multi", False):
                # 一条回复给多个方案（首帧 + 尾帧）：每个方案单独确认
                msg["plans"] = list(plans)
                msg["plan_statuses"] = ["pending"] * len(plans)
            else:
                # 单个方案照旧用旧字段存，旧聊天文件、旧代码都还能读
                msg["plan"] = plans[0]
                msg["plan_status"] = "pending"
            if problems:
                msg["plan_warnings"] = problems
        if plan_err:
            msg["plan_error"] = plan_err
        if rounds:
            msg["fix_rounds"] = rounds
        thread["messages"].append(msg)

    _update(project_dir, target, finish)


def _start(project_dir, target, prepare, worker_args, background):
    """加忙碌标记 + 记一条消息，然后在后台跑。prepare(thread, state) 负责写入消息和准备参数。"""
    state = {}

    def add(thread):
        if thread.get("busy") and not _stale(thread.get("busy_since")):
            state["err"] = "还在回复上一句，请稍等。"
            return
        prepare(thread, state)
        if state.get("err"):
            return
        thread["busy"] = True
        thread["busy_since"] = now()

    _update(project_dir, target, add)
    if state.get("err"):
        return None, state["err"]
    args = (project_dir, target, *worker_args(state))
    if background:
        threading.Thread(target=_reply_worker, args=args, daemon=True).start()
    else:
        _reply_worker(*args)
    return load_thread(project_dir, target), None


def send_message(project_dir, target, message, runner=None, background=True, model=None, limit=None):
    """用户发一句话。model 为 None 时沿用这个对话上次用的模型。返回 (对话, 错误)。

    limit 只给内部调用放宽字数上限（例如把 Codex 的意见全文带进本集聊天），用户输入照旧 MAX_MESSAGE。
    """
    max_len = limit or MAX_MESSAGE
    if not isinstance(message, str) or not message.strip():
        return None, "消息不能为空"
    if len(message) > max_len:
        return None, f"消息不能超过 {max_len} 字"
    if model is not None and model not in MODELS:
        return None, "模型只能是 deepseek 或 claude"
    if not chat_target(project_dir, target):
        return None, "要聊的文件不存在"
    if shot_dir_id(project_dir, target):
        # 镜头文件夹还没有就用第一次时创建
        (Path(project_dir) / target).mkdir(parents=True, exist_ok=True)
    text = message.strip()

    def prepare(thread, state):
        use = model or thread.get("model") or DEFAULT_MODEL
        sid = _sessions(thread).get(use)
        earlier = thread["messages"]
        state.update(model=use, sid=sid, prompt=text if sid else _history_text(earlier) + text)
        thread["model"] = use
        thread["messages"].append({"role": "user", "text": text, "time": now()})

    return _start(project_dir, target, prepare,
                  lambda s: (s["prompt"], s["sid"], s["model"], runner or run_claude), background)


# ---------- 让 Claude 复核一个方案 ----------
def review_request(plan, original):
    lines = ["请复核下面这个生成方案，用户准备花钱生成。按 docs/创作方法.md 第 7 节（八栏/七栏、开拍前检查、控制抽卡规则）逐项看：",
             "诊断对不对、是不是只改了出错的那一栏、数字（人数/次数/秒数/方向）写死没有、保持不变的东西写了没有、禁止项全不全。",
             "先用一两句话给结论。没问题就说\u201c可以直接生成\u201d，不要再给方案；有问题就说清改了什么，并给出修正后的完整 ```generate 方案（out 换一个新文件名）。"]
    if original:
        lines += ["【原提示词】", original, "【原提示词结束】"]
    lines += ["【待复核的方案】", json.dumps({k: v for k, v in plan.items() if k != "cost"}, ensure_ascii=False, indent=1), "【方案结束】"]
    return "\n".join(lines)


def review_plan(project_dir, target, index, plan_index=0, runner=None, background=True):
    """用户在方案卡片上点"让 Claude 看一眼"：开一个新的 Claude 会话只看这一个方案（省额度）。"""
    if not isinstance(plan_index, int) or isinstance(plan_index, bool):
        return None, "方案编号不对"

    def prepare(thread, state):
        msgs = thread["messages"]
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(msgs):
            state["err"] = "找不到这个方案"
            return
        msg = msgs[index]
        plan, status = plan_at(msg, plan_index)
        if not plan:
            state["err"] = "找不到这个方案"
            return
        if status != "pending":
            state["err"] = "这个方案已经执行过，不用复核了"
            return
        rec = chat_context.original_generation(project_dir, target)
        state["prompt"] = review_request(plan, rec["prompt"] if rec else None)
        msg["reviewed"] = True
        msgs.append({"role": "user", "text": "请 Claude 复核上面这个方案。", "time": now()})
        if plan_index:
            state["plan_index"] = plan_index

    return _start(project_dir, target, prepare,
                  lambda s: (s["prompt"], None, "claude", runner or run_claude,
                             {"review_of": index, "review_plan_index": s.get("plan_index", 0)}), background)


# ---------- 确认后执行生成 ----------
def build_ark_cmd(project_dir, plan):
    p = Path(project_dir)
    cmd = [sys.executable, str(ARK), plan["kind"], "--prompt", plan["prompt"], "--out", str(p / plan["out"])]
    if plan.get("ref"):
        cmd += ["--ref", *[str(p / r) for r in plan["ref"]]]
    if plan["kind"] == "video":
        if plan.get("first"):
            cmd += ["--first", str(p / plan["first"])]
        if plan.get("last"):
            cmd += ["--last", str(p / plan["last"])]
        cmd += ["--duration", str(plan["duration"])]
        if not plan.get("audio", True):
            cmd += ["--no-audio"]
    else:
        cmd += ["--size", "1152x2048"]
        if is_character_image(plan["out"]):
            # 人物图（母版、群演）一律用 Seedream 5.0 pro 纯文生图：只有它出的人脸能过视频平台的真人检测
            cmd += ["--model", CHARACTER_IMAGE_MODEL]
    return cmd


def is_character_image(out):
    return isinstance(out, str) and out.startswith("assets/characters/")


def run_ark(cmd):
    try:
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=GEN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "生成超过 20 分钟，已停止等待（任务可能仍在平台上跑）。"
    tail = (res.stdout.strip().splitlines() or [""])[-1]
    if res.returncode != 0:
        return False, (res.stderr or res.stdout)[-400:]
    return True, tail


def _gen_worker(project_dir, target, index, plan_index, plan, runner):
    ok, info = runner(build_ark_cmd(project_dir, plan))

    def finish(thread):
        msg = thread["messages"][index]
        set_plan_status(msg, plan_index, "done" if ok else "failed")
        text = f"已生成：{plan['out']}（{info}）" if ok else f"生成失败：{info}"
        thread["messages"].append({"role": "system", "text": text, "time": now(),
                                   "file": plan["out"] if ok else None})

    _update(project_dir, target, finish)


def confirm_generate(project_dir, target, index, plan_index=0, runner=None, background=True):
    """用户点了"确认生成"（一条回复有多个方案时，用 plan_index 选第几个）。返回 (对话, 错误)。"""
    if not isinstance(plan_index, int) or isinstance(plan_index, bool) or plan_index < 0:
        return None, "方案编号不对"
    state = {}

    def start(thread):
        msgs = thread["messages"]
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(msgs):
            state["err"] = "找不到这个方案"
            return
        msg = msgs[index]
        plan, status = plan_at(msg, plan_index)
        if not plan or status != "pending":
            state["err"] = "这个方案已经执行过或不能执行"
            return
        plan, err = validate_plan(project_dir, plan)  # 执行前再查一次（文件可能已存在）
        if err:
            state["err"] = err
            return
        set_plan_status(msg, plan_index, "running")
        thread["messages"].append({"role": "system", "text": f"开始生成 {plan['out']}，预计约 {plan['cost']} 元，需要几分钟。", "time": now()})
        state["plan"] = plan

    thread = _update(project_dir, target, start)
    if state.get("err"):
        return None, state["err"]
    args = (project_dir, target, index, plan_index, state["plan"], runner or run_ark)
    if background:
        threading.Thread(target=_gen_worker, args=args, daemon=True).start()
    else:
        _gen_worker(*args)
        thread = load_thread(project_dir, target)
    return thread, None


def mark_seen(project_dir, target):
    """用户打开了这条聊天：记下看到的最后一条消息时间（存在对话文件里，换浏览器也认）。"""
    if not _inside(project_dir, target, must_exist=False):
        return None, "要标记的聊天不存在"
    path = chat_path(project_dir, target)
    if not path.is_file():
        return {"seen_at": None}, None

    def fix(thread):
        msgs = thread.get("messages") or []
        if msgs:
            thread["seen_at"] = msgs[-1].get("time")

    thread = _update(project_dir, target, fix)
    return {"seen_at": thread.get("seen_at")}, None
