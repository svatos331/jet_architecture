#!/bin/bash
# skills-janitor (github.com/khendzel/skills-janitor) for this project only, pinned to one commit.
#   security.sh — prompt injection, hidden instructions, base64 payloads, curl|sh, credential reads: RISK fails.
#   lint.sh     — CRITICAL fails (broken frontmatter, broken symlinks). Its English-only "Use when" warnings
#                 and dupes.sh (the arch-check-* family overlaps by design) are left out as noise.
set -euo pipefail
JANITOR_REV=4b42f391fd537b791d1c09c7825be0bc641fd41c
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DIR="$ROOT/.cache/tools/skills-janitor"
cd "$ROOT"

if [[ "$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)" != "$JANITOR_REV" ]]; then
    rm -rf "$DIR" && mkdir -p "$DIR"
    git -C "$DIR" init -q
    git -C "$DIR" fetch -q --depth 1 https://github.com/khendzel/skills-janitor.git "$JANITOR_REV"
    git -C "$DIR" checkout -q FETCH_HEAD
fi

# an empty HOME keeps janitor on ./.claude/skills: it would otherwise scan the user's own skills too
FAKE_HOME="$(mktemp -d)"; trap 'rm -rf "$FAKE_HOME"' EXIT
fail=0

lint_out="$(HOME="$FAKE_HOME" bash "$DIR/scripts/lint.sh")"
if grep -q '\[CRITICAL\]' <<<"$lint_out"; then
    grep '\[CRITICAL\]' <<<"$lint_out"; fail=1
fi

for d in .claude/skills/*/; do
    HOME="$FAKE_HOME" bash "$DIR/scripts/security.sh" --path "$d" --json
done | python3 -c '
import json, sys
dec, text, bad = json.JSONDecoder(), sys.stdin.read(), 0
i = 0
while i < len(text):
    if text[i].isspace(): i += 1; continue
    obj, i = dec.raw_decode(text, i)
    for s in obj["skills"]:
        if s["verdict"] != "PASS":
            print("%-6s %s" % (s["verdict"], s["name"]))
            for f in s["findings"]: print("       ", f)
        bad |= s["verdict"] == "RISK"
sys.exit(bad)
' || fail=1

[[ $fail == 0 ]] && echo "skills-janitor: no critical lint, security PASS/REVIEW only"
exit $fail
