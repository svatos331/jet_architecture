#!/usr/bin/env python3
"""Stop hook: if the model changed in this session, do not let the session finish while verify.py reports errors.

Runs the full check (with the compiled-model export). Blocks at most once in a row: when the agent was already
sent back by this hook (stop_hook_active), it lets the stop through and only shows the user what is left,
so a check that cannot be fixed in-session never traps the conversation in a loop.
"""
import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VERIFY = os.path.join(REPO, ".claude", "skills", "c4-from-sources", "verify.py")
# every company project keeps its own markers: projects/<name>/.cache/c4-from-sources/hook/


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    import glob
    sid = data.get("session_id", "x")
    markers = glob.glob(os.path.join(REPO, "projects", "*", ".cache", "c4-from-sources", "hook", f"dirty-{sid}"))
    if not markers or not os.path.isfile(VERIFY):
        return
    texts = []
    for marker in markers:
        project = marker.split(os.sep + ".cache" + os.sep)[0]
        r = subprocess.run([sys.executable, "-I", VERIFY], cwd=project, capture_output=True, text=True, timeout=170,
                           env={**os.environ, "C4_PROJECT": project})
        if r.returncode == 0:
            os.remove(marker)
            continue
        out = r.stdout + r.stderr
        errors = [l.strip()[2:] for l in out.split("ОШИБКИ", 1)[-1].split("\n\n", 1)[0].splitlines() if l.strip().startswith("- ")]
        texts.append(f"verify.py, проект {os.path.basename(project)}: ошибок {len(errors)} после правок модели.\n- " + "\n- ".join(errors[:20]))
    if not texts:
        return
    text = "\n".join(texts)
    if data.get("stop_hook_active"):
        print(json.dumps({"systemMessage": text + "\nСессия завершена с ошибками модели."}, ensure_ascii=False))
        return
    print(json.dumps({"decision": "block",
                      "reason": text + "\nИсправь ошибки или объясни пользователю, почему они остаются."}, ensure_ascii=False))

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(json.dumps({"systemMessage": f"c4_stop: {e}"}, ensure_ascii=False))
