#!/bin/bash
# 主畫面編輯器 App 一鍵簽署＋公證＋安裝
# 用法：雙擊此檔。需要：Developer ID Application 憑證、notarytool keychain profile（預設名稱 notary-profile，可用 NOTARY_PROFILE 環境變數覆寫）
set -e
cd "$(dirname "$0")"
APP="主畫面編輯器.app"
IDENTITY="$(security find-identity -v -p codesigning | grep 'Developer ID Application' | head -1 | sed 's/.*"\(.*\)".*/\1/')"
PROFILE="${NOTARY_PROFILE:-notary-profile}"  # notarytool keychain profile 名稱，可用環境變數覆寫

echo "=== 1/5 組裝 App ==="
bash build-app.command

echo "=== 2/5 簽署（Developer ID＋hardened runtime）==="
codesign --force --deep --options runtime --timestamp --sign "$IDENTITY" "$APP"
codesign --verify --strict --verbose=2 "$APP"

echo "=== 3/5 打包送公證（約需幾分鐘，請稍候）==="
rm -f 主畫面編輯器-notarize.zip
ditto -c -k --keepParent "$APP" 主畫面編輯器-notarize.zip
xcrun notarytool submit 主畫面編輯器-notarize.zip --keychain-profile "$PROFILE" --wait

echo "=== 4/5 釘公證票據 ==="
xcrun stapler staple "$APP"
spctl -a -t exec -vv "$APP" || true

echo "=== 5/5 安裝到「應用程式」==="
rm -rf "/Applications/$APP"
cp -R "$APP" /Applications/
rm -f 主畫面編輯器-notarize.zip

echo ""
echo "完成！「主畫面編輯器」已簽署、公證並安裝到「應用程式」。"
echo "把它的圖示拖到 Dock，以後點一下就開。"
read -p "按 Enter 結束"
