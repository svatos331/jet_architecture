#!/usr/bin/env python3
"""PostToolUse hook (Edit|Write): after a model file changes, run the fast model check and tell the agent what broke.

Model files: *.c4 anywhere in the project, generated/*.tsv, c4-project.json. Other files are ignored.
The check never blocks the edit: errors go back to the agent as context, scoped to the edited file
when possible, so parallel agents editing different files are not flooded with each other's errors.
It also leaves a marker so the Stop hook knows the model changed in this session.
"""
import json
import re
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKILL = os.path.join(REPO, ".claude", "skills", "c4-from-sources")
VERIFY = os.path.join(SKILL, "verify.py")
sys.path.insert(0, SKILL)
from c4paths import project_dir  # noqa: E402  the company project is projects/<name>/


def is_model_file(path, project):
    rel = os.path.relpath(os.path.abspath(path), project)
    if rel.startswith("..") or rel.startswith((".cache", "node_modules", "dist")):
        return False
    return rel.endswith(".c4") or (rel.startswith("generated" + os.sep) and rel.endswith(".tsv")) or rel == "c4-project.json"


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    path = (data.get("tool_input") or {}).get("file_path") or (data.get("tool_response") or {}).get("filePath") or ""
    project = project_dir(path) if path else None
    if not path or not project or not is_model_file(path, project) or not os.path.isfile(VERIFY):
        return
    MARKER_DIR = os.path.join(project, ".cache", "c4-from-sources", "hook")
    os.makedirs(MARKER_DIR, exist_ok=True)
    open(os.path.join(MARKER_DIR, f"dirty-{data.get('session_id', 'x')}"), "w").close()

    r = subprocess.run([sys.executable, "-I", VERIFY, "--fast"], cwd=project, capture_output=True, text=True, timeout=110,
                       env={**os.environ, "C4_PROJECT": project})
    out = r.stdout + r.stderr
    errors, section = [], None
    for line in out.splitlines():
        if line.startswith("ОШИБКИ"):
            section = "e"
        elif line and not line.startswith("  "):
            section = None
        elif section == "e" and line.strip().startswith("- "):
            errors.append(line.strip()[2:])
    if not errors:
        return
    name = os.path.basename(path)
    # errors of this file, plus model-wide ones that name no file (validate failed and the like)
    mine = [e for e in errors if name in e or not re.search(r"[\w.-]+\.(c4|tsv):\d+|generated/", e)]
    shown = mine or errors
    msg = (f"verify.py после правки {name}: ошибок всего {len(errors)}"
           + (f", в этом файле {len(mine)}" if mine else "") + ". Исправь до завершения:\n- "
           + "\n- ".join(shown[:15]) + ("\n- …" if len(shown) > 15 else ""))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a broken hook must never break editing
        print(json.dumps({"systemMessage": f"c4_after_edit: {e}"}, ensure_ascii=False))
