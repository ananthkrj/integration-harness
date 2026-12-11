#!/usr/bin/env bash
# Record adapters/<name>/demo.gif: a fresh run, then a rerun that skips everything.
# Requires VHS: brew install vhs
set -euo pipefail
name="${1:?usage: scripts/record_demo.sh <adapter>}"
root="$(cd "$(dirname "$0")/.." && pwd)"
[ -d "$root/adapters/$name" ] || { echo "no adapter: $name" >&2; exit 1; }

tape="$(mktemp -t demo).tape"
cat > "$tape" <<TAPE
Output "$root/adapters/$name/demo.gif"
Set Shell "bash"
Set FontSize 14
Set Width 1300
Set Height 860
Set Padding 18
Set Theme "Catppuccin Mocha"
Set TypingSpeed 35ms

Hide
Type "cd '$root' && uv sync -q && clear"
Enter
Wait@60s
Show

Type "uv run python run.py --adapter $name --reset"
Sleep 400ms
Enter
Wait@90s
Sleep 5s

Hide
Type "clear"
Enter
Show

Type "# run it again: every record should skip"
Enter
Type "uv run python run.py --adapter $name"
Sleep 400ms
Enter
Wait@90s
Sleep 4s
TAPE

vhs "$tape"
rm -f "$tape"
echo "wrote adapters/$name/demo.gif ($(du -h "$root/adapters/$name/demo.gif" | cut -f1))"
