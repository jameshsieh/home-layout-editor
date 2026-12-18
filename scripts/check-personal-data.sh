#!/bin/bash
# Push 前個人資料掃描：擋下不該進公開 repo 的內容。
# 用法：bash scripts/check-personal-data.sh
# 個人專屬詞彙（自己的 App 名、帳號等）放在 .personal-denylist.local（一行一詞），
# 該檔已被 .gitignore 排除，不會進 repo。
set -u
cd "$(dirname "$0")/.." || exit 1
FAIL=0

scan() {
  local label="$1" pattern="$2"
  local hits
  hits=$(grep -rn -i -E "$pattern" . \
    --exclude-dir=.git --exclude-dir=.venv --exclude-dir=backups \
    --exclude-dir=__pycache__ --exclude-dir=icons \
    --exclude='.personal-denylist.local' \
    --exclude='check-personal-data.sh' 2>/dev/null)
  if [ -n "$hits" ]; then
    echo "✗ $label"
    echo "$hits" | head -20
    FAIL=1
  else
    echo "✓ $label"
  fi
}

scan "本機路徑（/Users/<name>）" '/Users/[A-Za-z0-9._-]+'
EMAIL_HITS=$(grep -rn -E '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' . \
  --exclude-dir=.git --exclude-dir=.venv --exclude-dir=backups \
  --exclude-dir=__pycache__ --exclude='.personal-denylist.local' \
  --exclude='check-personal-data.sh' 2>/dev/null | grep -v -E '@[0-9]x\.(png|jpg|jpeg)')
if [ -n "$EMAIL_HITS" ]; then echo "✗ Email 位址"; echo "$EMAIL_HITS" | head -20; FAIL=1; else echo "✓ Email 位址"; fi
scan "Apple Team ID 形狀" 'Developer ID Application: [^"]*\([A-Z0-9]{10}\)'
scan "疑似密鑰/權杖" '(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})'
DATA_FILES=$(find . -path ./.git -prune -o -type f \( -name 'backup-*' -o -name '*-raw.plist' -o -name '*.mobileconfig' \) -print 2>/dev/null)
if [ -n "$DATA_FILES" ]; then echo "✗ 備份/版面資料檔"; echo "$DATA_FILES"; FAIL=1; else echo "✓ 備份/版面資料檔"; fi

if [ -f .personal-denylist.local ]; then
  while IFS= read -r term; do
    [ -z "$term" ] && continue
    case "$term" in \#*) continue;; esac
    scan "個人詞彙：$term" "$term"
  done < .personal-denylist.local
else
  echo "（未找到 .personal-denylist.local，略過個人詞彙掃描）"
fi

if [ "$FAIL" -ne 0 ]; then
  echo "掃描未通過：先處理上方項目再 push。"
  exit 1
fi
echo "掃描通過。"
