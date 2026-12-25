#!/usr/bin/env bash
set -euo pipefail

REMOTE="${1:-origin}"
BRANCH="${2:-release}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_ROOT"

if [ ! -d ".git" ]; then
  echo "[AstrBot-Iris] Current directory is not a Git repository." >&2
  exit 1
fi

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "[AstrBot-Iris] Local tracked changes detected. Commit/stash them first before updating." >&2
  exit 1
fi

echo "[AstrBot-Iris] Fetching ${REMOTE}/${BRANCH}..."
git fetch "$REMOTE" "$BRANCH" --depth=1
CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [ "$CURRENT_BRANCH" != "$BRANCH" ]; then
  git checkout -B "$BRANCH" "${REMOTE}/${BRANCH}"
else
  git pull --ff-only "$REMOTE" "$BRANCH"
fi

if [ -f "astrbot/dashboard/dist/index.html" ]; then
  echo "[AstrBot-Iris] Syncing prebuilt Iris Dashboard -> data/dist..."
  mkdir -p data
  rm -rf data/.dist-update-staging
  cp -R astrbot/dashboard/dist data/.dist-update-staging
  rm -rf data/dist
  mv data/.dist-update-staging data/dist
fi

REV="$(git rev-parse --short HEAD)"
echo "[AstrBot-Iris] Updated cleanly to ${BRANCH} @ ${REV}."
echo "[AstrBot-Iris] Your personal data/ configuration and databases were untouched."
