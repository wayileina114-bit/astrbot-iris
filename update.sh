#!/usr/bin/env bash
set -euo pipefail

FORCE=0
ROLLBACK=0
REMOTE="origin"
BRANCH="release"
POSITIONAL=()

while [ $# -gt 0 ]; do
  case "$1" in
    --force|-f)
      FORCE=1
      shift
      ;;
    --rollback)
      ROLLBACK=1
      shift
      ;;
    --help|-h)
      cat <<'EOF'
Usage: ./update.sh [OPTIONS] [REMOTE] [BRANCH]

Options:
  --force, -f   Discard local tracked modifications and reset to REMOTE/BRANCH
  --rollback    Roll back to the commit recorded in .iris-last-good-rev
  --help, -h    Show this help message
EOF
      exit 0
      ;;
    --)
      shift
      POSITIONAL+=("$@")
      break
      ;;
    -*)
      echo "[AstrBot-Iris] 未知参数: $1" >&2
      exit 1
      ;;
    *)
      POSITIONAL+=("$1")
      shift
      ;;
  esac
done

if [ "${#POSITIONAL[@]}" -ge 1 ]; then
  REMOTE="${POSITIONAL[0]}"
fi
if [ "${#POSITIONAL[@]}" -ge 2 ]; then
  BRANCH="${POSITIONAL[1]}"
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$REPO_ROOT"

assert_not_symlink() {
  local target="$1"
  if [ -L "$target" ]; then
    echo "[AstrBot-Iris] 安全拦截：检测到 ${target} 是符号链接，已中止操作以防止穿透删除！" >&2
    exit 1
  fi
}

check_running_processes() {
  local ps_out=""
  local hits=""
  if command -v ps >/dev/null 2>&1; then
    ps_out="$(ps -eo pid=,ppid=,args= 2>/dev/null || true)"
    if [ -n "$ps_out" ]; then
      hits="$(printf '%s\n' "$ps_out" | IRIS_ROOT="$REPO_ROOT" IRIS_SELF="$$" awk '
        BEGIN {
          r = tolower(ENVIRON["IRIS_ROOT"])
          while (length(r) > 1 && substr(r, length(r), 1) == "/") {
            r = substr(r, 1, length(r) - 1)
          }
          self = ENVIRON["IRIS_SELF"]
        }
        length(r) > 0 && $1 != self && $2 != self {
          line = $0
          sub(/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+[[:space:]]*/, "", line)
          low = tolower(line)
          matched = 0
          rest = ""
          scan = low
          while ((p = index(scan, r)) > 0) {
            prev_ch = (p > 1) ? substr(scan, p - 1, 1) : ""
            next_ch = substr(scan, p + length(r), 1)
            prev_ok = (prev_ch == "" || index(" \t\"'\''=:,(", prev_ch) > 0)
            next_ok = (r == "/" || next_ch == "" || index("/\\ \t\"'\'':,;)", next_ch) > 0)
            if (prev_ok && next_ok) {
              matched = 1
              rest = rest substr(scan, 1, p - 1)
              scan = substr(scan, p + length(r))
            } else {
              rest = rest substr(scan, 1, p)
              scan = substr(scan, p + 1)
            }
          }
          rest = rest scan
          if (matched && rest ~ /(python|astrbot)/) {
            print "  " $1 " " line
          }
        }
      ' || true)"
    fi
  fi
  if [ -n "$hits" ]; then
    echo "[AstrBot-Iris] 检测到本目录仍有运行中的 AstrBot/Python 进程：" >&2
    printf '%s\n' "$hits" >&2
    echo "[AstrBot-Iris] 请先在 AstrBot Launcher 或终端停止 AstrBot 后再执行更新。" >&2
    exit 1
  fi
}

run_git_network() {
  local out=""
  if ! out="$(git "$@" 2>&1)"; then
    printf '%s\n' "$out" >&2
    if printf '%s' "$out" | grep -Eiq '(schannel|revocation|SSL|TLS|timed out|Failed to connect|Could not resolve host|Connection reset|Recv failure)'; then
      echo "" >&2
      echo "[AstrBot-Iris] 网络或 TLS 校验异常，排查建议：" >&2
      echo "  1. 若连接超时或无法解析主机，请设置代理后重试：HTTPS_PROXY=http://127.0.0.1:7890 ./update.sh" >&2
      echo "  2. 如在 Windows Git Bash 中遇到 schannel 吊销检查失败，可改用：powershell -File update.ps1 -SchannelNoRevoke" >&2
    fi
    exit 1
  fi
  [ -n "$out" ] && printf '%s\n' "$out"
}

sync_iris_dist() {
  if [ ! -f "astrbot/dashboard/dist/index.html" ]; then
    echo "[AstrBot-Iris] 未发现预编译 astrbot/dashboard/dist/index.html，跳过 WebUI 同步。"
    return 0
  fi

  echo "[AstrBot-Iris] Syncing prebuilt Iris Dashboard -> data/dist (atomic swap)..."
  assert_not_symlink "data"
  mkdir -p data
  assert_not_symlink "data/dist"
  assert_not_symlink "data/.dist-update-staging"
  assert_not_symlink "data/.dist-backup"

  rm -rf data/.dist-update-staging data/.dist-backup
  cp -R astrbot/dashboard/dist data/.dist-update-staging

  local moved_old=0
  if [ -e "data/dist" ]; then
    mv data/dist data/.dist-backup
    moved_old=1
  fi

  if mv data/.dist-update-staging data/dist; then
    rm -rf data/.dist-backup
  else
    local rc=$?
    if [ "$moved_old" -eq 1 ] && [ -e "data/.dist-backup" ] && [ ! -e "data/dist" ]; then
      if mv data/.dist-backup data/dist; then
        echo "[AstrBot-Iris] 已自动回滚旧版 data/dist。" >&2
      else
        echo "[AstrBot-Iris] 严重警告：回滚失败，请手动将 data/.dist-backup 恢复为 data/dist。" >&2
      fi
    fi
    rm -rf data/.dist-update-staging || true
    exit "$rc"
  fi
}

# 1. Repository sentinel check
if [ ! -f "pyproject.toml" ] || [ ! -d "astrbot/core/companion" ]; then
  echo "[AstrBot-Iris] 仓库哨兵校验失败：当前目录 (${REPO_ROOT}) 缺少 pyproject.toml 或 astrbot/core/companion。" >&2
  exit 1
fi

# 2. Git worktree check (supports linked worktrees)
if [ "$(git rev-parse --is-inside-work-tree 2>/dev/null || true)" != "true" ]; then
  echo "[AstrBot-Iris] 当前目录不是有效的 Git 工作树。" >&2
  exit 1
fi

# 3. Active process guard
check_running_processes

LAST_GOOD_FILE=".iris-last-good-rev"
PREV_REV="$(git rev-parse HEAD)"

# 4. Dirty check (unless --force)
if [ -n "$(git status --porcelain --untracked-files=no)" ] && [ "$FORCE" -ne 1 ]; then
  echo "[AstrBot-Iris] 检测到本地已跟踪文件存在修改，已中止。如需强制覆盖请加 --force。" >&2
  exit 1
fi

# 5. Rollback mode
if [ "$ROLLBACK" -eq 1 ]; then
  if [ ! -f "$LAST_GOOD_FILE" ]; then
    echo "[AstrBot-Iris] 未找到 .iris-last-good-rev，无法执行回滚。" >&2
    exit 1
  fi
  TARGET_REV="$(tr -d '[:space:]' < "$LAST_GOOD_FILE")"
  if [ -z "$TARGET_REV" ] || ! git cat-file -e "${TARGET_REV}^{commit}" 2>/dev/null; then
    echo "[AstrBot-Iris] .iris-last-good-rev 中的提交无效: ${TARGET_REV:-<empty>}" >&2
    exit 1
  fi
  echo "[AstrBot-Iris] Rolling back to ${TARGET_REV}..."
  git reset --hard "$TARGET_REV"
  sync_iris_dist
  SHORT_REV="$(git rev-parse --short HEAD)"
  echo "[AstrBot-Iris] 已回滚至 ${SHORT_REV}。你的个人 data/ 配置与数据库未被触碰。"
  exit 0
fi

# 6. Fetch & update
CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
REFSPEC="+refs/heads/${BRANCH}:refs/remotes/${REMOTE}/${BRANCH}"
if [ "$FORCE" -eq 1 ]; then
  echo "[AstrBot-Iris] Fetching ${REMOTE}/${BRANCH}..."
  run_git_network fetch "$REMOTE" "$REFSPEC" --depth=1
  git checkout -f -B "$BRANCH" "${REMOTE}/${BRANCH}"
  git reset --hard "${REMOTE}/${BRANCH}"
elif [ "$CURRENT_BRANCH" != "$BRANCH" ]; then
  echo "[AstrBot-Iris] Fetching ${REMOTE}/${BRANCH}..."
  run_git_network fetch "$REMOTE" "$REFSPEC" --depth=1
  git checkout -B "$BRANCH" "${REMOTE}/${BRANCH}"
else
  echo "[AstrBot-Iris] Pulling ${REMOTE}/${BRANCH} (fast-forward only)..."
  run_git_network pull --ff-only "$REMOTE" "$BRANCH"
fi

# 7. Atomic WebUI sync
sync_iris_dist

# 8. Save rollback anchor if HEAD changed
NEW_REV="$(git rev-parse HEAD)"
if [ -n "$PREV_REV" ] && [ -n "$NEW_REV" ] && [ "$PREV_REV" != "$NEW_REV" ]; then
  printf '%s\n' "$PREV_REV" > "$LAST_GOOD_FILE"
  echo "[AstrBot-Iris] 已记录回滚锚点 (.iris-last-good-rev): ${PREV_REV:0:7}"
fi

REV="$(git rev-parse --short HEAD)"
echo "[AstrBot-Iris] 已成功更新至 ${BRANCH} @ ${REV}。"
echo "[AstrBot-Iris] 你的个人 data/ 配置与数据库未被触碰。"
