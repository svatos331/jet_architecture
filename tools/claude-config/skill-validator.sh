#!/bin/bash
# skill-validator (github.com/agent-ecosystem/skill-validator), pinned. Exit 1 = errors (fail), 2 = warnings only (pass).
# Flat layout is allowed: the Claude Code skills docs put reference.md / scripts/ next to SKILL.md.
set -uo pipefail
VERSION=v1.8.0
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BIN="$ROOT/.cache/tools/bin/skill-validator"
cd "$ROOT"
if [[ "$("$BIN" --version 2>/dev/null)" != *"$VERSION"* ]]; then
    GOBIN="$ROOT/.cache/tools/bin" go install "github.com/agent-ecosystem/skill-validator/cmd/skill-validator@$VERSION" || exit 1
fi
# Check what git tracks (with its working-tree edits): caches and tool state in the skill folders
# (__pycache__, .omc/) are not part of a skill, yet the validator counts their size against it.
TREE="$(mktemp -d)"
trap 'rm -rf "$TREE"' EXIT
git ls-files -z .claude/skills | while IFS= read -r -d '' f; do [[ -e "$f" ]] && printf '%s\0' "$f"; done \
    | tar --null -T - -cf - | tar -xf - -C "$TREE" || exit 1
cd "$TREE"
"$BIN" check -o compact --allow-flat-layouts --allow-dirs=templates .claude/skills/
code=$?
[[ $code == 2 ]] && exit 0
exit $code
