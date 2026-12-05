"""镜头聊天的"上下文 + 把关"：

- 找到这条素材当初生成时用的完整提示词（logs/ark_usage.jsonl），和分镜里这一镜的原文；
- 检查聊天里写出来的生成方案有没有丢掉固定开头、光线句、禁止项，是不是改得太多（应该只改出错的那一栏）；
- 读 .env 里的 DeepSeek 密钥，拼出用 DeepSeek 跑 claude 命令行需要的环境变量。
"""
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USAGE_LOG = ROOT / "logs" / "ark_usage.jsonl"
ENV_FILE = ROOT / ".env"
DEEPSEEK_BASE_URL = "https://api.deepseek.com/anthropic"
DEEPSEEK_MODEL = "deepseek-v4-flash"
MAX_UNIT_CHARS = 3000
MIN_KEPT_RATIO = 0.5          # 原稿句子至少照抄一半，否则算"重写"
KEY_WORDS = ("不要", "不许", "禁止", "光", "写实", "胶片", "竖屏")  # 含这些词的原句必须保留
NO_TEXT_RE = re.compile(r"不要[^。；\n]{0,8}文字|没有任何文字|无文字")
SENTENCE_RE = re.compile(r"[^。；;\n]+[。；;]?")
REF_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".webm"}
EPISODE_DOC_RE = re.compile(r"^第(\d+)集-.*\.md$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


# ---------- 原提示词 ----------
def _log_paths(log_path, root):
    """日志和相对路径的基准目录；显式传 None 时用模块默认值（方便测试替换）。"""
    return (Path(log_path) if log_path else USAGE_LOG), (Path(root) if root else ROOT)


def _generation_records(log_path, root):
    """逐行读日志，返回 [(绝对路径, 记录)]；日志读不了就当空。"""
    log_path, root = _log_paths(log_path, root)
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        out = rec.get("out")
        if not isinstance(out, str) or not out or not rec.get("prompt"):
            continue
        p = Path(out)
        records.append((str((p if p.is_absolute() else root / p).resolve()), rec))
    return records


def original_generation(project_dir, target, log_path=USAGE_LOG):
    """返回这条素材最后一次生成的记录（含 prompt），找不到返回 None。"""
    want = (Path(project_dir) / target).resolve()
    found = None
    for path, rec in _generation_records(log_path, ROOT):
        if Path(path) == want:
            found = rec
    return found


def generations_by_path(log_path=None, root=None):
    """一次读完整份日志，返回 {绝对路径: 最后一次生成的记录}。

    同一个 out 有多条记录时后面的覆盖前面的；相对路径按 root（默认项目根目录）解析。
    日志不存在或读不了时返回 {}，调用方不用处理异常。
    """
    result = {}
    for path, rec in _generation_records(log_path, root):
        result[path] = rec
    return result


# ---------- 分镜原文 ----------
def segment_id(target):
    """从 segments/<镜头>/… 或镜头文件夹 segments/<镜头> 取出镜头编号。"""
    parts = Path(target).parts
    return parts[1] if len(parts) >= 2 and parts[0] == "segments" else None


def _episode_docs(project_dir):
    docs = Path(project_dir) / "docs"
    if not docs.is_dir():
        return []
    try:
        return sorted((p for p in docs.iterdir() if p.is_file() and EPISODE_DOC_RE.match(p.name)),
                      key=lambda p: p.name)
    except OSError:
        return []


def _doc_shots(lines):
    """分镜文件"第二部分：分镜"里的五级镜头标题：[(镜头编号, 标题)]。"""
    shots = []
    in_part = False
    for line in lines:
        m = HEADING_RE.match(line)
        if not m:
            continue
        level = len(m.group(1))
        text = m.group(2).strip()
        if level <= 2:
            in_part = level == 2 and "分镜" in text
        elif not in_part:
            continue
        elif level == 5:
            parts = re.split(r"[｜|]", text, maxsplit=2)
            if len(parts) >= 3 and all(p.strip() for p in parts):
                shots.append((parts[0].strip(), parts[2].strip()))
    return shots


def storyboard_ids(project_dir):
    """项目分镜里出现过的镜头编号（和 server.scan_storyboard 的取法一致）。"""
    ids = set()
    for doc in _episode_docs(project_dir):
        try:
            lines = doc.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        ids.update(sid for sid, _title in _doc_shots(lines))
    return ids


def shot_ids(project_dir):
    """允许当"镜头文件夹"聊天的编号：project.json 的 segments + 分镜清单里的镜头。"""
    ids = set(storyboard_ids(project_dir))
    try:
        meta = json.loads((Path(project_dir) / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    segs = meta.get("segments") if isinstance(meta, dict) else None
    for seg in segs or []:
        if isinstance(seg, dict) and seg.get("id") is not None:
            ids.add(str(seg["id"]))
    return ids


def _project_segment(project_dir, sid):
    try:
        meta = json.loads((Path(project_dir) / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    segs = meta.get("segments") if isinstance(meta, dict) else None
    for seg in segs or []:
        if isinstance(seg, dict) and str(seg.get("id")) == str(sid):
            return seg
    return {}


def shot_episode(project_dir, sid):
    """这个镜头属于第几集：先看 project.json，再从分镜文件所在集数推断。"""
    episode = _project_segment(project_dir, sid).get("episode")
    if isinstance(episode, int) and not isinstance(episode, bool) and episode > 0:
        return episode
    for doc in _episode_docs(project_dir):
        try:
            lines = doc.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        if any(s == str(sid) for s, _t in _doc_shots(lines)):
            return int(EPISODE_DOC_RE.match(doc.name).group(1))
    return None


def _frame_path(sid, name):
    """project.json 里存的首/尾帧文件名 → 相对项目的完整路径；没选返回 None。"""
    return f"segments/{sid}/画面/{name}" if isinstance(name, str) and name else None


def selection(project_dir, sid):
    """这个镜头当前选定的参考图/首帧/尾帧：{"refs": [...], "first": 路径或 None, "last": 路径或 None}。

    参考图是用户在"分镜画面"里勾选的（project.json 的 refs），首尾帧是画面里选定的。
    视频方案的 refs_snapshot 就是这里的结果。
    """
    seg = _project_segment(project_dir, sid)
    refs = seg.get("refs")
    refs = [r for r in refs if isinstance(r, str) and r] if isinstance(refs, list) else []
    return {"refs": refs, "first": _frame_path(sid, seg.get("first_frame")),
            "last": _frame_path(sid, seg.get("last_frame"))}


def selection_changed(snapshot, current):
    """方案存下来时的选定和现在的选定比：refs 集合（顺序不限）、first、last 任何一个变了就是 True。

    旧方案没有快照（None）当作没变。
    """
    if not isinstance(snapshot, dict) or not isinstance(current, dict):
        return False
    return (set(snapshot.get("refs") or []) != set(current.get("refs") or [])
            or (snapshot.get("first") or None) != (current.get("first") or None)
            or (snapshot.get("last") or None) != (current.get("last") or None))


def shot_assets(project_dir, sid):
    """镜头文件夹里的画面、视频、已选定首尾帧，以及可用的场景图和人物母版。"""
    base = Path(project_dir) / "segments" / str(sid)
    frames, videos = [], []
    if base.is_dir():
        try:
            frame_dir = base / "画面"
            if frame_dir.is_dir():
                frames = sorted(p.name for p in frame_dir.iterdir()
                                if p.is_file() and p.suffix.lower() in REF_IMAGE_EXTS)
            videos = sorted(p.name for p in base.iterdir()
                            if p.is_file() and p.suffix.lower() in VIDEO_EXTS)
        except OSError:
            pass
    seg = _project_segment(project_dir, sid)
    episode = shot_episode(project_dir, sid)
    scenes = []
    if episode:
        scene_dir = Path(project_dir) / "assets" / "scenes" / f"第{episode}集"
        if scene_dir.is_dir():
            try:
                scenes = sorted(p.name for p in scene_dir.iterdir()
                                if p.is_file() and p.suffix.lower() in REF_IMAGE_EXTS)
            except OSError:
                scenes = []
    characters = []
    char_root = Path(project_dir) / "assets" / "characters"
    if char_root.is_dir():
        try:
            for entry in sorted(char_root.iterdir(), key=lambda p: p.name):
                if entry.is_dir() and (entry / "母版-5.0.png").is_file():
                    characters.append(f"assets/characters/{entry.name}/母版-5.0.png")
        except OSError:
            characters = []
    refs = seg.get("refs")
    return {
        "frames": frames, "videos": videos, "episode": episode, "scenes": scenes, "characters": characters,
        "first_frame": seg.get("first_frame"), "last_frame": seg.get("last_frame"),
        "refs": [r for r in refs if isinstance(r, str) and r] if isinstance(refs, list) else [],
    }


def storyboard_unit(project_dir, target):
    """在项目 docs/ 的分集文件里找到这一镜（例如 '##### S05｜…'）的那一节原文。"""
    seg = segment_id(target)
    docs = Path(project_dir) / "docs"
    if not seg or not docs.is_dir():
        return None
    head = re.compile(rf"^(#{{2,6}})\s*{re.escape(seg)}\s*[｜|：:]")
    for doc in sorted(docs.glob("*.md")):
        lines = doc.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            m = head.match(line)
            if not m:
                continue
            level = len(m.group(1))
            body = [line]
            for nxt in lines[i + 1:]:
                hm = re.match(r"^(#{1,6})\s", nxt)
                if hm and len(hm.group(1)) <= level:
                    break
                body.append(nxt)
            text = "\n".join(body).strip()
            return {"doc": doc.relative_to(project_dir).as_posix(), "text": text[:MAX_UNIT_CHARS]}
    return None


# ---------- 方案把关 ----------
def _sentences(text):
    return [s.strip() for s in SENTENCE_RE.findall(text or "") if len(s.strip().rstrip("。；;")) >= 6]


def _norm(s):
    return re.sub(r"\s+", "", s).rstrip("。；;")


def check_plan(plan, original_prompt=None, selection=None):
    """检查生成方案的写法。返回问题列表（空列表 = 通过）。

    selection 是这个镜头用户选定的参考图/首尾帧（`selection()` 的结果）：给了就要求视频方案的
    ref 正好是选的那几张（顺序不限、不能增删换图），first/last 按已选定的写。
    """
    problems = []
    prompt = plan.get("prompt", "")
    if not NO_TEXT_RE.search(prompt):
        problems.append("缺少禁止项：要写明“画面中不要出现任何文字”（字幕都是后期加）。")
    if plan.get("kind") == "image" and str(plan.get("out", "")).startswith("assets/characters/") and plan.get("ref"):
        problems.append("人物图（母版、群演）只能纯文字生成，不能带参考图，否则视频平台的真人检测过不了。把 ref 去掉，长相全用文字写。")
    for ref in plan.get("ref") or []:
        if ref.startswith("assets/characters/") and not (ref.endswith("/母版-5.0.png") or "尾帧" in ref):
            problems.append(f"人物参考只能用母版原图 母版-5.0.png（或人物的定妆尾帧），不能用 {ref}。")
    if plan.get("kind") == "video" and (plan.get("first") or plan.get("last")) and plan.get("ref"):
        # 平台规定（2026-11-19 S13b 实测被退回）：首帧/尾帧图和参考图不能同时上传
        problems.append("视频平台不允许首帧（或尾帧）和参考图同时用：要么只用首帧/尾帧、ref 留空；"
                        "要么去掉 first/last、只用参考图。按用户的选择二选一。")
    if selection and plan.get("kind") == "video":
        want_refs = [r for r in selection.get("refs") or [] if r]
        got_refs = [r for r in plan.get("ref") or [] if r]
        if plan.get("first") or plan.get("last"):
            want_refs = []  # 用首帧/尾帧时参考图不能一起传（见上），不再要求 ref 和选定一致
        if want_refs and set(got_refs) != set(want_refs):
            problems.append(
                f"用户选定的参考图是 {'、'.join(want_refs)}，方案里写的是 {'、'.join(got_refs) or '（没有）'}；"
                "ref 必须正好是用户选的这几张，不能增删、不能换成别的图。")
        for key, label in (("first", "首帧"), ("last", "尾帧")):
            want = selection.get(key)
            if want and plan.get(key) != want:
                got = plan.get(key) or "（没有）"
                problems.append(f"用户选定的{label}是 {want}，方案里写的是 {got}；首帧/尾帧要按已选定的写。")
    if original_prompt and not plan.get("rewrite"):
        flat = _norm(prompt)
        orig = _sentences(original_prompt)
        kept = [s for s in orig if _norm(s) in flat]
        missing_key = [s for s in orig if any(w in s for w in KEY_WORDS) and _norm(s) not in flat]
        for s in missing_key[:3]:
            problems.append(f"原稿里的这句被改掉或删掉了，要逐字保留：“{s}”")
        if orig and len(kept) / len(orig) < MIN_KEPT_RATIO:
            pct = round(100 * len(kept) / len(orig))
            problems.append(f"改动太多：原稿的句子只保留了 {pct}%。应该只改出错的那一栏，其余逐字照抄；"
                            "如果确实要整条重写，在方案里加 \"rewrite\": true 并说明原因。")
    return problems


# ---------- DeepSeek ----------
def read_env_value(key, env_file=ENV_FILE):
    if os.environ.get(key):  # 环境变量优先，其次项目根目录的 .env
        return os.environ[key]
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


def deepseek_env(base_env, env_file=ENV_FILE):
    """返回 (环境变量, 错误)。密钥从环境变量或 .env 读，不写进任何别的地方。"""
    key = read_env_value("DEEPSEEK_API_KEY", env_file)
    if not key:
        return None, "还没填 DeepSeek 密钥：设置环境变量 DEEPSEEK_API_KEY，或在项目根目录的 .env 里加一行 DEEPSEEK_API_KEY=你的密钥，或在聊天顶部切到 Claude。"
    env = dict(base_env)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.update({
        "ANTHROPIC_BASE_URL": DEEPSEEK_BASE_URL,
        "ANTHROPIC_API_KEY": key,
        "ANTHROPIC_MODEL": DEEPSEEK_MODEL,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": DEEPSEEK_MODEL,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": DEEPSEEK_MODEL,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": DEEPSEEK_MODEL,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    })
    return env, None
