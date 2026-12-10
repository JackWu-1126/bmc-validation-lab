#!/usr/bin/env bash
# 專案的驗證入口。只有最後印出 PASS 才算通過。
# 平行的 worktree 會同時跑這支腳本：建置輸出請放在專案內或用 mktemp，不要用固定的共用路徑。
# Git Bash 和 WSL 都能跑：Git Bash 的 python3 是 Microsoft Store 的空殼，所以經 wsl.exe 執行。
set -u
cd "$(dirname "$0")/.."

# 用 uname 判斷，不用「有沒有 wsl.exe」：WSL 裡也有 wsl.exe。
run_python() {
  case "$(uname -s)" in
    MINGW*|MSYS*)
      MSYS_NO_PATHCONV=1 wsl.exe --cd "$(cygpath -w "$PWD")" -e python3 -B "$@" ;;
    *)
      python3 -B "$@" ;;
  esac
}

# 單元測試：全部通過，而且至少跑了 1 個（0 個測試也算失敗）
run_unittest() {
  local log status n
  log="$(mktemp)" || return 1
  run_python -m unittest discover -s tests -t . -v >"$log" 2>&1
  status=$?
  cat "$log"
  n="$(tr -d '\r' <"$log" | sed -n 's/^Ran \([0-9][0-9]*\) tests\{0,1\} in .*/\1/p' | tail -n 1)"
  rm -f "$log"
  if [ "$status" -ne 0 ]; then
    return 1
  fi
  if [ -z "$n" ] || [ "$n" -eq 0 ]; then
    echo "no tests were run"
    return 1
  fi
  return 0
}

# 每項一行，格式：名稱|函式或指令。
CHECKS=(
  "unit tests|run_unittest"
)

if [ "${#CHECKS[@]}" -eq 0 ]; then
  echo "FAIL: no checks configured, edit CHECKS in scripts/verify.sh"
  exit 1
fi

for check in "${CHECKS[@]}"; do
  name="${check%%|*}"
  command="${check#*|}"
  echo "== $name"
  if ! $command; then
    echo "FAIL: $name"
    exit 1
  fi
done

echo "PASS"
