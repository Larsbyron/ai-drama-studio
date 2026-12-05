#!/usr/bin/env python3
"""火山方舟调用脚本：Seedream 生图、Seedance 生视频。只用 Python 标准库。

用法（在项目根目录运行）：
  python3 tools/ark.py models
  python3 tools/ark.py image --prompt "..." --out projects/example/assets/characters/主角/test.png
  python3 tools/ark.py video --prompt "..." --out projects/example/segments/01/take1.mp4 \
      [--ref 图.png ...] [--first 首帧.png] [--last 尾帧.png] [--audio 音色.mp3] \
      [--resolution 480p] [--ratio 9:16] [--duration 5] [--no-audio] [--draft]

API Key 从项目根目录的 .env 读取（ARK_API_KEY），不会打印出来。
每次调用都会记一行到 logs/ark_usage.jsonl，包括用量和估算花费。
"""
import argparse
import base64
import json
import os
import mimetypes
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_IMAGE_MODEL = "doubao-seedream-5-5-261028"
DEFAULT_VIDEO_MODEL = "doubao-seedance-2-5-flash-261115"  # 2026-11-15 开放；只有 480p/720p
FALLBACK_VIDEO_MODEL = "doubao-seedance-2-5-260628"
# 官方价格（2026-11）：Seedance 2.5 输入不含视频，480p/720p 70 元/百万 token，1080p 77 元；Seedream 5.5 输出 0.13/0.23 元每张
VIDEO_PRICE_PER_M = {"480p": 70.0, "720p": 70.0, "1080p": 77.0}
POLL_SECONDS = 10
MAX_REF_BYTES = 1_500_000  # 参考图超过 1.5 MB 就先压缩再上传
# python.org 版 Python 不带根证书，改用 macOS 自带的证书包（仍然完整校验证书）
MAC_CA = Path("/etc/ssl/cert.pem")
SSL_CTX = ssl.create_default_context(cafile=str(MAC_CA)) if MAC_CA.is_file() else ssl.create_default_context()
POLL_TIMEOUT = 45 * 60


def load_env():
    """读密钥：先看 .env，再用同名环境变量覆盖（环境变量优先）。"""
    env = {}
    path = ROOT / ".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if v})
    if not env.get("ARK_API_KEY"):
        sys.exit("还没有 API Key：请设置环境变量 ARK_API_KEY，或在项目根目录的 .env 里填好 ARK_API_KEY=你的Key")
    return env


def call(env, method, path, body=None):
    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Authorization": f"Bearer {env['ARK_API_KEY']}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=600, context=SSL_CTX) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"接口返回错误 {e.code}：{detail[:800]}") from None


def to_data_uri(path, allow_shrink=True):
    p = Path(path)
    if not p.is_file():
        sys.exit(f"找不到文件：{path}")
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    data = p.read_bytes()
    # 视频的人脸参考图必须是模型原始产物，压缩会让平台不再信任（会被判成真人），所以视频参考一律不压缩
    if allow_shrink and mime.startswith("image/") and len(data) > MAX_REF_BYTES:
        data, mime = shrink_image(p), "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def shrink_image(p):
    """参考图太大时（上传到北京容易超时），用 macOS 自带的 sips 转成长边 1600 像素的 JPEG。"""
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "ref.jpg"
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85", "-Z", "1600", str(p),
                        "--out", str(out)], check=True, capture_output=True)
        return out.read_bytes()


def download(url, out):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=300, context=SSL_CTX) as resp:
        out.write_bytes(resp.read())
    return out


def log(entry):
    path = ROOT / "logs" / "ark_usage.jsonl"
    path.parent.mkdir(exist_ok=True)
    entry = {"time": datetime.now().isoformat(timespec="seconds"), **entry}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def cmd_models(env, _args):
    data = call(env, "GET", "/models")
    for m in data.get("data", []):
        mid = m.get("id", "")
        if any(k in mid for k in ("seedream", "seedance")):
            print(mid)


def cmd_image(env, args):
    model = args.model or env.get("ARK_IMAGE_MODEL") or DEFAULT_IMAGE_MODEL
    body = {"model": model, "prompt": args.prompt, "size": args.size,
            "response_format": "url", "watermark": False}
    if args.ref:
        refs = [to_data_uri(r) for r in args.ref]
        body["image"] = refs if len(refs) > 1 else refs[0]
    t0 = time.time()
    data = call(env, "POST", "/images/generations", body)
    item = data["data"][0]
    out = download(item["url"], args.out)
    # 同时记下平台原始链接（24 小时有效）：视频参考图优先用这个链接，平台才认得是"本账号原始产物"
    Path(str(out) + ".url").write_text(item["url"], encoding="utf-8")
    secs = round(time.time() - t0, 1)
    print(f"已保存：{out}（{item.get('size')}，用时 {secs} 秒）")
    log({"type": "image", "model": data.get("model", model), "out": str(out), "seconds": secs,
         "size": item.get("size"), "refs": len(args.ref or []), "prompt": args.prompt})


def ref_url(path):
    """视频参考图：如果有 24 小时内的平台原始链接就用链接，否则原样上传文件。"""
    side = Path(str(path) + ".url")
    if side.is_file() and time.time() - side.stat().st_mtime < 23 * 3600:
        return side.read_text(encoding="utf-8").strip()
    return to_data_uri(path, allow_shrink=False)


def build_video_body(args, model):
    if args.from_draft:  # 用样片任务升级成正式版：沿用样片的动作和构图
        content = [{"type": "draft_task", "draft_task": {"id": args.from_draft}}]
        if args.prompt:
            content.insert(0, {"type": "text", "text": args.prompt})
        # 升级时不能再设 generate_audio（平台规定：声音跟样片走）
        return {"model": model, "content": content, "resolution": args.resolution,
                "watermark": False, "return_last_frame": args.last_frame}
    content = [{"type": "text", "text": args.prompt}]
    for r in args.ref or []:
        content.append({"type": "image_url", "image_url": {"url": ref_url(r)}, "role": "reference_image"})
    for role, path in (("first_frame", args.first), ("last_frame", args.last)):
        if path:
            content.append({"type": "image_url", "image_url": {"url": ref_url(path)}, "role": role})
    for a in args.audio or []:
        content.append({"type": "audio_url", "audio_url": {"url": to_data_uri(a)}, "role": "reference_audio"})
    ratio = "adaptive" if args.first else args.ratio
    return {"model": model, "content": content, "resolution": args.resolution, "ratio": ratio,
            "duration": args.duration, "generate_audio": not args.no_audio, "watermark": False,
            "draft": args.draft, "return_last_frame": args.last_frame}


def create_task(env, args):
    preferred = args.model or env.get("ARK_VIDEO_MODEL") or DEFAULT_VIDEO_MODEL
    candidates = [preferred] if (args.model or env.get("ARK_VIDEO_MODEL")) else [preferred, FALLBACK_VIDEO_MODEL]
    last_err = None
    for model in candidates:
        try:
            return model, call(env, "POST", "/contents/generations/tasks", build_video_body(args, model))
        except RuntimeError as e:
            last_err = e
            print(f"模型 {model} 不可用：{e}")
    raise last_err


def cmd_video(env, args):
    t0 = time.time()
    model, task = create_task(env, args)
    task_id = task["id"]
    # 记下任务编号：样片要靠它升级成正式版（样片编号有效期有限）
    Path(str(args.out) + ".task").parent.mkdir(parents=True, exist_ok=True)
    Path(str(args.out) + ".task").write_text(json.dumps(
        {"task": task_id, "model": model, "draft": bool(args.draft), "from_draft": args.from_draft,
         "resolution": args.resolution, "created": time.strftime("%Y-%m-%dT%H:%M:%S")}, ensure_ascii=False), encoding="utf-8")
    print(f"已提交：{task_id}（模型 {model}），开始等待……")
    while True:
        info = call(env, "GET", f"/contents/generations/tasks/{task_id}")
        status = info.get("status")
        if status in ("succeeded", "failed", "expired", "cancelled"):
            break
        if time.time() - t0 > POLL_TIMEOUT:
            sys.exit(f"等了 {POLL_TIMEOUT // 60} 分钟还没好，任务 {task_id} 仍是 {status}")
        print(f"  {int(time.time() - t0)} 秒：{status}")
        time.sleep(POLL_SECONDS)
    secs = round(time.time() - t0, 1)
    usage = info.get("usage") or {}
    tokens = usage.get("completion_tokens") or usage.get("total_tokens") or 0
    cost = round(tokens / 1e6 * VIDEO_PRICE_PER_M.get(args.resolution, 70.0), 2)
    entry = {"type": "video", "model": info.get("model", model), "task": task_id, "status": status,
             "seconds": secs, "resolution": args.resolution, "duration": info.get("duration", args.duration),
             "tokens": tokens, "est_cost_cny": cost, "prompt": args.prompt or "",
             "draft": bool(args.draft), "from_draft": args.from_draft}
    if status != "succeeded":
        log(entry)
        sys.exit(f"生成失败：{status} {json.dumps(info.get('error'), ensure_ascii=False)}")
    out = download(info["content"]["video_url"], args.out)
    lf = (info.get("content") or {}).get("last_frame_url")
    if lf:  # 官方尾帧：Seedance 产物，平台信任，可接着当参考图（记下原始链接）
        lf_path = Path(str(out).rsplit(".", 1)[0] + "-尾帧.jpg")
        download(lf, lf_path)
        Path(str(lf_path) + ".url").write_text(lf, encoding="utf-8")
        print(f"尾帧：{lf_path}")
    entry["out"] = str(out)
    log(entry)
    print(f"已保存：{out}\n用时 {secs} 秒，用量 {tokens} token，按标准价估算约 {cost} 元（flash 实际可能更便宜，以账单为准）")


def main():
    ap = argparse.ArgumentParser(description="火山方舟：Seedream 生图 / Seedance 生视频")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="列出账号可用的 Seedream / Seedance 模型")
    im = sub.add_parser("image", help="生成一张图")
    im.add_argument("--prompt", required=True)
    im.add_argument("--out", required=True)
    im.add_argument("--size", default="2K")
    im.add_argument("--ref", nargs="*", help="参考图（最多 10 张）")
    im.add_argument("--model")
    vd = sub.add_parser("video", help="生成一段视频")
    vd.add_argument("--prompt", help="提示词（用 --from-draft 升级时可以不写）")
    vd.add_argument("--out", required=True)
    vd.add_argument("--ref", nargs="*", help="参考图（人物、场景）")
    vd.add_argument("--first", help="首帧图")
    vd.add_argument("--last", help="尾帧图")
    vd.add_argument("--audio", nargs="*", help="参考音频（mp3 / wav，可多段，最多 10 段）")
    vd.add_argument("--resolution", default="480p", choices=["480p", "720p", "1080p"])
    vd.add_argument("--ratio", default="9:16")
    vd.add_argument("--duration", type=int, default=5)
    vd.add_argument("--no-audio", action="store_true", help="不生成声音")
    vd.add_argument("--draft", action="store_true", help="样片模式（仅 480p）；任务编号存在 <out>.task")
    vd.add_argument("--from-draft", help="用样片任务编号升级成正式版（配 --resolution）")
    vd.add_argument("--last-frame", action="store_true", help="同时返回官方尾帧（可接力当参考图）")
    vd.add_argument("--model")
    args = ap.parse_args()
    if args.cmd == "video" and not args.prompt and not args.from_draft:
        ap.error("video 需要 --prompt（或用 --from-draft 升级样片）")
    env = load_env()
    {"models": cmd_models, "image": cmd_image, "video": cmd_video}[args.cmd](env, args)


if __name__ == "__main__":
    main()
