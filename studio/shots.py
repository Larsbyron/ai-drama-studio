"""Studio 的"准备画面 → 写视频提示词 → 生成视频"三步流程后端（单个镜头 + 整集批量）。

- 两条一键消息（准备画面、写视频提示词）都发给镜头文件夹聊天 `segments/<镜头>`，固定用 Claude。
- 画面（首帧/尾帧）存在 `segments/<镜头>/画面/` 下；选定结果写进 `project.json` 的
  `first_frame` / `last_frame`（文件名，空 = 取消）。
- 批量任务按顺序一个一个做，同一项目同时只允许一个；花钱的动作只有用户确认后才执行。

本模块只被 server.py 和测试使用；`server` 在函数里延迟导入（server 顶层 import 了 shots，
顶层互相 import 会成环）。
"""
import json
import re
import threading
from datetime import datetime
from pathlib import Path

import chat
import chat_context

MAX_BATCH_ITEMS = 60
MAX_SHOT_REFS = 4            # Seedance 一次最多 4 张参考图（首帧/尾帧不算在这 4 张里）
BATCH_STALE_SECONDS = chat.CLAUDE_TIMEOUT + 60   # 批量任务多久没有进展就当已经停了

COMMON_RULES = (
    "要求：必须遵守分镜里这一镜的原文；人数、次数、秒数、方向这些数字全部写死；"
    "画面里不要出现任何文字（字幕、时间卡、姓名牌都是后期加）；一次只处理这一个镜头，不要顺带改别的镜头。"
)

PREPARE_MESSAGE = """请给这个镜头准备画面。
第一步：先判断这个镜头用哪种做法，回复第一行固定写“做法：首帧 / 首帧+尾帧 / 只用参考图（母版+场景图） / 后期做”，然后用一两句话说明理由。
判断时遵守这些规矩：
- 有人脸的镜头不做首帧（首帧里的人脸过不了平台真人检测），用人物母版 + 场景图当参考。
- 尾帧只在要和下一镜接上时才做。
- 空镜、道具、手、模型这类难画的东西优先做首帧。
- 能直接用已有场景图当首帧的，不要生成：第一行写“做法：首帧（用已有场景图）”，第二行固定写“首帧用：assets/scenes/第N集/<文件名>”。
需要生成画面时，给图片方案：在一个 ```generate 代码块里放一个 JSON 数组（最多 2 个方案：首帧、尾帧），每个方案 kind 是 "image"，out 写在 segments/<镜头>/画面/ 下（例如 segments/S07/画面/首帧-1.png、segments/S07/画面/尾帧-1.png）；提示词按 docs/创作方法.md 7.2 的七栏写；ref 最多 4 张，可以引用 assets/scenes/第N集/ 里的场景图，人物只用 assets/characters/<人物>/母版-5.0.png 原图。
写之前先用 7.3 开拍前检查过一遍，并按 7.4 的规则（先一条、失败先诊断再改）。
""" + COMMON_RULES


def _read_json(path):
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {"_error": f"{path.name} 读取失败：{exc}"}


def _write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _shot_id(project_dir, segment):
    """合法的镜头编号：在 project.json 或分镜里，且不许带路径。"""
    if not isinstance(segment, str) or not segment or segment in (".", ".."):
        return None
    if "/" in segment or "\\" in segment:
        return None
    return segment if segment in chat_context.shot_ids(project_dir) else None


def _storyboard_meta(project_dir, sid):
    import server  # 延迟导入，避免顶层循环 import
    for episode, items in server.scan_storyboard(project_dir).items():
        for shot in items:
            if str(shot.get("id")) == str(sid):
                return {"title": shot.get("title", ""),
                        "episode": int(episode) if str(episode).isdigit() else None}
    return {}


# ---------- 画面（首帧 / 尾帧） ----------
def set_frame(project_dir, data):
    """把某个镜头选定的首帧/尾帧写进 project.json（file 为 None = 取消）。返回 (镜头条目, 错误)。"""
    if not isinstance(data, dict):
        return None, "请求格式错误"
    segment = data.get("segment")
    role = data.get("role")
    file = data.get("file")
    if _shot_id(project_dir, segment) is None:
        return None, "找不到这个镜头"
    if role not in ("first", "last"):
        return None, "role 只能是 first 或 last"
    if file is not None:
        # 也接受写全路径 segments/<镜头>/画面/<文件名>，存进 project.json 时只留文件名
        prefix = f"segments/{segment}/画面/"
        if isinstance(file, str) and file.startswith(prefix):
            file = file[len(prefix):]
        if not isinstance(file, str) or not file or "/" in file or "\\" in file or file.startswith("."):
            return None, "画面文件名不对"
        frame = Path(project_dir) / "segments" / segment / "画面" / file
        if not frame.is_file() or frame.suffix.lower() not in chat_context.REF_IMAGE_EXTS:
            return None, "这个画面不在 画面/ 文件夹里"
    path = Path(project_dir) / "project.json"
    meta = _read_json(path)
    if "_error" in meta:
        return None, meta["_error"]
    segs = meta.setdefault("segments", [])
    if not isinstance(segs, list):
        return None, "project.json 的 segments 不是列表"
    seg = next((x for x in segs if isinstance(x, dict) and str(x.get("id")) == segment), None)
    if seg is None:
        # 分镜里有、还没拍的镜头：新建一条
        info = _storyboard_meta(project_dir, segment)
        seg = {"id": segment, "title": info.get("title", ""), "status": "todo",
               "episode": info.get("episode")}
        segs.append(seg)
    key = "first_frame" if role == "first" else "last_frame"
    if file is None:
        seg.pop(key, None)
    else:
        seg[key] = file
    _write_json(path, meta)
    return seg, None


def _frame_rel(sid, name):
    return f"segments/{sid}/画面/{name}"


# ---------- 用户选定的参考图 ----------
CHARACTER_RE = re.compile(r"^assets/characters/([^/]+)/")
SCENE_RE = re.compile(r"^assets/scenes/([^/]+)/(.+)$")
PROP_RE = re.compile(r"^assets/props/(.+)$")
FRAME_RE = re.compile(r"^segments/([^/]+)/画面/(.+)$")


def ref_description(rel):
    """一张参考图"是什么"：人物母版写人物名，场景图写场景名，镜头画面写道具/画面名。"""
    m = CHARACTER_RE.match(rel)
    if m:
        who = m.group(1)
        return f"人物「{who}」的母版" if rel.endswith("母版-5.0.png") else f"人物「{who}」的图"
    m = SCENE_RE.match(rel)
    if m:
        return f"场景「{Path(m.group(2)).stem}」（{m.group(1)}）"
    m = PROP_RE.match(rel)
    if m:
        return f"道具「{Path(m.group(1)).stem}」"
    m = FRAME_RE.match(rel)
    if m:
        return f"镜头 {m.group(1)} 的画面「{Path(m.group(2)).stem}」"
    return "参考图"


def _clean_ref(project_dir, rel):
    """校验一个参考图路径；合法返回 (规范化后的相对路径, None)，否则 (None, 中文错误)。"""
    if not isinstance(rel, str) or not rel.strip():
        return None, "参考图路径不对"
    rel = rel.strip()
    if rel.startswith("/") or ".." in Path(rel).parts:
        return None, f"参考图路径不对：{rel}"
    path = Path(project_dir) / rel
    try:
        path.resolve().relative_to(Path(project_dir).resolve())
    except (ValueError, OSError):
        return None, f"参考图路径不对：{rel}"
    if not path.is_file() or path.suffix.lower() not in chat_context.REF_IMAGE_EXTS:
        return None, f"参考图不存在或不是图片：{rel}"
    return rel, None


def set_refs(project_dir, data):
    """把用户选定的参考图写进 project.json（`refs`，最多 4 张，去重）。返回 (镜头条目, 错误)。"""
    if not isinstance(data, dict):
        return None, "请求格式错误"
    segment = data.get("segment")
    raw = data.get("refs")
    if _shot_id(project_dir, segment) is None:
        return None, "找不到这个镜头"
    if not isinstance(raw, list):
        return None, "refs 必须是列表"
    refs = []
    for rel in raw:
        clean, err = _clean_ref(project_dir, rel)
        if err:
            return None, err
        if clean not in refs:
            refs.append(clean)
    if len(refs) > MAX_SHOT_REFS:
        return None, "参考图最多 4 张，先取消一张"
    path = Path(project_dir) / "project.json"
    meta = _read_json(path)
    if "_error" in meta:
        return None, meta["_error"]
    segs = meta.setdefault("segments", [])
    if not isinstance(segs, list):
        return None, "project.json 的 segments 不是列表"
    seg = next((x for x in segs if isinstance(x, dict) and str(x.get("id")) == segment), None)
    if seg is None:
        # 分镜里有、还没拍的镜头：新建一条（和 set_frame 一样）
        info = _storyboard_meta(project_dir, segment)
        seg = {"id": segment, "title": info.get("title", ""), "status": "todo",
               "episode": info.get("episode")}
        segs.append(seg)
    seg["refs"] = refs
    seg["refs_updated"] = _now()
    _write_json(path, meta)
    return seg, None


# ---------- 两条一键消息 ----------
def video_message(project_dir, sid):
    """写视频提示词的消息：把已选定的首帧/尾帧和已有文件都告诉 Claude。"""
    info = chat_context.shot_assets(project_dir, sid)
    lines = ["请给这个镜头写视频生成方案。"]
    first = info.get("first_frame")
    last = info.get("last_frame")
    if first:
        lines.append(f"这个镜头已选定的首帧：{_frame_rel(sid, first)}")
    else:
        lines.append("这个镜头还没有在画面里选定首帧。如果你准备画面时写了“首帧用：<已有场景图路径>”，"
                     "就把那张图写进 first；否则按“只用参考图”（人物母版 + 场景图）来写，不写 first。")
    if last:
        lines.append(f"已选定的尾帧：{_frame_rel(sid, last)}")
    else:
        lines.append("没有尾帧，方案里不要写 last。")
    refs = info.get("refs") or []
    if refs:
        lines.append(f"这个镜头用户选定的参考图（共 {len(refs)} 张，ref 就用这几张）：")
        for n, rel in enumerate(refs, 1):
            lines.append(f"{n}. {rel}（{ref_description(rel)}）")
        lines.append("视频方案的 ref 必须正好是这几张，不能增删、不能换成别的图；首帧/尾帧按已选定的写。"
                     "若你认为选得不合适（例如少了某个人物的母版），在方案外面用一句话建议，但方案本身仍按用户选的写。")
    else:
        lines.append("这个镜头用户还没有选定参考图；ref 按准备画面时的做法自己挑（最多 4 张，"
                     "人物只用母版原图、场景用 assets/scenes/第N集/ 里的图）。")
    if info.get("videos"):
        lines.append("镜头文件夹里已有的视频：" + "、".join(info["videos"])
                     + "（新文件不要和它们重名）。")
    else:
        lines.append("镜头文件夹里还没有视频。")
    ref_example = ("上面列出的这几张参考图路径" if refs else "场景图或人物母版，最多 4 张")
    lines.append(
        '视频方案写在 ```generate 代码块里：{"kind":"video","prompt":"完整提示词",'
        f'"out":"segments/{sid}/take1.mp4","first":"已选定的首帧路径（没有就不写）",'
        f'"last":"已选定的尾帧路径（没有就不写）","ref":["{ref_example}"],'
        '"duration":6}。duration 按分镜时长留余量，取 4–15 的整数；out 写在 segments/<镜头>/ 下，'
        "文件名带 take 编号、不要和已有文件重名。")
    lines.append(
        "提示词按 docs/创作方法.md 7.1 的八栏写（素材指代 / 景别+运镜 / 主体+数量 / 动作时间线 / 保持不变 / "
        "光影 / 风格+质量+时代 / 声音+禁止项）；先用 7.3 开拍前检查过一遍，并按 7.4 的规则（先一条、失败先诊断再改）。")
    lines.append("注意：视频平台不允许首帧/尾帧和参考图同时上传。用了首帧（或尾帧）就不要写 ref；"
                 "用户既选了首帧又选了参考图时，先在回复里问用户要哪一种（用选项按钮），不要两个都写进方案。")
    lines.append(COMMON_RULES)
    return "\n".join(lines)


def send_shot_message(project_dir, segment, action, runner=None, background=True):
    """按钮触发的一键消息：action 是 prepare（准备画面）或 video（写视频提示词），固定用 Claude。"""
    sid = _shot_id(project_dir, segment)
    if sid is None:
        return None, "找不到这个镜头"
    if action == "prepare":
        message = PREPARE_MESSAGE
    elif action == "video":
        message = video_message(project_dir, sid)
    else:
        return None, "action 只能是 prepare 或 video"
    return chat.send_message(project_dir, f"segments/{sid}", message,
                             runner=runner, background=background, model="claude")


def prepare_frames(project_dir, segment, runner=None, background=True):
    return send_shot_message(project_dir, segment, "prepare", runner=runner, background=background)


def write_video_prompt(project_dir, segment, runner=None, background=True):
    return send_shot_message(project_dir, segment, "video", runner=runner, background=background)


# ---------- 整集批量 ----------
_tasks = {}
_tasks_lock = threading.Lock()


def _key(project_dir):
    return str(Path(project_dir).resolve())


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _task_stale(task):
    """很久没有进展（例如服务器中途重启）就当任务已经停了，不要一直卡着。"""
    try:
        seen = datetime.fromisoformat(task.get("heartbeat") or task.get("started"))
        return (datetime.now() - seen).total_seconds() > BATCH_STALE_SECONDS
    except (TypeError, ValueError):
        return True


def _task_copy(task):
    return {
        "step": task.get("step"),
        "total": task.get("total", 0),
        "done": task.get("done", 0),
        "current": task.get("current"),
        "errors": list(task.get("errors") or []),
        "running": bool(task.get("running")),
    }


def batch_status(project_dir):
    """当前批量任务的进度；没有任务时 step=None、running=False。"""
    with _tasks_lock:
        task = _tasks.get(_key(project_dir))
        if not task:
            return {"step": None, "total": 0, "done": 0, "current": None, "errors": [], "running": False}
        if task.get("running") and _task_stale(task):
            task["running"] = False
            task["current"] = None
            task["errors"].append("批量任务很久没有进展（服务器可能重启过），已停止")
        return _task_copy(task)


def _claim(project_dir, step, total):
    key = _key(project_dir)
    with _tasks_lock:
        task = _tasks.get(key)
        if task and task.get("running") and not _task_stale(task):
            return None, "已有批量任务在进行"
        task = {"step": step, "total": total, "done": 0, "current": None, "errors": [],
                "running": True, "started": _now(), "heartbeat": _now()}
        _tasks[key] = task
        return task, None


def _run_task(task, items, fn, background):
    """按顺序一个一个做：前一个做完了才做下一个（不并发）。"""
    def work():
        for item in items:
            task["current"] = item if isinstance(item, str) else item.get("target")
            task["heartbeat"] = _now()
            try:
                fn(item)
            except Exception as exc:  # 单个失败不中断整批
                task["errors"].append(f"{task['current']}：{exc}")
            task["done"] += 1
            task["heartbeat"] = _now()
        task["running"] = False
        task["current"] = None

    if background:
        threading.Thread(target=work, daemon=True).start()
    else:
        work()


def _scan(project_dir):
    import server  # 延迟导入，避免顶层循环 import
    return server.scan_project(project_dir)


def batch_segments(project_dir, episode, step):
    """这一集要处理的镜头（准备画面 / 写视频提示词）。"""
    data = _scan(project_dir)
    shots = data["storyboard"].get(str(episode), [])
    segs = {str(s.get("id")): s for s in data["segments"]}
    ids = []
    for shot in shots:
        sid = str(shot.get("id"))
        if shot.get("post"):
            continue
        seg = segs.get(sid)
        if step == "prepare":
            # 还没有视频、也还没准备过画面的镜头（已有画面、待确认方案或已定做法的跳过，免得重复问）
            if seg and (seg.get("candidates") or seg.get("frames") or seg.get("pending_plans") or seg.get("only_ref")):
                continue
            ids.append(sid)
        else:
            # 已选定首帧、已选定参考图、或准备画面的回复里写了"只用参考图"，而且还没有视频方案
            if not seg or not (seg.get("first_frame") or seg.get("refs") or seg.get("only_ref")):
                continue
            if seg.get("video_planned"):
                continue
            ids.append(sid)
    return ids


def start_batch(project_dir, episode, step, segments=None, runner=None, background=True):
    """开始一个批量任务（按顺序发消息）。返回 (进度, 错误)。"""
    if not isinstance(episode, int) or isinstance(episode, bool) or episode <= 0:
        return None, "episode 必须是正整数"
    if step not in ("prepare", "write_video"):
        return None, "step 只能是 prepare 或 write_video"
    if segments is None:
        ids = batch_segments(project_dir, episode, step)
    else:
        if not isinstance(segments, list) or len(segments) > MAX_BATCH_ITEMS:
            return None, "segments 格式错误"
        known = chat_context.shot_ids(project_dir)
        ids = []
        for item in segments:
            if not isinstance(item, str) or item not in known:
                return None, f"没有这个镜头：{item!r}"
            if item not in ids:
                ids.append(item)
    if not ids:
        return None, "没有要处理的镜头"
    task, err = _claim(project_dir, step, len(ids))
    if err:
        return None, err

    def run_one(sid):
        fn = prepare_frames if step == "prepare" else write_video_prompt
        _thread, err = fn(project_dir, sid, runner=runner, background=False)
        if err:
            task["errors"].append(f"{sid}：{err}")

    _run_task(task, ids, run_one, background)
    return _task_copy(task), None


def _resolve_item(project_dir, item):
    if not isinstance(item, dict):
        return None, "条目格式错误"
    target = item.get("target")
    index = item.get("index")
    plan_index = item.get("plan_index", 0)
    if not isinstance(target, str) or chat.shot_dir_id(project_dir, target) is None:
        return None, f"不是镜头聊天：{target!r}"
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        return None, "index 必须是非负整数"
    if not isinstance(plan_index, int) or isinstance(plan_index, bool) or plan_index < 0:
        return None, "plan_index 必须是非负整数"
    thread = chat.load_thread(project_dir, target)
    messages = thread.get("messages") or []
    if index >= len(messages):
        return None, "找不到这条消息"
    plan, status = chat.plan_at(messages[index], plan_index)
    if not plan:
        return None, "找不到这个方案"
    if status != "pending":
        return None, "这个方案已经执行过，不能重复生成"
    plan, err = chat.validate_plan(project_dir, plan)   # dry_run 也要先校验（文件可能已存在）
    if err:
        return None, err
    return {
        "target": target, "index": index, "plan_index": plan_index,
        "kind": plan.get("kind"), "out": plan.get("out"),
        "cost": plan.get("cost") or 0, "prompt": plan.get("prompt", ""),
    }, None


def batch_generate(project_dir, episode, kind, items, dry_run=True, runner=None, background=True):
    """批量生成画面/视频。dry_run=True 时只校验并返回列表和总价，不执行、不花钱。"""
    if not isinstance(episode, int) or isinstance(episode, bool) or episode <= 0:
        return None, "episode 必须是正整数"
    if kind not in ("image", "video"):
        return None, "kind 只能是 image 或 video"
    if not isinstance(items, list) or not items:
        return None, "items 不能为空"
    if len(items) > MAX_BATCH_ITEMS:
        return None, f"一次最多 {MAX_BATCH_ITEMS} 项"
    resolved, seen = [], set()
    for n, item in enumerate(items):
        got, err = _resolve_item(project_dir, item)
        if err:
            return None, f"第 {n + 1} 项：{err}"
        if got["kind"] != kind:
            return None, f"第 {n + 1} 项不是{'图片' if kind == 'image' else '视频'}方案"
        key = (got["target"], got["index"], got["plan_index"])
        if key in seen:
            return None, f"第 {n + 1} 项重复了"
        seen.add(key)
        resolved.append(got)
    total = round(sum(float(x["cost"] or 0) for x in resolved), 1)
    summary = {
        "episode": episode, "kind": kind, "count": len(resolved), "total": total,
        "items": [{k: x[k] for k in ("target", "index", "plan_index", "out", "cost", "prompt")}
                  for x in resolved],
    }
    if dry_run:
        return summary, None
    task, err = _claim(project_dir, f"generate_{kind}", len(resolved))
    if err:
        return None, err

    def run_one(item):
        _thread, err = chat.confirm_generate(project_dir, item["target"], item["index"], item["plan_index"],
                                             runner=runner, background=False)
        if err:
            task["errors"].append(f"{item['target']}：{err}")

    _run_task(task, resolved, run_one, background)
    return {**_task_copy(task), "episode": episode, "kind": kind, "total_cost": total}, None
