# iPhone 主畫面編輯器（home-layout-editor）

在 Mac 上整理 iPhone 主畫面版面的本機工具：讀取目前版面、拖曳/點選調整 App 與資料夾位置、預覽差異後寫回手機。寫入走 SpringBoard 的 icon state 服務（經 pymobiledevice3，USB 連線）。

## 快速開始

1. 把本資料夾放在 `~/Developer/home-layout-editor`
2. iPhone 用傳輸線接 Mac 並解鎖（第一次按「信任這台電腦」）
3. 雙擊 `run.command`（第一次會自動建立 .venv 並安裝 pymobiledevice3）。想要 Dock 圖示的話，先在終端機跑一次 `chmod +x run.command build-app.command 簽署安裝主畫面編輯器.command && bash build-app.command`，把產生的「主畫面編輯器.app」拖到「應用程式」或 Dock
4. 瀏覽器打開 http://127.0.0.1:8765，按「重新讀取」

詳細操作與版面規則見 [使用說明.md](使用說明.md)。

## 重要提醒

- 每次套用前先按「立即備份」；套用後逐頁確認，有問題用備份還原
- 寫入會重設 iOS 的隱藏頁狀態與專注模式選頁：若有專注模式專用頁，套用後需重新隱藏並重新指定專注選頁（見使用說明）
- 本工具使用非官方的 icon state 寫入通道，目前 iOS 版本可用，未來 iOS 更新可能失效
- 每頁 20 格上限是為了露出桌布最下排的設計；不需要此設計的人請注意最下排會留空

## 檔案

- `server.py` / `layout_core.py` / `editor.html` — 編輯器本體（v2.6.21）
- `run.command` — 終端機啟動器（自動安裝相依套件）
- `app-src/` + `build-app.command` — Dock 啟動器 App 的原始檔與組裝腳本（跑一次 build-app.command 產生「主畫面編輯器.app」）
- `簽署安裝主畫面編輯器.command` — Developer ID 簽署＋公證＋安裝到「應用程式」（需自備憑證與 notarytool profile）
- `使用說明.md` — 操作與版面規則

## 開發追蹤

功能修改與問題用 GitHub Issues 追蹤；改程式前先開 issue 說明要改什麼，改完附測試結果再合併。

## 授權與免責

本專案以 MIT 授權釋出（見 LICENSE）。相依套件 pymobiledevice3 為 GPL-3.0 授權，由使用者自行以 pip 安裝，未打包於本 repo。

本工具為個人工具，透過 iOS 的 icon state 服務寫入主畫面版面（非 Apple 官方功能）。使用前請先備份版面（編輯器內建備份與還原）；作者不保證未來 iOS 版本仍可運作，也不提供使用支援保證。版面寫入的風險由使用者自行承擔。
