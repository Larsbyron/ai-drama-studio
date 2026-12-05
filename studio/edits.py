"""剪辑单（每集一个 JSON）：读取、校验、原子保存、版本备份。

- 文件存在 `projects/<项目>/edits/第N集.json`。
- 时间一律是**成片时间轴上的秒数**（从 0 开始）；`video` 的 `in`/`out` 是**素材内**的秒数。
- 声音可以跨镜：`video[].audio_tail`（画面切走后声音再延续 0–4 秒，L-cut）、
  `video[].audio_in`（声音从素材第几秒开始，早于 in 就是 J-cut）、`music[].src_start` / `loop`
  （配乐从第几秒取、文件不够长是否循环）、`sfx[].kind = "voice"`（旁白，音乐自动再压低 8 dB）。
- 只依赖标准库：Studio 服务器是系统 python3 跑的（没有 Pillow / faster-whisper），
  所以这里只用 ffprobe 读时长，合成交给 `render_episode.py`（用项目自带的 .venv 跑）。
- 校验失败返回清楚的中文错误；保存时先把旧版本复制到 `edits/第N集.<时间>.json`，最多留 20 份。
"""
import json
import math
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

MAX_BACKUPS = 20
MAX_SUB_CHARS = 40
MAX_CARD_LINES = 8
MAX_CARD_LINE_CHARS = 40
MAX_CARD_SECONDS = 600
MAX_AUDIO_TAIL = 4.0       # 一段画面切走后，它自己的声音最多再延续 4 秒
MAX_TALK_OVERLAP = 4.0     # 相邻两段同时说话的时长上限（声音延续 + 下一段的提前量）
TRANSITION_TYPES = ("cut", "dissolve", "black", "white")
SUB_KINDS = ("dialogue", "place", "name", "title", "ai")
SFX_KINDS = ("sfx", "voice")   # sfx = 音效；voice = 旁白 / 画外音
VIDEO_EXTS = {".mp4", ".mov", ".webm"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".aac", ".flac"}
DURATION_TOLERANCE = 0.06   # ffprobe 的时长和剪辑单里的 out 差一点点不算错

_durations = {}   # {绝对路径: ((mtime_ns, size), 秒数)}


def now():
    return datetime.now().isoformat(timespec="seconds")


def edit_dir(project_dir):
    return Path(project_dir) / "edits"


def edit_path(project_dir, episode):
    return edit_dir(project_dir) / f"第{episode}集.json"


# ---------- 素材时长（ffprobe，带缓存） ----------
def clear_duration_cache():
    _durations.clear()


def probe_duration(path):
    """用 ffprobe 读素材时长（秒）；读不出来返回 None。按 mtime + 大小缓存。"""
    path = Path(path)
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path.resolve())
    sig = (st.st_mtime_ns, st.st_size)
    hit = _durations.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30)
        dur = float(res.stdout.strip()) if res.returncode == 0 and res.stdout.strip() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        dur = None
    if dur is None or not math.isfinite(dur) or dur <= 0:
        return None
    _durations[key] = (sig, dur)
    return dur


# ---------- 校验小工具 ----------
def _num(value, label, lo=None, hi=None, default=None):
    """数字字段：拒绝 bool / 非数字 / NaN；返回 (值, 错误)。"""
    if value is None and default is not None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{label}必须是数字"
    value = float(value)
    if not math.isfinite(value):
        return None, f"{label}不是有效数字"
    if lo is not None and value < lo:
        return None, f"{label}不能小于 {lo:g}"
    if hi is not None and value > hi:
        return None, f"{label}不能大于 {hi:g}"
    return value, None


def _flag(value, label, default=False):
    """开关字段：只接受 true / false（不许写 1 / "是"），缺省用 default。"""
    if value is None:
        return default, None
    if not isinstance(value, bool):
        return None, f"{label}必须是 true 或 false"
    return value, None


def _text(value, label, max_len=None, required=True):
    if value is None and not required:
        return "", None
    if not isinstance(value, str):
        return None, f"{label}必须是文字"
    value = value.strip()
    if required and not value:
        return None, f"{label}不能为空"
    if max_len is not None and len(value) > max_len:
        return None, f"{label}不能超过 {max_len} 个字"
    return value, None


def _project_file(project_dir, rel, exts, label):
    """项目里的文件：必须是项目内的相对路径、存在、扩展名对。返回 (绝对路径, 规范化相对路径, 错误)。"""
    if not isinstance(rel, str) or not rel.strip():
        return None, None, f"{label}不能为空"
    rel = rel.strip().replace("\\", "/")
    if rel.startswith("/"):
        return None, None, f"{label}要写项目里的相对路径：{rel}"
    parts = Path(rel).parts
    if ".." in parts:
        return None, None, f"{label}不能跳出项目文件夹：{rel}"
    base = Path(project_dir).resolve()
    path = (base / rel).resolve()
    try:
        path.relative_to(base)
    except ValueError:
        return None, None, f"{label}不能跳出项目文件夹：{rel}"
    if not path.is_file():
        return None, None, f"{label}不存在：{rel}"
    if path.suffix.lower() not in exts:
        return None, None, f"{label}不是支持的格式：{rel}"
    return path, Path(rel).as_posix(), None


# ---------- 剪辑单校验 ----------
def _check_transition(raw):
    if raw is None:
        return {"type": "cut", "duration": 0.0}, None
    if not isinstance(raw, dict):
        return None, "转场必须是带 type 和 duration 的对象"
    kind = raw.get("type", "cut")
    if kind not in TRANSITION_TYPES:
        return None, "转场类型只能是 " + " / ".join(TRANSITION_TYPES)
    duration, err = _num(raw.get("duration", 0), "转场时长", lo=0, hi=1.5, default=0)
    if err:
        return None, err
    return {"type": kind, "duration": round(duration, 3)}, None


def _check_video(project_dir, items, duration_fn):
    if not isinstance(items, list):
        return None, "video 必须是列表"
    if not items:
        return None, "剪辑单至少要有 1 段视频"
    clean, seen = [], set()
    for i, item in enumerate(items):
        prefix = f"视频第 {i + 1} 段"
        if not isinstance(item, dict):
            return None, f"{prefix}不是 JSON 对象"
        segment, err = _text(item.get("segment"), f"{prefix}的 segment")
        if err:
            return None, err
        if segment in seen:
            return None, f"{prefix}的 segment 重复了：{segment}"
        seen.add(segment)
        _path, rel, err = _project_file(project_dir, item.get("file"), VIDEO_EXTS, f"{prefix}的 file")
        if err:
            return None, err
        start, err = _num(item.get("in"), f"{prefix}的 in", lo=0)
        if err:
            return None, err
        end, err = _num(item.get("out"), f"{prefix}的 out", lo=0)
        if err:
            return None, err
        if start >= end:
            return None, f"{prefix}的 in 必须小于 out（现在是 {start:g} → {end:g}）"
        dur = duration_fn(_path) if duration_fn else probe_duration(_path)
        if dur is None:
            return None, f"{prefix}读不出素材时长：{rel}"
        if end > dur + DURATION_TOLERANCE:
            return None, f"{prefix}的 out 超出素材时长：素材只有 {dur:.2f} 秒，写的是 {end:g} 秒"
        transition, err = _check_transition(item.get("transition"))
        if err:
            return None, f"{prefix}：{err}"
        lead, err = _num(item.get("audio_lead", 0), f"{prefix}的 audio_lead", lo=0, hi=30, default=0)
        if err:
            return None, err
        tail, err = _num(item.get("audio_tail", 0), f"{prefix}的 audio_tail（声音延续）",
                         lo=0, hi=MAX_AUDIO_TAIL, default=0)
        if err:
            return None, err
        raw_audio_in = item.get("audio_in")
        if raw_audio_in is None:
            audio_in = start          # 默认从画面入点开始出声（和以前一样）
        else:
            audio_in, err = _num(raw_audio_in, f"{prefix}的 audio_in（声音起点）", lo=0)
            if err:
                return None, err
            if audio_in >= end - 0.001:
                return None, (f"{prefix}的声音起点（{audio_in:g} 秒）必须早于 out（{end:g} 秒），"
                              "否则这一段就没有声音了")
        gain, err = _num(item.get("gain_db", 0), f"{prefix}的 gain_db", lo=-60, hi=24, default=0)
        if err:
            return None, err
        if end + tail > dur + DURATION_TOLERANCE:
            return None, (f"{prefix}的声音延续 {tail:g} 秒超出了素材：素材只有 {dur:.2f} 秒，"
                          f"声音要到 {end + tail:.2f} 秒")
        clean.append({
            "segment": segment, "file": rel,
            "in": round(start, 3), "out": round(end, 3),
            "transition": transition,
            "audio_lead": round(lead, 3), "audio_tail": round(tail, 3),
            "audio_in": round(audio_in, 3), "gain_db": round(gain, 2),
        })
    # 上一段的声音尾巴还没说完，下一段又提前进来：两段人声不能叠太久
    for i in range(len(clean) - 1):
        tail = clean[i]["audio_tail"]
        nxt = clean[i + 1]
        lead = nxt["audio_lead"] + max(0.0, nxt["in"] - nxt["audio_in"])
        if tail + lead > MAX_TALK_OVERLAP + 1e-9:
            return None, (f"视频第 {i + 1} 段的声音延续（{tail:g} 秒）加上视频第 {i + 2} 段的"
                          f"声音提前（{lead:g} 秒），会让两段在同一时间说话 {tail + lead:.1f} 秒，"
                          f"超过 {MAX_TALK_OVERLAP:g} 秒")
    return clean, None


def _check_after(raw, video_ids, label):
    if raw in (None, ""):
        return None, None
    if not isinstance(raw, str):
        return None, f"{label}的 after 必须是镜头编号或 null"
    raw = raw.strip()
    if raw not in video_ids:
        return None, f"{label}的 after 找不到对应的视频段：{raw}"
    return raw, None


def _check_cards(items, video_ids):
    if items is None:
        return [], None
    if not isinstance(items, list):
        return None, "cards 必须是列表"
    clean = []
    for i, item in enumerate(items):
        prefix = f"字卡第 {i + 1} 张"
        if not isinstance(item, dict):
            return None, f"{prefix}不是 JSON 对象"
        segment, err = _text(item.get("segment"), f"{prefix}的 segment")
        if err:
            return None, err
        after, err = _check_after(item.get("after"), video_ids, prefix)
        if err:
            return None, err
        seconds, err = _num(item.get("seconds"), f"{prefix}的 seconds", lo=0.1, hi=MAX_CARD_SECONDS)
        if err:
            return None, err
        lines = item.get("lines")
        if not isinstance(lines, list) or len(lines) > MAX_CARD_LINES:
            return None, f"{prefix}的 lines 要是 0–{MAX_CARD_LINES} 行文字的列表（黑场可以给空列表）"
        clean_lines = []
        for n, line in enumerate(lines):
            text, err = _text(line, f"{prefix}第 {n + 1} 行", max_len=MAX_CARD_LINE_CHARS)
            if err:
                return None, err
            clean_lines.append(text)
        sub, err = _text(item.get("sub"), f"{prefix}的 sub", max_len=60, required=False)
        if err:
            return None, err
        entry = {"segment": segment, "after": after, "seconds": round(seconds, 3), "lines": clean_lines}
        if sub:
            entry["sub"] = sub
        clean.append(entry)
    return clean, None


def _check_stills(project_dir, items, video_ids):
    if items is None:
        return [], None
    if not isinstance(items, list):
        return None, "stills 必须是列表"
    clean = []
    for i, item in enumerate(items):
        prefix = f"静帧第 {i + 1} 张"
        if not isinstance(item, dict):
            return None, f"{prefix}不是 JSON 对象"
        segment, err = _text(item.get("segment"), f"{prefix}的 segment")
        if err:
            return None, err
        after, err = _check_after(item.get("after"), video_ids, prefix)
        if err:
            return None, err
        _path, rel, err = _project_file(project_dir, item.get("image"), IMAGE_EXTS, f"{prefix}的 image")
        if err:
            return None, err
        seconds, err = _num(item.get("seconds"), f"{prefix}的 seconds", lo=0.1, hi=MAX_CARD_SECONDS)
        if err:
            return None, err
        zoom, err = _num(item.get("zoom_to", 1.0), f"{prefix}的 zoom_to", lo=1.0, hi=2.0, default=1.0)
        if err:
            return None, err
        clean.append({"segment": segment, "after": after, "image": rel,
                      "seconds": round(seconds, 3), "zoom_to": round(zoom, 3)})
    return clean, None


def _check_music(project_dir, items, duration_fn=None):
    if items is None:
        return [], None
    if not isinstance(items, list):
        return None, "music 必须是列表"
    clean = []
    for i, item in enumerate(items):
        prefix = f"音乐第 {i + 1} 段"
        if not isinstance(item, dict):
            return None, f"{prefix}不是 JSON 对象"
        raw_file = item.get("file")
        if raw_file in (None, ""):
            rel, path = None, None
        else:
            path, rel, err = _project_file(project_dir, raw_file, AUDIO_EXTS, f"{prefix}的 file")
            if err:
                return None, err
        start, err = _num(item.get("start"), f"{prefix}的 start", lo=0)
        if err:
            return None, err
        duration, err = _num(item.get("duration"), f"{prefix}的 duration", lo=0.1)
        if err:
            return None, err
        gain, err = _num(item.get("gain_db", -14), f"{prefix}的 gain_db", lo=-60, hi=24, default=-14)
        if err:
            return None, err
        fade_in, err = _num(item.get("fade_in", 0), f"{prefix}的 fade_in", lo=0, hi=duration, default=0)
        if err:
            return None, err
        fade_out, err = _num(item.get("fade_out", 0), f"{prefix}的 fade_out", lo=0, hi=duration, default=0)
        if err:
            return None, err
        src_start, err = _num(item.get("src_start", 0), f"{prefix}的 src_start（从第几秒开始取）",
                              lo=0, default=0)
        if err:
            return None, err
        loop, err = _flag(item.get("loop"), f"{prefix}的 loop（循环）", default=False)
        if err:
            return None, err
        if path is not None and src_start > 0:
            file_dur = duration_fn(path) if duration_fn else probe_duration(path)
            if file_dur is not None and src_start >= file_dur - 0.01:
                return None, (f"{prefix}的 src_start（{src_start:g} 秒）不能超过音乐文件时长"
                              f"（只有 {file_dur:.2f} 秒）")
        label, err = _text(item.get("label"), f"{prefix}的 label", max_len=80, required=False)
        if err:
            return None, err
        if rel is None and not label:
            return None, f"{prefix}没有音乐文件，必须在 label 里写清要配什么音乐"
        clean.append({"file": rel, "start": round(start, 3), "duration": round(duration, 3),
                      "gain_db": round(gain, 2), "label": label,
                      "fade_in": round(fade_in, 3), "fade_out": round(fade_out, 3),
                      "src_start": round(src_start, 3), "loop": loop})
    return clean, None


def _check_sfx(project_dir, items):
    if items is None:
        return [], None
    if not isinstance(items, list):
        return None, "sfx 必须是列表"
    clean = []
    for i, item in enumerate(items):
        prefix = f"音效第 {i + 1} 条"
        if not isinstance(item, dict):
            return None, f"{prefix}不是 JSON 对象"
        raw_file = item.get("file")
        if raw_file in (None, ""):
            rel = None
        else:
            _path, rel, err = _project_file(project_dir, raw_file, AUDIO_EXTS, f"{prefix}的 file")
            if err:
                return None, err
        start, err = _num(item.get("start"), f"{prefix}的 start", lo=0)
        if err:
            return None, err
        gain, err = _num(item.get("gain_db", -6), f"{prefix}的 gain_db", lo=-60, hi=24, default=-6)
        if err:
            return None, err
        kind = item.get("kind", "sfx")
        if kind not in SFX_KINDS:
            return None, f"{prefix}的 kind 只能是 " + " / ".join(SFX_KINDS) + "（sfx 音效、voice 旁白）"
        duration = None
        if item.get("duration") is not None:
            duration, err = _num(item.get("duration"), f"{prefix}的 duration", lo=0.1)
            if err:
                return None, err
        fade_hi = duration or 60
        fade_in, err = _num(item.get("fade_in", 0), f"{prefix}的 fade_in", lo=0, hi=fade_hi, default=0)
        if err:
            return None, err
        fade_out, err = _num(item.get("fade_out", 0), f"{prefix}的 fade_out", lo=0, hi=fade_hi, default=0)
        if err:
            return None, err
        label, err = _text(item.get("label"), f"{prefix}的 label", max_len=80, required=False)
        if err:
            return None, err
        if rel is None and not label:
            return None, f"{prefix}没有音效文件，必须在 label 里写清要配什么音效"
        entry = {"file": rel, "start": round(start, 3), "gain_db": round(gain, 2),
                 "label": label, "kind": kind}
        if duration is not None:
            entry["duration"] = round(duration, 3)
        if fade_in > 0:
            entry["fade_in"] = round(fade_in, 3)
        if fade_out > 0:
            entry["fade_out"] = round(fade_out, 3)
        clean.append(entry)
    return clean, None


def _check_subs(items):
    if items is None:
        return [], None
    if not isinstance(items, list):
        return None, "subs 必须是列表"
    clean = []
    for i, item in enumerate(items):
        prefix = f"字幕第 {i + 1} 条"
        if not isinstance(item, dict):
            return None, f"{prefix}不是 JSON 对象"
        start, err = _num(item.get("start"), f"{prefix}的 start", lo=0)
        if err:
            return None, err
        end, err = _num(item.get("end"), f"{prefix}的 end", lo=0)
        if err:
            return None, err
        if end <= start:
            return None, f"{prefix}的 end 必须大于 start"
        text, err = _text(item.get("text"), f"{prefix}的 text", max_len=MAX_SUB_CHARS)
        if err:
            return None, err
        kind = item.get("kind")
        if kind not in SUB_KINDS:
            return None, f"{prefix}的 kind 只能是 " + " / ".join(SUB_KINDS)
        clean.append({"start": round(start, 3), "end": round(end, 3), "text": text, "kind": kind})
    return clean, None


def validate_edit(project_dir, data, episode=None, duration_fn=None):
    """校验一整份剪辑单。返回 (规范化后的剪辑单, 错误信息)；错误信息是给用户和 Claude 看的中文。"""
    if not isinstance(data, dict):
        return None, "剪辑单不是 JSON 对象"
    raw_episode = data.get("episode", episode)
    if isinstance(raw_episode, bool) or not isinstance(raw_episode, int) or raw_episode <= 0:
        return None, "episode 必须是正整数"
    if episode is not None and raw_episode != episode:
        return None, f"剪辑单的 episode（{raw_episode}）和要保存的第 {episode} 集对不上"
    video, err = _check_video(project_dir, data.get("video"), duration_fn)
    if err:
        return None, err
    video_ids = {v["segment"] for v in video}
    cards, err = _check_cards(data.get("cards"), video_ids)
    if err:
        return None, err
    stills, err = _check_stills(project_dir, data.get("stills"), video_ids)
    if err:
        return None, err
    music, err = _check_music(project_dir, data.get("music"), duration_fn=duration_fn)
    if err:
        return None, err
    sfx, err = _check_sfx(project_dir, data.get("sfx"))
    if err:
        return None, err
    subs, err = _check_subs(data.get("subs"))
    if err:
        return None, err
    report, err = _text(data.get("report"), "report", max_len=4000, required=False)
    if err:
        return None, err
    source = data.get("source")
    if source not in ("auto", "user"):
        source = "auto"
    return {
        "episode": raw_episode,
        "updated": data.get("updated") or now(),
        "source": source,
        "video": video, "cards": cards, "stills": stills,
        "music": music, "sfx": sfx, "subs": subs,
        "report": report,
    }, None


# ---------- 读 / 保存 / 备份 ----------
def read_edit(project_dir, episode):
    """读剪辑单。没有文件返回 (None, None)；文件坏了返回 (None, 错误)。"""
    path = edit_path(project_dir, episode)
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"剪辑单读取失败：{exc}"


def backups(project_dir, episode):
    """这一集的旧版本备份，按时间从旧到新。"""
    folder = edit_dir(project_dir)
    if not folder.is_dir():
        return []
    found = []
    for path in folder.glob(f"第{episode}集.*.json"):
        if path.name == f"第{episode}集.json":
            continue
        try:
            found.append((path.stat().st_mtime_ns, path.name, path))
        except OSError:
            continue
    found.sort()
    return [path for _m, _n, path in found]


def _prune_backups(project_dir, episode):
    old = backups(project_dir, episode)
    for path in old[:-MAX_BACKUPS] if len(old) > MAX_BACKUPS else []:
        try:
            path.unlink()
        except OSError:
            pass


def backup_edit(project_dir, episode):
    """把当前剪辑单复制成带时间的备份；没有正在用的剪辑单就什么也不做。"""
    path = edit_path(project_dir, episode)
    if not path.is_file():
        return None
    folder = edit_dir(project_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    target = folder / f"第{episode}集.{stamp}.json"
    n = 2
    while target.exists():
        target = folder / f"第{episode}集.{stamp}-{n}.json"
        n += 1
    shutil.copyfile(path, target)
    _prune_backups(project_dir, episode)
    return target


def save_edit(project_dir, data, source="user", episode=None, duration_fn=None):
    """校验后原子写入；写之前先把旧版本备份。返回 (规范化后的剪辑单, 错误)。"""
    clean, err = validate_edit(project_dir, data, episode=episode, duration_fn=duration_fn)
    if err:
        return None, err
    clean["source"] = source if source in ("auto", "user") else "user"
    clean["updated"] = now()
    path = edit_path(project_dir, clean["episode"])
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_edit(project_dir, clean["episode"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return clean, None


# ---------- 给 autocut 用的小工具 ----------
def list_media(project_dir, folder, exts=AUDIO_EXTS):
    """项目里某个文件夹下的素材（只列一层），返回项目内相对路径。"""
    base = Path(project_dir) / folder
    if not base.is_dir():
        return []
    try:
        files = [p for p in base.iterdir() if p.is_file() and p.suffix.lower() in exts]
    except OSError:
        return []
    return sorted((p.relative_to(Path(project_dir)).as_posix() for p in files), key=lambda s: s.lower())


def ordered_edit_items(edit):
    """把 video / cards / stills 排成一条：cards、stills 按 after 插到对应视频段后面。"""
    videos = edit.get("video") or []
    after_cards, after_stills = {}, {}
    start_cards, start_stills = [], []
    for card in edit.get("cards") or []:
        if card.get("after"):
            after_cards.setdefault(card["after"], []).append(card)
        else:
            start_cards.append(card)
    for still in edit.get("stills") or []:
        if still.get("after"):
            after_stills.setdefault(still["after"], []).append(still)
        else:
            start_stills.append(still)

    items = [("card", c) for c in start_cards] + [("still", s) for s in start_stills]
    used = set()
    for video in videos:
        items.append(("video", video))
        used.add(video.get("segment"))
        # 同一段后面既有静帧又有字卡：静帧在前（例如 S19 → P1 照片 → 卡 2"下一集"黑场）
        items += [("still", s) for s in after_stills.get(video.get("segment"), [])]
        items += [("card", c) for c in after_cards.get(video.get("segment"), [])]
    # after 指向不存在的视频段（理论上校验会拦住）：放到最后，不丢素材
    for seg, cards in after_cards.items():
        if seg not in used:
            items += [("card", c) for c in cards]
    for seg, stills in after_stills.items():
        if seg not in used:
            items += [("still", s) for s in stills]
    return items


def timeline_layout(edit):
    """整份剪辑单在成片时间轴上的排布（render_episode.py 和字幕对齐都用这一套）。

    返回 [{"kind": "video|card|still", "item": {...}, "start": 秒, "length": 秒,
           "overlap": 和上一段重叠的秒数, "transition": {...}}]。
    dissolve/black/white 会和上一段重叠 transition.duration 秒：这一段从
    「上一段结束时间 - 重叠」开始。cut 没有重叠；字卡、静帧一律硬切。
    """
    layout = []
    end = 0.0
    for i, (kind, item) in enumerate(ordered_edit_items(edit)):
        if kind == "video":
            length = float(item.get("out", 0)) - float(item.get("in", 0))
            trans = item.get("transition") or {"type": "cut", "duration": 0}
        else:
            length = float(item.get("seconds", 0))
            trans = {"type": "cut", "duration": 0}
        if i == 0 or kind != "video":
            trans = {"type": "cut", "duration": 0}
        kind_name = trans.get("type") or "cut"
        overlap = float(trans.get("duration") or 0) if kind_name in TRANSITION_TYPES and kind_name != "cut" else 0.0
        overlap = max(0.0, min(overlap, end, max(0.0, length - 0.05)))
        start = max(0.0, end - overlap)
        layout.append({"kind": kind, "item": item, "start": round(start, 3),
                       "length": length, "overlap": round(overlap, 3), "transition": trans})
        end = start + length
    return layout


def video_starts(edit):
    """成片时间轴上每段视频的起点（和 render_episode.py 的拼接算法一致）。"""
    return [entry["start"] for entry in timeline_layout(edit) if entry["kind"] == "video"]
