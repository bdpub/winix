#!/bin/bash
# Personal-data guard for this public repo: runs the owner's guard, home-assistant/scripts/check-private.sh, whose
# denylist lives only in that private repo (never copied here). Finds it through HA_DEV_ROOT, else beside this repo.
# Called by .githooks/pre-commit (--staged), .githooks/pre-push (--range) and the tests (--all); the same file is in
# every public HA project. Without the private repo, hooks fail closed; --all warns and passes (for other people).
#   scripts/check-private.sh --staged | --range <a>..<b> | --all
repo=$(cd "$(dirname "$0")/.." && pwd -P) || exit 2
cd "$repo" || exit 2
for root in "${HA_DEV_ROOT:-}" "$repo/.." "$repo/../ha"; do
  guard="$root/home-assistant/scripts/check-private.sh"
  [ -n "$root" ] && [ -f "$guard" ] && exec bash "$guard" "$@"
done
if [ "${1:-}" = --all ]; then
  echo "check-private: skipped (private home-assistant repo not found; set HA_DEV_ROOT)"
  exit 0
fi
echo "check-private: can't find home-assistant/scripts/check-private.sh (set HA_DEV_ROOT to the folder holding" >&2
echo "the HA projects): blocked, the personal-data check can't run. Never bypass with --no-verify." >&2
exit 2
