#!/usr/bin/env bash
# 在暫存副本裡逐項破壞程式碼，確認 verify.sh 抓得到。不會動到工作目錄。
#
# mutations.txt 每行：名稱|檔案|sed 指令，可以在行尾加「  ## expect: <正規表示式>」。
#   有 expect 時，verify.sh 的輸出要符合它才算抓到，否則判 WRONG REASON。
#   用來確認是被預期的檢查抓到，例如單元測試，而不是 lint 因為多了未使用的變數先失敗。
# 「#keep: <目錄名稱>」：項目之間保留副本裡這個名稱的未追蹤目錄（預設 node_modules），
#   verify.sh 只要在第一次安裝套件，之後重複使用。破壞套件清單（package.json、lock 檔等）的項目會先清掉再跑。
#
# 最後一行：
#   PASS       全部抓到。
#   FAIL       有項目 MISSED／NOT APPLIED／WRONG REASON，或沒改過的副本就不通過。
#   ENV ERROR  環境問題（記憶體、磁碟、行程被砍）：不算任何一項的結果，排除原因後重跑。
set -u
cd "$(dirname "$0")/.."

MUTATIONS="scripts/mutations.txt"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "FAIL: not a git repository"
  exit 1
fi

# 清單含 \r（CRLF）時 sed 和 expect 都會對不上。用 tr 判斷：Git Bash 的 grep $'\r' 會全部命中。
if [ -n "$(tr '\r' '\001' <"$MUTATIONS" | awk '/\001/ { print NR; exit }')" ]; then
  echo "ENV ERROR: $MUTATIONS contains carriage returns (CRLF); convert it to LF and run again"
  exit 2
fi

# 副本不含被忽略的 .venv、node_modules，verify.sh 可以用這個路徑找到主專案的環境
VERIFY_SOURCE_ROOT="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
export VERIFY_SOURCE_ROOT

# ------------------------------------------------------------ 讀清單
NAMES=(); FILES=(); EXPRS=(); EXPECTS=(); KEEP=()
while IFS='|' read -r name file expr <&3; do
  case "$name" in
    "#keep: "*) KEEP+=("${name#\#keep: }"); continue ;;
    ''|\#*) continue ;;
  esac
  expect=""
  case "$expr" in
    *"  ## expect: "*) expect="${expr##*  ## expect: }"; expr="${expr%%  ## expect: *}" ;;
  esac
  NAMES+=("$name"); FILES+=("$file"); EXPRS+=("$expr"); EXPECTS+=("$expect")
done 3<"$MUTATIONS"
[ "${#KEEP[@]}" -eq 0 ] && KEEP=(node_modules)
TOTAL=${#NAMES[@]}
if [ "$TOTAL" -eq 0 ]; then
  echo "FAIL: no mutations listed in $MUTATIONS"
  exit 1
fi
DUPES="$(printf '%s\n' "${NAMES[@]}" | LC_ALL=C sort | uniq -d)"
if [ -n "$DUPES" ]; then
  echo "FAIL: duplicate mutation name(s) in $MUTATIONS:"
  printf '  %s\n' "$DUPES"
  exit 1
fi

# ------------------------------------------------------------ 暫存
WORK="$(mktemp -d)" || { echo "ENV ERROR: mktemp -d failed"; exit 2; }
if [ -z "$WORK" ] || [ ! -d "$WORK" ]; then
  echo "ENV ERROR: mktemp -d did not give a directory"
  exit 2
fi
trap 'rm -rf -- "$WORK"' EXIT

ENV_PATTERN='MemoryError|JavaScript heap out of memory|ENOMEM|out of memory|Cannot allocate memory|No space left on device|ENOSPC|EMFILE|Too many open files|fork: (retry|Resource|Cannot)|Resource temporarily unavailable|paging file|WinError 1455|0xC000012D|child_info_fork'
# 是環境問題就印出原因並回傳 0
env_reason() { # status logfile
  if [ "$1" -ge 128 ]; then echo "verify.sh was killed (exit status $1)"; return 0; fi
  local hit
  hit="$(grep -Eaoi -m1 -- "$ENV_PATTERN" "$2" 2>/dev/null | head -n 1)"
  [ -n "$hit" ] && { echo "log contains \"$hit\""; return 0; }
  return 1
}
env_stop() { # message logfile
  tail -n 8 "$2" | sed 's/^/    /'
  echo "This is an environment problem, not a result for any mutation. Fix the machine and run again."
  echo "ENV ERROR: $1"
  exit 2
}

# ------------------------------------------------------------ 副本
tree_files() {
  git ls-files -co --exclude-standard -z | while IFS= read -r -d '' file; do
    [ -f "$file" ] && printf '%s\0' "$file"
  done
}
copy_files() { # 副本裡的檔案，跳過 KEEP 目錄（用 -prune，不走進 node_modules）
  local args=() k
  for k in "${KEEP[@]}"; do args+=(-name "$k" -prune -o); done
  (cd "$WORK/p" && find . "${args[@]}" -type f -print) | LC_ALL=C sort
}
manifest() {
  copy_files | tr '\n' '\0' | (cd "$WORK/p" && xargs -0 -r sha1sum)
}
# 開始時把專案快照到 $WORK/src，之後還原、重建、比對都只用快照：
# 跑的途中改檔案或切換分支，不會混進這一輪的結果
snapshot() {
  rm -rf -- "$WORK/src"
  mkdir -p "$WORK/src" || return 1
  tree_files | while IFS= read -r -d '' file; do
    mkdir -p "$WORK/src/$(dirname "$file")" && cp -p "$file" "$WORK/src/$file" || exit 1
  done || return 1
  tree_files | tr '\0' '\n' | sed 's|^|./|' | LC_ALL=C sort >"$WORK/expected.txt"
  src_manifest >"$WORK/src.sha"
}
src_manifest() { # 專案目前的追蹤檔案，用來在結束時提醒「途中有改動」
  tree_files | xargs -0 -r sha1sum
}
fresh_copy() {
  rm -rf -- "$WORK/p"
  mkdir -p "$WORK/p" || return 1
  cp -pR "$WORK/src/." "$WORK/p/" || return 1
  manifest >"$WORK/manifest.base"
}
# 還原上一項改的檔案，刪掉追蹤清單以外的產物（保留 KEEP 目錄），再用雜湊確認副本回到乾淨狀態；對不上就整份重建。
RESETS=0
reset_copy() { # file changed by the previous item
  [ -n "$1" ] && cp -p "$WORK/src/$1" "$WORK/p/$1"
  copy_files | comm -13 "$WORK/expected.txt" - | tr '\n' '\0' | (cd "$WORK/p" && xargs -0 -r rm -f)
  if ! manifest | cmp -s - "$WORK/manifest.base"; then
    RESETS=$((RESETS + 1))
    echo "reset fallback: the copy did not match its clean state, rebuilding it"
    fresh_copy || env_stop "cannot rebuild the copy" /dev/null
  fi
}
# find 不會跟著連結走；verify.sh 若在副本裡用 junction／符號連結接到主專案，rm 只刪連結本身
drop_kept() {
  local k
  for k in "${KEEP[@]}"; do
    find "$WORK/p" -name "$k" -prune -exec rm -rf -- {} +
  done
}

snapshot || env_stop "cannot snapshot the project" /dev/null
fresh_copy || env_stop "cannot build the copy" /dev/null
START=$SECONDS
(cd "$WORK/p" && bash scripts/verify.sh) >"$WORK/baseline.log" 2>&1
status=$?
if [ "$status" -ne 0 ]; then
  reason="$(env_reason "$status" "$WORK/baseline.log")" && env_stop "baseline: $reason" "$WORK/baseline.log"
  tail -n 20 "$WORK/baseline.log"
  echo "FAIL: verify.sh does not pass on an unmodified copy"
  echo "A check may depend on ignored files such as installed packages."
  exit 1
fi
echo "baseline: passes in $((SECONDS - START))s"

# ------------------------------------------------------------ 逐項
missed=0
last=""
for i in "${!NAMES[@]}"; do
  name="${NAMES[$i]}"; file="${FILES[$i]}"; expr="${EXPRS[$i]}"; expect="${EXPECTS[$i]}"
  reset_copy "$last"
  last=""
  target="$WORK/p/$file"
  if [ ! -f "$target" ]; then
    echo "NOT APPLIED: $name ($file not found)"
    missed=$((missed + 1))
    continue
  fi
  last="$file"
  sed "$expr" "$target" >"$target.new" && mv "$target.new" "$target"
  # 忽略行尾：工作目錄可能是 CRLF，sed 轉成 LF 後 cmp 會誤以為有改到
  if cmp -s <(tr -d '\r' <"$WORK/src/$file") <(tr -d '\r' <"$target"); then
    echo "NOT APPLIED: $name (sed changed nothing)"
    missed=$((missed + 1))
    continue
  fi
  case "$(basename "$file")" in
    package.json|package-lock.json|yarn.lock|pnpm-lock.yaml|bun.lock*|requirements*.txt|pyproject.toml|poetry.lock|Cargo.toml|Cargo.lock|go.mod|go.sum) drop_kept ;;
  esac
  START=$SECONDS
  (cd "$WORK/p" && bash scripts/verify.sh) >"$WORK/run.log" 2>&1
  status=$?
  secs=$((SECONDS - START))
  if [ "$status" -ne 0 ]; then
    reason="$(env_reason "$status" "$WORK/run.log")" && env_stop "while running \"$name\": $reason" "$WORK/run.log"
  fi
  if [ "$status" -eq 0 ]; then
    echo "MISSED: $name"
    missed=$((missed + 1))
  elif [ -n "$expect" ] && ! grep -Eq -- "$expect" "$WORK/run.log"; then
    echo "WRONG REASON: $name (failed, but the output does not match: $expect) :: $(grep -E '^FAIL' "$WORK/run.log" | tail -n 1)"
    missed=$((missed + 1))
  else
    echo "caught (${secs}s): $name :: $(grep -E '^FAIL' "$WORK/run.log" | tail -n 1)${expect:+ [matched: $expect]}"
  fi
done
[ "$RESETS" -gt 0 ] && echo "reset fallbacks: $RESETS"
if ! src_manifest | cmp -s - "$WORK/src.sha"; then
  echo "NOTE: project files changed during the run; these results are for the snapshot taken at the start, not the current files"
fi

if [ "$missed" -gt 0 ]; then
  echo "FAIL: $missed of $TOTAL mutation(s) not caught"
  exit 1
fi
echo "PASS: all $TOTAL mutation(s) caught"
