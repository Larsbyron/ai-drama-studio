"""Studio 的“集”：集数来自文档、新增一集、本集聊天（剧本 / 分镜）、可选的 Codex 只读检查。

- 集数 = docs/第N集-*.md ∪ project.json 的 segments[].episode ∪ 分镜里有镜头的集，按 N 升序。
- 新增一集只新建一份模板文档；已有的文件绝不覆盖。
- 本集聊天（target = docs/第N集-*.md）的规矩（system_prompt）放在这里，chat 按需调用。
- Codex 检查走本机 `codex exec`、只读、删掉按量付费的 API 环境变量，同一项目同时只允许一个；
  意见原文存到仓库根目录 docs/评审/，再自动让 Claude 在本集聊天里逐条说明。
"""
import json
import os
import re
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path

import chat

ROOT = Path(__file__).resolve().parent.parent
EPISODE_DOC_RE = re.compile(r"^第(\d+)集-(.+)\.md$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
BAD_TITLE_CHARS = {chr(92), ":", "*", "?", '"', "<", ">", "|", "/"}
MAX_TITLE = 20
MAX_EPISODE = 999
CODEX_TIMEOUT = 20 * 60
REVIEW_STALE_SECONDS = CODEX_TIMEOUT + 120     # 超过这个时间没有结果就当已经停了
CODEX_MODEL = "gpt-6-astra"  # 2026-11-19 实测 ChatGPT 订阅可用
QUOTA_WORDS = ("usage limit", "rate limit", "quota", "exceeded", "429")
CODEX_EXTRA_PATH = ("~/.bun/bin", "/opt/homebrew/bin", "/usr/local/bin")
MAX_CODEX_MESSAGE = 20000                      # 意见全文可能比普通聊天的 4000 字长

_reviews = {}
_reviews_lock = threading.Lock()


def now():
    return datetime.now().isoformat(timespec="seconds")


def _natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(name))]


# ---------- 集数和文档 ----------
def episode_docs(project_dir):
    """项目 docs/ 这一层的分集文档：[(N, 标题, 路径)]，按 N 升序。旧版/ 里的不算。"""
    docs_dir = Path(project_dir) / "docs"
    if not docs_dir.is_dir():
        return []
    try:
        paths = [p for p in docs_dir.iterdir() if p.is_file() and EPISODE_DOC_RE.match(p.name)]
    except OSError:
        return []
    found = []
    for path in sorted(paths, key=lambda p: _natural_key(p.name)):
        m = EPISODE_DOC_RE.match(path.name)
        found.append((int(m.group(1)), m.group(2).strip(), path))
    found.sort(key=lambda item: (item[0], _natural_key(item[2].name)))
    return found


def find_episode_doc(project_dir, episode):
    """第 N 集的文档路径；没有返回 None。"""
    for n, _title, path in episode_docs(project_dir):
        if n == episode:
            return path
    return None


def episode_number(project_dir, target):
    """target 是本集的文档（docs/第N集-*.md，且文件存在）时返回 N，否则 None。"""
    if not isinstance(target, str) or not target:
        return None
    parts = Path(target).parts
    if len(parts) != 2 or parts[0] != "docs":
        return None
    m = EPISODE_DOC_RE.match(parts[1])
    if not m:
        return None
    path = Path(project_dir) / target
    return int(m.group(1)) if path.is_file() else None


def _doc_headings(path):
    """文档里的场标题（三级、四级标题）。"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    scenes = []
    for line in lines:
        m = HEADING_RE.match(line)
        if m and len(m.group(1)) in (3, 4):
            text = m.group(2).strip()
            if text and text not in scenes:
                scenes.append(text)
    return scenes


def _project_episode_titles(project_dir):
    """project.json 里各集的标题，给没有文档的集兜底用。"""
    try:
        meta = json.loads((Path(project_dir) / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    titles = {}
    segs = meta.get("segments") if isinstance(meta, dict) else None
    for seg in segs or []:
        if not isinstance(seg, dict):
            continue
        n = seg.get("episode")
        title = (seg.get("title") or "").strip()
        if isinstance(n, int) and not isinstance(n, bool) and n > 0 and title:
            titles.setdefault(n, title)
    return titles


def _chat_status(project_dir, target):
    thread = chat.load_thread(project_dir, target)
    info = chat.thread_status(thread)
    info["count"] = len(thread.get("messages") or [])
    return info


def list_episodes(project_dir, storyboard=None):
    """集数列表：[{n, title, doc, shots, scenes, updated, chat_status}]，按 N 升序。

    文档里有的集都在（哪怕还没有分镜）；segments 里出现过的集、分镜里有的集也补进来。
    """
    project_dir = Path(project_dir)
    entries = {}
    for n, title, path in episode_docs(project_dir):
        entries.setdefault(n, {
            "n": n,
            "title": title,
            "doc": path.relative_to(project_dir).as_posix(),
            "scenes": _doc_headings(path),
            "updated": path.stat().st_mtime,
            "chat_status": _chat_status(project_dir, path.relative_to(project_dir).as_posix()),
        })
    fallback_titles = _project_episode_titles(project_dir)
    try:
        meta = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    segs = meta.get("segments") if isinstance(meta, dict) else None
    for seg in segs or []:
        if not isinstance(seg, dict):
            continue
        n = seg.get("episode")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            entries.setdefault(n, {"n": n, "title": "", "doc": None, "scenes": [],
                                   "updated": None, "chat_status": None})
    if storyboard is None:
        import server  # 延迟导入，避免和 server 顶层互相 import
        storyboard = server.scan_storyboard(project_dir)
    counts = {}
    for key, items in (storyboard or {}).items():
        if str(key).isdigit() and items:
            n = int(key)
            counts[n] = len(items)
            entries.setdefault(n, {"n": n, "title": "", "doc": None, "scenes": [],
                                   "updated": None, "chat_status": None})
    result = []
    for n in sorted(entries):
        entry = dict(entries[n])
        entry["shots"] = counts.get(n, 0)
        if not entry["title"]:
            entry["title"] = fallback_titles.get(n, "")
        entry.setdefault("chat_status", None)
        result.append(entry)
    return result


# ---------- 新增一集 ----------
def episode_template(n, title):
    return (
        f"# 第 {n} 集《{title}》\n"
        "\n"
        "> 状态：草稿。在 Studio 的\"本集聊天\"里和 Claude 定剧本，再拆分镜。\n"
        "\n"
        "## 第一部分：剧本\n"
        "\n"
        "（还没写）\n"
        "\n"
        "## 第二部分：分镜\n"
        "\n"
        "（剧本定稿后再写。每个镜头一个五级标题：##### 编号｜开始–结束｜标题，"
        "例如 ##### S01｜0:00–0:04｜……）\n"
        "\n"
        "## 第三部分：改动记录\n"
    )


def validate_episode(project_dir, n, title):
    """检查新增一集的集数和集名。返回 (规范化后的值, 错误)。"""
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_EPISODE:
        return None, "集数必须是 1 到 999 的整数"
    if not isinstance(title, str):
        return None, "集名不能为空"
    title = title.strip()
    if not 1 <= len(title) <= MAX_TITLE:
        return None, f"集名要 1–{MAX_TITLE} 个字"
    if any(c in BAD_TITLE_CHARS for c in title):
        return None, "集名里不能有 / 冒号 星号 问号 引号 尖括号 竖线 反斜杠"
    if ".." in title:
        return None, "集名里不能有 .."
    if any(c in title for c in (chr(10), chr(13), chr(9))):
        return None, "集名只能写一行"
    if find_episode_doc(project_dir, n):
        return None, f"第 {n} 集已经有文档了，换个集数"
    return {"n": n, "title": title}, None


def new_episode(project_dir, n, title):
    """新建 projects/<p>/docs/第N集-xxx.md。文件已存在就报错，绝不覆盖。返回 (条目, 错误)。"""
    clean, err = validate_episode(project_dir, n, title)
    if err:
        return None, err
    project_dir = Path(project_dir)
    path = project_dir / "docs" / f"第{clean['n']}集-{clean['title']}.md"
    if path.exists():
        return None, "这个文件已经存在，不会覆盖"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as fh:   # "x"：已存在会抛 FileExistsError
            fh.write(episode_template(clean["n"], clean["title"]))
    except FileExistsError:
        return None, "这个文件已经存在，不会覆盖"
    except OSError as exc:
        return None, f"新建失败：{exc}"
    rel = path.relative_to(project_dir).as_posix()
    return {"n": clean["n"], "title": clean["title"], "doc": rel, "shots": 0,
            "scenes": [], "updated": path.stat().st_mtime,
            "chat_status": _chat_status(project_dir, rel)}, None


# ---------- 本集聊天的系统提示 ----------
def _rel(project_dir, path):
    path = Path(path)
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def system_prompt(project_dir, target):
    """target = docs/第N集-*.md 的“编剧 / 分镜”说明。"""
    project_dir = Path(project_dir)
    n = episode_number(project_dir, target)
    title = ""
    m = EPISODE_DOC_RE.match(Path(target).name)
    if m:
        title = m.group(2).strip()
    doc_rel = _rel(project_dir, project_dir / target)
    project_rel = _rel(project_dir, project_dir)
    refs = [
        "- docs/项目总览.md：第 4 节的决定不能推翻。",
        "- docs/剧集设定.md。",
        "- docs/创作方法.md：第 2 节短剧结构、第 7 节提示词框架。",
        f"- docs/大纲.md（如果有）：第 {n} 集和前后各一集"
        + (f"（第 {n - 1} 集、第 {n + 1} 集）。" if n > 1 else "（第 1 集、第 2 集）。"),
    ]
    if n > 1:
        prev = find_episode_doc(project_dir, n - 1)
        prev_name = _rel(project_dir, prev) if prev else "（找不到上一集的文档）"
        refs.append(f"- 上一集的文档：{prev_name}（看结尾怎么接）。")
    else:
        refs.append("- 这是第 1 集，没有上一集。")
    refs.append(f"- 格式范本：{project_rel}/docs/ 里第 1 集的文档"
                "（第一部分 剧本、第二部分 分镜、第三部分 改动记录）。")
    lines = [
        f"你现在在 AI 短剧 Studio 网页的\"本集聊天\"里，和用户一起写第 {n} 集《{title}》。",
        f"这一集的文档：{doc_rel}（只改这一份）。",
        "先读这些再动笔：",
        *refs,
        "顺序：先剧本后分镜（剧本没定稿前不要写分镜）。",
        "剧本的硬要求：开头 3 秒内必须有钩子，不铺垫；最后 6 秒留悬念（大纲里每集都有结尾钩子）。"
        "第 2 集起开头可以有 2–3 秒前情。全集时长按大纲，约 80–100 秒。",
        "分镜格式严格照第 1 集：每个镜头一个五级标题 ##### 编号｜m:ss–m:ss｜标题，下面用列表项写 "
        "**场景参考**、**人物**、**景别 / 运镜**、**画面**、**台词**、**字幕**、**声音**、**易错**；"
        "字卡、黑场用\"卡 N\"编号，静帧用\"P N\"。",
        "改文档前先在回复里给出要改的内容（整段剧本或分镜条目），等用户说可以再写进这一集的文档（用 Edit）；"
        "只改这一集的文档和它的\"第三部分：改动记录\"，不改别的文件。",
        "回复用中文、口语、简短，技术背景有限的用户也能看懂。",
        chat.CHOICES_RULE,
        "本集聊天不出 ```generate 方案（不花钱）：不生成图片或视频，只写剧本和分镜。"
        "如果用户要求生成素材，告诉他去镜头聊天里做。",
    ]
    return "\n".join(lines)


# ---------- Codex 只读检查 ----------
def _key(project_dir):
    return str(Path(project_dir).resolve())


def _review_stale(state):
    try:
        seen = datetime.fromisoformat(state.get("started") or "")
        return (datetime.now() - seen).total_seconds() > REVIEW_STALE_SECONDS
    except (TypeError, ValueError):
        return True


def _state_copy(state):
    return {k: state.get(k) for k in ("running", "episode", "started", "file", "error")}


def review_status(project_dir):
    """当前 Codex 检查状态 {running, episode, started, file, error}。"""
    with _reviews_lock:
        state = _reviews.get(_key(project_dir))
        if not state:
            return {"running": False, "episode": None, "started": None, "file": None, "error": None}
        if state.get("running") and _review_stale(state):
            state["running"] = False
            state["error"] = state.get("error") or "Codex 检查很久没有结果（服务器可能重启过），已停止"
        return _state_copy(state)


def codex_env(base_env=None):
    """调用 codex 的环境变量：删掉按量付费的 API 变量，PATH 里补上常见安装目录。"""
    env = dict(os.environ if base_env is None else base_env)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
        env.pop(key, None)
    dirs = []
    for raw in CODEX_EXTRA_PATH:
        path = os.path.expanduser(raw)
        if path and path not in dirs:
            dirs.append(path)
    current = env.get("PATH") or ""
    have = current.split(os.pathsep) if current else []
    prefix = [d for d in dirs if d not in have]
    env["PATH"] = os.pathsep.join(prefix + ([current] if current else []))
    return env


def review_prompt(project_dir, episode, doc_rel):
    prev = find_episode_doc(project_dir, episode - 1) if episode > 1 else None
    prev_text = (_rel(project_dir, prev) if prev else "这是第 1 集，没有上一集")
    return (
        f"请只读检查第 {episode} 集的文档 {doc_rel}（剧本和分镜），不要改任何文件。\n"
        f"对照这些资料：docs/项目总览.md 第 4 节、docs/剧集设定.md、docs/创作方法.md、"
        f"docs/大纲.md（如果有）里第 {episode} 集和前后各一集，以及上一集：{prev_text}。\n"
        "逐条指出问题并给修改建议，按\"严重 / 一般 / 建议\"分级。重点看：\n"
        "1. 剧情逻辑和人物动机；\n"
        "2. 和前后集是否接得上；\n"
        "3. 开头 3 秒钩子和结尾 6 秒悬念；\n"
        "4. 每个镜头能不能用 AI 视频拍出来（一镜一事、数字写死）；\n"
        "5. 合规红线；\n"
        "6. 是否违反 docs/创作方法.md 的提示词框架。\n"
        "用中文回答，先说结论，再逐条列问题。不要修改任何文件。"
    )


def codex_cmd(root, out_path, prompt):
    # 用户 Codex 配置里的默认模型（gpt-6.1-sol）用 ChatGPT 订阅登录时不支持，这里指定一个订阅可用的
    model = os.environ.get("STUDIO_CODEX_MODEL", CODEX_MODEL)
    return ["codex", "exec", "-s", "read-only", "--skip-git-repo-check", "-m", model, "-C", str(root),
            "-o", str(out_path), prompt]


def run_codex(cmd, env, cwd, timeout):
    """真正调用 codex 命令行。返回 (返回码, 输出)。测试时会被替换。"""
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                         env=env, stdin=subprocess.DEVNULL)
    output = res.stdout or ""
    if res.stderr:
        output = (output + "\n" + res.stderr).strip()
    return res.returncode, output


def _review_file(reviews_dir, episode):
    day = datetime.now().strftime("%Y-%m-%d")
    base = f"{day}-codex-第{episode}集-剧本分镜"
    path = Path(reviews_dir) / f"{base}.md"
    n = 2
    while path.exists():
        path = Path(reviews_dir) / f"{base}-{n}.md"
        n += 1
    return path


def _append(project_dir, target, message):
    message = {"time": now(), **message}
    return chat.append_message(project_dir, target, message)


def _finish(state, error=None, file=None):
    with _reviews_lock:
        state["running"] = False
        if error is not None:
            state["error"] = error
        if file is not None:
            state["file"] = file


def _codex_worker(project_dir, target, episode, state, runner, root, reviews_dir, claude_runner):
    root = Path(root or ROOT)
    reviews_dir = Path(reviews_dir or root / "docs" / "评审")
    doc = find_episode_doc(project_dir, episode)
    doc_rel = _rel(project_dir, doc) if doc else ""
    fd, tmp_name = tempfile.mkstemp(prefix=f"codex-review-{episode}-", suffix=".md")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        cmd = codex_cmd(root, tmp, review_prompt(project_dir, episode, doc_rel))
        try:
            code, output = runner(cmd, codex_env(), root, CODEX_TIMEOUT)
        except FileNotFoundError:
            _append(project_dir, target, {"role": "error", "text": "这台电脑上找不到 codex 命令行。"})
            _finish(state, error="这台电脑上找不到 codex 命令行。")
            return
        except subprocess.TimeoutExpired:
            text = "Codex 检查超过 20 分钟，已停止（不会产生额外费用）。"
            _append(project_dir, target, {"role": "error", "text": text})
            _finish(state, error=text)
            return
        except Exception as exc:  # 调用出意外也不能把后台线程卡死
            text = f"Codex 检查没跑起来：{exc}"
            _append(project_dir, target, {"role": "error", "text": text})
            _finish(state, error=text)
            return
        output = (output or "").strip()
        if code != 0:
            if any(word in output.lower() for word in QUOTA_WORDS):
                text = "Codex 的订阅额度用完了，已停止，没有产生任何费用。等额度恢复后再点。"
            else:
                tail = output[-300:] if output else "没有输出"
                text = f"Codex 检查失败：{tail}"
            _append(project_dir, target, {"role": "error", "text": text})
            _finish(state, error=text)
            return
        try:
            opinion = tmp.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            opinion = ""
        if not opinion:
            opinion = output
        if not opinion:
            text = "Codex 没有返回内容，检查失败。"
            _append(project_dir, target, {"role": "error", "text": text})
            _finish(state, error=text)
            return
        reviews_dir.mkdir(parents=True, exist_ok=True)
        out_path = _review_file(reviews_dir, episode)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        header = (f"> 来源：{stamp}，用 ChatGPT 订阅里的 Codex（只读）检查 {doc_rel}。"
                  "下面是意见原文，没有改动任何文件。\n\n")
        try:
            out_path.write_text(header + opinion + "\n", encoding="utf-8")
        except OSError as exc:
            text = f"意见没能存进 docs/评审/：{exc}"
            _append(project_dir, target, {"role": "error", "text": text})
            _finish(state, error=text)
            return
        try:
            rel = out_path.relative_to(root).as_posix()
        except ValueError:
            rel = out_path.as_posix()
        _append(project_dir, target, {
            "role": "system",
            "text": f"Codex 检查完了，意见原文：{rel}",
            "review_file": rel,
            "detail": opinion,
        })
        _finish(state, file=rel)
        prompt = (f"下面是 Codex 对第 {episode} 集的检查意见，请逐条用一两句话说明它建议改什么、"
                  f"你同不同意、为什么；不要直接改文档，等用户决定采纳哪些。\n\n{opinion}")
        chat.send_message(project_dir, target, prompt, runner=claude_runner, background=False,
                          model="claude", limit=MAX_CODEX_MESSAGE)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def start_review(project_dir, episode, runner=None, background=True, root=None,
                 reviews_dir=None, claude_runner=None):
    """开始一次 Codex 检查。返回 (状态, 错误)。同一项目同时只允许一个检查。"""
    if not isinstance(episode, int) or isinstance(episode, bool) or episode <= 0:
        return None, "episode 必须是正整数"
    doc = find_episode_doc(project_dir, episode)
    if not doc:
        return None, f"第 {episode} 集还没有文档，先在“＋ 新增一集”里建一份"
    key = _key(project_dir)
    with _reviews_lock:
        state = _reviews.get(key)
        if state and state.get("running") and not _review_stale(state):
            return None, "已经有一个 Codex 检查在跑，等它结束"
        state = {"running": True, "episode": episode, "started": now(), "file": None, "error": None}
        _reviews[key] = state
    target = f"docs/{doc.name}"
    args = (project_dir, target, episode, state, runner or run_codex, root, reviews_dir, claude_runner)
    if background:
        threading.Thread(target=_codex_worker, args=args, daemon=True).start()
    else:
        _codex_worker(*args)
    return _state_copy(state), None
