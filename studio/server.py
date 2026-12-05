#!/usr/bin/env python3
"""AI 短剧 Studio 本地服务器：浏览项目素材、播放视频、记录反馈。只用标准库。"""
import json
import mimetypes
import re
import subprocess
import sys
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import autocut
import chat
import reconcile
import chat_context
import edits
import episodes
import render
import shots

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = Path(__file__).resolve().parent / "ui"
DEFAULT_PORT = 8777
CHUNK = 256 * 1024
MAX_BODY = 64 * 1024
MAX_NOTE = 2000
MAX_TIMELINE_ITEMS = 500

KINDS = {
    "image": {".png", ".jpg", ".jpeg", ".webp"},
    "video": {".mp4", ".mov", ".webm"},
    "audio": {".mp3", ".wav", ".m4a", ".ogg"},
    "doc": {".md", ".txt"},
}
ASSET_CATEGORIES = ("characters", "scenes", "props", "voices")
SLUG_RE = re.compile(r"^[\w\-]+$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
EPISODE_DOC_RE = re.compile(r"^第(\d+)集-.*\.md$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
SHOT_RE = re.compile(r"^#####\s+(.+?)\s*$")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$")
BOLD_KEY_RE = re.compile(r"^\*\*(.+?)\*\*\s*[：:]?\s*(.*)$")
SUMMARY_KEYS = ("画面", "景别/运镜", "怎么做")
SUMMARY_MAX = 160


def file_kind(path):
    ext = path.suffix.lower()
    return next((k for k, exts in KINDS.items() if ext in exts), None)


def natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def safe_join(base, rel):
    """Resolve rel under base; return None if it escapes base or does not exist."""
    target = (base / rel).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError:
        return None
    return target if target.exists() else None


def open_in_finder(target):
    """在访达里打开：文件夹直接打开，文件就打开所在文件夹并选中它。"""
    args = ["open", str(target)] if target.is_dir() else ["open", "-R", str(target)]
    subprocess.run(args, check=True, timeout=10)


def reveal(project_dir, rel):
    """把项目里的一个文件 / 文件夹在访达里打开。返回 (结果, 错误)。"""
    if not isinstance(rel, str) or not rel.strip():
        return None, "缺少要打开的路径"
    target = safe_join(project_dir, rel.strip())
    if not target:
        return None, "文件或文件夹不存在"
    try:
        open_in_finder(target)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"打不开访达：{exc}"
    return {"path": rel.strip()}, None


def media_files(folder, project_dir):
    if not folder.is_dir():
        return []
    files = [p for p in folder.iterdir() if p.is_file() and file_kind(p)]
    return [
        {"name": p.name, "path": p.relative_to(project_dir).as_posix(), "kind": file_kind(p)}
        for p in sorted(files, key=lambda p: natural_key(p.name))
    ]


def scan_assets(project_dir):
    assets = {}
    for cat in ASSET_CATEGORIES:
        cat_dir = project_dir / "assets" / cat
        items = []
        if cat_dir.is_dir():
            for entry in sorted(cat_dir.iterdir(), key=lambda p: natural_key(p.name)):
                if entry.is_dir():
                    files = with_chat_status(project_dir, media_files(entry, project_dir))
                    items.append({"name": entry.name, "files": files})
                elif entry.is_file() and file_kind(entry):
                    files = with_chat_status(project_dir, media_files_single(entry, project_dir))
                    items.append({"name": entry.stem, "files": files})
        assets[cat] = items
    return assets


def media_files_single(path, project_dir):
    return [{"name": path.name, "path": path.relative_to(project_dir).as_posix(), "kind": file_kind(path)}]


def chat_status_for(project_dir, target):
    """这条素材的聊天状态：state / updated / file / pending，再加消息条数 count。"""
    thread = chat.load_thread(project_dir, target)
    info = chat.thread_status(thread)
    info["count"] = len(thread.get("messages") or [])
    seen_at = thread.get("seen_at")
    info["seen"] = bool(seen_at and info.get("updated") and str(seen_at) >= str(info["updated"]))
    return info


def derived_status(seg, candidates):
    """选用了 → done（已选定）；有视频没选用 → review（待挑片）；都没有 → 原样。"""
    if seg.get("chosen"):  # 选用的也可能是图片（例如母版测试那组），不只看视频候选
        return "done"
    if candidates:
        return "review"
    return seg.get("status", "todo")


def mark_handled(seg_out, sid, chosen, chosen_at):
    """用户已经选用了这一段的某条视频：选用之前的聊天动态（新视频好了 / 等你决定）都算处理过了；
    生成出来的正是被选用的那条，也算处理过了。"""
    chosen_path = f"segments/{sid}/{chosen}" if chosen else None
    statuses = [c.get("chat_status") for c in seg_out["candidates"] + seg_out["frames"]] + [seg_out.get("chat_status")]
    for st in statuses:
        if not isinstance(st, dict):
            continue
        updated = st.get("updated")
        if chosen_at and updated and str(updated) <= str(chosen_at):
            st["handled"] = True
        if chosen_path and st.get("state") == "ready" and st.get("file") in (chosen_path, chosen_path + ".mp4"):
            st["handled"] = True


def with_chat_status(project_dir, files):
    """资产里能聊天的（视频）带上聊天状态；图片、声音不用聊天，保持原样。"""
    for f in files:
        if f["kind"] == "video":
            f["chat_status"] = chat_status_for(project_dir, f["path"])
    return files


def generation_info(rec):
    """把日志里的一条生成记录整理成前端用的字段；没有记录返回 None。"""
    if not rec:
        return None
    return {
        "prompt": rec.get("prompt") or "",
        "model": rec.get("model"),
        "duration": rec.get("duration"),
        "resolution": rec.get("resolution"),
        "time": rec.get("time"),
    }


APPROACH_RE = re.compile(r"^做法\s*[：:]\s*(.+)$")
FIRST_USE_RE = re.compile(r"^首帧用\s*[：:]")
# 回复正文里写到的图片路径：assets/…、segments/… 都认；少写 assets/ 的 characters/…、scenes/…、props/… 也认。
# 路径里可以有中文和空格以外的常见字符，遇到空白、引号、括号、中英文标点就停。
REF_PATH_RE = re.compile(
    r"(?<![\w/.\-])(?P<path>(?:assets|segments|characters|scenes|props)"
    r"/[^\s`'\"()\[\]<>，。、；：！？（）【】《》“”‘’,;|\\]+?\.(?:png|jpe?g|webp))",
    re.IGNORECASE,
)
REF_DIR_PREFIXES = ("characters", "scenes", "props")


def _plain_line(line):
    """去掉 markdown 的加粗、引用符号和列表符号，方便认“做法：”“首帧用：”。"""
    text = line.strip().replace("**", "").strip()
    while text[:1] == ">":
        text = text[1:].strip()
    return text.lstrip("-*+ ").strip()


def reply_approach(reply):
    """最近一条 Claude 回复第一行的“做法：……”，给批量面板说明哪些镜头不用出图。"""
    if not reply:
        return None
    for line in (reply.get("text") or "").splitlines():
        line = _plain_line(line)
        if not line:
            continue
        m = APPROACH_RE.match(line)
        return m.group(1).strip() if m else None
    return None


def reply_with_approach(messages):
    """聊天里最近一条写了“做法：”的 Claude 回复；没有返回 None。"""
    for message in reversed(messages or []):
        if message.get("role") != "assistant":
            continue
        for line in (message.get("text") or "").splitlines():
            if APPROACH_RE.match(_plain_line(line)):
                return message
    return None



IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")


def generated_files(project_dir, messages):
    """聊天里"已生成：xxx"的系统消息带的图片文件（只要真实存在的、在 画面/ 以外的）。"""
    out = []
    for m in messages or []:
        f = m.get("file")
        if (m.get("role") == "system" and isinstance(f, str) and f.lower().endswith(IMAGE_SUFFIXES)
                and "/画面/" not in f and (Path(project_dir) / f).is_file() and f not in out):
            out.append(f)
    return out


def with_generated_images(project_dir, refs, messages):
    """在"做法"回复列出的参考图之外，再补上后来生成的新图：
    - 镜头聊天里生成的（例如新做的配角母版）→ role "new"；
    - 在某张参考图自己的聊天里生成的新版本 → role "new"，from 指向那张参考图，排在它后面。
    新图排在对应参考图后面；同一文件只出现一次。"""
    seen = {r["path"] for r in refs}
    result = []
    for r in refs:
        result.append(r)
        for f in generated_files(project_dir, chat.load_thread(project_dir, r["path"]).get("messages")):
            if f not in seen:
                seen.add(f)
                result.append({"path": f, "role": "new", "exists": True, "from": r["path"]})
    for f in generated_files(project_dir, messages):
        if f not in seen:
            seen.add(f)
            result.append({"path": f, "role": "new", "exists": True})
    return result

def reply_ref_images(project_dir, reply):
    """这条回复里用到的画面：[{"path", "role", "exists"}]。

    “首帧用：”那一行的图 role 是 first，其余是 ref；去重、保持出现顺序，
    只留项目里真实存在的文件（不存在的直接不返回）。
    """
    if not reply:
        return []
    base = Path(project_dir)
    root = base.resolve()
    found, seen = [], set()
    for line in (reply.get("text") or "").splitlines():
        role = "first" if FIRST_USE_RE.match(_plain_line(line)) else "ref"
        for match in REF_PATH_RE.finditer(line):
            rel = match.group("path").strip()
            if rel.split("/", 1)[0] in REF_DIR_PREFIXES:
                rel = f"assets/{rel}"
            if rel in seen:
                continue
            path = (base / rel).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                continue
            if not path.is_file():
                continue
            seen.add(rel)
            found.append({"path": rel, "role": role, "exists": True})
    return found


def shot_chat_info(project_dir, sid):
    """镜头文件夹的聊天：状态 + 最近一条回复里的方案（给批量面板和镜头按钮用）。"""
    thread = chat.load_thread(project_dir, f"segments/{sid}")
    messages = thread.get("messages") or []
    status = chat.thread_status(thread)
    status["count"] = len(messages)
    # 方案取"最近一条带方案的回复"：用户后来又聊了几句，没生成的方案也不会被挤掉
    reply_index = next((i for i in range(len(messages) - 1, -1, -1)
                        if messages[i].get("role") == "assistant" and chat.message_plans(messages[i])), None)
    if reply_index is None:
        reply_index = next((i for i in range(len(messages) - 1, -1, -1)
                            if messages[i].get("role") == "assistant"), None)
    reply = messages[reply_index] if reply_index is not None else None
    approach_reply = reply_with_approach(messages)
    plans = chat.message_plans(reply) if reply else []
    # 视频方案存了当时的参考图快照：现在的选定（refs / first / last）和它不一样就算过期
    current = chat_context.selection(project_dir, sid)
    pending = []
    for i, p, st in plans:
        if st != "pending":
            continue
        item = {"index": reply_index, "plan_index": i, "kind": p.get("kind"), "out": p.get("out"),
                "cost": p.get("cost"), "prompt": p.get("prompt")}
        if p.get("kind") == "video":
            snap = p.get("refs_snapshot")
            item["stale"] = chat_context.selection_changed(snap, current)
            # 有快照就按快照里的张数（用户当时选了几张）；旧方案没有快照，退回方案自己的 ref
            refs_at_plan = snap.get("refs") if isinstance(snap, dict) else p.get("ref")
            item["refs_count"] = len(refs_at_plan or [])
        pending.append(item)
    return {
        "chat_status": status,
        "pending_plans": pending,
        "only_ref": bool(approach_reply and any(k in (approach_reply.get("text") or "") for k in ("只用参考图", "首帧用："))),
        "video_planned": any(p.get("kind") == "video" for _i, p, _st in plans),
        # 做法和参考图都取最近一条带"做法："的回复（之后的追问不会把它们挤掉）
        "approach": reply_approach(approach_reply),
        "ref_images": with_generated_images(project_dir, reply_ref_images(project_dir, approach_reply), messages),
    }


def selected_refs(project_dir, seg):
    """project.json 里选定的参考图，只保留项目里仍然存在的图片文件。"""
    raw = seg.get("refs")
    if not isinstance(raw, list):
        return []
    root = Path(project_dir).resolve()
    result = []
    for rel in raw:
        if not isinstance(rel, str) or not rel or rel in result:
            continue
        path = (Path(project_dir) / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            continue
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            result.append(rel)
    return result


def scan_segments(project_dir, meta_segments, generations=None, storyboard=None):
    generations = generations or {}
    seg_root = project_dir / "segments"
    on_disk = sorted(
        (p.name for p in seg_root.iterdir() if p.is_dir()) if seg_root.is_dir() else [],
        key=natural_key,
    )
    known_ids = [str(s.get("id")) for s in meta_segments]
    ordered = list(meta_segments) + [{"id": sid} for sid in on_disk if sid not in known_ids]
    # 分镜里的镜头信息：还没写进 project.json 的镜头也能拿到标题和集数
    shot_meta = {}
    for episode, items in (storyboard or {}).items():
        ep = int(episode) if str(episode).isdigit() else None
        for shot in items:
            shot_meta.setdefault(str(shot.get("id")), {**shot, "episode": ep})
    result = []
    for seg in ordered:
        sid = str(seg.get("id"))
        seg_dir = seg_root / sid
        meta = shot_meta.get(sid) or {}
        candidates = []
        for f in media_files(seg_dir, project_dir):
            if f["kind"] != "video":
                continue
            frames = media_files(seg_dir / "frames" / Path(f["name"]).stem, project_dir)
            status = chat_status_for(project_dir, f["path"])
            rec = generations.get(str((project_dir / f["path"]).resolve()))
            candidates.append({**f, "frames": frames, "chats": status["count"],
                               "chat_status": status, "gen": generation_info(rec)})
        shot_frames = []
        for f in media_files(seg_dir / "画面", project_dir):
            if f["kind"] != "image":
                continue
            status = chat_status_for(project_dir, f["path"])
            rec = generations.get(str((project_dir / f["path"]).resolve()))
            shot_frames.append({**f, "chats": status["count"], "chat_status": status, "gen": generation_info(rec)})
        episode = seg.get("episode")
        if episode is None:
            episode = meta.get("episode")
        result.append({
            "id": sid,
            "title": seg.get("title") or meta.get("title", ""),
            # 状态以"有没有选用"为准：project.json 里旧的 status 可能没跟着改（例如先选用、后来才有 done 的写法）
            "status": derived_status(seg, candidates),
            "chosen": seg.get("chosen"),
            "note": seg.get("note", ""),
            "episode": episode,
            "candidates": candidates,
            "frames": shot_frames,
            "first_frame": seg.get("first_frame"),
            "last_frame": seg.get("last_frame"),
            "refs": selected_refs(project_dir, seg),
            "refs_updated": seg.get("refs_updated"),
            **shot_chat_info(project_dir, sid),
        })
        mark_handled(result[-1], sid, seg.get("chosen"), seg.get("chosen_at"))
    return result


def _clean_summary(text):
    text = re.sub(r"\s+", " ", (text or "").replace("**", "")).strip()
    return text[:SUMMARY_MAX]


def _shot_items(body):
    """把镜头标题下面的列表拆成 [(关键字或 None, 内容)]，支持一条列表项写多行。"""
    items = []
    current = None
    for line in body:
        m = LIST_ITEM_RE.match(line)
        if m:
            if current is not None:
                items.append(current)
            current = [m.group(1).strip()]
        elif current is not None and line.strip() and line[:1] in (" ", "\t"):
            current.append(line.strip())
        elif not line.strip() or not line[:1].isspace():
            if current is not None:
                items.append(current)
                current = None
    if current is not None:
        items.append(current)
    parsed = []
    for parts in items:
        text = " ".join(p for p in parts if p).strip()
        if not text:
            continue
        m = BOLD_KEY_RE.match(text)
        if m:
            key = re.sub(r"\s+", "", m.group(1))
            parsed.append((key, m.group(2).strip()))
        else:
            parsed.append((None, text))
    return parsed


def _shot_summary(body):
    items = _shot_items(body)
    by_key = {}
    for key, value in items:
        if key and key not in by_key and value:
            by_key[key] = value
    for key in SUMMARY_KEYS:
        if by_key.get(key):
            return _clean_summary(by_key[key])
    if items and items[0][1]:
        return _clean_summary(items[0][1])
    return ""


def _parse_shot(line, body, scene, doc, line_no):
    m = SHOT_RE.match(line)
    if not m:
        return None
    parts = re.split(r"[｜|]", m.group(1), maxsplit=2)
    if len(parts) < 3:
        return None
    shot_id, shot_time, title = (p.strip() for p in parts)
    if not shot_id or not shot_time or not title:
        return None
    return {
        "id": shot_id,
        "time": shot_time,
        "title": title,
        "scene": scene,
        "summary": _shot_summary(body),
        "text": "\n".join([line] + body).strip()[:SUMMARY_MAX * 20],
        "post": shot_id.startswith("卡") or "静帧" in title or "不用视频生成" in title,
        "doc": doc,
        "line": line_no,
    }


def _parse_storyboard(lines, doc):
    """只读"第二部分：分镜"里的五级标题；前面的剧本、后面的改动记录都不算镜头。"""
    shots = []
    in_part = False
    scene = ""
    for i, line in enumerate(lines):
        hm = HEADING_RE.match(line)
        if not hm:
            continue
        level = len(hm.group(1))
        text = hm.group(2).strip()
        if level <= 2:
            in_part = level == 2 and "分镜" in text
            scene = ""
        elif not in_part:
            continue
        elif level == 4:
            scene = text
        elif level == 5:
            body = []
            for nxt in lines[i + 1:]:
                nm = HEADING_RE.match(nxt)
                if nm and len(nm.group(1)) <= 5:
                    break
                body.append(nxt)
            shot = _parse_shot(line, body, scene, doc, i + 1)
            if shot:
                shots.append(shot)
    return shots


def scan_storyboard(project_dir):
    """读 docs/第N集-*.md 里的分镜清单（按文件出现顺序）。读不了或格式不对就跳过。"""
    docs_dir = project_dir / "docs"
    result = {}
    if not docs_dir.is_dir():
        return result
    try:
        docs = sorted(
            (p for p in docs_dir.iterdir() if p.is_file() and EPISODE_DOC_RE.match(p.name)),
            key=lambda p: natural_key(p.name),
        )
    except OSError:
        return result
    for path in docs:
        episode = EPISODE_DOC_RE.match(path.name).group(1)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        try:
            shots = _parse_storyboard(lines, path.relative_to(project_dir).as_posix())
        except Exception:  # 单个文件格式再怪，也不能让整个接口报错
            continue
        if shots:
            result.setdefault(episode, []).extend(shots)
    return result


def read_json(path, default):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {"_error": f"{path.name} 读取失败：{exc}"}


def read_feedback(project_dir):
    path = project_dir / "feedback.jsonl"
    if not path.is_file():
        return []
    items = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            items.append({"id": f"bad-{line_no}", "note": f"第 {line_no} 行格式错误", "status": "error"})
    return items


def scan_project(project_dir, generations=None):
    reconcile.reconcile_project(project_dir)  # 服务器重启后，把卡在"生成中"的方案补记成完成/中断
    meta = read_json(project_dir / "project.json", {})
    meta_segments = meta.get("segments", []) if isinstance(meta.get("segments"), list) else []
    cuts = with_chat_status(
        project_dir, [f for f in media_files(project_dir / "cuts", project_dir) if f["kind"] == "video"])
    timelines = meta.get("timelines")
    # 每次请求只读一遍日志；读不了就是空字典，不影响接口
    if generations is None:
        generations = chat_context.generations_by_path()
    storyboard = scan_storyboard(project_dir)
    return {
        "slug": project_dir.name,
        "title": meta.get("title", project_dir.name),
        "format": meta.get("format", ""),
        "error": meta.get("_error"),
        "docs": [f for f in media_files(project_dir / "docs", project_dir) if f["kind"] == "doc"],
        "assets": scan_assets(project_dir),
        "segments": scan_segments(project_dir, meta_segments, generations, storyboard),
        "storyboard": storyboard,
        "episodes": episodes.list_episodes(project_dir, storyboard),
        "timelines": timelines if isinstance(timelines, dict) else {},
        "cuts": cuts,
        "feedback": read_feedback(project_dir),
    }


def choose_candidate(project_dir, segment, file):
    """把某段的选用候选写进 project.json（status 改成 done）。file 为空表示取消选用。"""
    if not isinstance(segment, str) or not SLUG_RE.match(segment):
        return None, "段号格式错误"
    if file is not None:
        if not isinstance(file, str) or "/" in file or not (project_dir / "segments" / segment / file).is_file():
            return None, "这个候选视频不存在"
    path = project_dir / "project.json"
    meta = read_json(path, {})
    if "_error" in meta:
        return None, meta["_error"]
    segs = meta.setdefault("segments", [])
    seg = next((x for x in segs if str(x.get("id")) == segment), None)
    if seg is None:
        seg = {"id": segment}
        segs.append(seg)
    if file is None:
        seg.pop("chosen", None)
        seg["status"] = "review"
    else:
        seg["chosen"] = file
        seg["status"] = "done"
        seg["chosen_at"] = chat.now()  # 选用之前的聊天动态都算处理过了（见 mark_handled）
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return seg, None


def segment_ids(project_dir, meta_segments):
    """项目里存在的段号：project.json 里登记的 + segments/ 下真实存在的文件夹。"""
    ids = {str(s.get("id")) for s in meta_segments if s.get("id") is not None}
    seg_root = project_dir / "segments"
    if seg_root.is_dir():
        ids.update(p.name for p in seg_root.iterdir() if p.is_dir())
    return ids


def save_timeline(project_dir, data):
    """把某一集的轨道顺序 / 移出的段写进 project.json 的 timelines。只记预览用，不动成片。"""
    if not isinstance(data, dict):
        return None, "请求格式错误"
    episode = data.get("episode")
    if not isinstance(episode, int) or isinstance(episode, bool) or episode <= 0:
        return None, "episode 必须是正整数"
    path = project_dir / "project.json"
    meta = read_json(path, {})
    if "_error" in meta:
        return None, meta["_error"]
    known = segment_ids(project_dir, meta.get("segments") if isinstance(meta.get("segments"), list) else [])
    saved = {"episode": episode}
    for key in ("order", "hidden"):
        items = data.get(key, [])
        if not isinstance(items, list):
            return None, f"{key} 必须是列表"
        if len(items) > MAX_TIMELINE_ITEMS:
            return None, f"{key} 不能超过 {MAX_TIMELINE_ITEMS} 项"
        for item in items:
            if not isinstance(item, str) or item not in known:
                return None, f"{key} 里有不存在的段号：{item!r}"
        saved[key] = list(items)
    timelines = meta.get("timelines")
    if not isinstance(timelines, dict):
        timelines = {}
    timelines[str(episode)] = {"order": saved["order"], "hidden": saved["hidden"]}
    meta["timelines"] = timelines
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return saved, None


def cut_versions(project_dir, episode):
    """这一集已经合成过的成片：cuts/第N集-v<K>.mp4，按版本号从小到大。"""
    folder = Path(project_dir) / "cuts"
    found = []
    if folder.is_dir():
        for path in folder.iterdir():
            m = render.CUT_RE.match(path.name)
            if m and int(m.group(1)) == episode:
                found.append((int(m.group(2)), path.relative_to(Path(project_dir)).as_posix()))
    found.sort()
    return [rel for _k, rel in found]


def edit_info(project_dir, episode):
    """剪辑单接口的完整返回：剪辑单本身 + 编辑器要用的素材、时长、排布、成片版本。

    `media` / `versions` 不依赖剪辑单；`durations` / `layout` 在没有剪辑单时是空。
    """
    data, err = edits.read_edit(project_dir, episode)
    info = {
        "episode": episode,
        "exists": data is not None,
        "edit": data,
        "media": {
            "music": edits.list_media(project_dir, "assets/music"),
            "sfx": edits.list_media(project_dir, "assets/sfx"),
        },
        "durations": {},
        "audio_durations": {},   # 音乐 / 音效文件各自的时长（剪辑台限制 src_start 用）
        "layout": [],
        "versions": cut_versions(project_dir, episode),
    }
    for folder in ("music", "sfx"):
        for rel in info["media"][folder]:
            dur = edits.probe_duration(Path(project_dir) / rel)
            if dur is not None:
                info["audio_durations"][rel] = round(dur, 3)
    if err:
        return info, err
    if not data:
        return info, None
    for item in data.get("video") or []:
        rel = item.get("file") if isinstance(item, dict) else None
        if not isinstance(rel, str) or not rel:
            continue
        dur = edits.probe_duration(Path(project_dir) / rel)
        if dur is not None:
            info["durations"][rel] = round(dur, 3)
    try:
        info["layout"] = edits.timeline_layout(data)
    except (TypeError, ValueError, KeyError, AttributeError):
        info["layout"] = []   # 剪辑单坏了就交给编辑器报错，别让菜单都打不开
    return info, None


def validate_feedback(data):
    if not isinstance(data, dict):
        return None, "请求格式错误"
    note = data.get("note")
    if not isinstance(note, str) or not note.strip():
        return None, "意见不能为空"
    if len(note) > MAX_NOTE:
        return None, f"意见不能超过 {MAX_NOTE} 字"
    target = data.get("target", "")
    if not isinstance(target, str) or len(target) > 300:
        return None, "target 格式错误"
    t = data.get("time")
    if t is not None and (not isinstance(t, (int, float)) or isinstance(t, bool) or t < 0):
        return None, "time 必须是非负数字"
    return {
        "id": str(int(time.time() * 1000)),
        "created": datetime.now().isoformat(timespec="seconds"),
        "target": target,
        "time": round(float(t), 2) if t is not None else None,
        "note": note.strip(),
        "status": "open",
    }, None


class StudioHandler(BaseHTTPRequestHandler):
    projects_dir = ROOT / "projects"

    def log_message(self, fmt, *args):
        sys.stderr.write("[studio] " + fmt % args + "\n")

    # ---- helpers ----
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, message):
        self.send_json({"error": message}, status)

    def project_dir(self, slug):
        if not SLUG_RE.match(slug):
            return None
        d = self.projects_dir / slug
        return d if d.is_dir() else None

    def send_file(self, path):
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        header = self.headers.get("Range")
        if header:
            m = RANGE_RE.match(header.strip())
            if not m or (m.group(1) == "" and m.group(2) == ""):
                return self.send_range_error(size)
            s, e = m.groups()
            if s == "":
                start = max(0, size - int(e))
            else:
                start = int(s)
                end = min(int(e), size - 1) if e else size - 1
            if start > end or start >= size:
                return self.send_range_error(size)
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = fh.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器拖动进度条时会主动断开旧请求，属正常情况

    def send_range_error(self, size):
        self.send_response(416)
        self.send_header("Content-Range", f"bytes */{size}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- routes ----
    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path in ("/", "/index.html"):
            return self.send_file(UI_DIR / "index.html")
        if path.startswith("/ui/"):
            f = safe_join(UI_DIR, path[len("/ui/"):])
            return self.send_file(f) if f and f.is_file() else self.send_error_json(404, "文件不存在")
        if path == "/api/projects":
            root = self.projects_dir
            dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: natural_key(d.name)) if root.is_dir() else []
            return self.send_json([
                {"slug": d.name, "title": read_json(d / "project.json", {}).get("title", d.name),
                 "updated": (d / "project.json").stat().st_mtime if (d / "project.json").is_file() else 0}
                for d in dirs if SLUG_RE.match(d.name)
            ])
        m = re.match(r"^/api/projects/([^/]+)$", path)
        if m:
            d = self.project_dir(m.group(1))
            return self.send_json(scan_project(d)) if d else self.send_error_json(404, "项目不存在")
        m = re.match(r"^/api/projects/([^/]+)/chat$", path)
        if m:
            d = self.project_dir(m.group(1))
            target = (parse_qs(urlparse(self.path).query).get("target") or [""])[0]
            if not d or not target:
                return self.send_error_json(404, "项目或文件不存在")
            return self.send_json(chat.load_thread(d, target))
        m = re.match(r"^/api/projects/([^/]+)/batch$", path)
        if m:
            d = self.project_dir(m.group(1))
            return self.send_json(shots.batch_status(d)) if d else self.send_error_json(404, "项目不存在")
        m = re.match(r"^/api/projects/([^/]+)/codex-review$", path)
        if m:
            d = self.project_dir(m.group(1))
            return self.send_json(episodes.review_status(d)) if d else self.send_error_json(404, "项目不存在")
        m = re.match(r"^/api/projects/([^/]+)/edit$", path)
        if m:
            d = self.project_dir(m.group(1))
            if not d:
                return self.send_error_json(404, "项目不存在")
            episode, err = self.query_episode()
            if err:
                return self.send_error_json(400, err)
            info, err = edit_info(d, episode)
            if err:
                return self.send_error_json(400, err)
            return self.send_json(info)
        m = re.match(r"^/api/projects/([^/]+)/autocut$", path)
        if m:
            d = self.project_dir(m.group(1))
            return self.send_json(autocut.autocut_status(d)) if d else self.send_error_json(404, "项目不存在")
        m = re.match(r"^/api/projects/([^/]+)/render$", path)
        if m:
            d = self.project_dir(m.group(1))
            return self.send_json(render.render_status(d)) if d else self.send_error_json(404, "项目不存在")
        m = re.match(r"^/media/([^/]+)/(.+)$", path)
        if m:
            d = self.project_dir(m.group(1))
            f = safe_join(d, m.group(2)) if d else None
            return self.send_file(f) if f and f.is_file() else self.send_error_json(404, "文件不存在")
        self.send_error_json(404, "接口不存在")

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return None, "请求内容为空或过大"
        try:
            return json.loads(self.rfile.read(length).decode("utf-8")), None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, "请求不是合法 JSON"

    def query_episode(self):
        """?episode=N：剪辑单接口按集数取。返回 (集数, 错误)。"""
        raw = (parse_qs(urlparse(self.path).query).get("episode") or [""])[0]
        try:
            episode = int(raw)
        except (TypeError, ValueError):
            return None, "episode 必须是正整数"
        if isinstance(episode, bool) or episode <= 0:
            return None, "episode 必须是正整数"
        return episode, None

    def edit_episode(self, data):
        """保存剪辑单时的集数：body 里的 episode 优先，其次 ?episode=N。"""
        if data.get("episode") is None:
            return self.query_episode()
        episode = data.get("episode")
        if isinstance(episode, bool) or not isinstance(episode, int) or episode <= 0:
            return None, "episode 必须是正整数"
        return episode, None

    def do_PUT(self):
        path = unquote(urlparse(self.path).path)
        m = re.match(r"^/api/projects/([^/]+)/edit$", path)
        if not m:
            return self.send_error_json(404, "接口不存在")
        d = self.project_dir(m.group(1))
        if not d:
            return self.send_error_json(404, "项目不存在")
        data, err = self.read_body()
        if err:
            return self.send_error_json(400, err)
        if not isinstance(data, dict):
            return self.send_error_json(400, "请求格式错误")
        episode, err = self.edit_episode(data)
        if err:
            return self.send_error_json(400, err)
        saved, err = edits.save_edit(d, data, source="user", episode=episode)
        return self.send_error_json(400, err) if err else self.send_json(saved)

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        m = re.match(r"^/api/projects/([^/]+)/(feedback|choose|chat|generate|timeline|review|frame|refs|shot|batch|batch-generate|episode|codex-review|edit|autocut|render|chat-seen|reveal)$", path)
        if not m:
            return self.send_error_json(404, "接口不存在")
        d = self.project_dir(m.group(1))
        if not d:
            return self.send_error_json(404, "项目不存在")
        data, err = self.read_body()
        if err:
            return self.send_error_json(400, err)
        if not isinstance(data, dict):
            return self.send_error_json(400, "请求格式错误")
        action = m.group(2)
        if action == "reveal":
            result, err = reveal(d, data.get("path"))
            return self.send_error_json(400, err) if err else self.send_json(result)
        if action == "chat-seen":
            seen, err = chat.mark_seen(d, data.get("target", ""))
            return self.send_error_json(400, err) if err else self.send_json(seen)
        if action == "episode":
            item, err = episodes.new_episode(d, data.get("n"), data.get("title"))
            return self.send_error_json(400, err) if err else self.send_json(item, 201)
        if action == "codex-review":
            status, err = episodes.start_review(d, data.get("episode"))
            return self.send_error_json(400, err) if err else self.send_json(status, 202)
        if action == "edit":
            episode, err = self.edit_episode(data)
            if err:
                return self.send_error_json(400, err)
            saved, err = edits.save_edit(d, data, source="user", episode=episode)
            return self.send_error_json(400, err) if err else self.send_json(saved)
        if action == "autocut":
            status, err = autocut.start_autocut(d, data.get("episode"))
            return self.send_error_json(400, err) if err else self.send_json(status, 202)
        if action == "render":
            status, err = render.start_render(d, data.get("episode"))
            return self.send_error_json(400, err) if err else self.send_json(status, 202)
        if action == "choose":
            seg, err = choose_candidate(d, data.get("segment"), data.get("file"))
            return self.send_error_json(400, err) if err else self.send_json(seg)
        if action == "timeline":
            saved, err = save_timeline(d, data)
            return self.send_error_json(400, err) if err else self.send_json(saved)
        if action == "chat":
            thread, err = chat.send_message(d, data.get("target", ""), data.get("message"), model=data.get("model"))
            return self.send_error_json(400, err) if err else self.send_json(thread, 202)
        if action == "generate":
            thread, err = chat.confirm_generate(d, data.get("target", ""), data.get("index"),
                                                data.get("plan_index", 0))
            return self.send_error_json(400, err) if err else self.send_json(thread, 202)
        if action == "review":
            thread, err = chat.review_plan(d, data.get("target", ""), data.get("index"),
                                           data.get("plan_index", 0))
            return self.send_error_json(400, err) if err else self.send_json(thread, 202)
        if action == "frame":
            seg, err = shots.set_frame(d, data)
            return self.send_error_json(400, err) if err else self.send_json(seg)
        if action == "refs":
            seg, err = shots.set_refs(d, data)
            return self.send_error_json(400, err) if err else self.send_json(seg)
        if action == "shot":
            thread, err = shots.send_shot_message(d, data.get("segment"), data.get("action"))
            return self.send_error_json(400, err) if err else self.send_json(thread, 202)
        if action == "batch":
            status, err = shots.start_batch(d, data.get("episode"), data.get("step"), data.get("segments"))
            return self.send_error_json(400, err) if err else self.send_json(status, 202)
        if action == "batch-generate":
            result, err = shots.batch_generate(d, data.get("episode"), data.get("kind"), data.get("items"),
                                               dry_run=data.get("dry_run", True) is not False)
            if err:
                return self.send_error_json(400, err)
            return self.send_json(result, 200 if data.get("dry_run", True) is not False else 202)
        item, err = validate_feedback(data)
        if err:
            return self.send_error_json(400, err)
        with open(d / "feedback.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        self.send_json(item, 201)


class StudioServer(ThreadingHTTPServer):
    # 默认排队上限只有 5：页面一次加载十几个脚本、视频时会被直接断开（ERR_CONNECTION_RESET）
    request_queue_size = 128
    daemon_threads = True


def make_server(projects_dir, port=DEFAULT_PORT):
    handler = type("Handler", (StudioHandler,), {"projects_dir": Path(projects_dir)})
    return StudioServer(("127.0.0.1", port), handler)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    server = make_server(ROOT / "projects", port)
    print(f"Studio 已启动：http://127.0.0.1:{port}  （Ctrl+C 退出）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
