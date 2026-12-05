#!/usr/bin/env python3
"""ElevenLabs：用文字描述设计声音（不克隆任何真人录音），再用设计好的声音念台词。只用标准库。

用法（项目根目录运行）：
  python3 tools/elevenlabs.py design --name 主角 --desc "..." --sample "至少 100 字的样本台词" --outdir 目录
      → 生成 3 个候选音色，存成 A/B/C 试听文件，并保存到账号的声音库，打印 voice_id
  python3 tools/elevenlabs.py tts --voice <voice_id> --text "..." --out 文件.mp3 [--model eleven_v4]
Key 从 .env 的 ELEVENLABS_API_KEY 读取。
"""
import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ark import ROOT, SSL_CTX, log  # noqa: E402  复用 .env 读取路径、证书和用量日志

API = "https://api.elevenlabs.io/v1"


def key():
    if os.environ.get("ELEVENLABS_API_KEY"):  # 环境变量优先
        return os.environ["ELEVENLABS_API_KEY"]
    path = ROOT / ".env"
    for line in (path.read_text(encoding="utf-8").splitlines() if path.is_file() else []):
        if line.startswith("ELEVENLABS_API_KEY="):
            v = line.split("=", 1)[1].strip()
            if v:
                return v
    sys.exit("还没有 ElevenLabs Key：请设置环境变量 ELEVENLABS_API_KEY，或在 .env 里填好")


def call(path, body, raw=False):
    req = urllib.request.Request(API + path, method="POST", data=json.dumps(body).encode("utf-8"),
                                 headers={"xi-api-key": key(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180, context=SSL_CTX) as r:
            data = r.read()
            return data if raw else json.loads(data)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ElevenLabs 返回错误 {e.code}：{e.read().decode('utf-8', 'replace')[:600]}") from None


def cmd_design(a):
    res = call("/text-to-voice/design", {"voice_description": a.desc, "text": a.sample, "model_id": "eleven_ttv_v3"})
    out = Path(a.outdir)
    out.mkdir(parents=True, exist_ok=True)
    for label, p in zip("ABC", res.get("previews", [])):
        f = out / f"{a.name}-{label}-样本.mp3"
        f.write_bytes(base64.b64decode(p["audio_base_64"]))
        voice = call("/text-to-voice", {"voice_name": f"{a.name}-{label}", "voice_description": a.desc,
                                        "generated_voice_id": p["generated_voice_id"]})
        print(f"{label}: voice_id={voice['voice_id']}  试听：{f}")
        log({"type": "voice_design", "provider": "elevenlabs", "name": f"{a.name}-{label}",
             "voice_id": voice["voice_id"], "out": str(f)})


def cmd_tts(a):
    audio = call(f"/text-to-speech/{a.voice}?output_format=mp3_44100_128",
                 {"text": a.text, "model_id": a.model}, raw=True)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(audio)
    print(f"已保存：{out}")
    log({"type": "tts", "provider": "elevenlabs", "model": a.model, "voice_id": a.voice, "out": str(out),
         "chars": len(a.text), "text": a.text})


def main():
    ap = argparse.ArgumentParser(description="ElevenLabs 声音设计 / 文字转语音")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("design")
    d.add_argument("--name", required=True)
    d.add_argument("--desc", required=True)
    d.add_argument("--sample", required=True, help="100–1000 字符的样本台词")
    d.add_argument("--outdir", required=True)
    t = sub.add_parser("tts")
    t.add_argument("--voice", required=True)
    t.add_argument("--text", required=True)
    t.add_argument("--out", required=True)
    t.add_argument("--model", default="eleven_v4")
    a = ap.parse_args()
    {"design": cmd_design, "tts": cmd_tts}[a.cmd](a)


if __name__ == "__main__":
    main()
