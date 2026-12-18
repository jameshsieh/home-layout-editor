#!/bin/bash
# iPhone 主畫面編輯器啟動器
# 在本資料夾建立 .venv 並安裝 pymobiledevice3，啟動編輯器，
# 等 server 真的就緒後才打開瀏覽器。
cd "$(dirname "$0")"

pause_exit() {
  echo "$1"
  read -p "按 Enter 結束"
  exit 1
}

if ! command -v python3 >/dev/null 2>&1; then
  echo "找不到 python3，正在請求安裝 Xcode Command Line Tools…"
  xcode-select --install
  pause_exit "安裝完成後，請重新雙擊 run.command。"
fi

if [ ! -x .venv/bin/python ]; then
  echo "第一次啟動：建立虛擬環境 .venv…"
  python3 -m venv .venv || pause_exit "建立虛擬環境失敗，請把這段訊息貼給助理。"
fi

if ! .venv/bin/python -c "import pymobiledevice3" >/dev/null 2>&1; then
  echo "安裝 pymobiledevice3（讀寫 iPhone 版面的工具）…"
  .venv/bin/python -m pip install --upgrade pip >/dev/null 2>&1
  .venv/bin/python -m pip install pymobiledevice3 \
    || pause_exit "安裝失敗，請把這段訊息貼給助理。"
fi

.venv/bin/python server.py &
SERVER_PID=$!
trap 'kill $SERVER_PID 2>/dev/null' EXIT INT TERM

echo "編輯器啟動中…"
for i in $(seq 1 30); do
  if .venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=1)" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

echo "編輯器已啟動：http://127.0.0.1:8765"
echo "把 iPhone 用 USB 線接上 Mac、解鎖，並點「信任這台電腦」，然後在瀏覽器按「重新讀取手機」。"
echo "用完後在此視窗按 Ctrl+C 結束。"
open "http://127.0.0.1:8765" 2>/dev/null
wait $SERVER_PID
