#!/usr/bin/env python3
"""Stop hook: if the model changed in this session, do not let the session finish while verify.py reports errors.

Runs the full check (with the compiled-model export). Does nothing while agents or workflows of the session
still run in the background (`background_tasks` of the Stop input): the coordinator is then only waiting for
its fixers and the model is half-edited — the check runs when the session stops after they are done.
Blocks at most once per batch of model edits: when the agent was already sent back by this hook
(stop_hook_active), it lets the stop through, shows the user what is left and clears the marker, so a check
that cannot be fixed in-session neither traps the conversation in a loop nor blocks every later turn; the next
model edit sets the marker again. When verify.py itself fails, the hook says so, with the end of its output.
"""
import glob
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VERIFY = os.path.join(REPO, ".claude", "skills", "c4-from-sources", "verify.py")
sys.dont_write_bytecode = True  # no __pycache__ next to the hooks and skills
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from c4_after_edit import run_verify  # noqa: E402
# every company project keeps its own markers: projects/<name>/.cache/c4-from-sources/hook/dirty-<session>
AGENT_TASKS = {"subagent", "workflow", "teammate"}
FINISHED = {"completed", "failed", "killed", "stopped", "cancelled", "canceled", "error", "done"}


def agents_running(data):
    return [t for t in data.get("background_tasks") or [] if isinstance(t, dict) and t.get("type") in AGENT_TASKS
            and str(t.get("status") or "running").lower() not in FINISHED]


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    sid = data.get("session_id", "x")
    markers = glob.glob(os.path.join(REPO, "projects", "*", ".cache", "c4-from-sources", "hook", f"dirty-{sid}"))
    if not markers or not os.path.isfile(VERIFY) or agents_running(data):
        return
    texts = []
    for marker in markers:
        # projects/<name>/.cache/c4-from-sources/hook/dirty-<session>: four levels up is the project
        project = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(marker))))
        errors, problem = run_verify(project, timeout=170)
        if problem:
            texts.append(f"Проект {os.path.basename(project)}: {problem}")
        elif errors:
            texts.append(f"verify.py, проект {os.path.basename(project)}: ошибок {len(errors)} после правок модели.\n- "
                         + "\n- ".join(errors[:20]) + ("\n- …" if len(errors) > 20 else ""))
        else:
            os.remove(marker)
    if not texts:
        return
    text = "\n".join(texts)
    if data.get("stop_hook_active"):
        for marker in markers:  # shown to the user once; the next model edit sets the marker again
            if os.path.exists(marker):
                os.remove(marker)
        print(json.dumps({"systemMessage": text + "\nСессия завершена с ошибками модели."}, ensure_ascii=False))
        return
    print(json.dumps({"decision": "block",
                      "reason": text + "\nИсправь ошибки или объясни пользователю, почему они остаются."}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(json.dumps({"systemMessage": f"c4_stop: {e}"}, ensure_ascii=False))
