#!/bin/bash
# 双击 Studio.app 时运行：Studio 没在跑就在后台启动它，然后用浏览器打开。
# 从"访达"启动的 App 拿不到终端里的 PATH，所以这里把 python3、ffmpeg、claude 所在的目录写全。
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/3.13/bin:/usr/bin:/bin:$PATH"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
URL="http://localhost:8777"
LOG="$ROOT/logs/studio-server.log"

running() { curl -s -o /dev/null --max-time 2 "$URL/api/projects"; }

if ! running; then
  mkdir -p "$ROOT/logs"
  cd "$ROOT" || exit 1
  nohup python3 studio/server.py >> "$LOG" 2>&1 &
  for _ in $(seq 1 20); do
    running && break
    sleep 0.5
  done
fi

if running; then
  open "$URL"
else
  osascript -e 'display alert "Studio 没能启动" message "请把 logs/studio-server.log 发给 Claude 看看。"'
  exit 1
fi
