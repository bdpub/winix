#!/bin/bash
# Path guard: fails if a file in the repo hard-codes a home path (/Users/..., ~/..., $HOME/...), so a clone works
# in any folder on any machine. Refer to other projects sibling-relative (../air-control) or through HA_DEV_ROOT.
# Allowed: things that live outside the repos on purpose (the HA token, the Hue key and settings, Claude's own
# folder) and the layout roots named on their own (~/src/ha, ~/src/hue; never a path inside them).
# The same file is in every HA project and runs with its tests. Checks tracked and new (not ignored) files.
cd "$(dirname "$0")/.." || exit 2
home='(/Users/|~/|\$HOME/|\$\{HOME\}/)'
allow='(~|\$HOME|\$\{HOME\})/(\.config/(homeassistant|hue)/|\.claude/|src/(ha|hue)([^/[:alnum:]_-]|$))'
hits=$(git grep --untracked -n -I -E "$home" -- . ':(exclude)scripts/check-paths.sh' </dev/null |
  while IFS= read -r line; do
    printf '%s\n' "$line" | sed -E "s#$allow##g" | grep -qE "$home" && printf '%s\n' "$line"
  done)
if [ -n "$hits" ]; then
  echo "check-paths: hard-coded home paths (use ../<repo>, HA_DEV_ROOT, or a path inside the repo):"
  printf '%s\n' "$hits"
  exit 1
fi
echo "check-paths: ok"
