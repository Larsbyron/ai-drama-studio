"""本机合成（改完剪辑单随时重来，不花钱）。

- 真正干活的是 `studio/render_episode.py`，必须用项目自带的 `.venv/bin/python` 跑
  （里面有 Pillow；Studio 服务器是系统 python3，没有 Pillow，所以不能在服务器进程里 import compose）。
- 输出 `projects/<p>/cuts/第N集-v<K>.mp4`，K 自动递增，**不覆盖旧版本**；同时写一份
  `cuts/第N集-v<K>.json`（当时用的剪辑单副本）。
- 同一项目同时只允许一个合成任务；超时 15 分钟。
"""
import json
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path

import edits

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve().with_name("render_episode.py")
RENDER_TIMEOUT = 15 * 60
STALE_SECONDS = RENDER_TIMEOUT + 120
CUT_RE = re.compile(r"^第(\d+)集-v(\d+)\.mp4$")

_render = {}
_render_lock = threading.Lock()


def now():
    return datetime.now().isoformat(timespec="seconds")


def venv_python():
    return ROOT / ".venv" / "bin" / "python"


def venv_ready():
    return venv_python().is_file()


def _key(project_dir):
    return str(Path(project_dir).resolve())


def _stale(state):
    try:
        seen = datetime.fromisoformat(state.get("started") or "")
        return (datetime.now() - seen).total_seconds() > STALE_SECONDS
    except (TypeError, ValueError):
        return True


def _copy(state):
    return {
        "running": bool(state.get("running")),
        "episode": state.get("episode"),
        "error": state.get("error"),
        "output": state.get("output"),
    }


def render_status(project_dir):
    """当前合成进度：{running, episode, error, output}。output 是最后一次成功的成片。"""
    with _render_lock:
        state = _render.get(_key(project_dir))
        if not state:
            return {"running": False, "episode": None, "error": None, "output": None}
        if state.get("running") and _stale(state):
            state["running"] = False
            state["error"] = state.get("error") or "合成很久没有结果（服务器可能重启过），已停止"
        return _copy(state)


def next_cut_path(project_dir, episode):
    """下一个成片文件名：cuts/第N集-v<K>.mp4，K 取现有最大 + 1（不覆盖旧版本）。"""
    folder = Path(project_dir) / "cuts"
    top = 0
    if folder.is_dir():
        for path in folder.iterdir():
            m = CUT_RE.match(path.name)
            if m and int(m.group(1)) == episode:
                top = max(top, int(m.group(2)))
    return folder / f"第{episode}集-v{top + 1}.mp4"


def render_command(project_dir, episode, out_path, tmp_dir, python=None):
    """给测试看的命令：`.venv/bin/python studio/render_episode.py 项目 集数 输出 临时目录`。"""
    return [str(python or venv_python()), str(SCRIPT), str(project_dir), str(episode),
            str(out_path), str(tmp_dir)]


def run_render_command(cmd):
    """真正跑合成脚本。返回 (成功?, 最后一小段输出)。测试时会被替换。"""
    try:
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=RENDER_TIMEOUT)
    except FileNotFoundError:
        return False, "找不到 .venv 里的 python，没法合成"
    except subprocess.TimeoutExpired:
        return False, "合成超过 15 分钟，已停止"
    tail = ((res.stdout or "").strip().splitlines() or [""])[-1]
    if res.returncode != 0:
        return False, ((res.stderr or "") or (res.stdout or ""))[-600:]
    return True, tail


def render_once(project_dir, episode, runner=None, python=None):
    """按剪辑单合成一次。返回 (成片相对路径, 错误)。runner 只在测试里替换。"""
    data, err = edits.read_edit(project_dir, episode)
    if err:
        return None, err
    if not data:
        return None, f"第 {episode} 集还没有剪辑单，先做一次一键成片或保存剪辑单"
    out_path = next_cut_path(project_dir, episode)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"studio-render-第{episode}集-"))
    cmd = render_command(project_dir, episode, out_path, tmp_dir, python=python)
    try:
        ok, info = (runner or run_render_command)(cmd)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if not ok:
        return None, f"合成失败：{info}"
    # 剪辑单副本（render_episode.py 也会写；这里兜底，测试里用假 runner 时也能留下记录）
    copy = out_path.with_suffix(".json")
    if not copy.is_file():
        copy.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        rel = out_path.relative_to(Path(project_dir)).as_posix()
    except ValueError:
        rel = out_path.as_posix()
    return rel, None


def _worker(project_dir, episode, state, runner):
    output, err = render_once(project_dir, episode, runner=runner)
    with _render_lock:
        state["running"] = False
        if err:
            state["error"] = err
        else:
            state["output"] = output


def start_render(project_dir, episode, runner=None, background=True):
    """开始一次合成。返回 (进度, 错误)。同一项目同时只允许一个。"""
    if isinstance(episode, bool) or not isinstance(episode, int) or episode <= 0:
        return None, "episode 必须是正整数"
    if not venv_ready():
        return None, ("这台电脑还没有 .venv（合成要用里面的 Pillow）。"
                      "在项目根目录运行：python3 -m venv .venv && .venv/bin/pip install pillow faster-whisper")
    data, err = edits.read_edit(project_dir, episode)
    if err:
        return None, err
    if not data:
        return None, f"第 {episode} 集还没有剪辑单，先做一次一键成片或保存剪辑单"
    key = _key(project_dir)
    with _render_lock:
        state = _render.get(key)
        if state and state.get("running") and not _stale(state):
            return None, "已有合成任务在进行，等它结束"
        state = {"running": True, "episode": episode, "error": None, "output": None, "started": now()}
        _render[key] = state
    args = (project_dir, episode, state, runner or run_render_command)
    if background:
        threading.Thread(target=_worker, args=args, daemon=True).start()
    else:
        _worker(*args)
    return _copy(state), None

