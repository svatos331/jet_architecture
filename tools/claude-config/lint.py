#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6"]
# ///
"""Lint .claude/ (skills, subagents, hooks) against the official Claude Code docs.

    uv run tools/claude-config/lint.py            # errors fail (exit 1), warnings are shown
    uv run tools/claude-config/lint.py --strict   # warnings fail too

Sources of the rules (each rule names its doc):
  skills    https://code.claude.com/docs/en/skills
  subagents https://code.claude.com/docs/en/sub-agents
  hooks     https://code.claude.com/docs/en/hooks
Project rules (ORCH-*) keep the orchestration consistent: who launches whom, who may write where.
Rule ids and what they mean: tools/claude-config/RULES.md.
"""
import json
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CLAUDE = os.path.join(ROOT, ".claude")

# --- facts from the docs -----------------------------------------------------------------------
SKILL_FIELDS = {"name", "description", "when_to_use", "argument-hint", "arguments", "disable-model-invocation",
                "user-invocable", "allowed-tools", "disallowed-tools", "model", "effort", "context", "agent",
                "background", "hooks", "paths", "shell", "metadata", "license", "compatibility"}
AGENT_FIELDS = {"name", "description", "tools", "disallowedTools", "model", "permissionMode", "maxTurns",
                "autoCompactWindow", "skills", "mcpServers", "hooks", "memory", "background", "omitClaudeMd",
                "effort", "isolation", "color", "initialPrompt", "experimental"}
EFFORT = {"low", "medium", "high", "xhigh", "max"}
MODELS = {"sonnet", "opus", "haiku", "fable", "inherit"}
PERMISSION_MODES = {"default", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan", "manual"}
COLORS = {"red", "blue", "green", "yellow", "purple", "orange", "pink", "cyan"}
TOOLS = {"Agent", "AskUserQuestion", "Bash", "Edit", "Glob", "Grep", "LS", "Monitor", "MultiEdit", "NotebookEdit",
         "NotebookRead", "PowerShell", "Read", "SendMessage", "Skill", "TaskStop", "TodoWrite", "ToolSearch",
         "WebFetch", "WebSearch", "Write"}
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
EVENTS = {"SessionStart", "Setup", "UserPromptSubmit", "UserPromptExpansion", "PreSkillShellCommand", "PreToolUse",
          "PermissionRequest", "PermissionDenied", "PostToolUse", "PostToolUseFailure", "PostToolBatch",
          "InstructionsLoaded", "CwdChanged", "FileChanged", "WorktreeCreate", "WorktreeRemove", "PreCompact",
          "PostCompact", "PreModelSwitch", "PostModelSwitch", "SessionEnd", "Notification", "MessageDisplay",
          "SubagentStart", "SubagentStop", "TaskCreated", "TaskCompleted", "Stop", "StopFailure", "TeammateIdle",
          "ConfigChange", "DirectoryAdded", "Elicitation", "ElicitationResult"}
NO_MATCHER = {"UserPromptSubmit", "PostToolBatch", "MessageDisplay", "TaskCreated", "TaskCompleted", "Stop",
              "TeammateIdle", "CwdChanged", "WorktreeCreate", "WorktreeRemove"}
TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest", "PermissionDenied"}
HANDLER_FIELDS = {
    "command": {"command", "args", "async", "asyncRewake", "shell", "onFailure"},
    "http": {"url", "headers", "allowedEnvVars", "onFailure"},
    "mcp_tool": {"server", "tool", "input", "onFailure"},
    "prompt": {"prompt", "model"},
    "agent": {"prompt", "model"},
}
HANDLER_REQUIRED = {"command": "command", "http": "url", "mcp_tool": "tool", "prompt": "prompt", "agent": "prompt"}
HANDLER_COMMON = {"type", "if", "timeout", "statusMessage", "once"}
DESC_CAP = 1536          # skills: description + when_to_use, truncated in the listing
SKILL_MAX_LINES = 500    # skills: "Keep SKILL.md under 500 lines"
# paths a skill may mention that do not exist yet: outputs, caches, user-supplied
GENERATED_PREFIXES = (".cache/", "reviews/", "dist/", "/tmp", "/private/tmp", "node_modules/", "~", "$")

findings = []


def report(sev, rule, path, line, msg):
    findings.append((sev, rule, os.path.relpath(path, ROOT), line, msg))


def frontmatter(path, rule):
    """(dict | None, body, body_start_line). Reports a broken frontmatter under `rule`."""
    text = open(path, encoding="utf-8").read()
    if not text.startswith("---\n"):
        report("error", rule, path, 1, "frontmatter must start on line 1 with '---' (otherwise it is read as body)")
        return None, text, 1
    end = text.find("\n---", 4)
    if end < 0:
        report("error", rule, path, 1, "frontmatter has no closing '---'")
        return None, text, 1
    raw = text[4:end]
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        report("error", rule, path, (mark.line + 2) if mark else 1,
               f"frontmatter is not valid YAML ({getattr(e, 'problem', e)}); Claude Code then loads it with NO fields. "
               "Quote values that contain ': '")
        return None, text[end + 4:], raw.count("\n") + 3
    if not isinstance(data, dict):
        report("error", rule, path, 1, "frontmatter must be a YAML mapping")
        return None, text[end + 4:], raw.count("\n") + 3
    return data, text[end + 4:], raw.count("\n") + 3


def as_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v]
    return [x.strip() for x in re.split(r"[,\s]+(?![^()]*\))", str(v)) if x.strip()]


def bad_name_chars(name):
    return (re.search(r"[\x00-\x1f\x7f​-‏‪-‮⁦-⁩<>]", name)
            or name != name.strip() or "  " in name or " " in name)


# --- hooks ---------------------------------------------------------------------------------------
def check_hooks(hooks, where, origin):
    """hooks: the `hooks` mapping (settings.json or frontmatter). origin: 'settings' | 'agent' | 'skill'."""
    if not isinstance(hooks, dict):
        report("error", "HOOK-SHAPE", where, 1, "`hooks` must be a mapping of event -> list of matcher groups")
        return
    for event, groups in hooks.items():
        if event not in EVENTS:
            report("error", "HOOK-EVENT", where, 1, f"unknown hook event `{event}` (hooks reference)")
            continue
        if origin == "settings" and event == "Stop":
            pass  # main session only; subagents fire SubagentStop
        if not isinstance(groups, list):
            report("error", "HOOK-SHAPE", where, 1, f"{event}: must be a list of matcher groups")
            continue
        for g in groups:
            if not isinstance(g, dict) or "hooks" not in g:
                report("error", "HOOK-SHAPE", where, 1, f"{event}: each group needs a `hooks` list")
                continue
            extra = set(g) - {"matcher", "hooks"}
            if extra:
                report("error", "HOOK-SHAPE", where, 1, f"{event}: unknown group field(s) {sorted(extra)}")
            m = g.get("matcher")
            if m not in (None, "", "*"):
                if event in NO_MATCHER:
                    report("warning", "HOOK-MATCHER", where, 1,
                           f"{event} does not support matchers; `{m}` is silently ignored")
                try:
                    re.compile(m)
                except re.error as e:
                    report("error", "HOOK-MATCHER", where, 1, f"{event}: matcher `{m}` is not a valid regex ({e})")
                if event in TOOL_EVENTS:
                    for part in re.split(r"[|,]", m):
                        part = part.strip()
                        if part and re.fullmatch(r"\w+", part) and part not in TOOLS:
                            report("warning", "HOOK-MATCHER", where, 1,
                                   f"{event}: matcher names unknown tool `{part}` (typo? it never matches)")
            for h in g.get("hooks") or []:
                check_handler(h, event, where)


def check_handler(h, event, where):
    if not isinstance(h, dict):
        report("error", "HOOK-HANDLER", where, 1, f"{event}: handler must be a mapping")
        return
    t = h.get("type")
    if t not in HANDLER_FIELDS:
        report("error", "HOOK-HANDLER", where, 1, f"{event}: handler type `{t}` is not one of {sorted(HANDLER_FIELDS)}")
        return
    extra = set(h) - HANDLER_COMMON - HANDLER_FIELDS[t]
    if extra:
        report("error", "HOOK-HANDLER", where, 1, f"{event}: unknown field(s) {sorted(extra)} for type `{t}`")
    if not h.get(HANDLER_REQUIRED[t]):
        report("error", "HOOK-HANDLER", where, 1, f"{event}: type `{t}` needs `{HANDLER_REQUIRED[t]}`")
    to = h.get("timeout")
    if to is not None and (not isinstance(to, (int, float)) or to <= 0):
        report("error", "HOOK-HANDLER", where, 1, f"{event}: timeout must be a positive number of seconds")
    if t == "command" and h.get("command"):
        check_command(h["command"], event, where)


SCRIPT_RE = re.compile(r"\$\{?CLAUDE_PROJECT_DIR\}?/([^\"'\s]+)")


def check_command(cmd, event, where):
    scripts = SCRIPT_RE.findall(cmd)
    if not scripts and re.search(r"(^|\s)\.{0,2}/?[\w.-]+/[\w./-]+\.(py|sh|js|ts)\b", cmd):
        report("warning", "HOOK-PATH", where, 1,
               f"{event}: script path is relative to the cwd; use \"$CLAUDE_PROJECT_DIR/...\" (hooks reference)")
    for rel in scripts:
        path = os.path.join(ROOT, rel)
        HOOK_SCRIPTS_USED.add(os.path.realpath(path))
        if not os.path.isfile(path):
            report("error", "HOOK-SCRIPT", where, 1, f"{event}: hook script `{rel}` does not exist")
        elif path.endswith(".py"):
            try:
                compile(open(path, encoding="utf-8").read(), path, "exec")
            except SyntaxError as e:
                report("error", "HOOK-SCRIPT", path, e.lineno or 1, f"hook script does not compile: {e.msg}")


HOOK_SCRIPTS_USED = set()


def write_guarded(hooks, tools):
    """Which of `tools` are covered by a PreToolUse command hook in this frontmatter."""
    covered = set()
    for g in (hooks or {}).get("PreToolUse") or []:
        if not isinstance(g, dict) or not any(isinstance(h, dict) and h.get("type") == "command"
                                              for h in g.get("hooks") or []):
            continue
        m = g.get("matcher") or "*"
        for t in tools:
            if m == "*" or re.fullmatch(m, t) or t in re.split(r"[|,]", m):
                covered.add(t)
    return covered


# --- skills --------------------------------------------------------------------------------------
def check_skills(agents):
    skills = {}
    sdir = os.path.join(CLAUDE, "skills")
    for name in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
        d = os.path.join(sdir, name)
        if not os.path.isdir(d):
            continue
        f = os.path.join(d, "SKILL.md")
        if not os.path.isfile(f):
            report("error", "SKILL-FILE", d, 1, "skill directory without SKILL.md (it will not load)")
            continue
        if name.lower() == "synced" or name.startswith("anthropic-skills") or bad_name_chars(name):
            report("error", "SKILL-NAME", f, 1, f"directory name `{name}` is reserved or has forbidden characters")
        fm, body, body_line = frontmatter(f, "SKILL-FRONTMATTER")
        skills[name] = {"dir": d, "fm": fm or {}, "text": open(f, encoding="utf-8").read()}
        lines = len(open(f, encoding="utf-8").read().splitlines())  # a final newline ends the last line, it adds none
        if lines > SKILL_MAX_LINES:
            report("error", "SKILL-SIZE", f, 1, f"SKILL.md has {lines} lines; docs: keep it under {SKILL_MAX_LINES}, "
                                                 "move reference material to separate files")
        if fm is None:
            continue
        for k in sorted(set(fm) - SKILL_FIELDS):
            report("error", "SKILL-FIELD", f, 1, f"unknown frontmatter field `{k}` (silently ignored: typo?)")
        n = fm.get("name")
        if n is not None and (str(n) != name):
            report("error", "SKILL-NAME", f, 1, f"`name: {n}` differs from the directory `{name}`")
        if n is not None and bad_name_chars(str(n)):
            report("error", "SKILL-NAME", f, 1, "name has forbidden characters (control, zero-width, bidi, <, >, extra spaces)")
        desc = str(fm.get("description") or "").strip()
        if not desc:
            report("error", "SKILL-DESC", f, 1, "no `description`: Claude cannot tell when to use the skill")
        total = len(desc) + len(str(fm.get("when_to_use") or ""))
        if total > DESC_CAP:
            report("error", "SKILL-DESC", f, 1, f"description + when_to_use = {total} chars; the listing truncates at {DESC_CAP}")
        if fm.get("effort") is not None and fm["effort"] not in EFFORT:
            report("error", "SKILL-FIELD", f, 1, f"effort `{fm['effort']}` not in {sorted(EFFORT)}")
        if fm.get("context") is not None and fm["context"] != "fork":
            report("error", "SKILL-FIELD", f, 1, "context accepts only `fork`")
        if fm.get("agent") and fm.get("context") != "fork":
            report("warning", "SKILL-FIELD", f, 1, "`agent` only applies with `context: fork`")
        if fm.get("agent") and fm["agent"] not in agents and fm["agent"] not in ("general-purpose", "Explore", "Plan"):
            report("error", "SKILL-FIELD", f, 1, f"agent `{fm['agent']}` is not defined in .claude/agents/")
        if fm.get("shell") is not None and fm["shell"] not in ("bash", "powershell"):
            report("error", "SKILL-FIELD", f, 1, "shell must be `bash` or `powershell`")
        if fm.get("compatibility") is not None and len(str(fm["compatibility"])) > 500:
            report("error", "SKILL-FIELD", f, 1, "compatibility is limited to 500 characters")
        if fm.get("metadata") is not None and not isinstance(fm["metadata"], dict):
            report("warning", "SKILL-FIELD", f, 1, "metadata must be a map; other values are dropped")
        if fm.get("hooks") is not None:
            check_hooks(fm["hooks"], f, "skill")
        check_refs(f, body, body_line, d)
    return skills


REF_RE = re.compile(r"`([^`\s<>*{}|]+?\.(?:md|py|sh|tmpl|tsv|json|c4|yaml|yml))`|\]\(([^)\s#]+?)\)")


_NAMES = None


def project_names():
    """Every file name in the project (outputs in .cache/ included: skills name what they produce)."""
    global _NAMES
    if _NAMES is None:
        _NAMES = {f for dp, dn, fs in os.walk(ROOT) for f in fs
                  if not dn.__setitem__(slice(None), [d for d in dn if d not in ("node_modules", ".git")])}
    return _NAMES


def check_refs(path, body, body_line, base):
    """Local files a skill/agent tells Claude to read must exist."""
    in_fence = False
    for i, line in enumerate(body.split("\n"), start=body_line):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in REF_RE.finditer(line):
            ref = m.group(1) or m.group(2)
            if re.match(r"[a-z]+:", ref) or ref.startswith(GENERATED_PREFIXES) or re.search(r"YYYY|<|\$", ref):
                continue
            candidates = [os.path.join(base, ref), os.path.join(ROOT, ref), os.path.join(CLAUDE, ref)]
            if "/" not in ref and (ref in project_names() or ref.startswith(".") and ref.count(".") == 2):
                continue  # bare file name that exists somewhere in the project, or a bare extension like `.c4.tmpl`
            if not any(os.path.exists(c) for c in candidates):
                report("warning", "REF-MISSING", path, i, f"mentions `{ref}`, which does not exist")


# --- agents --------------------------------------------------------------------------------------
def check_agents():
    agents = {}
    adir = os.path.join(CLAUDE, "agents")
    for fn in sorted(os.listdir(adir)) if os.path.isdir(adir) else []:
        if not fn.endswith(".md"):
            continue
        f = os.path.join(adir, fn)
        fm, body, body_line = frontmatter(f, "AGENT-FRONTMATTER")
        stem = fn[:-3]
        agents[stem] = {"file": f, "fm": fm or {}, "body": body, "text": open(f, encoding="utf-8").read()}
        if fm is None:
            continue
        for k in sorted(set(fm) - AGENT_FIELDS):
            report("error", "AGENT-FIELD", f, 1, f"unknown frontmatter field `{k}` (fields are camelCase; unknown ones are ignored)")
        n = str(fm.get("name") or "")
        if not n:
            report("error", "AGENT-NAME", f, 1, "`name` is required")
        elif ":" in n or n.startswith("-") or len(n) > 256:
            report("error", "AGENT-NAME", f, 1, "name cannot contain ':', start with '-', or exceed 256 chars")
        elif n != stem:
            report("error", "AGENT-NAME", f, 1, f"name `{n}` differs from the file name `{stem}`")
        if not str(fm.get("description") or "").strip():
            report("error", "AGENT-DESC", f, 1, "`description` is required: it is how Claude decides to delegate")
        tools = as_list(fm.get("tools"))
        for t in tools:
            base_t = t.split("(")[0]
            if base_t not in TOOLS and not base_t.startswith("mcp__"):
                report("warning", "AGENT-TOOLS", f, 1, f"unknown tool `{t}` (if nothing resolves the agent fails to launch)")
        model = fm.get("model")
        if model is not None and model not in MODELS and not str(model).startswith("claude-"):
            report("error", "AGENT-FIELD", f, 1, f"model `{model}` is not an alias, `inherit` or a claude-* id")
        for key, allowed in (("permissionMode", PERMISSION_MODES), ("color", COLORS), ("effort", EFFORT),
                             ("memory", {"user", "project", "local"}), ("isolation", {"worktree"})):
            if fm.get(key) is not None and fm[key] not in allowed:
                report("error", "AGENT-FIELD", f, 1, f"{key} `{fm[key]}` not in {sorted(allowed)}")
        if fm.get("permissionMode") == "bypassPermissions":
            report("warning", "AGENT-SAFETY", f, 1, "permissionMode bypassPermissions: every call runs unchecked")
        if fm.get("hooks") is not None:
            check_hooks(fm["hooks"], f, "agent")
        # ORCH-GUARD: an invariant ("writes only X", "read-only") must be held by a hook, not by prose
        effective = set(TOOLS) if not tools else {t.split("(")[0] for t in tools}
        effective -= {t.split("(")[0] for t in as_list(fm.get("disallowedTools"))}
        if fm.get("memory"):
            effective |= {"Read", "Write", "Edit"}
        risky = (effective & WRITE_TOOLS) | (effective & {"Bash"})
        missing = risky - write_guarded(fm.get("hooks"), risky)
        if missing:
            report("error", "ORCH-GUARD", f, 1,
                   f"can use {sorted(missing)} without a PreToolUse guard; put the agent's write limits into a hook "
                   "(.claude/hooks/c4_guard.py has readonly / fixer / reviewer modes)")
        check_refs(f, body, body_line, CLAUDE)
    return agents


# --- orchestration -------------------------------------------------------------------------------
def check_orchestration(agents, skills):
    skill_text = {n: s["text"] + "".join(open(os.path.join(dp, x), encoding="utf-8", errors="ignore").read()
                                          for dp, _, fs in os.walk(s["dir"]) if "__pycache__" not in dp
                                          for x in fs if x.endswith((".md", ".tmpl")))
                  for n, s in skills.items()}
    claude_md = os.path.join(ROOT, "CLAUDE.md")
    root_text = open(claude_md, encoding="utf-8").read() if os.path.isfile(claude_md) else ""
    if not root_text:
        report("warning", "ORCH-MAP", claude_md, 1, "no CLAUDE.md: nothing tells a session how skills, agents and hooks fit together")
    for name, a in agents.items():
        desc = str(a["fm"].get("description") or "")
        launchers = [s for s in skills if re.search(rf"(?<![\w-]){re.escape(s)}(?![\w-])", desc)]
        for s in launchers:
            if not re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", skill_text[s]):
                report("error", "ORCH-LINK", a["file"], 1,
                       f"description says skill `{s}` launches it, but that skill never names `{name}`")
        users = [s for s, t in skill_text.items() if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", t)]
        if not users and name not in root_text:
            report("warning", "ORCH-ORPHAN", a["file"], 1, "no skill and no CLAUDE.md mentions this agent: who launches it?")
        if root_text and name not in root_text:
            report("warning", "ORCH-MAP", claude_md, 1, f"CLAUDE.md orchestration map does not mention agent `{name}`")
        for s in as_list(a["fm"].get("skills")):
            if s not in skills:
                report("error", "AGENT-SKILLS", a["file"], 1, f"preloads skill `{s}`, which does not exist")
            elif skills[s]["fm"].get("disable-model-invocation") in (True, "true"):
                report("error", "AGENT-SKILLS", a["file"], 1, f"skill `{s}` has disable-model-invocation and cannot be preloaded")
    if root_text:
        for s in skills:
            if s not in root_text:
                report("warning", "ORCH-MAP", claude_md, 1, f"CLAUDE.md orchestration map does not mention skill `{s}`")
    # hook scripts nobody runs
    hdir = os.path.join(CLAUDE, "hooks")
    for fn in sorted(os.listdir(hdir)) if os.path.isdir(hdir) else []:
        p = os.path.realpath(os.path.join(hdir, fn))
        if fn.endswith((".py", ".sh", ".js", ".ts")) and p not in HOOK_SCRIPTS_USED:
            report("warning", "HOOK-ORPHAN", p, 1, "hook script is not referenced by any settings or frontmatter hook")


def check_settings():
    for fn in ("settings.json", "settings.local.json"):
        f = os.path.join(CLAUDE, fn)
        if not os.path.isfile(f):
            continue
        try:
            data = json.load(open(f, encoding="utf-8"))
        except ValueError as e:
            report("error", "SETTINGS-JSON", f, 1, f"not valid JSON: {e}")
            continue
        if "hooks" in data:
            check_hooks(data["hooks"], f, "settings")


def main():
    strict = "--strict" in sys.argv
    check_settings()
    agents = check_agents()
    skills = check_skills(agents)
    check_orchestration(agents, skills)
    errors = [x for x in findings if x[0] == "error"]
    for sev, rule, path, line, msg in sorted(findings, key=lambda x: (x[0] != "error", x[2], x[3])):
        print(f"{'ERROR  ' if sev == 'error' else 'warning'} {rule:<17} {path}:{line}: {msg}")
    warns = len(findings) - len(errors)
    print(f"\nclaude-config lint: {len(agents)} agents, {len(skills)} skills — {len(errors)} errors, {warns} warnings")
    sys.exit(1 if errors or (strict and warns) else 0)


if __name__ == "__main__":
    main()
