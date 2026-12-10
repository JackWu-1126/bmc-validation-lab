#!/usr/bin/env bash
# 專案的驗證入口。只有最後印出 PASS 才算通過。
# 平行的 worktree 會同時跑這支腳本：建置輸出請放在專案內或用 mktemp，不要用固定的共用路徑。
set -u
cd "$(dirname "$0")/.."

# 每項一行，格式：名稱|指令。例如 "unit tests|npm test"
CHECKS=(
)

if [ "${#CHECKS[@]}" -eq 0 ]; then
  echo "FAIL: no checks configured, edit CHECKS in scripts/verify.sh"
  exit 1
fi

for check in "${CHECKS[@]}"; do
  name="${check%%|*}"
  command="${check#*|}"
  echo "== $name"
  if ! bash -c "$command"; then
    echo "FAIL: $name"
    exit 1
  fi
done

echo "PASS"
