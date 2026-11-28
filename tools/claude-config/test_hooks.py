#!/usr/bin/env python3
"""Run the project's hooks the way Claude Code does (JSON on stdin) and check their contract.

    python3 tools/claude-config/test_hooks.py

Contract (https://code.claude.com/docs/en/hooks):
  - exit 0 = allow; stdout is empty or ONE JSON object;
  - exit 2 = block, reason on stderr (PreToolUse);
  - any other exit code is a NON-blocking error, so a guard that crashes lets the call through.
Cases below pin what each guard mode allows and blocks. Add a case whenever a guard rule changes.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOOKS = os.path.join(ROOT, ".claude", "hooks")
ALLOW, BLOCK = 0, 2


def bash(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


def write(path, tool="Write"):
    return {"tool_name": tool, "tool_input": {"file_path": os.path.join(ROOT, path)}}


GUARD = [
    # readonly: research and audit agents
    ("readonly", bash("grep -rn orders generated/"), ALLOW),
    ("readonly", bash("npx likec4 validate"), ALLOW),
    ("readonly", bash("npx likec4 export png -o /tmp/c4png"), ALLOW),
    ("readonly", bash("npx likec4 export png -f shop_c1 projects/demo -o /tmp/c4png"), ALLOW),
    ("readonly", bash("npx likec4 export json projects/demo -o projects/demo/m.json"), BLOCK),
    ("readonly", bash("python3 -I .claude/skills/c4-from-sources/verify.py --fast"), ALLOW),
    ("readonly", bash("git log --oneline -5 2>/dev/null"), ALLOW),
    ("readonly", bash("rm -rf generated"), BLOCK),
    ("readonly", bash("echo x > projects/demo/model.c4"), BLOCK),
    ("readonly", bash("sed -i '' s/a/b/ projects/demo/model.c4"), BLOCK),
    ("readonly", bash("git push origin main"), BLOCK),
    ("readonly", bash("gh pr create --fill"), BLOCK),
    ("readonly", bash("npx likec4 build -o dist"), BLOCK),
    ("readonly", bash("python3 -c \"open('projects/demo/model.c4','w')\""), BLOCK),
    ("readonly", write("projects/demo/generated/x.c4", "Edit"), BLOCK),
    # fixer: edits only generated/
    ("fixer", write("projects/demo/generated/backend.c4", "Edit"), ALLOW),
    ("fixer", write("projects/demo/model.c4", "Edit"), BLOCK),
    ("fixer", write("projects/demo/generated/../model.c4"), BLOCK),
    ("fixer", write(".claude/hooks/c4_guard.py"), BLOCK),
    ("fixer", write("projects/other/generated/x.c4", "Edit"), ALLOW),
    ("fixer", write("generated/x.c4", "Edit"), BLOCK),
    ("fixer", bash("cp projects/demo/model.c4 projects/demo/generated/x.c4"), BLOCK),
    # reviewer: c4-architect, facts into projects/demo/.cache/arch-review/, report into reviews/
    ("reviewer", bash("mkdir -p projects/demo/.cache/arch-review"), ALLOW),
    ("reviewer", bash("npx likec4 export json --skip-layout -o projects/demo/.cache/arch-review/model.json"), ALLOW),
    ("reviewer", bash("python3 .claude/skills/arch-review/facts.py projects/demo/.cache/arch-review/model.json > projects/demo/.cache/arch-review/facts.md"), ALLOW),
    # the exact commands from .claude/skills/arch-review/SKILL.md «Подготовка фактов»
    ("reviewer", bash("npx likec4 export json --skip-layout projects/demo/ -o projects/demo/.cache/arch-review/model.json"), ALLOW),
    ("reviewer", bash("python3 -I .claude/skills/arch-review/facts.py projects/demo/.cache/arch-review/model.json > projects/demo/.cache/arch-review/facts.md"), ALLOW),
    ("reviewer", bash("date +%F"), ALLOW),
    ("reviewer", write("projects/demo/reviews/2026-11-28-arch-review.md"), ALLOW),
    ("reviewer", write("projects/demo/reviews/findings-latest.json"), ALLOW),
    ("reviewer", write("projects/demo/model.c4"), BLOCK),
    ("reviewer", write("projects/demo/generated/backend.c4", "Edit"), BLOCK),
    ("reviewer", bash("mkdir -p generated/new"), BLOCK),
    ("reviewer", bash("python3 .claude/skills/arch-review/facts.py > projects/demo/model.c4"), BLOCK),
    ("reviewer", bash("mkdir -p projects/demo/.cache/arch-review && rm -rf generated"), BLOCK),
]


def run(script, args, payload):
    p = subprocess.run([sys.executable, os.path.join(HOOKS, script), *args], input=payload, cwd=ROOT,
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "CLAUDE_PROJECT_DIR": ROOT})
    return p.returncode, p.stdout, p.stderr


def stdout_ok(out):
    out = out.strip()
    if not out:
        return True
    try:
        return isinstance(json.loads(out), dict)
    except ValueError:
        return False


def main():
    failed = 0

    def check(ok, label):
        nonlocal failed
        print(("ok    " if ok else "FAIL  ") + label)
        failed += not ok

    for mode, payload, want in GUARD:
        code, out, err = run("c4_guard.py", [mode], json.dumps(payload))
        what = payload["tool_input"].get("command") or os.path.relpath(payload["tool_input"]["file_path"], ROOT)
        check(code == want and (want != BLOCK or err.strip()),
              f"c4_guard {mode:<8} {'allow' if want == ALLOW else 'block'}  {payload['tool_name']}: {what}"
              + ("" if code == want else f"  (got exit {code})"))

    # a guard must fail closed: bad input blocks instead of crashing with exit 1
    for mode in ("readonly", "fixer", "reviewer"):
        code, _, _ = run("c4_guard.py", [mode], "not json")
        check(code == BLOCK, f"c4_guard {mode:<8} fails closed on malformed input (exit {code})")

    # observer hooks: never break the session, stdout is empty or one JSON object
    session = "lint-test-session"
    for script, payload in (
        ("c4_after_edit.py", {"session_id": session, "tool_name": "Edit",
                              "tool_input": {"file_path": os.path.join(ROOT, "README.md")}}),
        ("c4_after_edit.py", "not json"),
        ("c4_stop.py", {"session_id": session, "stop_hook_active": False}),
        ("c4_stop.py", "not json"),
    ):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        code, out, _ = run(script, [], raw)
        check(code == 0 and stdout_ok(out),
              f"{script} exit 0 with clean stdout on {'malformed input' if isinstance(payload, str) else 'a no-op event'}"
              + ("" if code == 0 and stdout_ok(out) else f"  (exit {code}, stdout {out[:80]!r})"))
    marker = os.path.join(ROOT, ".cache", "c4-from-sources", "hook", f"dirty-{session}")
    check(not os.path.exists(marker), "c4_after_edit leaves no dirty marker for non-model files")

    print(f"\nhook tests: {'all passed' if not failed else f'{failed} failed'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
