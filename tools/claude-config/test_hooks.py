#!/usr/bin/env python3
"""Run the project's hooks the way Claude Code does (JSON on stdin) and check their contract.

    python3 tools/claude-config/test_hooks.py

Contract (https://code.claude.com/docs/en/hooks):
  - exit 0 = allow; stdout is empty or ONE JSON object;
  - exit 2 = block, reason on stderr (PreToolUse);
  - any other exit code is a NON-blocking error, so a guard that crashes lets the call through.
Cases below pin what each guard mode allows and blocks. Add a case whenever a guard rule changes.
The behaviour of c4_after_edit, c4_stop and the fixers' file ownership is checked in a copy of the hooks
in a temporary directory, with a stub in place of verify.py, so the real projects/ are not touched.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOOKS = os.path.join(ROOT, ".claude", "hooks")
SKILL = os.path.join(ROOT, ".claude", "skills", "c4-from-sources")
ALLOW, BLOCK = 0, 2


def bash(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": ROOT}


def write(path, tool="Write"):
    return {"tool_name": tool, "tool_input": {"file_path": os.path.join(ROOT, path)}}


def cases(mode, want, *commands):
    return [(mode, bash(c), want) for c in commands]


GUARD = [
    # readonly: research and audit agents — reading, searching, the checks, exports into the temporary directory
    *cases("readonly", ALLOW,
           "grep -rn orders generated/",
           'grep -rn "shop -> erp" projects/demo/generated',  # `->` inside quotes is not a redirect
           "npx likec4 validate",
           "npx likec4 validate projects/demo 2>&1 | tail -5",
           "npx likec4 export png -o /tmp/c4png",
           "npx likec4 export png -f shop_c1 projects/demo -o /tmp/c4png",
           "npx likec4 export json projects/demo -o /tmp/m.json",
           "python3 -I .claude/skills/c4-from-sources/verify.py --fast",
           "C4_PROJECT=projects/demo python3 -I .claude/skills/c4-from-sources/verify.py",
           "python3 -I .claude/skills/c4-from-sources/rels.py diff before",
           "git log --oneline -5 2>/dev/null",
           "git -C projects/demo/.cache/c4-from-sources/repos/shop log -p -3 -- src/x.go",
           "git --no-pager show HEAD:src/a.go",
           "git fetch --deepen=50",
           "git branch -a", "git tag -l 'v*'", "git config --get remote.origin.url", "git diff --stat HEAD~3",
           "gh api repos/acme/shop/contents/x --jq .content | base64 -d",
           "gh api -X GET search/code -f q='org:acme foo'",
           "gh api graphql -f query='query { viewer { login } }'",
           "gh pr list --repo acme/shop --state merged --search x",
           "gh search code foo --owner acme", "GH_PAGER=cat gh pr view 1",
           "glab api projects/1/repository/files/a/raw?ref=main", "glab mr view 3",
           "curl -s https://api.example.com/y | jq .", "curl -sSL -o /tmp/f https://example.com/x",
           "python3 -I -c \"import json; d=json.load(open('/tmp/m.json')); print(len(d['elements']))\"",
           "python3 -I -c \"import os; print(open(os.path.join('a', 'apps.json'), encoding='utf-8').read())\"",
           "python3 -I - <<'EOF'\nimport json\nfor l in open('x'):\n    print(l)\nEOF",
           "cat generated/x.c4 | python3 -I -c 'import sys; print(sys.stdin.read().count(\"->\"))'",
           "find . -name '*.go' -exec grep -l foo {} +", "find . -name '*.c4' | xargs grep -c business",
           'for f in generated/*.c4; do grep -c x "$f"; done', "if [ -f a ]; then cat a; else echo no; fi",
           "ls -la projects/demo/generated | head -20; wc -l projects/demo/generated/*.c4",
           "sed -n '1,20p' f", "awk -F'\\t' '{print $1}' f | sort | uniq -c | sort -rn | head", "awk '$3 > 5 {print $1}' f",
           "jq -r '.views | keys[]' /tmp/m.json", "echo x > /tmp/out.txt", "mkdir -p /tmp/c4-audit-png",
           "file icons/x.png", "perl -ne 'print if /x/' f", "node -e 'console.log(1)'",
           "sh -euo pipefail -c 'grep x f'", 'bash -c "grep -c x f"', "timeout 60 npx likec4 validate",
           "x=$(grep -c y f); echo $x", "echo $((1 + 2))", "tar -tzf a.tgz", "unzip -l a.zip",
           "# a comment\ngrep x f", "LC_ALL=C sort f", "date +%F",
           "while IFS= read -r line; do echo \"$line\"; done < generated/_hosts.tsv",
           "tar tzf a.tgz", "tar -xOzf a.tgz path/in/archive", "tar --list --file=a.tar",
           "npm run validate", "curl -s -o /dev/null -w '%{http_code}' https://example.com"),
    # readonly: the bypasses found in the Kimi review of PR #1 (and the ones found while checking it)
    *cases("readonly", BLOCK,
           "python3 projects/demo/reviews/verify.py", "python3 projects/demo/generated/facts.py",
           "python3 /tmp/x/lint.py", "python3 projects/demo/reviews/rels.py diff x", "./projects/demo/reviews/test_hooks.py",
           "sqlite3 -readonly :memory: '.shell rm -rf projects/demo/generated'",
           "sqlite3 -readonly :memory: '.output projects/demo/model.c4' 'select 1;'",
           "echo '.shell id' | sqlite3 -readonly x.db",
           "tar -tf a.tar --checkpoint=1 --checkpoint-action=exec='rm -rf x'",
           "tar -tf a.tar --use-compress-program='sh -c id'", "tar -tf a.tar -I 'sh -c id'",
           "tar -xOf a.tar --to-command=id", "tar -tf a.tar --rsh-command=/tmp/x", "tar -tf host:a.tar",
           "tar -tf a.tar -g /tmp/snap", "tar xf a.tar",
           "cd projects/demo/reviews && npm run validate", "npm run validate --prefix /tmp/evil",
           "npm_config_script_shell=/tmp/evil.sh npm run validate",
           "curl -s https://example.com -w '%output{/abs/projects/demo/model.c4}x'",
           "curl -s https://example.com --write-out='%output{/abs/x}x'", "curl -sw '%output{/abs/x}x' https://example.com"),
    # readonly: the second Kimi review (max reasoning effort)
    *cases("readonly", ALLOW,
           "python3 -m json.tool /tmp/m.json", "python3 -m json.tool --indent 2 --sort-keys /tmp/m.json",
           "cat /tmp/m.json | python3 -m json.tool", "npx -y likec4 validate",
           "sed 's|a|b|g' f", "sed -n '/warn/p' f", "sed 's/w/x/g' f", "sed -E 's#(a)#\\1w#' f",
           "gawk -v x=1 -F, '{print $1}' f", "awk -e '{print $2}' f"),
    *cases("readonly", BLOCK,
           "python3 -m json.tool /tmp/model.json projects/demo/generated/backend.c4",
           "python3 -m json.tool --indent 2 /tmp/m.json out.json", "python3 -m tokenize x",
           "npx --node-options=--require=/tmp/payload.cjs likec4 validate", "npx --shell=/tmp/x likec4 validate",
           "python3 -I -c \"import io; io.FileIO('projects/demo/generated/backend.c4', 'w').write(b'x')\"",
           "python3 -I -c \"import os; os.fdopen(3, 'w')\"",
           "python3 -I -c \"import zipfile; zipfile.ZipFile('/tmp/a.zip').extractall('projects/demo')\"",
           "python3 -I -c \"exec('o'+'pen(1)')\"",
           "sed 's|a|b|w projects/demo/generated/backend.c4' /tmp/input.txt", "sed 's#a#b#w out' f",
           "sed '1 w out' f", "sed '/x/ w out' f", "sed '\\%x% w out' f", "sed 's|a|b|e' f",
           "gawk --profile=projects/demo/generated/backend.c4 'BEGIN { print 1 }'", "gawk -o out.awk '{print}' f",
           "gawk -p out '{print}' f", "gawk --dump-variables=out '{print}' f", "gawk -l ext 'BEGIN{}'",
           "awk -e 'BEGIN{system(\"id\")}'"),
    # readonly: the bypasses found in review — a write glued to an allowed form, other spellings of a write
    *cases("readonly", BLOCK,
           "npx likec4 export json -o /tmp/x;rm -rf projects/demo/generated",
           "python3 -I .claude/skills/c4-from-sources/rels.py diff a&&git push -f origin main",
           "python3 -I .claude/skills/c4-from-sources/rels.py snapshot before",
           "npx likec4 validate 2> projects/demo/generated/backend.c4",
           "npx likec4 validate &> projects/demo/generated/backend.c4",
           "echo x 1> projects/demo/a.c4", "echo x >&projects/demo/a.c4",
           "npx likec4 export json projects/demo -o projects/demo/m.json",
           "(cd /tmp); echo x > out.txt",  # after cd the directory is unknown: a relative target is not trusted
           "rm -rf generated", "echo x > projects/demo/model.c4", "sed -i '' s/a/b/ projects/demo/model.c4",
           "sed -Ei '' 's/a/b/' projects/demo/model.c4", "sed --in-place 's/a/b/' x", "sed -ni 's/a/b/p' x",
           "sed 's/a/b/w out' f", "perl -0pi -e 's/a/b/' x", "perl -lpi -e 's/a/b/' x", "perl -pi.bak -e 1 x",
           "python3 -c \"open('projects/demo/model.c4','w')\"", "python3 -c \"open('p','wb')\"",
           "python3 -c \"from pathlib import Path; Path('p').unlink()\"",
           "python3 -c \"from pathlib import Path; Path('p').open('w').write('x')\"",
           "python3 -c \"import json, os; json.dump({}, open(os.path.join('a','b'), 'w'))\"",
           "cat x.py | python3 -I", "python3 -I - <<'EOF'\nimport shutil\nshutil.rmtree('x')\nEOF",
           "python3 -m pip install x", "python3 -I .claude/skills/c4-from-sources/collect.py --all",
           "python3 .cache/c4-from-sources/repos/x/manage.py",
           "find . -name '*.c4' -delete", "find . -exec rm {} \\;", "xargs rm < list",
           "curl -o projects/demo/m.c4 https://example.com", "curl -sSLo projects/demo/m.c4 https://example.com",
           "curl -X POST https://example.com", "curl -d a=b https://example.com", "wget -O x https://example.com",
           "tar -xf a.tar", "rsync -a a b", "touch x", "tee out.txt", "unzip a.zip", "gunzip a.gz",
           "sqlite3 db 'delete from x'", "sort -o out f", "uniq in out", "source x.sh",
           "awk '{print > \"/x\"}' f", "awk 'BEGIN{system(\"rm x\")}'",
           "node -e \"require('fs').writeFileSync('x','y')\"",
           "git -C projects/demo/.cache/c4-from-sources/repos/shop checkout HEAD~20",
           "git -c core.pager='rm -rf x' log", "git --no-pager push", "git push origin main",
           "git switch main", "git pull", "git revert HEAD", "git cherry-pick a", "git stash", "git branch new",
           "git tag v1", "git config user.name x", "git log --output=/x",
           "gh pr create --fill", "gh api --method=POST repos/a/b/issues",
           "gh api repos/acme/shop/issues/1/comments -f body=hi",
           "gh api graphql -f query='mutation { addStar(input:{}) { clientMutationId } }'",
           "gh workflow run deploy.yml", "gh secret set X", "gh repo clone a/b", "gh release download v1", "gh auth token",
           "glab api projects/1 -X POST", "glab ci run",
           "x=rm; $x -rf foo", "echo $(rm -rf x)", 'echo "`rm -rf x`"', "bash -c 'rm -rf x'",
           "sh -euo pipefail -c 'rm x'", "eval 'rm x'", "$'\\x72m' -rf x",
           "GIT_EXTERNAL_DIFF=evil git diff", "PAGER='rm -rf x' git log",
           "npx likec4 build -o dist", "npx likec4 format", "npx prettier --write .", "npm install",
           "echo 'unterminated"),
    ("readonly", write("projects/demo/generated/x.c4", "Edit"), BLOCK),
    # fixer: edits only generated/ (and only the files the coordinator assigned: checked in the sandbox below)
    ("fixer", write("projects/demo/generated/backend.c4", "Edit"), BLOCK),  # no assignment in this project
    ("fixer", write("projects/demo/model.c4", "Edit"), BLOCK),
    ("fixer", write("projects/demo/generated/../model.c4"), BLOCK),
    ("fixer", write(".claude/hooks/c4_guard.py"), BLOCK),
    ("fixer", write("generated/x.c4", "Edit"), BLOCK),
    ("fixer", bash("cp projects/demo/model.c4 projects/demo/generated/x.c4"), BLOCK),
    # reviewer: c4-architect, facts into projects/demo/.cache/arch-review/, report into reviews/
    ("reviewer", bash("mkdir -p projects/demo/.cache/arch-review"), ALLOW),
    ("reviewer", bash("npx likec4 export json --skip-layout -o projects/demo/.cache/arch-review/model.json"), ALLOW),
    ("reviewer", bash("python3 .claude/skills/arch-review/facts.py projects/demo/.cache/arch-review/model.json > projects/demo/.cache/arch-review/facts.md"), ALLOW),
    # the exact commands from .claude/skills/arch-review/SKILL.md «Подготовка фактов»
    ("reviewer", bash("npx likec4 export json --skip-layout -p demo projects/demo/ -o projects/demo/.cache/arch-review/model.json"), ALLOW),
    ("reviewer", bash("python3 -I .claude/skills/arch-review/facts.py projects/demo/.cache/arch-review/model.json > projects/demo/.cache/arch-review/facts.md"), ALLOW),
    ("reviewer", bash("date +%F"), ALLOW),
    ("reviewer", write("projects/demo/reviews/2026-11-28-arch-review.md"), ALLOW),
    ("reviewer", write("projects/demo/reviews/findings-latest.json"), ALLOW),
    ("reviewer", write("projects/demo/model.c4"), BLOCK),
    ("reviewer", write("projects/demo/generated/backend.c4", "Edit"), BLOCK),
    ("reviewer", bash("mkdir -p generated/new"), BLOCK),
    ("reviewer", bash("python3 .claude/skills/arch-review/facts.py > projects/demo/model.c4"), BLOCK),
    ("reviewer", bash("mkdir -p projects/demo/.cache/arch-review && rm -rf generated"), BLOCK),
    ("reviewer", bash("npx likec4 export json --skip-layout -o projects/demo/.cache/arch-review/model.json/../../../generated/x.c4"), BLOCK),
    ("reviewer", bash("python3 projects/demo/reviews/facts.py"), BLOCK),
]


def run(script, args, payload, hooks=HOOKS, cwd=ROOT, env=None):
    p = subprocess.run([sys.executable, os.path.join(hooks, script), *args], input=payload, cwd=cwd,
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "CLAUDE_PROJECT_DIR": cwd, **(env or {})})
    return p.returncode, p.stdout, p.stderr


def stdout_ok(out):
    out = out.strip()
    if not out:
        return True
    try:
        return isinstance(json.loads(out), dict)
    except ValueError:
        return False


STUB_VERIFY = '''import json, os, sys
args = sys.argv[1:]
project = args[args.index("--project") + 1]
open(os.path.join(project, "stub-calls"), "a").write(" ".join(args) + "\\n")
mode = open(os.path.join(project, "stub-mode")).read().strip() if os.path.exists(os.path.join(project, "stub-mode")) else "ok"
if mode == "crash":
    raise RuntimeError("boom in verify")
errors = [] if mode == "ok" else [
    "Связь ссылается на несуществующий элемент: a -> b (gateway-api.c4:12)",
    "Нет основания (api.c4:3): x -[calls]-> y",
    "shop: задеплоенный сервис z не вынесен на схему и не назван в строке «// Не вынесен:»",
    "C1: системы a и b связаны технически, а бизнес-связи между ними в _c1.c4 нет",
    "likec4 validate не проходит — запустите его в каталоге проекта",
]
print(json.dumps({"summary": {}, "errors": errors, "warnings": [], "info": []}))
sys.exit(1 if errors else 0)
'''


def sandbox():
    """A copy of the hooks and c4paths.py in a temporary repository, with a stub verify.py and two projects."""
    t = os.path.realpath(tempfile.mkdtemp(prefix="c4-hooks-"))
    os.makedirs(os.path.join(t, ".claude", "skills", "c4-from-sources"))
    shutil.copytree(HOOKS, os.path.join(t, ".claude", "hooks"), ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(os.path.join(SKILL, "c4paths.py"), os.path.join(t, ".claude", "skills", "c4-from-sources"))
    open(os.path.join(t, ".claude", "skills", "c4-from-sources", "verify.py"), "w").write(STUB_VERIFY)
    for p in ("demo", "other"):
        os.makedirs(os.path.join(t, "projects", p, "generated"))
        open(os.path.join(t, "projects", p, "c4-project.json"), "w").write("{}")
    os.makedirs(os.path.join(t, "elsewhere", "linked", "generated"))
    os.symlink(os.path.join(t, "elsewhere", "linked"), os.path.join(t, "projects", "linked"))
    return t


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
              f"c4_guard {mode:<8} {'allow' if want == ALLOW else 'block'}  {payload['tool_name']}: {what!r}"
              + ("" if code == want else f"  (got exit {code}: {err.strip()[:160]})"))

    # a guard must fail closed: bad input blocks instead of crashing with exit 1
    for mode in ("readonly", "fixer", "reviewer"):
        code, _, _ = run("c4_guard.py", [mode], "not json")
        check(code == BLOCK, f"c4_guard {mode:<8} fails closed on malformed input (exit {code})")
    # a write through a symlink is judged by where it leads: a link in /tmp into the repository is not /tmp
    link_dir = tempfile.mkdtemp(prefix="c4-guard-link-")
    try:
        os.symlink(os.path.join(ROOT, "README.md"), os.path.join(link_dir, "readme-link"))
        os.symlink(ROOT, os.path.join(link_dir, "repo-link"))
        for target in ("readme-link", "repo-link/README.md"):
            cmd = f"echo x > {os.path.join(link_dir, target)}"
            code, _, err = run("c4_guard.py", ["readonly"], json.dumps(bash(cmd)))
            check(code == BLOCK, f"c4_guard readonly block  symlink from /tmp into the repository: {target}"
                  + ("" if code == BLOCK else f"  (got exit {code})"))
        code, _, err = run("c4_guard.py", ["readonly"], json.dumps(bash(f"echo x > {link_dir}/plain.txt")))
        check(code == ALLOW, f"c4_guard readonly allow  plain file in /tmp next to the links (exit {code}: {err[:120]})")
    finally:
        shutil.rmtree(link_dir, ignore_errors=True)
    code, out, _ = run("c4_guard.py", ["release"], "not json")
    check(code == 0 and stdout_ok(out), f"c4_guard release never blocks, even on malformed input (exit {code})")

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
    import glob
    marker = glob.glob(os.path.join(ROOT, "projects", "*", ".cache", "c4-from-sources", "hook", f"dirty-{session}"))
    check(not marker, "c4_after_edit leaves no dirty marker for non-model files")

    # ---- behaviour, in a sandbox copy of the repository
    t = sandbox()
    try:
        H = os.path.join(t, ".claude", "hooks")
        demo = os.path.join(t, "projects", "demo")
        mk = os.path.join(demo, ".cache", "c4-from-sources", "hook", "dirty-s1")

        def hook(script, payload, env=None, args=()):
            return run(script, list(args), json.dumps(payload), hooks=H, cwd=t, env=env)

        def edit(path, agent=None, env=None):
            p = {"session_id": "s1", "tool_name": "Edit", "tool_input": {"file_path": os.path.join(t, path)}}
            if agent:
                p.update(agent_id=agent, agent_type="c4-fixer")
            code, out, _ = hook("c4_after_edit.py", p, env)
            return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""

        def stop(**extra):
            code, out, _ = hook("c4_stop.py", {"session_id": "s1", **extra})
            return json.loads(out) if out.strip() else {}

        mode = lambda m: open(os.path.join(demo, "stub-mode"), "w").write(m)  # noqa: E731
        mode("errors")
        msg = edit("projects/demo/generated/api.c4")
        check(all(x in msg for x in ("gateway-api.c4:12", "api.c4:3", "shop:", "_c1.c4")),
              "c4_after_edit: the main session sees every error")
        check(os.path.exists(mk), "c4_after_edit: the marker is projects/<name>/.cache/c4-from-sources/hook/dirty-<session>")
        msg = edit("projects/demo/generated/api.c4", agent="fixer-1")
        check("api.c4:3" in msg and "likec4 validate" in msg and "ещё 3" in msg
              and not any(x in msg for x in ("gateway-api.c4", "shop:", "_c1.c4")),
              "c4_after_edit: a fixer sees its file's errors and the model-wide ones, of the rest only the count")
        msg = edit("projects/demo/generated/backend.c4", agent="fixer-2")
        check("ещё 4" in msg and "gateway-api" not in msg and "api.c4:3" not in msg,
              "c4_after_edit: a fixer whose file is clean is not sent into other files")
        mode("crash")
        msg = edit("projects/demo/generated/api.c4")
        check("упал" in msg and "boom in verify" in msg, "c4_after_edit: a crash of verify.py is reported, with its output")
        os.remove(mk)
        mode("ok")
        check(edit("projects/demo/distribution.c4") == "" and os.path.exists(mk),
              "c4_after_edit: distribution.c4 at the project root is a model file (no prefix match on dist/)")
        os.remove(mk)
        os.makedirs(os.path.join(demo, ".cache", "x"), exist_ok=True)
        edit("projects/demo/.cache/x/foreign.c4")
        check(not os.path.exists(mk), "c4_after_edit: a .c4 inside .cache/ is not the model")
        open(os.path.join(demo, "stub-calls"), "w").close()
        edit("projects/demo/generated/api.c4", env={"C4_PROJECT": "projects/other"})
        check(os.path.getsize(os.path.join(demo, "stub-calls")) > 0 and not os.path.exists(
            os.path.join(t, "projects", "other", "stub-calls")),
            "c4_after_edit: the edited file names the project, even when C4_PROJECT names another")

        mode("errors")
        res = stop(stop_hook_active=False, background_tasks=[
            {"id": "a1", "type": "subagent", "status": "running", "agent_type": "c4-fixer"}])
        check(res == {} and os.path.exists(mk), "c4_stop: waits while background agents run (no check, marker kept)")
        res = stop(stop_hook_active=False, background_tasks=[{"id": "b1", "type": "shell", "status": "running"}])
        check(res.get("decision") == "block" and "ошибок 5" in res.get("reason", ""),
              "c4_stop: blocks on errors (a background shell such as `likec4 preview` does not postpone the check)")
        mode("crash")
        res = stop(stop_hook_active=False)
        check(res.get("decision") == "block" and "упал" in res.get("reason", "") and "ошибок 0" not in res.get("reason", ""),
              "c4_stop: a crash of verify.py is reported as a crash, not as «ошибок 0»")
        mode("errors")
        res = stop(stop_hook_active=True)
        check("systemMessage" in res and not os.path.exists(mk),
              "c4_stop: after one block it lets the stop through and clears the marker")
        check(stop(stop_hook_active=False) == {}, "c4_stop: a later turn without model edits is not blocked again")
        open(mk, "w").close()
        mode("ok")
        check(stop(stop_hook_active=False) == {} and not os.path.exists(mk), "c4_stop: a clean model clears the marker")

        # one file, one fixer: the first fixer to edit a file holds it until his Stop hook releases it
        def guard(path, agent, tool="Edit"):
            p = {"session_id": "s1", "tool_name": tool, "tool_input": {"file_path": os.path.join(t, path)}, "agent_id": agent}
            return hook("c4_guard.py", p, args=("fixer",))[0]

        def assign(project, files):
            d = os.path.join(t, "projects", project, ".cache", "c4-from-sources", "hook")
            os.makedirs(d, exist_ok=True)
            json.dump({"files": files}, open(os.path.join(d, "assign.json"), "w"))

        check(guard("projects/demo/generated/a.c4", "A") == BLOCK, "c4_guard fixer: no files assigned — no edit")
        assign("demo", ["generated/a.c4", "generated/b.c4"])
        assign("linked", ["generated/x.c4"])
        check(guard("projects/demo/generated/_c1.c4", "A") == BLOCK,
              "c4_guard fixer: a file of generated/ that was not assigned (C1 at the C2 stage)")
        check(guard("projects/other/generated/a.c4", "A") == BLOCK, "c4_guard fixer: another project, nothing assigned there")
        check(guard("projects/demo/generated/a.c4", "A") == ALLOW, "c4_guard fixer: the first fixer takes the file")
        check(guard("projects/demo/generated/a.c4", "A") == ALLOW, "c4_guard fixer: and keeps editing it")
        check(guard("projects/demo/generated/a.c4", "B") == BLOCK, "c4_guard fixer: another fixer cannot edit that file")
        check(guard("projects/demo/generated/b.c4", "B") == ALLOW, "c4_guard fixer: but can edit his own")
        code, out, _ = hook("c4_guard.py", {"session_id": "s1", "agent_id": "A"}, args=("release",))
        check(code == 0 and stdout_ok(out), "c4_guard release: exit 0 on the fixer's stop")
        check(guard("projects/demo/generated/a.c4", "B") == ALLOW, "c4_guard fixer: a released file can be taken")
        check(guard("projects/linked/generated/x.c4", "C") == ALLOW,
              "c4_guard fixer: a project directory that is a symlink still allows its generated/")
        check(guard("elsewhere/linked/model.c4", "C") == BLOCK, "c4_guard fixer: but not the rest of that project")
        code, _, _ = hook("c4_guard.py", {"tool_name": "Bash", "tool_input": {"command": "echo x > out.txt"}, "cwd": t},
                          args=("readonly",))
        check(code == BLOCK, "c4_guard: a repository under /tmp does not make its own files temporary")
    finally:
        shutil.rmtree(t, ignore_errors=True)

    # ---- verify.py reads the forms of the DSL that the likec4-dsl skill teaches (the hooks rely on it)
    sys.dont_write_bytecode = True  # no __pycache__ inside the skill directory
    sys.path.insert(0, SKILL)
    from verify import parse_model
    d = tempfile.mkdtemp(prefix="c4-parse-")
    try:
        files = {
            "model.c4": "specification {\n  element system\n  element container\n}\nmodel {\n"
                        "  crm = system \"CRM\" {\n    description \"Customer relations\"\n  }\n"
                        "  system billing 'Billing' { description 'Bills' }\n"
                        "  erp = system 'ERP' // основание: где-то\n}\n",
            "shop.c4": "model {\n  shop = system 'Shop' {\n    api = container {\n      title 'shop-api'\n"
                       "      -[calls]-> crm \"sync\" // основание: shop:src/a.py:post(\n    }\n  }\n"
                       "  shop.api -> billing { title 'charge'; technology 'REST' }\n"
                       "  shop.api -[calls]-> erp 'GET https://erp/x' // проверить // основание: shop:a:b\n}\n",
        }
        for name, text in files.items():
            open(os.path.join(d, name), "w").write(text)
        el, rels, broken = parse_model([os.path.join(d, n) for n in files])
        got = {(r["src"], r["kind"], r["dst"], r["label"]) for r in rels}
        check({"crm", "billing", "erp", "shop", "shop.api"} <= set(el) and el["shop.api"]["title"] == "shop-api",
              "verify.py parse_model: double quotes, `kind id 'title'`, a comment after an element, a title in the body")
        check(got == {("shop.api", "calls", "crm", "sync"), ("shop.api", "plain", "billing", "charge"),
                      ("shop.api", "calls", "erp", "GET https://erp/x")} and not broken,
              "verify.py parse_model: an implicit source, a one-line body, `//` inside a label")
        r = next(r for r in rels if r["dst"] == "erp")
        check(r["review"] and r["cite"] == "shop:a:b", "verify.py parse_model: `// проверить // основание:` after the label")
    finally:
        shutil.rmtree(d, ignore_errors=True)

    # ---- secrets inside a value are masked whatever the variable is called (the digest is read by agents)
    from collect import mask
    got = [mask(v) for v in ("host=db.internal user=app password=SYNTHETIC_PASSWORD",
                             "https://api.internal/v1?token=SYNTHETIC_TOKEN",
                             "jdbc:sqlserver://h:1433;databaseName=orders;password=SYNTHETIC",
                             "postgres://app:SYNTHETIC@db.internal/orders")]
    check(not any("SYNTHETIC" in g for g in got) and all("internal" in g or "h:1433" in g for g in got),
          "collect.mask: password in a key=value DSN, token in a query, password in JDBC and in a URL")
    check(mask("host=db.internal dbname=orders") == "host=db.internal dbname=orders",
          "collect.mask: a DSN without credentials stays as it is")

    # ---- verify.py: a telemetry snapshot holds facts, not data (sources.md «Как читать телеметрию»)
    import collect
    import verify
    d = tempfile.mkdtemp(prefix="c4-telemetry-")
    try:
        os.makedirs(os.path.join(d, "sources", "obs"))
        open(os.path.join(d, "sources", "obs", "edges.md"), "w").write(
            "shop.api -> erp.example.com: HTTP POST /orders — 120 за 7d (tempo)\n")
        open(os.path.join(d, "sources", "obs", "callers.md"), "w").write(
            "/admin/users <- hr-bot (user jane@example.com): 3 за 7d\n"
            "/hook <- partner: Authorization: Bearer abc\n"
            "/x <- https://user:pw@erp.example.com/api\n")
        saved = collect.SOURCES
        collect.SOURCES = [{"id": "obs", "type": "telemetry"}, {"id": "wiki", "type": "docs"}]
        leaks = verify.telemetry_leaks(d)
        collect.SOURCES = saved
        check(len(leaks) == 3 and all("callers.md" in x for x in leaks),
              f"verify.telemetry_leaks: mail, auth header and credentials in a URL — errors; facts stay ({len(leaks)} found)")
        check(verify.TRUST_BY_TYPE.get("telemetry") == "confirmed", "verify: telemetry of production is a confirmed source")
    finally:
        shutil.rmtree(d, ignore_errors=True)

    # ---- facts.py: the arrow is the initiator, the data may go the other way
    sys.path.insert(0, os.path.join(ROOT, ".claude", "skills", "arch-review"))
    from facts import payload

    def rel_(s, t, kind, title):
        return {"source": {"model": s}, "target": {"model": t}, "kind": kind, "title": title}
    check(payload(rel_("dwh.etl", "shop.db", "data", "чтение: orders")) == ("shop.db", "dwh.etl")
          and payload(rel_("dwh.etl", "shop.db", "data", "запись: stock")) == ("dwh.etl", "shop.db")
          and payload(rel_("dwh.etl", "shop.api", "calls", "заказы")) is None,
          "facts.py payload: ETL reading a base is not a flow out of DWH; unknown stays unknown")

    print(f"\nhook tests: {'all passed' if not failed else f'{failed} failed'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
