#!/usr/bin/env python3
"""PostToolUse hook (Edit|Write|MultiEdit): after a model file changes, run the fast model check and tell the agent what broke.

Model files: *.c4 anywhere in the project (not in .cache/, node_modules/, dist/), generated/*.tsv, c4-project.json.
Other files are ignored. The check never blocks the edit: errors go back to the agent as context.
The main session gets every error: the model is its. A subagent (agent_id in the input — fixers work in
parallel, each on its own files) gets the errors of the edited file and the ones that name no file;
of the rest only their number, so it does not go into another agent's file.
If verify.py itself fails, the agent is told so, with the end of its output.
It also leaves a marker so the Stop hook knows the model changed in this session.
"""
import json
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKILL = os.path.join(REPO, ".claude", "skills", "c4-from-sources")
VERIFY = os.path.join(SKILL, "verify.py")
sys.dont_write_bytecode = True  # no __pycache__ inside the skill directory
sys.path.insert(0, SKILL)
from c4paths import project_dir  # noqa: E402  the company project is projects/<name>/ (the edited file names it)

NOT_MODEL_DIRS = {".cache", "node_modules", "dist"}
FILE_REF = re.compile(r"(?<![\w.-])([\w.-]+\.(?:c4|likec4|tsv))(?::\d+)?(?![\w.-])")


def is_model_file(path, project):
    rel = os.path.relpath(os.path.abspath(path), project)
    parts = rel.split(os.sep)
    if parts[0] == ".." or set(parts[:-1]) & NOT_MODEL_DIRS:
        return False
    return (rel.endswith((".c4", ".likec4")) or (parts[0] == "generated" and len(parts) == 2 and rel.endswith(".tsv"))
            or rel == "c4-project.json")


def files_of(error):
    """Names of the model files an error of verify.py belongs to; empty — the error is about the whole model."""
    names = set(FILE_REF.findall(error))
    m = re.match(r"^([A-Za-z0-9_.-]+)(?:/[A-Za-z0-9_.-]+)?: ", error)  # "<repo>: …", "<repo>/<unit>: …"
    if m and m.group(1) != "C1":
        names.add(m.group(1) if m.group(1).endswith(".json") else m.group(1) + ".c4")
    m = re.match(r"^Репозиторий ([A-Za-z0-9_.-]+) ", error)
    if m:
        names |= {m.group(1) + ".c4", "_skipped.tsv"}
    return names


def run_verify(project, *args, timeout):
    """(errors, problem): the errors of verify.py --json, or None and what went wrong when it did not report."""
    try:
        r = subprocess.run([sys.executable, "-I", VERIFY, "--json", "--project", project, *args], cwd=project,
                           capture_output=True, text=True, timeout=timeout, env={**os.environ, "C4_PROJECT": project})
    except subprocess.TimeoutExpired:
        return None, f"verify.py не уложился в {timeout} с"
    try:
        return json.loads(r.stdout)["errors"], None
    except (ValueError, KeyError, TypeError):
        tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-12:])
        return None, f"verify.py упал (код {r.returncode}), модель не проверена:\n{tail}"


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    path = (data.get("tool_input") or {}).get("file_path") or (data.get("tool_response") or {}).get("filePath") or ""
    project = project_dir(path) if path else None
    if not path or not project or not is_model_file(path, project) or not os.path.isfile(VERIFY):
        return
    marker_dir = os.path.join(project, ".cache", "c4-from-sources", "hook")
    os.makedirs(marker_dir, exist_ok=True)
    open(os.path.join(marker_dir, f"dirty-{data.get('session_id', 'x')}"), "w").close()

    name = os.path.basename(path)
    errors, problem = run_verify(project, "--fast", timeout=110)
    if problem:
        msg = f"После правки {name}: {problem}"
    elif not errors:
        return
    elif not data.get("agent_id"):
        msg = (f"verify.py после правки {name}: ошибок {len(errors)}. Исправь до завершения:\n- "
               + "\n- ".join(errors[:15]) + ("\n- …" if len(errors) > 15 else ""))
    else:
        mine = [e for e in errors if name in files_of(e)]
        general = [e for e in errors if not files_of(e)]
        others = len(errors) - len(mine) - len(general)
        note = f"; в других файлах ещё {others} — их правят другие, не трогай" if others else ""
        shown = mine + general
        if not shown:
            msg = f"verify.py после правки {name}: в этом файле ошибок нет{note}."
        else:
            msg = (f"verify.py после правки {name}: ошибок в этом файле {len(mine)}"
                   + (f", общих для модели {len(general)}" if general else "") + note + ". Исправь их до завершения:\n- "
                   + "\n- ".join(shown[:15]) + ("\n- …" if len(shown) > 15 else ""))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a broken hook must never break editing
        print(json.dumps({"systemMessage": f"c4_after_edit: {e}"}, ensure_ascii=False))
