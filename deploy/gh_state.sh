#!/usr/bin/env bash
# Moves the parser's data/ (SQLite base with chat cursors, outbox, decisions; Firsay cursor; run.log)
# between GitHub Actions runs. It lives encrypted (AES-256, key = secret STATE_KEY) as the only file
# of the orphan branch "state" of this repository; the branch is force-pushed, so it never grows.
# The Telegram session is NOT here: it is the secret TG_SESSION.
#   deploy/gh_state.sh pull   # before a run; a missing branch means the very first run
#   deploy/gh_state.sh push   # after a run (always, even when the run failed)
set -euo pipefail
cd "$(dirname "$0")/.."
: "${STATE_KEY:?STATE_KEY is not set}"
BRANCH=state
FILE=state.tar.gz.enc
DATA=apps/telegram-offer-parser/data
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

case "${1:-}" in
pull)
  mkdir -p "$DATA"
  # exit code 2 = the branch does not exist; any other failure (network) must stop the run,
  # or the next push would replace the real state with an empty one
  set +e
  git ls-remote --exit-code --heads origin "$BRANCH" > /dev/null
  CODE=$?
  set -e
  if [ "$CODE" = 2 ]; then
    echo "no saved state yet: first run"
    exit 0
  fi
  [ "$CODE" = 0 ] || { echo "cannot reach the state branch (git exit $CODE)"; exit 1; }
  git fetch -q --depth 1 origin "$BRANCH"
  git show "origin/$BRANCH:$FILE" > "$WORK/$FILE"
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:STATE_KEY -in "$WORK/$FILE" -out "$WORK/state.tar.gz"
  tar -xzf "$WORK/state.tar.gz"
  echo "state restored: $(du -sh "$DATA" | cut -f1)"
  ;;
push)
  [ -f "$DATA/parser.db" ] || { echo "$DATA/parser.db missing: refusing to overwrite the saved state"; exit 1; }
  tar -czf "$WORK/state.tar.gz" --exclude='*.db-wal' --exclude='*.db-shm' "$DATA"
  openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:STATE_KEY -in "$WORK/state.tar.gz" -out "$WORK/$FILE"
  REPO_URL=$(git remote get-url origin)
  mkdir "$WORK/r" && mv "$WORK/$FILE" "$WORK/r/$FILE"
  git -C "$WORK/r" init -q -b "$BRANCH"
  git -C "$WORK/r" -c user.name=parser-bot -c user.email=parser-bot@users.noreply.github.com add "$FILE"
  git -C "$WORK/r" -c user.name=parser-bot -c user.email=parser-bot@users.noreply.github.com commit -q -m "state $(date -u +%Y-%m-%dT%H:%MZ)"
  # actions/checkout keeps the token as an extraheader of the main checkout; reuse it
  AUTH=$(git config --get "http.https://github.com/.extraheader" || true)
  if [ -n "$AUTH" ]; then
    git -C "$WORK/r" -c "http.https://github.com/.extraheader=$AUTH" push -q -f "$REPO_URL" "$BRANCH:$BRANCH"
  else
    git -C "$WORK/r" push -q -f "$REPO_URL" "$BRANCH:$BRANCH"
  fi
  echo "state saved: $(du -h "$WORK/r/$FILE" | cut -f1)"
  ;;
*)
  echo "usage: $0 pull|push"; exit 2 ;;
esac
