#!/bin/bash
# 双击"停止 Studio.app"时运行：关掉后台的 Studio 服务。
PIDS=$(lsof -t -nP -iTCP:8777 -sTCP:LISTEN 2>/dev/null)
if [ -n "$PIDS" ]; then
  kill $PIDS
  osascript -e 'display notification "Studio 已停止" with title "Studio"'
else
  osascript -e 'display notification "Studio 本来就没在运行" with title "Studio"'
fi
