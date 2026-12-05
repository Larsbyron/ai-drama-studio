"""一键成片（后端）：整理这一集的素材 → 让 Claude 写粗剪剪辑单 → 对字幕 → 本机合成。

- 只用 Claude 订阅额度：一集只发一次新会话（不 resume 本集聊天），不合格时在同一次会话里
  打回最多 2 次。
- 合成本身在本机用 ffmpeg 做（`render.py` / `render_episode.py`），不花钱。
- 同一项目同时只允许一个一键成片任务；后台线程 + 心跳的写法照 `shots.py`。
- 测试里 runner / whisper_runner / render_runner / sheet_fn / duration_fn 都可以换成假的。
"""
import json
import re
import subprocess
import threading
from datetime import datetime
from pathlib import Path

import chat
import edits

ROOT = Path(__file__).resolve().parent.parent
EDIT_BLOCK_RE = re.compile(r"```edit\s*\n(.*?)\n```", re.S)
MAX_FIX_ROUNDS = 2
MAX_DOC_CHARS = 30000
STALE_SECONDS = 35 * 60          # 合成最多 15 分钟，留足余量
WORDS_TIMEOUT = 900
WORDS_CODE = (
    "import json,sys; sys.path.insert(0, sys.argv[1]); "
    "from tools import compose; print(json.dumps(compose.words(sys.argv[2]), ensure_ascii=False))"
)

_tasks = {}
_tasks_lock = threading.Lock()


def now():
    return datetime.now().isoformat(timespec="seconds")


def _key(project_dir):
    return str(Path(project_dir).resolve())


def _stale(task):
    try:
        seen = datetime.fromisoformat(task.get("heartbeat") or task.get("started"))
        return (datetime.now() - seen).total_seconds() > STALE_SECONDS
    except (TypeError, ValueError):
        return True


def _copy(task):
    return {
        "running": bool(task.get("running")),
        "episode": task.get("episode"),
        "step": task.get("step"),
        "error": task.get("error"),
        "edit": task.get("edit"),
        "output": task.get("output"),
    }


def autocut_status(project_dir):
    """当前一键成片的进度：{running, episode, step, error, edit, output}。"""
    with _tasks_lock:
        task = _tasks.get(_key(project_dir))
        if not task:
            return {"running": False, "episode": None, "step": None, "error": None, "edit": None, "output": None}
        if task.get("running") and _stale(task):
            task["running"] = False
            task["step"] = None
            task["error"] = task.get("error") or "一键成片很久没有进展（服务器可能重启过），已停止"
        return _copy(task)


def _claim(project_dir, episode):
    key = _key(project_dir)
    with _tasks_lock:
        task = _tasks.get(key)
        if task and task.get("running") and not _stale(task):
            return None, "已有一键成片任务在进行，等它结束"
        task = {"running": True, "episode": episode, "step": None, "error": None, "edit": None,
                "output": None, "started": now(), "heartbeat": now()}
        _tasks[key] = task
        return task, None


def _beat(task, step=None):
    if step is not None:
        task["step"] = step
    task["heartbeat"] = now()


def _read_meta(project_dir):
    try:
        return json.loads((Path(project_dir) / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


# ---------- 整理这一集的素材 ----------
def collect_episode(project_dir, episode, duration_fn=None, sheet_fn=None):
    """按分镜顺序（timelines 里用户调过的顺序优先）列出这一集已选中的视频 + 后期镜头。"""
    import server  # 延迟导入，避免顶层循环 import

    storyboard = server.scan_storyboard(project_dir)
    shots = storyboard.get(str(episode), [])
    meta = _read_meta(project_dir)
    segments = meta.get("segments") if isinstance(meta.get("segments"), list) else []
    by_id = {str(s.get("id")): s for s in segments if isinstance(s, dict)}
    timelines = meta.get("timelines") if isinstance(meta.get("timelines"), dict) else {}
    line = timelines.get(str(episode)) if isinstance(timelines.get(str(episode)), dict) else {}
    order = line.get("order") if isinstance(line.get("order"), list) else []
    hidden = {str(x) for x in (line.get("hidden") or [])}
    shot_by_id = {str(s.get("id")): s for s in shots}
    duration_fn = duration_fn or edits.probe_duration
    sheet_fn = sheet_fn or chat.frame_sheet

    shot_ids = [str(s.get("id")) for s in shots if not s.get("post")]
    # 用户调过的顺序优先（分镜外、但 project.json 里的段号也认），再按分镜顺序补
    ordered = [sid for sid in order if sid in shot_ids or sid in by_id]
    ordered += [sid for sid in shot_ids if sid not in ordered]

    videos, chosen_ids, missing, seen = [], set(), [], set()

    def add(sid):
        if sid in hidden or sid in seen:
            return
        seg = by_id.get(sid)
        if not seg or not seg.get("chosen"):
            if sid in shot_ids and sid not in missing:
                missing.append(sid)
            return
        rel = f"segments/{sid}/{seg['chosen']}"
        path = Path(project_dir) / rel
        if not path.is_file():
            missing.append(sid)
            return
        seen.add(sid)
        chosen_ids.add(sid)
        shot = shot_by_id.get(sid) or {}
        videos.append({
            "segment": sid,
            "file": rel,
            "duration": duration_fn(path),
            "title": shot.get("title") or seg.get("title") or "",
            "text": shot.get("text") or "",
            "sheet": sheet_fn(project_dir, rel),
        })

    for sid in ordered:
        add(sid)
    # 分镜里没有、但 project.json 里属于这一集的已选视频，按段号补在后面
    extra = [str(s.get("id")) for s in segments
             if isinstance(s, dict) and str(s.get("id")) not in shot_by_id
             and s.get("episode") == episode and s.get("chosen")]
    for sid in sorted(extra, key=lambda s: (len(s), s)):
        add(sid)
    posts = []
    for s in shots:
        if not s.get("post"):
            continue
        sid = str(s.get("id"))
        posts.append({
            "segment": sid,
            "title": s.get("title") or "",
            "text": s.get("text") or "",
            "images": edits.list_media(project_dir, f"segments/{sid}/画面", edits.IMAGE_EXTS),
        })
    return {
        "videos": videos,
        "posts": posts,
        "missing": missing,
        "music": edits.list_media(project_dir, "assets/music"),
        "sfx": edits.list_media(project_dir, "assets/sfx"),
        "scenes": edits.list_media(project_dir, f"assets/scenes/第{episode}集", edits.IMAGE_EXTS),
    }


# ---------- 给 Claude 的消息 ----------
STRUCTURE = """{
  "episode": 1, "source": "auto",
  "video": [{"segment": "S03", "file": "segments/S03/街口-take2.mp4", "in": 0.5, "out": 4.0,
             "transition": {"type": "cut", "duration": 0},
             "audio_lead": 0.0, "audio_tail": 0.0, "audio_in": 0.5, "gain_db": 0}],
  "cards": [{"segment": "卡 1", "after": "S02", "seconds": 5, "lines": ["示例短剧"], "sub": "本剧纯属虚构"}],
  "stills": [{"segment": "P1", "after": "S19", "image": "segments/P1/画面/照片.png", "seconds": 4, "zoom_to": 1.15}],
  "music": [{"file": null, "start": 10.0, "duration": 13.0, "src_start": 0.0, "loop": false,
             "gain_db": -14, "label": "低频鼓点，越来越密", "fade_in": 0.5, "fade_out": 1.0}],
  "sfx": [{"file": "assets/sfx/xxx.wav", "start": 22.8, "gain_db": -6,
           "kind": "sfx", "label": "隔墙闷响"}],
  "subs": [{"start": 10.2, "end": 13.0, "text": "某年某月·某座小城", "kind": "place"}],
  "report": "开头 3 秒钩子：……；结尾 6 秒悬念：……；还缺：……"
}"""
TRANSITION_HELP = ("transition.type 只能是 cut / dissolve / black / white；"
                   "transition.duration 是 0–1.5 秒（cut 写 0）。")
SUB_HELP = "subs[].kind 只能是 dialogue / place / name / title / ai。"
AUDIO_HELP = ("声音跨镜：audio_tail 是这一段画面切走后、它自己的声音再继续的秒数（0–4，L-cut，"
              "画面先切、话说完）；audio_in 是这一段声音从素材的哪一秒开始（默认等于 in，"
              "比 in 早就成了 J-cut，声音提前进来）；audio_lead 是下一段声音提前进来的秒数。"
              "一段的 audio_tail 加下一段的提前量不能超过 4 秒。"
              "music 的 src_start 是从文件第几秒开始取，loop=true 时文件不够长会循环补足"
              "（false 就按文件能覆盖的长度收尾）。sfx 的 kind=voice 是旁白（出现时音乐自动压低 8 dB）。")


def _rel_doc(project_dir, episode):
    """本集文档：返回 (项目内相对路径, 完整路径)；没有返回 (None, None)。"""
    import episodes
    doc = episodes.find_episode_doc(project_dir, episode)
    if not doc:
        return None, None
    path = Path(doc)
    try:
        rel = path.relative_to(Path(project_dir)).as_posix()
    except ValueError:
        rel = path.name
    return rel, path


def build_message(project_dir, episode, pack):
    _doc, doc_path = _rel_doc(project_dir, episode)
    doc_text = ""
    if doc_path and doc_path.is_file():
        try:
            doc_text = doc_path.read_text(encoding="utf-8")[:MAX_DOC_CHARS]
        except (OSError, UnicodeDecodeError):
            doc_text = ""
    try:
        project_rel = Path(project_dir).resolve().relative_to(ROOT).as_posix() + "/"
    except ValueError:
        project_rel = str(Path(project_dir).resolve()) + "/"
    lines = [
        f"请给第 {episode} 集做粗剪（自动粗剪），最后只输出一个 ```edit 代码块的 JSON，代码块外面不要写任何东西。",
        f"这个项目的文件夹是 {project_rel}（用 Read 看抽帧拼图、图片时，在下面的相对路径前面加上它）；"
        "剪辑单里的 file / image 仍然写**相对项目文件夹**的路径（例如 segments/S01/take1.mp4）。",
        "",
        "【剪辑单结构（照这个写，字段名一个字都不要改）】",
        STRUCTURE,
        TRANSITION_HELP,
        SUB_HELP,
        AUDIO_HELP,
        "",
        "【时间怎么算】",
        "- 所有时间（video 之外的 start/end、music/sfx 的 start）都是**成片时间轴上的秒数**，从 0 开始；"
        "video 的 in/out 是**素材内部**的秒数。",
        "- transition 是这一段和**上一段之间**的转场，第一段的 transition 忽略。",
        "- audio_lead > 0 表示这一段的声音提前这么多秒进来（J-cut，分镜里写“跨切”“声音延续”时用）；"
        "要“画面先切、上一句话说完”就用上一段的 audio_tail。",
        "",
        "【这一集已选中的视频（已按分镜/用户排好的顺序）】",
    ]
    if pack["videos"]:
        for n, v in enumerate(pack["videos"], 1):
            dur = f"{v['duration']:.2f} 秒" if isinstance(v["duration"], (int, float)) else "读不出时长"
            lines.append(f"{n}. {v['segment']}｜{v['title']}｜{v['file']}｜时长 {dur}")
            if v.get("sheet"):
                lines.append(f"   抽帧拼图（每 0.5 秒一帧，从左到右、从上到下）：{v['sheet']}")
    else:
        lines.append("（没有已选中的视频）")
    lines.append("")
    lines.append("【还没选中视频的镜头】" + ("、".join(pack["missing"]) if pack["missing"] else "无"))
    lines.append("")
    lines.append("【后期镜头（字卡 / 黑场 / 静帧，放进 cards 或 stills）】")
    if pack["posts"]:
        for post in pack["posts"]:
            lines.append(f"- {post['segment']}｜{post['title']}")
            if post.get("images"):
                lines.append("   这个镜头文件夹里已有的图片：" + "、".join(post["images"]))
            if post["text"]:
                lines.append(post["text"])
    else:
        lines.append("（这一集没有后期镜头）")
    if pack.get("scenes"):
        lines.append("【assets/scenes/第%d集/ 里已有的场景图】" % episode + "、".join(pack["scenes"]))
    lines += [
        "",
        "【现有音乐文件】" + ("、".join(pack["music"]) if pack["music"] else "没有音乐文件"),
        "【现有音效文件】" + ("、".join(pack["sfx"]) if pack["sfx"] else "没有音效文件"),
        "",
        "【这一集的分镜原文（含“声音和音乐总表”“后期清单”）】",
        doc_text,
        "",
        "【要求】",
        "1. 按分镜时长和画面里的动作点（例如开炮那一帧）定每段 in/out，**不要把动作切掉**；"
        "out 不能超过素材时长。",
        "2. 转场：默认硬切（cut）；时间/地点大跳跃用 dissolve；每集结尾和闪回用 black；"
        "分镜里写了“跨切”“声音延续”的：画面先切、上一句说完用上一段的 audio_tail，"
        "下一句提前进来用 audio_lead / audio_in。",
        "3. 音乐按“声音和音乐总表”放：表里写“无音乐/无”的地方不放；没有合适的音乐文件就放 "
        "file: null 的占位块，并在 label 里写清要配什么（乐器、情绪、密度）；有台词的段落 gain_db 压到 -18 左右。",
        "4. 字幕：**所有台词（含画外延续）都配中文字幕**，kind=dialogue；地点时间卡 kind=place；"
        "金色姓名牌 kind=name；剧名卡 kind=title；再加一条整片常驻的 kind=ai，text 写“本片由 AI 生成”。"
        "每条字幕不超过 40 个字。",
        "5. 字卡、黑场、静帧按分镜放进 cards / stills：cards 的 lines 是黑底白字的行"
        "（纯黑场给 lines: []）；stills 用已生成的图片（image 写项目里的相对路径）。",
        "6. report 里写：开头 3 秒有没有钩子、最后 6 秒有没有悬念、还缺哪些素材（没选中视频的镜头、"
        "待配乐的块），每条一句话。",
        "7. 只用上面列出的素材文件，不要编造不存在的路径；video 的 file 直接用上面给的路径。",
    ]
    return "\n".join(lines)


def fix_message(problems):
    return ("程序检查没通过你刚才的剪辑单，问题：\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\n请只改这些问题，重新输出**完整的** ```edit 代码块（整份剪辑单，不要只给改动部分）。")


def _pending_audio_note(edit):
    """music / sfx 里 file 为空（占位）的块，在 report 里列成“待配乐”。"""
    labels = [m.get("label") or "未说明" for m in (edit.get("music") or []) if not m.get("file")]
    labels += [s.get("label") or "未说明" for s in (edit.get("sfx") or []) if not s.get("file")]
    return ("待配乐：" + "、".join(labels)) if labels else ""


def parse_edit_reply(text):
    """从回复里取出 ```edit 代码块并解析成 JSON。返回 (数据, 错误)。"""
    m = EDIT_BLOCK_RE.search(text or "")
    if not m:
        return None, "回复里没有 ```edit 代码块（要输出一个 JSON）"
    try:
        return json.loads(m.group(1)), None
    except json.JSONDecodeError as exc:
        return None, f"edit 代码块不是合法 JSON：{exc}"


# ---------- 对白字幕对时间 ----------
def _venv_words(project_dir, rel_file, start, end):
    """默认的语音识别：用项目自带的 .venv 跑 compose.words()（只取 [start, end] 里的词）。"""
    import render
    python = render.venv_python()
    if not python.is_file():
        raise RuntimeError("没有 .venv，没法用 faster-whisper 对字幕")
    cmd = [str(python), "-c", WORDS_CODE, str(ROOT), str(Path(project_dir) / rel_file)]
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=WORDS_TIMEOUT)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout)[-300:])
    lines = (res.stdout or "").strip().splitlines()
    words = json.loads(lines[-1]) if lines else []
    return [(w, s, e) for w, s, e in words if e > start and s < end]


def align_subs(project_dir, edit, whisper_runner=None):
    """把 dialogue 字幕的 start/end 对到实际说话的时间（换算到成片时间轴）。

    做法：把字幕时间换算成素材内时间，用 faster-whisper 词时间找重叠的说话片段，
    取这段词的首尾。识别不到就保留 Claude 给的时间。返回 (报告句子, 是否全部失败)。
    """
    whisper_runner = whisper_runner or _venv_words
    layout = [entry for entry in edits.timeline_layout(edit) if entry["kind"] == "video"]
    dialogue_subs = [s for s in (edit.get("subs") or []) if s.get("kind") == "dialogue"]
    if not layout or not dialogue_subs:
        return "", False
    cache, failures, adjusted, found_any = {}, [], 0, False
    for sub in edit.get("subs") or []:
        if sub.get("kind") != "dialogue":
            continue
        mid = (float(sub["start"]) + float(sub["end"])) / 2
        index = 0
        for i, entry in enumerate(layout):
            if entry["start"] <= mid:
                index = i
        entry = layout[index]
        if mid > entry["start"] + entry["length"]:
            continue
        item = entry["item"]
        key = item["segment"]
        if key not in cache:
            try:
                cache[key] = whisper_runner(project_dir, item["file"], float(item["in"]), float(item["out"]))
            except Exception as exc:  # 单段识别失败不影响整体
                cache[key] = None
                failures.append(f"{key}：{exc}")
        words = cache[key]
        if not words:
            continue
        found_any = True
        offset = entry["start"] - float(item["in"])
        src_start = float(sub["start"]) - offset
        src_end = float(sub["end"]) - offset
        hit = [w for w in words if w[2] > src_start and w[1] < src_end]
        if not hit:
            continue
        new_start = max(float(item["in"]), min(w[1] for w in hit))
        new_end = min(float(item["out"]), max(w[2] for w in hit))
        final_start, final_end = offset + new_start, offset + new_end
        if final_end - final_start < 0.2:
            continue
        if abs(final_start - sub["start"]) > 0.05 or abs(final_end - sub["end"]) > 0.05:
            adjusted += 1
        sub["start"], sub["end"] = round(final_start, 2), round(final_end, 2)
    if failures:
        return f"字幕对齐没做成（{failures[0]}），字幕时间用 Claude 给的", True
    if not found_any:
        return "字幕对齐：没识别到语音，字幕时间保留 Claude 给的", False
    return f"字幕对齐：按实际说话校准了 {adjusted} 条对白", False


# ---------- 后台任务 ----------
def _run(project_dir, episode, task, runner, whisper_runner, render_runner, duration_fn, sheet_fn):
    import render
    try:
        _beat(task, "抽帧")
        pack = collect_episode(project_dir, episode, duration_fn=duration_fn, sheet_fn=sheet_fn)
        if not pack["videos"]:
            raise RuntimeError("这一集还没有选中的视频，先在卡片上“选用这条”")
        _beat(task)

        _beat(task, "写剪辑单")
        target, _path = _rel_doc(project_dir, episode)
        text, sid, err = runner(project_dir, target, build_message(project_dir, episode, pack), None, "claude")
        rounds = 0
        while True:
            if err:
                raise RuntimeError(err)
            data, problem = parse_edit_reply(text)
            problems = [problem] if problem else []
            clean = None
            if not problems:
                clean, verr = edits.validate_edit(project_dir, data, episode=episode, duration_fn=duration_fn)
                if verr:
                    problems = [verr]
            if not problems:
                break
            if rounds >= MAX_FIX_ROUNDS:
                raise RuntimeError("剪辑单改了两次还是不合格：" + "；".join(problems))
            rounds += 1
            _beat(task, "写剪辑单")
            text, sid, err = runner(project_dir, target, fix_message(problems), sid, "claude")
        _beat(task)

        _beat(task, "对字幕")
        for note in (_pending_audio_note(clean),
                     align_subs(project_dir, clean, whisper_runner=whisper_runner)[0]):
            if note:
                report = (clean.get("report") or "").strip().rstrip("。；; ")
                clean["report"] = f"{report}；{note}" if report else note
        _beat(task)

        saved, serr = edits.save_edit(project_dir, clean, source="auto", episode=episode,
                                      duration_fn=duration_fn)
        if serr:
            raise RuntimeError(serr)
        task["edit"] = edits.edit_path(project_dir, episode).relative_to(Path(project_dir)).as_posix()
        _beat(task)

        _beat(task, "合成")
        output, rerr = render.render_once(project_dir, episode, runner=render_runner)
        if rerr:
            raise RuntimeError(rerr)
        task["output"] = output
        task["running"] = False
        task["step"] = None
        task["heartbeat"] = now()
    except Exception as exc:
        task["error"] = str(exc)
        task["running"] = False
        task["step"] = None
        task["heartbeat"] = now()


def start_autocut(project_dir, episode, runner=None, whisper_runner=None, render_runner=None,
                  background=True, duration_fn=None, sheet_fn=None):
    """开始一键成片。返回 (进度, 错误)。同一项目同时只允许一个。"""
    import render
    if isinstance(episode, bool) or not isinstance(episode, int) or episode <= 0:
        return None, "episode 必须是正整数"
    doc, _path = _rel_doc(project_dir, episode)
    if not doc:
        return None, f"第 {episode} 集还没有文档"
    task, err = _claim(project_dir, episode)
    if err:
        return None, err
    args = (project_dir, episode, task, runner or chat.run_claude, whisper_runner,
            render_runner, duration_fn, sheet_fn)
    if background:
        threading.Thread(target=_run, args=args, daemon=True).start()
    else:
        _run(*args)
    return _copy(task), None

