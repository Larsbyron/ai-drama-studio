#!/usr/bin/env python3
"""豆包语音合成 2.0（seed-tts-2.0）：中文、方言配音。只用标准库。

用法（项目根目录运行）：
  python3 tools/doubao_tts.py --speaker zh_male_m191_uranus_bigtts --dialect sichuan \
      --emotion "憨厚、慢悠悠、带点好笑" --text "鬼晓得。" --out 文件.mp3
认证用 .env 里的 DOUBAO_APP_ID 和 DOUBAO_ACCESS_TOKEN，不会打印出来。
"""
import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ark import ROOT, SSL_CTX, log  # noqa: E402

URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"


def creds():
    env = {}
    path = ROOT / ".env"
    for line in (path.read_text(encoding="utf-8").splitlines() if path.is_file() else []):
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if v})  # 环境变量优先
    if not env.get("DOUBAO_APP_ID") or not env.get("DOUBAO_ACCESS_TOKEN"):
        sys.exit("请设置环境变量（或在 .env 里填好）DOUBAO_APP_ID 和 DOUBAO_ACCESS_TOKEN")
    return env["DOUBAO_APP_ID"], env["DOUBAO_ACCESS_TOKEN"]


def synth(text, speaker, out, dialect=None, emotion=None, speech_rate=0):
    app_id, token = creds()
    additions = {}
    if dialect:
        additions["explicit_dialect"] = dialect
    if emotion:
        additions["context_texts"] = [emotion]
    body = {"req_params": {"text": text, "speaker": speaker,
                           "audio_params": {"format": "mp3", "sample_rate": 24000, "speech_rate": speech_rate},
                           "additions": json.dumps(additions, ensure_ascii=False)}}
    req = urllib.request.Request(URL, method="POST", data=json.dumps(body).encode("utf-8"), headers={
        "X-Api-App-Id": app_id, "X-Api-Access-Key": token, "X-Api-Resource-Id": "seed-tts-2.0",
        "X-Api-Request-Id": str(uuid.uuid4()), "Content-Type": "application/json",
        "X-Control-Require-Usage-Tokens-Return": "*"})
    audio, usage = bytearray(), None
    try:
        with urllib.request.urlopen(req, timeout=120, context=SSL_CTX) as resp:
            for raw in resp:  # 流式返回：每行一个 JSON
                raw = raw.strip()
                if not raw:
                    continue
                msg = json.loads(raw)
                code = msg.get("code", 0)
                if msg.get("data"):
                    audio += base64.b64decode(msg["data"])
                if msg.get("usage"):
                    usage = msg["usage"]
                if code not in (0, 20000000):
                    raise RuntimeError(f"豆包语音返回错误 {code}：{msg.get('message')}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"豆包语音返回错误 {e.code}：{e.read().decode('utf-8', 'replace')[:400]}") from None
    if not audio:
        raise RuntimeError("没有收到音频数据")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(bytes(audio))
    log({"type": "tts", "provider": "doubao", "model": "seed-tts-2.0", "speaker": speaker, "dialect": dialect,
         "emotion": emotion, "chars": len(text), "usage": usage, "out": str(out), "text": text})
    print(f"已保存：{out}（计费字数 {usage}）")


def main():
    ap = argparse.ArgumentParser(description="豆包语音合成 2.0")
    ap.add_argument("--text", required=True)
    ap.add_argument("--speaker", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dialect", help="方言，例如 sichuan")
    ap.add_argument("--emotion", help="语气指令，例如 温和、疲惫、轻声")
    ap.add_argument("--rate", type=int, default=0, help="语速 -50 到 100")
    a = ap.parse_args()
    synth(a.text, a.speaker, a.out, a.dialect, a.emotion, a.rate)


if __name__ == "__main__":
    main()
