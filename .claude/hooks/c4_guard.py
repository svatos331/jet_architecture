#!/usr/bin/env python3
"""PreToolUse guard for the c4-* agents (declared in their .claude/agents/*.md frontmatter).

    c4_guard.py readonly   — Bash: read-only commands only (c4-verifier, c4-researcher, c4-auditor)
    c4_guard.py fixer      — Edit/Write: only the files of projects/<name>/generated/ that the coordinator assigned
                             to this stage (.cache/c4-from-sources/hook/assign.json), and a file another fixer
                             is editing stays his until he finishes; Bash: as readonly (c4-fixer)
    c4_guard.py reviewer   — Edit/Write: only files under projects/<name>/reviews/; Bash: as readonly, plus the
                             arch-review fact preparation that writes into projects/<name>/.cache/arch-review/
    c4_guard.py release    — the fixer's Stop (SubagentStop) hook: frees the files the fixer held

Bash is checked against an allowlist. The command is split into simple commands the way the shell does it
(quotes, `;` `&&` `||` `|` `&`, newlines, subshells, `$(…)`, backticks, here-documents), and each one must be a
known read-only form: a program from READ_ONLY, or one of the programs checked argument by argument (git, gh, glab,
curl, python, node, perl, npx likec4, sed, awk, find, xargs, sh -c …). Output may be redirected only to /dev/null,
to another descriptor or into the temporary directory. Anything else is blocked: an unknown program, `$VAR` in the
place of a program, a write flag, a redirect into a file. This stops the usual ways an agent writes; it is not a
sandbox — code that hides a write (a computed name in Python) is not seen.

Exit code 2 blocks the tool call; the reason on stderr goes back to the agent. Any failure blocks too (exit 1
would let the call through).
"""
import codecs
import json
import os
import re
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:  # not on POSIX: the file ownership of fixers is then not locked between processes
    fcntl = None

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_REAL = os.path.realpath(REPO)
PROJECTS = os.path.join(REPO, "projects")
WRITE_DIRS = {"fixer": "generated", "reviewer": "reviews"}
TMP_ROOTS = tuple(sorted({"/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", tempfile.gettempdir(),
                          os.path.realpath(tempfile.gettempdir())}))
OWNER_TTL = 30 * 60  # a fixer that has not edited a file for this long no longer holds it


class Blocked(Exception):
    pass


# ---------- shell lexer ----------

OPS = sorted(["&>>", "<<<", "<<-", ";;&", ">>", "<<", "&&", "||", ";;", ";&", "|&", "&>", ">&", "<&", "<>", ">|",
              ">", "<", "|", "&", ";", "(", ")", "\n"], key=len, reverse=True)
SEPARATORS = {";", "&&", "||", "|", "|&", "&", "\n", "(", ")", ";;", ";&", ";;&"}


def take_sub(s, i):
    """The command inside `…`, $(…), <(…) or >(…) starting at s[i]; returns (inner, index after it)."""
    if s[i] == "`":
        j = i + 1
        while j < len(s) and s[j] != "`":
            j += 2 if s[j] == "\\" else 1
        if j >= len(s):
            raise Blocked("незакрытая обратная кавычка")
        return s[i + 1:j], j + 1
    depth, j, q = 1, i + 2, None
    while j < len(s):
        c = s[j]
        if q:
            if c == "\\" and q == '"':
                j += 2
                continue
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "\\":
            j += 2
            continue
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return s[i + 2:j], j + 1
        j += 1
    raise Blocked("незакрытая скобка $( … )")


def lex(s):
    """Tokens of a shell command: [kind, text, quoted, heredoc body]; kind is "w" (word) or "op".
    Also returns the commands found inside substitutions — they are checked like the outer one."""
    toks, subs, pending = [], [], []
    word, have, quoted = [], False, False
    i, n = 0, len(s)

    def flush():
        nonlocal word, have, quoted
        if have:
            tok = ["w", "".join(word), quoted, None]
            toks.append(tok)
            if pending and pending[-1][0] is None and len(toks) >= 2 and toks[-2][:2] in (["op", "<<"], ["op", "<<-"]):
                pending[-1] = (tok, pending[-1][1])  # the delimiter of the here-document just opened
        word, have, quoted = [], False, False

    def heredocs(i):
        """Read the bodies of the here-documents opened on the line that just ended."""
        for tok, strip in pending:
            if tok is None:  # `<<` without a word: simple_commands reports it
                continue
            delim, lines = tok[1], []
            while i < n:
                j = s.find("\n", i)
                line = s[i:] if j < 0 else s[i:j]
                i = n if j < 0 else j + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                lines.append(line)
            tok[3] = "\n".join(lines)
            if not tok[2]:  # an unquoted delimiter: the shell expands $(…) and `…` in the body
                k = 0
                while k < len(tok[3]):
                    if tok[3].startswith("$(", k) or tok[3][k] == "`":
                        inner, k = take_sub(tok[3], k)
                        subs.append(inner)
                    else:
                        k += 1
        pending.clear()
        return i

    while i < n:
        c = s[i]
        if c in " \t\r":
            flush()
            i += 1
        elif c == "\\":
            if s.startswith("\\\n", i):
                i += 2
                continue
            if i + 1 < n:
                word.append(s[i + 1])
                have = quoted = True
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise Blocked("незакрытая кавычка")
            word.append(s[i + 1:j])
            have = quoted = True
            i = j + 1
        elif s.startswith("$'", i):  # ANSI-C quoting: decode, so `$'\x72m'` is seen as rm
            j, buf = i + 2, []
            while j < n and s[j] != "'":
                buf.append(s[j:j + 2] if s[j] == "\\" else s[j])
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise Blocked("незакрытая кавычка")
            try:
                word.append(codecs.decode("".join(buf), "unicode_escape"))
            except UnicodeError:
                word.append("".join(buf))
            have = quoted = True
            i = j + 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and s[j] != '"':
                if s[j] == "\\" and j + 1 < n and s[j + 1] in '"\\$`\n':
                    if s[j + 1] != "\n":
                        buf.append(s[j + 1])
                    j += 2
                elif s[j] == "`" or s.startswith("$(", j):
                    inner, j = take_sub(s, j)
                    subs.append(inner)
                    buf.append("$(…)")
                else:
                    buf.append(s[j])
                    j += 1
            if j >= n:
                raise Blocked("незакрытая кавычка")
            word.append("".join(buf))
            have = quoted = True
            i = j + 1
        elif c == "`" or s.startswith(("$(", "<(", ">("), i):
            inner, i = take_sub(s, i)
            if inner.startswith("(") and inner.endswith(")"):  # $(( arithmetic )): only substitutions inside count
                k = 0
                while k < len(inner):
                    if inner.startswith("$(", k) or inner[k] == "`":
                        sub, k = take_sub(inner, k)
                        subs.append(sub)
                    else:
                        k += 1
                word.append("0")
            else:
                subs.append(inner)
                word.append("/dev/fd/63" if c in "<>" else "$(…)")
            have = True
        elif c == "#" and not have:
            j = s.find("\n", i)
            i = n if j < 0 else j
        else:
            op = next((o for o in OPS if s.startswith(o, i)), None)
            if not op:
                word.append(c)
                have = True
                i += 1
                continue
            if op[0] in "<>" and have and not quoted and "".join(word).isdigit():  # 2>file, 1>>file, 2>&1
                fd = "".join(word)
                word, have = [], False
                toks.append(["op", fd + op, False, None])
            else:
                flush()
                toks.append(["op", op, False, None])
            i += len(op)
            if op in ("<<", "<<-"):
                pending.append((None, op == "<<-"))
            if op == "\n" and pending:
                i = heredocs(i)
    flush()
    if pending:
        heredocs(n)
    return toks, subs


def simple_commands(toks):
    cmds, cur = [], dict(words=[], redirs=[], heredocs=[])
    i = 0
    while i < len(toks):
        kind, text, _, body = toks[i]
        if kind == "op" and text in SEPARATORS:
            if cur["words"] or cur["redirs"]:
                cmds.append(cur)
            cur = dict(words=[], redirs=[], heredocs=[])
            i += 1
        elif kind == "op":
            if i + 1 >= len(toks) or toks[i + 1][0] != "w":
                raise Blocked(f"перенаправление `{text}` без цели")
            if text in ("<<", "<<-"):
                cur["heredocs"].append(toks[i + 1][3] or "")
            else:
                cur["redirs"].append((text, toks[i + 1][1]))
            i += 2
        else:
            cur["words"].append(text)
            i += 1
    if cur["words"] or cur["redirs"]:
        cmds.append(cur)
    return cmds


# ---------- paths ----------

class Ctx:
    def __init__(self, mode, cwd):
        self.mode, self.cwd = mode, cwd


def norm(p, ctx):
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        if not ctx.cwd:
            return None
        p = os.path.join(ctx.cwd, p)
    return os.path.normpath(p)


def under(p, root):
    return p == root or p.startswith(root + os.sep)


def in_tmp(p):
    """Inside the temporary directory, and not inside this repository (which may itself live under /tmp).
    The real path counts too: a symlink in /tmp may point into the repository."""
    if not p:
        return False
    real = os.path.realpath(p)
    return any(under(p, r) for r in TMP_ROOTS) and any(under(real, r) for r in TMP_ROOTS) \
        and not under(p, REPO) and not under(real, REPO_REAL)


def arch_review(p, *tail):
    """p is projects/<name>/.cache/arch-review[/tail] of some company project."""
    if not p:
        return False
    rel = os.path.relpath(p, PROJECTS).split(os.sep)
    if not (len(rel) == 3 + len(tail) and rel[0] not in ("..", ".", "") and rel[1:3] == [".cache", "arch-review"]
            and rel[3:] == list(tail)):
        return False
    # a symlink inside .cache/arch-review/ must not lead out of it
    return under(os.path.realpath(p), os.path.realpath(os.path.join(PROJECTS, rel[0], ".cache", "arch-review")))


# ---------- the checks ----------

READ_ONLY = {
    "cat", "head", "tail", "wc", "cut", "tr", "paste", "join", "comm", "column", "nl", "fold", "rev", "tac", "expand",
    "unexpand", "fmt", "strings", "od", "hexdump", "diff", "cmp", "grep", "egrep", "fgrep", "zgrep", "zcat", "gzcat",
    "bzcat", "xzcat", "zstdcat", "ls", "stat", "du", "df", "realpath", "readlink", "basename", "dirname", "pwd", "md5",
    "md5sum", "shasum", "sha1sum", "sha256sum", "sha512sum", "cksum", "jq", "ag", "ack", "look", "numfmt",
    "echo", "printf", "true", "false", "test", "[", "[[", ":", "cd", "pushd", "popd", "dirs", "unset", "set", "shopt",
    "read", "return", "exit", "break", "continue", "shift", "wait", "jobs", "type", "which", "whereis", "hash",
    "getopts", "let", "sleep", "seq", "expr", "date", "cal", "uname", "whoami", "id", "groups", "printenv", "locale",
    "nproc", "getconf", "sw_vers", "ulimit", "umask", "ps", "pgrep", "lsof", "uptime", "bc", "for", "select", "case",
    "esac", "fi", "done", "}", "]]",
}
PREFIX_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"}  # the command follows them
SAFE_ENV = {"C4_PROJECT", "IFS", "LANG", "LANGUAGE", "TZ", "NO_COLOR", "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "COLUMNS",
            "LINES", "TERM", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "GH_HOST", "GH_REPO",
            "GIT_TERMINAL_PROMPT", "GH_PROMPT_DISABLED", "GLAB_NO_PROMPT"}
PAGER_ENV = {"PAGER", "GIT_PAGER", "GH_PAGER", "GLAB_PAGER", "MANPAGER"}


def check_assignment(word):
    name, _, value = word.partition("=")
    if name in SAFE_ENV or name.startswith("LC_"):
        return
    if name in PAGER_ENV and value in ("", "cat", "less", "more"):
        return
    if name.lower().startswith("npm_config_"):  # npm reads its settings from the environment in any case
        raise Blocked(f"переменная {name} меняет настройки npm (например, script-shell)")
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name):  # a shell variable of the command itself, not an environment knob
        return
    raise Blocked(f"переменная {name} перед командой может подменить поведение программы")


def check_redirects(cmd, ctx, allowed=None):
    for op, target in cmd["redirs"]:
        base = op.lstrip("0123456789")
        if base in ("<", "<<<", "<&"):
            continue
        if base in (">&", "<&") and re.fullmatch(r"\d+-?|-", target):
            continue  # duplicate or close a descriptor: 2>&1
        if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"):
            continue
        p = norm(target, ctx)
        if in_tmp(p) or (allowed and p == allowed):
            continue
        raise Blocked(f"перенаправление `{op} {target}` пишет в файл")


def short_letters(args, stop=""):
    """Letters of the short options in `args` (`-sSLo` -> sSLo); a letter from `stop` takes the rest as its value."""
    out = []
    for a in args:
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for ch in a[1:]:
                out.append(ch)
                if ch in stop:
                    break
    return "".join(out)


def check(cmd_text, ctx, depth=0):
    """Check a whole command line."""
    if depth > 6:
        raise Blocked("слишком глубокая вложенность команд")
    toks, subs = lex(cmd_text)
    for sub in subs:
        check(sub, ctx, depth + 1)
    for cmd in simple_commands(toks):
        check_simple(cmd, ctx, depth)


def check_simple(cmd, ctx, depth):
    words = list(cmd["words"])
    while words and words[0] in PREFIX_WORDS:
        words.pop(0)
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        check_assignment(words.pop(0))
    allowed = None  # the reviewer writes the facts of arch-review: facts.py > projects/<name>/.cache/arch-review/facts.md
    if ctx.mode == "reviewer" and words and re.fullmatch(r"python[\d.]*", os.path.basename(words[0])) and any(
            os.path.basename(w) == "facts.py" for w in words):
        allowed = next((t for t in (norm(target, ctx) for _, target in cmd["redirs"]) if arch_review(t, "facts.md")), None)
    check_redirects(cmd, ctx, allowed)
    if words:
        check_program(words, cmd, ctx, depth)


def check_program(words, cmd, ctx, depth):
    prog = words[0]
    if "$" in prog or "`" in prog:
        raise Blocked(f"программа задана подстановкой ({prog}) — не видно, что запускается")
    name, args = os.path.basename(prog), words[1:]
    if name in ("cd", "pushd", "popd"):
        # after a cd the directory is no longer known (it may have been in a subshell): relative paths that would
        # be written to are then blocked, absolute ones are judged as they are
        ctx.cwd = None
        return
    if name in READ_ONLY:
        return
    checker = CHECKERS.get(name) or (check_python if re.fullmatch(r"python[\d.]*", name) else None)
    if checker:
        return checker(name, args, cmd, ctx, depth)
    if name.endswith(".py"):  # a script run directly (shebang)
        return check_script(prog, args, ctx)
    raise Blocked(f"`{name}` нет в списке команд для чтения")


def recurse(words, cmd, ctx, depth):
    if words:
        check_program(words, dict(cmd, redirs=[]), ctx, depth + 1)


def chk_export(name, args, cmd, ctx, depth):
    for a in args:
        if "=" in a and not a.startswith("-"):
            check_assignment(a)


def chk_env(name, args, cmd, ctx, depth):
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-i", "-", "-0", "-v", "--ignore-environment", "--null"):
            i += 1
        elif a in ("-u", "--unset"):
            i += 2
        elif a.startswith("--unset="):
            i += 1
        elif a.startswith("-"):
            raise Blocked(f"env {a}")
        elif "=" in a:
            check_assignment(a)
            i += 1
        else:
            break
    recurse(args[i:], cmd, ctx, depth)


def chk_wrapper(name, args, cmd, ctx, depth):
    """nice, timeout, command, builtin, exec, stdbuf: options, then the command."""
    i = 0
    if name == "command" and args[:1] and args[0] in ("-v", "-V"):
        return
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-n", "-s", "-k", "--signal", "--kill-after", "-a", "-i", "-o", "-e") else 1
    if name == "timeout" and i < len(args):
        i += 1  # the duration
    recurse(args[i:], cmd, ctx, depth)


def chk_shell(name, args, cmd, ctx, depth):
    i = 0
    while i < len(args) and args[i].startswith(("-", "+")):
        a = args[i]
        letters = a[1:] if not a.startswith("--") else ""
        takes = 1 + letters.count("o")  # -o NAME, and -euo NAME
        if "c" in letters:
            code_at = i + takes
            if code_at >= len(args):
                raise Blocked(f"{name} -c без команды")
            return check(args[code_at], ctx, depth + 1)
        i += takes
    if i >= len(args) and cmd["heredocs"]:
        for body in cmd["heredocs"]:
            check(body, ctx, depth + 1)
        return
    raise Blocked(f"{name}: запуск скрипта или команд из stdin — не видно, что выполняется")


def chk_eval(name, args, cmd, ctx, depth):
    check(" ".join(args), ctx, depth + 1)


def chk_xargs(name, args, cmd, ctx, depth):
    i = 0
    with_value = {"-n", "-L", "-P", "-s", "-d", "-E", "-I", "-a", "--max-args", "--max-lines", "--max-procs",
                  "--delimiter", "--eof", "--replace", "--arg-file", "--max-chars"}
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in with_value else 1
    recurse(args[i:] or ["echo"], cmd, ctx, depth)


def chk_find(name, args, cmd, ctx, depth):
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls"):
            raise Blocked(f"find {a} удаляет или пишет файлы")
        if a in ("-exec", "-execdir", "-ok", "-okdir"):
            j = i + 1
            while j < len(args) and args[j] not in (";", "+"):
                j += 1
            recurse([("x" if w == "{}" else w) for w in args[i + 1:j]], cmd, ctx, depth)
            i = j
        i += 1


def chk_fd(name, args, cmd, ctx, depth):
    if any(a in ("-x", "--exec", "-X", "--exec-batch") or a.startswith(("--exec=", "--exec-batch=")) for a in args):
        raise Blocked("fd --exec запускает команды")


def chk_rg(name, args, cmd, ctx, depth):
    if any(a == "--pre" or a.startswith("--pre=") for a in args):
        raise Blocked("rg --pre запускает команду на каждом файле")


def chk_sed(name, args, cmd, ctx, depth):
    scripts, i, have_e = [], 0, False
    while i < len(args):
        a = args[i]
        if a in ("--in-place",) or a.startswith("--in-place="):
            raise Blocked("sed --in-place меняет файл")
        if a in ("-f", "--file") or a.startswith("--file="):
            raise Blocked("sed -f: скрипт из файла не виден")
        if a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
            have_e = True
        elif a == "--expression":
            scripts.append(args[i + 1] if i + 1 < len(args) else "")
            have_e = True
            i += 1
        elif a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                if ch == "i":
                    raise Blocked("sed -i меняет файл")
                if ch == "f":
                    raise Blocked("sed -f: скрипт из файла не виден")
                if ch == "e":
                    rest = a[k + 1:]
                    if rest:
                        scripts.append(rest)
                    else:
                        scripts.append(args[i + 1] if i + 1 < len(args) else "")
                        i += 1
                    have_e = True
                    break
                if ch == "l":
                    if not a[k + 1:]:
                        i += 1
                    break
        elif not a.startswith("-") and not have_e and not scripts:
            scripts.append(a)
        i += 1
    for s in scripts:  # `w file` writes, `e` and the s///e flag run a command
        if sed_writes(s):
            raise Blocked("sed: команда w/W/e или флаг s///w, s///e в скрипте пишет файл или запускает команду")


SED_S = re.compile(r"s([^\s\\\w])((?:\\.|(?!\1)[^\n])*)\1((?:\\.|(?!\1)[^\n])*)\1([^;\n}]*)")
SED_Y = re.compile(r"y([^\s\\\w])((?:\\.|(?!\1)[^\n])*)\1((?:\\.|(?!\1)[^\n])*)\1")
SED_ADDR = re.compile(r"/(?:\\.|[^/\n])*/[IM]*|\\([^\n])(?:\\.|(?!\1)[^\n])*\1[IM]*")


def sed_writes(script):
    """A w, W or e command, or an s command with the w or e flag, whatever its delimiter (s|a|b|w f)."""
    for m in SED_S.finditer(script):
        if re.match(r"[gpIiMm0-9]*[we]", m.group(4).strip()):
            return True
    rest = SED_ADDR.sub(" ", SED_Y.sub(" ", SED_S.sub(" ", script)))
    return bool(re.search(r"(?:^|[;\n{}\s0-9$!,~+])[wWe](?:\s|$|;|})", rest))


def awk_writes(prog):
    if re.search(r"\bsystem\s*\(|\|\s*&|\|\s*getline", prog):
        return True
    s = re.sub(r'"(?:\\.|[^"\\])*"', '""', prog)
    prev = None
    while prev != s:
        prev, s = s, re.sub(r"\([^()]*\)", "()", s)
    return any(re.search(r">|\|", m.group(1)) for m in re.finditer(r"\bprintf?\b([^;{}\n]*)", s))


AWK_FLAGS = {"--posix", "-P", "--traditional", "-c", "--re-interval", "-r", "--characters-as-bytes", "-b",
             "--sandbox", "-S", "--non-decimal-data", "-n", "--bignum", "-M", "--lint", "-L", "--use-lc-numeric", "-N",
             "--version", "-V", "--help", "-h", "--"}


def chk_awk(name, args, cmd, ctx, depth):
    """Options by an allowlist: gawk --profile/-p, --pretty-print/-o, --dump-variables/-d write files,
    -f, -i, -l, -E, --load load code. The program (first argument or -e/--source) is checked for writes."""
    i, have_prog = 0, False
    while i < len(args):
        a = args[i]
        key = a.split("=", 1)[0]
        if a in ("-F", "-v", "--assign", "--field-separator"):
            i += 2
            continue
        if key in ("--assign", "--field-separator") or (a[:2] in ("-F", "-v") and len(a) > 2):
            i += 1
            continue
        if a in ("-e", "--source") or key == "--source":
            prog = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if awk_writes(prog):
                raise Blocked(f"{name}: print > файл, | команда или system() в программе")
            have_prog = True
            i += 1 if "=" in a else 2
            continue
        if a.startswith("-") and a != "-":
            if a not in AWK_FLAGS:
                raise Blocked(f"{name} {key}: параметр пишет файлы или подгружает код (разрешены -F, -v, -e и флаги разбора)")
            i += 1
            continue
        if not have_prog and awk_writes(a):
            raise Blocked(f"{name}: print > файл, | команда или system() в программе")
        return


def chk_sort(name, args, cmd, ctx, depth):
    if any(a.startswith(("--output", "--compress-program")) for a in args) or "o" in short_letters(args, "ktSTo"):
        raise Blocked("sort -o пишет файл")


def chk_uniq(name, args, cmd, ctx, depth):
    pos, i = [], 0
    while i < len(args):
        if args[i] in ("-f", "-s", "-w"):
            i += 2
            continue
        if not args[i].startswith("-") or args[i] == "-":
            pos.append(args[i])
        i += 1
    if len(pos) > 1:
        raise Blocked("uniq ВХОД ВЫХОД пишет файл")


def chk_opt_block(*bad):
    def chk(name, args, cmd, ctx, depth):
        for a in args:
            if a in bad or any(a.startswith(b + "=") for b in bad if b.startswith("--")):
                raise Blocked(f"{name} {a} пишет файл")
    return chk


def chk_xxd(name, args, cmd, ctx, depth):
    if len([a for a in args if not a.startswith("-")]) > 1:
        raise Blocked("xxd ВХОД ВЫХОД пишет файл")


def chk_unzip(name, args, cmd, ctx, depth):
    letters = short_letters(args)
    if not set(letters) & set("lvZtpc") or "d" in letters:
        raise Blocked("unzip распаковывает файлы (можно -l, -p, -t)")


def chk_compress(name, args, cmd, ctx, depth):
    letters = short_letters(args)
    if not (set(letters) & set("clt") or any(a in ("--stdout", "--to-stdout", "--list", "--test") for a in args)):
        raise Blocked(f"{name} меняет файлы на месте (можно -c, -l, -t)")


TAR_LETTERS = set("txOvzjJZaqf")  # list, extract to stdout, verbose, decompression, archive file
TAR_LONGS = {"--list", "--extract", "--get", "--to-stdout", "--verbose", "--gzip", "--gunzip", "--ungzip", "--bzip2",
             "--xz", "--zstd", "--lzma", "--auto-compress", "--fast-read", "--wildcards", "--no-wildcards",
             "--anchored", "--no-anchored", "--ignore-case", "--no-ignore-case", "--force-local"}
TAR_LONGS_VALUE = {"--file", "--exclude", "--include"}


def chk_tar(name, args, cmd, ctx, depth):
    """tar -t and tar -xO only, by an allowlist of options: others run programs (--use-compress-program, -I,
    --checkpoint-action, --to-command, --rsh-command, -F) or write files (-g, --index-file)."""
    letters, files, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            key = a.split("=", 1)[0]
            if key in TAR_LONGS_VALUE:
                if key == "--file":
                    files.append(a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else ""))
                i += 1 if "=" in a else 2
                continue
            if a not in TAR_LONGS:
                raise Blocked(f"tar {key}: разрешены только -t и -xO с параметрами чтения")
            letters += {"--list": "t", "--extract": "x", "--get": "x", "--to-stdout": "O"}.get(a, "")
        elif a.startswith("-") and len(a) > 1 or (i == 0 and a and not a.startswith("-")):
            cluster = a[1:] if a.startswith("-") else a
            for k, ch in enumerate(cluster):
                if ch not in TAR_LETTERS:
                    raise Blocked(f"tar -{ch}: разрешены только -t и -xO с параметрами чтения")
                letters.append(ch)
                if ch == "f":
                    rest = cluster[k + 1:]
                    if rest and a.startswith("-"):
                        files.append(rest)
                    else:
                        files.append(args[i + 1] if i + 1 < len(args) else "")
                        i += 1
                    break
        i += 1
    if "t" not in letters and "x" not in letters:
        raise Blocked("tar: разрешены только -t (список) и -xO (в stdout)")
    if "x" in letters and "O" not in letters:
        raise Blocked("tar -x распаковывает файлы (можно -t или -xO)")
    if any(":" in f for f in files) and "--force-local" not in args:
        raise Blocked("tar -f host:file запускает удалённую команду (rsh)")


def chk_mkdir(name, args, cmd, ctx, depth):
    dirs = [a for a in args if not a.startswith("-")]
    if any(a not in ("-p", "-v", "--parents", "--verbose") for a in args if a.startswith("-")) or not dirs:
        raise Blocked("mkdir: только -p")
    for d in dirs:
        p = norm(d, ctx)
        if in_tmp(p) or (ctx.mode == "reviewer" and arch_review(p)):
            continue
        raise Blocked(f"mkdir {d}: каталоги — только во временном каталоге"
                      + (" или в projects/<имя>/.cache/arch-review/" if ctx.mode == "reviewer" else ""))


def chk_mktemp(name, args, cmd, ctx, depth):
    for a in args:
        if not a.startswith("-") and not in_tmp(norm(a, ctx)):
            raise Blocked("mktemp: шаблон вне временного каталога")


def chk_tee(name, args, cmd, ctx, depth):
    for a in args:
        if not a.startswith("-") and a != "/dev/null" and not in_tmp(norm(a, ctx)):
            raise Blocked(f"tee {a} пишет файл")


# --- git, gh, glab, curl

GIT_GLOBAL_VALUE = {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
GIT_GLOBAL_FLAG = {"--no-pager", "-P", "-p", "--paginate", "--bare", "--no-replace-objects", "--literal-pathspecs",
                   "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-optional-locks",
                   "--no-lazy-fetch", "--no-advice"}
GIT_READ = {"log", "show", "diff", "blame", "annotate", "grep", "ls-files", "ls-tree", "ls-remote", "rev-parse",
            "rev-list", "cat-file", "describe", "shortlog", "status", "name-rev", "merge-base", "for-each-ref",
            "show-ref", "show-branch", "count-objects", "whatchanged", "cherry", "range-diff", "diff-tree",
            "diff-files", "diff-index", "check-ignore", "check-attr", "check-ref-format", "var", "verify-commit",
            "verify-tag", "fsck", "help", "version", "fetch", "branch", "tag", "remote", "config", "stash",
            "worktree", "reflog", "notes", "submodule"}
LISTING = {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}


def chk_git(name, args, cmd, ctx, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a, key = args[i], args[i].split("=", 1)[0]
        if key in ("-c", "--config-env", "--exec-path") or (a.startswith("-c") and len(a) > 2):
            raise Blocked("git -c / --config-env / --exec-path: настройки git могут запустить команду")
        if key in GIT_GLOBAL_VALUE:
            i += 1 if "=" in a else 2
        elif a in GIT_GLOBAL_FLAG:
            i += 1
        elif a in ("--version", "--help", "-h", "-v", "--html-path", "--man-path", "--info-path"):
            return
        else:
            raise Blocked(f"git {a}: неизвестный глобальный параметр")
    if i >= len(args):
        return
    sub, rest = args[i], args[i + 1:]
    opts = [a.split("=", 1)[0] for a in rest if a.startswith("-")]
    pos = [a for a in rest if not a.startswith("-")]
    bad = f"git {sub} {' '.join(rest)}".strip() + " меняет репозиторий или клон"
    if sub not in GIT_READ:
        raise Blocked(bad)
    if sub in ("log", "show", "diff", "whatchanged", "range-diff", "diff-tree", "diff-index", "diff-files") \
            and "--output" in opts:
        raise Blocked(f"git {sub} --output пишет файл")
    if sub == "grep" and ("-O" in opts or "--open-files-in-pager" in opts):
        raise Blocked("git grep -O запускает программу")
    if sub in ("fetch", "ls-remote") and ("--upload-pack" in opts or (sub == "ls-remote" and "-u" in opts)):
        raise Blocked(f"git {sub} --upload-pack запускает программу")
    if sub == "branch":
        writes = {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u",
                  "--set-upstream-to", "--unset-upstream", "--edit-description", "-t", "--track", "--no-track",
                  "--create-reflog"}
        if set(opts) & writes or (pos and not set(opts) & LISTING):
            raise Blocked(bad)
    if sub == "tag":
        writes = {"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-u", "--local-user", "-f", "--force",
                  "-m", "--message", "-F", "--file", "-e", "--edit", "--create-reflog"}
        if set(opts) & writes or (pos and not set(opts) & LISTING):
            raise Blocked(bad)
    if sub == "remote" and pos and pos[0] not in ("show", "get-url"):
        raise Blocked(bad)
    if sub == "config":
        reads = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "--get-color",
                 "--get-colorbool"}
        if not (set(opts) & reads or (pos[:1] and pos[0] in ("get", "list"))
                or (len(pos) == 1 and not set(opts) - {"--global", "--local", "--system", "--show-origin", "-z",
                                                       "--null", "--type", "--default", "--name-only"})):
            raise Blocked(bad)
    if sub == "stash" and not (pos[:1] and pos[0] in ("list", "show")):
        raise Blocked(bad)
    if sub == "worktree" and pos[:1] != ["list"]:
        raise Blocked(bad)
    if sub == "reflog" and pos[:1] and pos[0] in ("expire", "delete", "drop", "write"):
        raise Blocked(bad)
    if sub == "notes" and pos[:1] and pos[0] not in ("list", "show"):
        raise Blocked(bad)
    if sub == "submodule" and pos[:1] and pos[0] not in ("status", "summary"):
        raise Blocked(bad)


def check_api(tool, rest):
    """`gh api` / `glab api`: GET only. Fields (-f/-F/--input) switch the method to POST unless -X GET is given."""
    method, fields, texts, endpoint, i = None, False, [], None, 0
    with_value = {"-q", "--jq", "-t", "--template", "--hostname", "-p", "--preview", "--cache", "-R", "--repo"}
    while i < len(rest):
        a = rest[i]
        nxt = rest[i + 1] if i + 1 < len(rest) else ""
        if a in ("-X", "--method"):
            method, i = nxt, i + 2
            continue
        if a.startswith("--method="):
            method = a.split("=", 1)[1]
        elif a.startswith("-X") and len(a) > 2:
            method = a[2:]
        elif a in ("-f", "-F", "--field", "--raw-field", "--input"):
            fields = True
            texts.append(nxt)
            i += 2
            continue
        elif a.startswith(("--field=", "--raw-field=", "--input=")) or (a[:2] in ("-f", "-F") and len(a) > 2):
            fields = True
            texts.append(a)
        elif a in ("-H", "--header") or a.startswith("--header="):
            if "method-override" in (nxt if "=" not in a else a).lower():
                raise Blocked(f"{tool} api: заголовок X-HTTP-Method-Override")
            if "=" not in a:
                i += 2
                continue
        elif a in with_value:
            i += 2
            continue
        elif not a.startswith("-") and endpoint is None:
            endpoint = a
        i += 1
    m = (method or "").upper()
    if m and m not in ("GET", "HEAD"):
        raise Blocked(f"{tool} api -X {m}: запись во внешнюю систему")
    if endpoint == "graphql":
        if any(re.search(r"\bmutation\b", t) for t in texts + rest):
            raise Blocked(f"{tool} api graphql: mutation меняет данные")
        return
    if fields and not m:
        raise Blocked(f"{tool} api с полями (-f/-F/--input) шлёт POST — для чтения добавь -X GET")


GH_READ = {"pr": {"view", "list", "diff", "checks", "status"}, "issue": {"view", "list", "status"},
           "repo": {"view", "list"}, "release": {"view", "list"}, "run": {"view", "list", "watch"},
           "workflow": {"view", "list"}, "label": {"list"}, "cache": {"list"}, "gist": {"view", "list"},
           "org": {"list"}, "ruleset": {"view", "list", "check"}, "project": {"view", "list", "item-list", "field-list"},
           "variable": {"list", "get"}, "secret": {"list"}, "auth": {"status"}, "search": None, "status": None}
GLAB_READ = {"mr": {"view", "list", "diff"}, "issue": {"view", "list"}, "repo": {"view", "list"},
             "ci": {"view", "list", "status", "trace", "get"}, "pipeline": {"view", "list", "status", "trace", "get"},
             "release": {"view", "list"}, "variable": {"list", "get"}, "label": {"list"}, "auth": {"status"},
             "milestone": {"view", "list"}, "snippet": {"view", "list"}}


def chk_hosting(name, args, cmd, ctx, depth):
    groups = GH_READ if name == "gh" else GLAB_READ
    if not args or args[0] in ("--version", "--help", "-h", "version", "help"):
        return
    sub, rest = args[0], args[1:]
    if sub == "api":
        return check_api(name, rest)
    if sub not in groups:
        raise Blocked(f"{name} {sub}: запись во внешнюю систему или в файлы")
    if groups[sub] is None:
        return
    verb, i = None, 0
    while i < len(rest):
        if rest[i] in ("-R", "--repo"):
            i += 2
            continue
        if not rest[i].startswith("-"):
            verb = rest[i]
            break
        i += 1
    if verb not in groups[sub]:
        raise Blocked(f"{name} {sub} {verb or ''}: запись во внешнюю систему или в файлы — разрешено только чтение")


def chk_curl(name, args, cmd, ctx, depth):
    get = "-G" in args or "--get" in args
    method = None
    longs_write = ("--output-dir", "--remote-name", "--remote-name-all", "--dump-header", "--cookie-jar",
                   "--upload-file", "--json", "--form", "--form-string", "--config", "--trace", "--trace-ascii",
                   "--stderr", "--libcurl", "--create-dirs", "--etag-save", "--hsts", "--alt-svc")
    i = 0
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a.startswith("--"):
            key, _, val = a.partition("=")
            if key == "--output":
                if (val or nxt) != "/dev/null" and not in_tmp(norm(val or nxt, ctx)):
                    raise Blocked("curl --output: только во временный каталог")
            elif key in longs_write or (key.startswith("--data") and not get):
                raise Blocked(f"curl {key} пишет файл или шлёт данные")
            elif key == "--request":
                method = val or nxt
            elif key == "--write-out" and "%output{" in (val or nxt):
                raise Blocked("curl --write-out %output{…} пишет файл")
        elif a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                value = a[k + 1:] or nxt
                if ch == "o":
                    if (value) != "/dev/null" and not in_tmp(norm(value, ctx)):
                        raise Blocked("curl -o: только во временный каталог")
                    break
                if ch in "OcTFK" or (ch == "d" and not get):
                    raise Blocked(f"curl -{ch} пишет файл или шлёт данные")
                if ch == "D" and value != "-":
                    raise Blocked("curl -D пишет заголовки в файл")
                if ch == "X":
                    method = value
                if ch == "w" and "%output{" in value:
                    raise Blocked("curl -w %output{…} пишет файл")
                if ch in "AbCdDeEHmPQrtuUwxXyYz":
                    break
        i += 1
    if method and method.upper() not in ("GET", "HEAD"):
        raise Blocked(f"curl -X {method}: запись во внешнюю систему")


# --- interpreters

PY_WRITE = re.compile(
    r"\.write_(?:text|bytes)\s*\(|\.(?:touch|unlink|rmdir|mkdir|rename|symlink_to|hardlink_to|link_to|chmod|lchmod)\s*\("
    r"|\bos\.(?:remove|unlink|rmdir|removedirs|rename|renames|replace|makedirs|mkdir|symlink|link|truncate|ftruncate"
    r"|chmod|lchmod|chown|lchown|chflags|mkfifo|mknod|system|popen|exec\w*|spawn\w*|posix_spawn\w*|fork\w*|kill\w*"
    r"|startfile|write|putenv|fdopen|pwrite\w*|writev|sendfile|copy_file_range|splice)\b|\bshutil\b|\bsubprocess\b"
    r"|\bpty\b|\b__import__\b|\bimportlib\b|\bctypes\b|\bsqlite3\b|\bFileIO\b|\bmmap\b|\bdbm\b|\bshelve\b"
    r"|\.extract(?:all)?\s*\(|\b(?:exec|eval|compile)\s*\(|\b__builtins__\b|\bbuiltins\b")
PY_MODULE_OPEN = {"io", "codecs", "gzip", "bz2", "lzma", "tarfile", "builtins", "zipfile"}  # open(file, mode)
JS_WRITE = re.compile(
    r"\b(?:writeFile|appendFile|createWriteStream|unlink|rmSync|rmdir|mkdir|mkdtemp|rename|copyFile|cpSync|symlink"
    r"|truncate|chmod|chown|utimes|lchmod|lchown)\w*\s*\(|\bfs(?:\.promises)?\.(?:open|write|rm|cp|link)\w*\s*\("
    r"|child_process|\bprocess\.(?:binding|dlopen)\b|\bworker_threads\b")
PERL_WRITE = re.compile(r"\b(?:unlink|rename|mkdir|rmdir|symlink|link|chmod|chown|truncate|utime|system|exec|fork|kill"
                        r"|sysopen)\b|`|\bqx\b|\bopen\b[^;]*?['\"]\s*(?:\+?>|\+<|\||-\|)")
RUBY_WRITE = re.compile(r"File\.(?:write|delete|unlink|rename|symlink|link|chmod|chown|truncate)|FileUtils|IO\.(?:write|popen"
                        r"|sysopen)|\b(?:system|exec|spawn)\b|`|%x|Dir\.(?:mkdir|rmdir|delete|unlink)|\bOpen3\b|\bPTY\b"
                        r"|File\.(?:open|new)\s*\(?[^)\n]*,\s*['\"][rbt]*[wa+]")


def call_args(code, j):
    """Top-level arguments of the call whose `(` is at code[j]."""
    args, buf, depth, q, k = [], [], 0, None, j + 1
    while k < len(code):
        c = code[k]
        if q:
            buf.append(c)
            if c == "\\":
                buf.append(code[k + 1:k + 2])
                k += 2
                continue
            if code.startswith(q, k):
                buf.append(q[1:])
                k += len(q)
                q = None
                continue
        elif c in "'\"":
            q = c * 3 if code.startswith(c * 3, k) else c
            buf.append(q)
            k += len(q)
            continue
        elif c in "([{":
            depth += 1
            buf.append(c)
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 0:
            args.append("".join(buf).strip())
            buf = []
        else:
            buf.append(c)
        k += 1
    args.append("".join(buf).strip())
    return [a for a in args if a]


def writes_mode(arg):
    """A file mode argument that writes (a literal with w/a/x/+, or something that is not a literal)."""
    arg = re.sub(r"^mode\s*=\s*", "", arg)
    m = re.fullmatch(r"[rbuRBU]*(['\"])(.*)\1", arg, re.S)
    return bool(re.search(r"[wax+]", m.group(2))) if m else True


def check_py_code(code):
    m = PY_WRITE.search(code)
    if m:
        raise Blocked(f"python: `{m.group(0).strip()}` пишет, удаляет или запускает команды")
    for m in re.finditer(r"\b(open|ZipFile|TarFile)\s*\(", code):
        args = call_args(code, m.end() - 1)
        method = code[:m.start()].rstrip().endswith(".")
        recv = re.search(r"(\w+)\s*\.\s*$", code[:m.start()])
        recv = recv.group(1) if method and recv else None
        if recv == "os":
            if re.search(r"O_(WRONLY|RDWR|CREAT|APPEND|TRUNC)", " ".join(args[1:2])):
                raise Blocked("python: os.open на запись")
            continue
        positional = [a for a in args if not re.match(r"^\w+\s*=(?!=)", a)]
        mode = next((a for a in args if re.match(r"^mode\s*=", a)), None)
        if mode is None:
            # builtin open(file, mode), io.open/gzip.open/ZipFile(file, mode); a method — Path(p).open(mode)
            idx = 0 if method and m.group(1) == "open" and recv not in PY_MODULE_OPEN else 1
            mode = positional[idx] if len(positional) > idx else None
        if mode is not None and writes_mode(mode):
            raise Blocked(f"python: {m.group(1)}(…) на запись")


SCRIPTS = {  # the scripts an agent may run, by their place in this repository (a same-named file elsewhere is not one)
    ".claude/skills/c4-from-sources/verify.py", ".claude/skills/c4-from-sources/rels.py",
    ".claude/skills/arch-review/facts.py", "tools/claude-config/lint.py", "tools/claude-config/test_hooks.py",
}


def check_script(path, args, ctx):
    base = os.path.basename(path)
    if base == "collect.py":
        raise Blocked("collect.py клонирует репозитории и пишет сводки — его запускает координатор")
    full = norm(path, ctx)
    known = {os.path.realpath(os.path.join(REPO, s)) for s in SCRIPTS}
    if not full or os.path.realpath(full) not in known:
        raise Blocked(f"python {path}: чужой или неизвестный скрипт (разрешены только штатные: "
                      f"{', '.join(sorted(SCRIPTS))}) — разбор делай через python3 -I -c или here-документ")
    if base == "rels.py" and (len(args) != 2 or args[0] != "diff"):
        raise Blocked("rels.py snapshot пишет снимок — его делает координатор; агенту — только rels.py diff ИМЯ")


JSON_TOOL_FLAGS = {"--sort-keys", "--tab", "--no-indent", "--compact", "--no-ensure-ascii", "--json-lines", "-h", "--help"}


def check_json_tool(rest):
    """json.tool [options] [infile [outfile]]: the second file is opened for writing."""
    pos, k = [], 0
    while k < len(rest):
        a = rest[k]
        if a == "--indent":
            k += 2
            continue
        if a.startswith("-") and a != "-":
            if a not in JSON_TOOL_FLAGS and not a.startswith("--indent="):
                raise Blocked(f"python -m json.tool {a}: неизвестный параметр")
        else:
            pos.append(a)
        k += 1
    if len(pos) > 1:
        raise Blocked("python -m json.tool ВХОД ВЫХОД пишет файл — только один входной файл или stdin")


def check_python(name, args, cmd, ctx, depth):
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-":
            break
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            letters = a[1:]
            for k, ch in enumerate(letters):
                if ch == "c":
                    code = letters[k + 1:] or (args[i + 1] if i + 1 < len(args) else "")
                    return check_py_code(code)
                if ch == "m":
                    attached = bool(letters[k + 1:])
                    mod = letters[k + 1:] or (args[i + 1] if i + 1 < len(args) else "")
                    if mod != "json.tool":
                        raise Blocked(f"python -m {mod}: запускается модуль — разрешён только json.tool")
                    return check_json_tool(args[i + (1 if attached else 2):])
                if ch in "WX":
                    if not letters[k + 1:]:
                        i += 1
                    break
            i += 1
            continue
        if a.startswith("--"):
            if a in ("--version", "--help"):
                return
            i += 1
            continue
        return check_script(a, args[i + 1:], ctx)
    if cmd["heredocs"]:
        for body in cmd["heredocs"]:
            check_py_code(body)
        return
    # no -c, -m, script or here-document: python reads its code from stdin (`… | python3`), and it is not visible
    raise Blocked("python читает код из stdin — его не видно; пиши код в -c или в here-документ")


def inline_code(args, letters, longs):
    """The code of -e (or another option from `letters`/`longs`): (True, code) or (False, None)."""
    for k, a in enumerate(args):
        if a in longs:
            return True, args[k + 1] if k + 1 < len(args) else ""
        if a.startswith(tuple(f + "=" for f in longs)):
            return True, a.split("=", 1)[1]
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            for j, ch in enumerate(a[1:], 1):
                if ch in letters:
                    return True, a[j + 1:] or (args[k + 1] if k + 1 < len(args) else "")
    return False, None


def check_interpreter(name, args, cmd, rx, letters, longs):
    """node, perl, ruby: the code of -e (and the like) or of a here-document is checked; scripts are not run."""
    found, code = inline_code(args, letters, longs)
    bodies = [code] if found else cmd["heredocs"] if not [a for a in args if not a.startswith("-")] else None
    if found or bodies:
        for body in bodies:
            m = rx.search(body)
            if m:
                raise Blocked(f"{name}: `{m.group(0).strip()}` пишет, удаляет или запускает команды")
        return
    if args[:1] and args[0] in ("--version", "-v", "-V", "--help", "-h"):
        return
    raise Blocked(f"{name}: запуск скрипта — разрешён только код в -e без записи")


def chk_node(name, args, cmd, ctx, depth):
    if any(a in ("-r", "--require", "--import", "--loader", "--experimental-loader") for a in args):
        raise Blocked("node --require/--import подгружает код")
    check_interpreter(name, args, cmd, JS_WRITE, "ep", ("--eval", "--print"))


def perl_inplace(a):
    """-i in a cluster of perl switches: -pi, -0pi, -lpi, -i.bak (-l and -0 take digits, -e and the like the rest)."""
    k, s = 0, a[1:]
    while k < len(s):
        ch = s[k]
        if ch == "i":
            return True
        if ch in "eEMmIxCdDF":
            return False
        k += 1
        if ch in "l0":
            while k < len(s) and (s[k].isdigit() or (ch == "0" and s[k] in "xXabcdefABCDEF")):
                k += 1
    return False


def chk_perl(name, args, cmd, ctx, depth):
    if any(a.startswith("-") and not a.startswith("--") and perl_inplace(a) for a in args):
        raise Blocked("perl -i меняет файл")
    check_interpreter(name, args, cmd, PERL_WRITE, "eE", ())


def chk_ruby(name, args, cmd, ctx, depth):
    if any(a.startswith("-") and not a.startswith("--") and "i" in a[1:].split("e")[0] for a in args):
        raise Blocked("ruby -i меняет файл")
    check_interpreter(name, args, cmd, RUBY_WRITE, "e", ())


# --- likec4, npx, npm

def chk_likec4(name, args, cmd, ctx, depth):
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        if all(a in ("--version", "-v", "--help", "-h") for a in args):
            return
        raise Blocked("likec4 без команды")
    sub = pos[0]
    if sub in ("validate", "list-icons", "help"):
        return
    if sub != "export":
        raise Blocked(f"likec4 {sub} пишет файлы (сборка, форматирование, генерация) — этому агенту нельзя")
    fmt = pos[1] if len(pos) > 1 else ""
    if fmt not in ("json", "png"):
        raise Blocked(f"likec4 export {fmt}: можно только json и png во временный каталог")
    out = None
    for k, a in enumerate(args):
        key, _, val = a.partition("=")
        if key in ("-o", "--outfile", "--outdir", "--output"):
            out = val or (args[k + 1] if k + 1 < len(args) else "")
    if out is None:
        raise Blocked("likec4 export без -o пишет рядом с исходниками — укажи -o во временный каталог")
    p = norm(out, ctx)
    if in_tmp(p) or (ctx.mode == "reviewer" and fmt == "json" and arch_review(p, "model.json")):
        return
    raise Blocked(f"likec4 export -o {out}: выгружать только во временный каталог вне проекта"
                  + (" (или projects/<имя>/.cache/arch-review/model.json)" if ctx.mode == "reviewer" else ""))


def chk_npx(name, args, cmd, ctx, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] not in ("-y", "--yes", "--no", "-q", "--quiet", "--offline", "--prefer-offline", "--no-install"):
            raise Blocked(f"npx {args[i].split('=', 1)[0]}: параметры npx меняют запускаемый код "
                          "(--package, --call, --node-options, --shell) — разрешено только npx likec4 …")
        i += 1
    if i >= len(args) or not re.fullmatch(r"likec4(@[\w.^~-]+)?", args[i]):
        raise Blocked("npx: разрешён только likec4")
    chk_likec4("likec4", args[i + 1:], cmd, ctx, depth)


def chk_npm(name, args, cmd, ctx, depth):
    pos = [a for a in args if not a.startswith("-")]
    if not pos and all(a in ("-v", "--version", "-h", "--help") for a in args):
        return
    if pos[:1] and pos[0] in ("ls", "list", "view", "v", "info", "show", "outdated", "explain", "why", "help"):
        return
    if pos[:2] == ["run", "validate"]:
        # package.json and .npmrc are read from the current directory, options can name another package
        if args != ["run", "validate"]:
            raise Blocked("npm run validate — без других параметров")
        if not ctx.cwd or os.path.realpath(ctx.cwd) != REPO_REAL:
            raise Blocked("npm run validate — только в корне репозитория (после cd каталог неизвестен)")
        return
    raise Blocked(f"npm {' '.join(pos[:2])}: ставит пакеты или запускает сборку")


def chk_block(reason):
    def chk(name, args, cmd, ctx, depth):
        raise Blocked(f"{name}: {reason}")
    return chk


CHECKERS = {
    "export": chk_export, "declare": chk_export, "typeset": chk_export, "local": chk_export, "readonly": chk_export,
    "env": chk_env, "nice": chk_wrapper, "timeout": chk_wrapper, "command": chk_wrapper, "builtin": chk_wrapper,
    "exec": chk_wrapper, "stdbuf": chk_wrapper,
    "bash": chk_shell, "sh": chk_shell, "zsh": chk_shell, "dash": chk_shell, "ksh": chk_shell, "eval": chk_eval,
    "xargs": chk_xargs, "find": chk_find, "fd": chk_fd, "rg": chk_rg, "sed": chk_sed, "gsed": chk_sed,
    "awk": chk_awk, "gawk": chk_awk, "mawk": chk_awk, "nawk": chk_awk, "sort": chk_sort, "uniq": chk_uniq,
    "tree": chk_opt_block("-o", "-R"), "file": chk_opt_block("-C", "--compile"),
    "base64": chk_opt_block("-o", "--output"), "iconv": chk_opt_block("-o", "--output"),
    "yq": chk_opt_block("-i", "--inplace"), "xxd": chk_xxd, "unzip": chk_unzip,
    "gzip": chk_compress, "gunzip": chk_compress, "bzip2": chk_compress, "bunzip2": chk_compress, "xz": chk_compress,
    "unxz": chk_compress, "zstd": chk_compress, "unzstd": chk_compress, "lzma": chk_compress,
    "tar": chk_tar, "mkdir": chk_mkdir, "mktemp": chk_mktemp, "tee": chk_tee,
    "git": chk_git, "gh": chk_hosting, "glab": chk_hosting, "curl": chk_curl,
    "node": chk_node, "perl": chk_perl, "ruby": chk_ruby,
    "likec4": chk_likec4, "npx": chk_npx, "npm": chk_npm,
    "source": chk_block("исполняет файл"), ".": chk_block("исполняет файл"),
    "sudo": chk_block("повышение прав"), "doas": chk_block("повышение прав"), "su": chk_block("повышение прав"),
    "nohup": chk_block("пишет nohup.out"),
    "sqlite3": chk_block("команды .shell, .system, .output запускают программы и пишут файлы даже с -readonly"), "trap": chk_block("запускает команду по сигналу"),
}


# ---------- Edit / Write ----------

def write_root(path, allowed):
    """projects/<name> whose <allowed>/ holds `path` (a real path), or None. Project directories may be symlinks."""
    roots = [os.path.realpath(PROJECTS)]
    if os.path.isdir(PROJECTS):
        roots += [os.path.realpath(os.path.join(PROJECTS, d)) for d in os.listdir(PROJECTS)
                  if os.path.islink(os.path.join(PROJECTS, d))]
    for r in roots:
        rel = os.path.relpath(path, r).split(os.sep)
        if r == roots[0] and len(rel) >= 3 and rel[0] not in ("..", ".", "") and rel[1] == allowed:
            return os.path.join(r, rel[0])
        if r != roots[0] and len(rel) >= 2 and rel[0] == allowed:
            return r
    return None


def owners_file(project, data):
    d = os.path.join(project, ".cache", "c4-from-sources", "hook")
    return d, os.path.join(d, f"owners-{data.get('session_id', 'x')}.json")


def with_owners(project, data, change):
    """Read-modify-write the file-ownership table of fixers under an exclusive lock."""
    d, f = owners_file(project, data)
    os.makedirs(d, exist_ok=True)
    with open(f + ".lock", "a") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            owners = json.load(open(f)) if os.path.isfile(f) else {}
        except ValueError:
            owners = {}
        result = change(owners)
        tmp = f + ".tmp"
        with open(tmp, "w") as out:
            json.dump(owners, out)
        os.replace(tmp, f)
    return result


def assigned(project, path, data):
    """The files the coordinator gave the fixers of this stage: projects/<name>/.cache/c4-from-sources/hook/
    assign.json, {"files": ["generated/api.c4", …]}. The fixer cannot write there (only generated/),
    so the list is the coordinator's. No list — nothing is assigned in this project, the edit is blocked."""
    f = os.path.join(project, ".cache", "c4-from-sources", "hook", "assign.json")
    rel = os.path.relpath(path, project)
    try:
        files = {os.path.normpath(x) for x in json.load(open(f)).get("files", [])}
    except (OSError, ValueError, AttributeError, TypeError):
        raise Blocked(f"c4_guard: в {os.path.basename(project)} исправителям не выданы файлы (нет списка "
                      f"{os.path.relpath(f, project)} от координатора) — назови нужную правку в отчёте.")
    if rel not in files:
        raise Blocked(f"c4_guard: {rel} не выдан исправителям на этом этапе (выданы: {', '.join(sorted(files)) or 'ничего'})"
                      " — не трогай его, назови нужную правку в отчёте.")


def claim(project, path, data):
    """One file, one fixer: the first fixer to edit a file holds it until he finishes (his Stop hook) or idles."""
    agent = data.get("agent_id")
    if not agent:
        return  # not inside a subagent: nobody to share the file with
    rel = os.path.relpath(path, project)

    def change(owners):
        now, o = time.time(), owners.get(rel)
        if o and o.get("agent") != agent and now - o.get("ts", 0) < OWNER_TTL:
            return f"c4_guard: {rel} сейчас правит другой исправитель — один файл, один исправитель. " \
                   "Не трогай его, назови нужную правку в отчёте."
        owners[rel] = {"agent": agent, "ts": now}
        return None

    msg = with_owners(project, data, change)
    if msg:
        raise Blocked(msg)


def release(data):
    """SubagentStop of a fixer: free his files. Never blocks — a Stop hook that exits 2 keeps the agent running."""
    agent = data.get("agent_id")
    if not agent or not os.path.isdir(PROJECTS):
        return
    for name in os.listdir(PROJECTS):
        project = os.path.join(PROJECTS, name)
        if os.path.isfile(owners_file(project, data)[1]):
            with_owners(project, data, lambda owners: [owners.pop(k) for k in
                                                       [k for k, v in owners.items() if v.get("agent") == agent]])


def check_edit(mode, data):
    inp = data.get("tool_input") or {}
    if mode not in WRITE_DIRS:
        raise Blocked("c4_guard: этот агент ничего не правит — только отчёт.")
    allowed = WRITE_DIRS[mode]
    path = os.path.realpath(inp.get("file_path") or inp.get("notebook_path") or "")
    project = write_root(path, allowed)
    if not project:
        raise Blocked(f"c4_guard: этот агент пишет только в projects/<проект>/{allowed}/; {os.path.relpath(path, REPO)} — "
                      "назови нужную правку в отчёте, её сделает координатор.")
    if mode == "fixer":
        assigned(project, path, data)
        claim(project, path, data)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "readonly"
    try:
        data = json.load(sys.stdin)
    except ValueError:
        if mode == "release":
            return
        raise Blocked("c4_guard: не разобрал вход хука — вызов заблокирован.")
    if mode == "release":
        return release(data)
    tool, inp = data.get("tool_name", ""), data.get("tool_input") or {}
    if tool == "Bash":
        ctx = Ctx(mode, data.get("cwd") or os.getcwd())
        try:
            check(inp.get("command", ""), ctx)
        except Blocked as e:
            raise Blocked("c4_guard: этому агенту Bash разрешён только для чтения и поиска — " + str(e) + ". "
                          + (f"Файлы пиши через Edit/Write, только в {WRITE_DIRS[mode]}/." if mode in WRITE_DIRS
                             else "Ты ничего не правишь — только отчёт.")
                          + " Можно: grep, cat, ls, find, git log/show/diff, gh и glab на чтение, python3 -I -c без записи,"
                          " npx likec4 validate, npx likec4 export json|png -o /tmp/….")
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        check_edit(mode, data)


if __name__ == "__main__":
    release_mode = len(sys.argv) > 1 and sys.argv[1] == "release"
    try:
        main()
    except Blocked as e:
        print(e, file=sys.stderr)
        sys.exit(2)
    except SystemExit:
        raise
    except Exception as e:  # a guard fails closed: exit 1 would let the call through
        if release_mode:
            sys.exit(0)
        print(f"c4_guard: сбой проверки ({type(e).__name__}: {e}) — вызов заблокирован.", file=sys.stderr)
        sys.exit(2)
