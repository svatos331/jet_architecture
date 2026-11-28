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
"$BIN" check -o compact --allow-flat-layouts --allow-dirs=templates,__pycache__ .claude/skills/
code=$?
[[ $code == 2 ]] && exit 0
exit $code
