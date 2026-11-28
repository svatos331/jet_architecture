#!/usr/bin/env python3
"""PreToolUse guard for the c4-from-sources agents (declared in their .claude/agents/*.md frontmatter).

    c4_guard.py readonly   — Bash: block commands that write files or write to external systems
    c4_guard.py fixer      — Edit/Write: only files under generated/; Bash: as readonly
    c4_guard.py reviewer   — Edit/Write: only files under reviews/; Bash: as readonly, plus the
                             arch-review fact preparation that writes into .cache/arch-review/

Exit code 2 blocks the tool call; the reason on stderr goes back to the agent.
"""
import json
import os
import re
import sys

PROJECT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

WRITE_CMD = re.compile(
    r"(?<![<>&\d])>{1,2}(?!\s*/dev/null|&)"         # redirection into a file
    r"|\btee\b|\brm\b|\bmv\b|\bcp\b|\bdd\b|\btruncate\b|\bmkdir\b|\btouch\b|\bchmod\b|\bln\b"
    r"|\bsed\b[^|;]*\s-i|\bperl\b[^|;]*\s-p?i\b"
    r"|\bgit\s+(commit|push|checkout|reset|restore|apply|am|rebase|merge|stash|clean|add|rm|mv|tag|branch\s+-[dD])\b"
    r"|\bgh\s+(pr|issue|release|repo)\s+(create|edit|close|merge|delete|comment|review|reopen|fork|rename|archive)\b"
    r"|\bgh\s+api\b[^|;]*(-X|--method)\s*(POST|PUT|PATCH|DELETE)"
    r"|\bglab\s+(mr|issue|release|repo)\s+(create|update|close|merge|delete|note|approve)\b"
    r"|\bnpm\s+(install|i|ci|publish)\b|\bpip\d?\s+install\b"
    r"|\blikec4\s+(build|format|export|gen|codegen)\b|\bnpm\s+run\s+(build|dev)\b"   # write outputs (allowed form stripped above)
    r"|open\([^)]*['\"][wax]\+?['\"]|\.write_text\(|\.write_bytes\(|\bshutil\.|os\.(remove|unlink|rename|replace)\(")


# arch-review fact preparation (.claude/skills/arch-review/SKILL.md): its only writes, all into .cache/arch-review/
# paths are inside the company project: projects/<name>/.cache/arch-review/ (or .cache/arch-review/ when run from it)
_P = r"(?:projects/[\w.-]+/)?"
REVIEWER_ALLOWED = re.compile(
    rf"mkdir -p {_P}\.cache/arch-review/?"
    rf"|npx likec4 export json --skip-layout(?: +{_P[:-1]})? -o {_P}\.cache/arch-review/model\.json"
    rf"|python3? (-I )?\.claude/skills/arch-review/facts\.py( {_P}\.cache/arch-review/model\.json)? > {_P}\.cache/arch-review/facts\.md")

WRITE_DIRS = {"fixer": "generated", "reviewer": "reviews"}


def block(msg):
    print(msg, file=sys.stderr)
    sys.exit(2)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "readonly"
    try:
        data = json.load(sys.stdin)
    except ValueError:
        block("c4_guard: не разобрал вход хука — вызов заблокирован.")
    tool, inp = data.get("tool_name", ""), data.get("tool_input") or {}
    if tool == "Bash":
        cmd = inp.get("command", "")
        # likec4 and verify.py write only into temp dirs; allow them explicitly
        if mode == "reviewer":
            cmd = REVIEWER_ALLOWED.sub("", cmd)
        stripped = re.sub(r"npx likec4 (validate|export (json|png)((?: +-(?:f|-filter|-pretty|-theme)(?: +[\w*.-]+)?| +projects/[\w.-]+/?)*) +-o +/(tmp|private/tmp)\S*)((?: +-(?:f|-filter|-pretty|-theme)(?: +[\w*.-]+)?| +projects/[\w.-]+/?)*)|python3? -I \S*(verify|rels)\.py( --fast| diff \S+)?", "", cmd)
        if WRITE_CMD.search(stripped):
            block("c4_guard: этому агенту Bash разрешён только для чтения и поиска "
                  "(команда похожа на запись в файл или во внешнюю систему). "
                  + (f"Пиши файлы через Edit/Write, только в {WRITE_DIRS[mode]}/." if mode in WRITE_DIRS
                     else "Ты ничего не правишь — только отчёт."))
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        if mode not in WRITE_DIRS:
            block("c4_guard: этот агент ничего не правит — только отчёт.")
        allowed = WRITE_DIRS[mode]
        path = os.path.realpath(inp.get("file_path") or inp.get("notebook_path") or "")
        # allowed: projects/<name>/<allowed>/ of any company project
        rel = os.path.relpath(path, os.path.realpath(os.path.join(PROJECT, "projects"))).split(os.sep)
        if len(rel) < 3 or rel[0] in ("..", "") or rel[1] != allowed:
            block(f"c4_guard: этот агент пишет только в projects/<проект>/{allowed}/; {os.path.relpath(path, PROJECT)} — "
                  "назови нужную правку в отчёте, её сделает координатор.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # a guard fails closed: exit 1 would let the call through
        block(f"c4_guard: сбой проверки ({e}) — вызов заблокирован.")
