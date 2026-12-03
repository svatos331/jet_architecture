#!/usr/bin/env python3
"""Check the generated LikeC4 model against what the repositories actually say.

Usage:
    python3 -I verify.py [--project DIR] [--cache DIR] [--json] [--fast]

Reads DIR/generated/*.c4, _skipped.tsv, _hosts.tsv, _ignored.tsv, the hand-written *.c4 anywhere else
in the project (not in .cache/, node_modules/, dist/) and the collector output (facts.json and the clones).
The project is --project, else C4_PROJECT, the current directory or the only one in projects/.
Exit code 1 when there are errors.

What it checks:
  1. every repository of the organization is either on the diagram or in _skipped.tsv;
  2. every deployed unit of a repository is a container (or the system itself);
  3. every service address found in configuration has a relation on the diagram;
  4. every relation on the diagram has evidence in configuration or code,
     or a `// основание: <repo>:<file>:<text>` citation that still holds; evidence from a non-git source
     is `// основание: @<source-id>/<file in its snapshot>:<text>` (snapshot: <cache>/sources/<source-id>/),
     and a relation resting only on a source with trust below "confirmed" is reported for the owner;
  5. C1: every pair of systems linked technically has a business relation in _c1.c4 (people included;
     pairs with a #channel element are exempt, and a business relation to a channel is an error),
     every system of ours has a context view <id>_c1,
     and every business relation rests on at least one technical relation;
  6. the model passes `likec4 validate` (errors in foreign LikeC4 models inside .cache/ are not counted);
  7. no relation is left without a label and no element without a title or description
     (LikeC4 renders the gap as `undefined`).
Errors name the file and line they come from (`file.c4:12`), so a hook can show each agent its own.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True  # no __pycache__ inside the skill directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402  the project settings: collect.configure()
from collect import read, walk, CODE_EXT  # noqa: E402
from c4paths import likec4_name  # noqa: E402

# trust of a source: as set in c4-project.json, otherwise by its type (see «Уровни доверия» in SKILL.md)
TRUST_BY_TYPE = {"git-org": "confirmed", "git-repo": "confirmed", "spec": "intended", "telemetry": "confirmed"}
TRUST_RU = {"intended": "задумано (спецификация)", "claimed": "со слов (документ, диаграмма, макет)"}
TRUST, GITOPS_REPO, GIT_SOURCE, LISTED_REPOS = {}, "", None, set()


def configure(project=None):
    """Load the company project (see collect.configure) and the source settings the checks use."""
    global TRUST, GITOPS_REPO, GIT_SOURCE, LISTED_REPOS
    collect.configure(project)
    TRUST = {x.get("id"): x.get("trust") or TRUST_BY_TYPE.get(x.get("type"), "claimed") for x in collect.SOURCES}
    GITOPS_REPO = collect.CFG.get("gitops_repo") or ""
    GIT_SOURCE = next((x.get("id") for x in collect.SOURCES if x.get("type") in ("git-org", "git-repo")), None)
    # repositories listed one by one (git-repo) count as part of the organization for the bookkeeping checks
    LISTED_REPOS = {re.sub(r"\.git$", "", u.rstrip("/").rsplit("/", 1)[-1])
                    for x in collect.SOURCES if x.get("type") == "git-repo" for u in x.get("repos", [])}
    return collect.PROJECT


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b", re.I)


def telemetry_leaks(cache):
    """A telemetry snapshot holds facts, not data: no mail addresses, credentials or tokens (sources.md)."""
    out = []
    for src in (x.get("id") for x in collect.SOURCES if x.get("type") == "telemetry"):
        base = os.path.join(cache, "sources", src or "")
        for d, _, files in os.walk(base):
            for f in files:
                path = os.path.join(d, f)
                for no, line in enumerate(read(path).split("\n"), 1):
                    hit = EMAIL.search(line) or re.search(r"(?<=://)[^/@\s]+@", line) or collect.SECRET_URL_PATH.search(line) \
                        or collect.SECRET_QUERY.search(line) or collect.SECRET_TOKEN.search(line) \
                        or re.search(r"(?i)\b(?:authorization|bearer|cookie)\b\s*[:=]", line)
                    if hit:
                        out.append(f"Снимок телеметрии с данными ({os.path.relpath(path, cache)}:{no}): «{hit.group(0)[:40]}» — "
                                   "почта, учётные данные и токены в снимок не попадают, убрать строку (sources.md)")
    return out


def check_cite(cite, cache):
    """`<repo>:<path>:<text>` (git clone) or `@<source>/<path>:<text>` (snapshot).
    Returns (holds, source id, problem); the file must lie inside its clone or snapshot."""
    cite = cite.strip()
    if cite.startswith("@"):
        loc, _, text = cite[1:].partition(":")
        src, _, path = loc.partition("/")
        if src not in TRUST:
            return False, src, f"источника «{src}» нет в sources файла c4-project.json"
        base = os.path.join(cache, "sources", src)
    else:
        repo, _, rest = cite.partition(":")
        path, _, text = rest.partition(":")
        src, base = GIT_SOURCE or "git", os.path.join(cache, "repos", repo.strip())
    full = os.path.realpath(os.path.join(base, path.strip()))
    if not path.strip() or not full.startswith(os.path.realpath(base) + os.sep):
        return False, src, "путь вне клона или снимка"
    if not text.strip() or text.strip() not in read(full, limit=200_000_000):
        return False, src, "текста нет в файле"
    return True, src, ""


# ---------- the model files ----------

LIKEC4_EXT = (".c4", ".likec4")
NOT_MODEL_DIRS = {".cache", "node_modules", "dist"}  # as `exclude` in the project's likec4.config.json


def model_files(project):
    """(hand files, generated files): the files LikeC4 reads as this project's model — generated/*.c4,
    and every other .c4 in the project outside caches, builds and nested LikeC4 projects."""
    gen = os.path.join(project, "generated")
    gen_files = sorted(os.path.join(gen, f) for f in os.listdir(gen) if f.endswith(LIKEC4_EXT)) if os.path.isdir(gen) else []
    hand = []
    for d, dirs, files in os.walk(project):
        keep = []
        for x in sorted(dirs):
            if x in NOT_MODEL_DIRS or x.startswith(".") or (d == project and x == "generated"):
                continue
            try:
                if any(collect.LIKEC4_CONFIG.match(f) for f in os.listdir(os.path.join(d, x))):
                    continue  # its own LikeC4 project
            except OSError:
                continue
            keep.append(x)
        dirs[:] = keep
        hand += sorted(os.path.join(d, f) for f in files if f.endswith(LIKEC4_EXT))
    return hand, gen_files


# ---------- the model parser ----------
#
# Line by line, after `scan` has replaced every string with a placeholder and cut comments off:
# quotes of either kind, `//` and braces inside strings then cannot confuse it. Understands the forms
# of references/model.md in the likec4-dsl skill: `id = kind 'title'`, `kind id 'title'`, a title-less
# element, `title '…'` in a body, one-line bodies `{ … }`, statements split by `;`, relations
# `a -> b`, `a -[kind]-> b`, `a <-> b`, `a .kind b`, an implicit source (`-> b` inside an element),
# `this` and `it`.

STR = "\x00"
NAME = r"[A-Za-z_][\w-]*"
REF = r"[A-Za-z_][\w.-]*"
PH = re.compile(r"\x00(\d+)\x00")  # a string placeholder
REL = re.compile(rf"^(?:(?P<src>{REF})\s*)?(?P<arrow>-\[(?P<k1>[\w-]+)\](?P<bi1><)?->|<->|->|\.(?P<k2>{NAME})(?=\s))"
                 rf"\s*(?P<dst>{REF})(?P<rest>.*)$")
EL_EQ = re.compile(rf"^(?P<id>{NAME})\s*=\s*(?P<kind>{NAME})(?P<rest>.*)$")
EL_KIND = re.compile(rf"^(?P<kind>{NAME})\s+(?P<id>{NAME})(?P<rest>(?:\s*\x00\d+\x00)*)\s*$")
BLOCKS = {"model", "views", "specification", "deployment", "global", "likec4lib"}
SUBJ = re.compile(r"[a-z_]+(?:\.[a-z_*{}]+)+")
NOT_UNIT = re.compile(r"//\s*Не вынесен[ы]?:\s*(.+)")


def scan(text):
    """Lines of code and of comments: a string becomes \\x00<n>\\x00 (its text — strings[n]), `//…` goes to
    the comment of its line, `/* … */` is dropped. A multi-line string keeps the lines it spans (empty)."""
    code, comment, strings = [[]], [""], []
    i, n = 0, len(text)

    def newlines(k):
        for _ in range(k):
            code.append([])
            comment.append("")

    while i < n:
        c = text[i]
        if c == "\n":
            newlines(1)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            comment[-1] = text[i:j]
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            newlines(text.count("\n", i, j))
            i = j
        elif c in "'\"":
            q = c * 3 if text.startswith(c * 3, i) else c
            j, buf = i + len(q), []
            while j < n and not text.startswith(q, j):
                if text[j] == "\\" and len(q) == 1 and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                buf.append(text[j])
                j += 1
            strings.append("".join(buf))
            code[-1].append(f"{STR}{len(strings) - 1}{STR}")
            newlines(text.count("\n", i, j))
            i = j + len(q)
        else:
            code[-1].append(c)
            i += 1
    return ["".join(x) for x in code], comment, strings


def element_kinds(scanned):
    """Element kinds declared in `specification { element <kind> … }` of any file."""
    kinds = set()
    for code, _, _ in scanned:
        depth, in_spec = 0, False
        for line in code:
            for part in re.split(r"([{};])", line):
                if part == "{":
                    depth += 1
                elif part == "}":
                    depth = max(depth - 1, 0)
                    in_spec = in_spec and depth > 0
                elif depth == 0 and part.strip() == "specification":
                    in_spec = True
                elif in_spec and depth == 1:
                    m = re.match(rf"^\s*element\s+({NAME})\s*$", part)
                    if m:
                        kinds.add(m.group(1))
    return kinds


def parse_model(files):
    """Return elements {fqn: {title, kind, file, line, tags, store?}},
    relations [{src, dst, kind, label, review, cite, scope, file, line, bidir}] and broken ones (unresolved ends)."""
    scanned = [scan(read(p)) for p in files]
    kinds = element_kinds(scanned)
    elements, raw = {}, []
    for path, (code, comments, strings) in zip(files, scanned):
        stack = []  # (what, value): ("model"|"other", name), ("el", id), ("ext", fqn), ("rel", index), ("", None)

        def scope():
            return ".".join(v for w, v in stack if w in ("el", "ext"))

        def first_string(rest):
            m = PH.search(rest)
            return strings[int(m.group(1))].strip() if m and not rest[:m.start()].strip() else None

        def statement(st, no):
            """Handle one statement; return the entry for the stack if a `{` follows it."""
            if not stack or stack[0][0] != "model":
                if not stack and st in BLOCKS:
                    return ("model" if st == "model" else "other", st)
                return None
            m = re.match(rf"^extend\s+({REF})$", st)
            if m:
                return ("ext", m.group(1))
            if st.startswith("extend "):  # extending a relation: nothing new
                return None
            m = REL.match(st)
            if m:
                cur = scope()
                src, dst = m.group("src"), m.group("dst")
                if src in (None, "this", "it"):
                    src = cur
                if dst in ("this", "it"):
                    dst = cur
                if not src:
                    return None
                comment = comments[no - 1]
                cite = re.search(r"//\s*основание:\s*(.+)$", comment)
                raw.append(dict(src=src, dst=dst, kind=m.group("k1") or m.group("k2") or "plain",
                                label=first_string(m.group("rest")) or "", review="// проверить" in comment,
                                cite=cite.group(1) if cite else None, scope=cur, file=path, line=no,
                                bidir=m.group("arrow") == "<->" or bool(m.group("bi1"))))
                return ("rel", len(raw) - 1)
            m = EL_EQ.match(st)
            if not m:
                m = EL_KIND.match(st)
                if m and m.group("kind") not in kinds:
                    m = None
            if m:
                fqn = ".".join(x for x in (scope(), m.group("id")) if x)
                elements[fqn] = dict(title=first_string(m.group("rest")), kind=m.group("kind"), file=path, line=no,
                                     tags=set())
                return ("el", m.group("id"))
            top = stack[-1] if stack else ("", None)
            m = re.match(r"^title\s+\x00(\d+)\x00", st)
            if m:  # a title in the body of an element or a relation
                if top[0] == "rel" and not raw[top[1]]["label"]:
                    raw[top[1]]["label"] = strings[int(m.group(1))].strip()
                elif top[0] == "el" and elements.get(scope(), {}).get("title") is None and scope() in elements:
                    elements[scope()]["title"] = strings[int(m.group(1))].strip()
                return None
            if st.startswith("#") and top[0] in ("el", "ext") and scope() in elements:
                elements[scope()]["tags"] |= set(re.findall(r"#([\w-]+)", st))
                return None
            if re.match(r"^shape\s+(storage|queue)\b", st):  # storages and brokers are containers, not services
                if scope() in elements:
                    elements[scope()]["store"] = True
                return None
            return None

        for no, line in enumerate(code, 1):
            opened = None
            for part in re.split(r"([{};])", line):
                if part == "{":
                    stack.append(opened or ("", None))
                    opened = None
                elif part == "}":
                    if stack:
                        stack.pop()
                    opened = None
                elif part == ";":
                    opened = None
                elif part.strip():
                    opened = statement(part.strip(), no)

    for q, e in elements.items():  # LikeC4: an element without a title is titled by its id
        if not e["title"]:
            e["title"] = q.rsplit(".", 1)[-1]

    def resolve(name, scope):
        while scope:
            if f"{scope}.{name}" in elements:
                return f"{scope}.{name}"
            scope = scope.rpartition(".")[0]
        return name if name in elements else None

    rels, broken = [], []
    for r in raw:
        s, d = resolve(r["src"], r["scope"]), resolve(r["dst"], r["scope"])
        if s and d:
            rels.append({**r, "src": s, "dst": d})
        else:
            broken.append(r)
    return elements, rels, broken


class Evidence:
    """Text of a unit: its values file plus the code under its source directory (cached)."""

    def __init__(self, cache, facts):
        self.cache, self.facts, self._text = cache, facts, {}

    def text(self, repo, unit):
        key = (repo, unit)
        if key not in self._text:
            f = self.facts["repos"].get(repo, {}).get("units", {}).get(unit, {})
            root = os.path.join(self.cache, "repos", repo)
            parts = ["\n".join(f.get("env", []))]
            if f.get("values") and os.path.isfile(os.path.join(root, f["values"])):
                parts.append(read(os.path.join(root, f["values"])))
            src = f.get("source")
            base = os.path.join(root, src) if src else root
            total = 0  # a unit whose source directory is unknown is checked against the whole repository
            for p in walk(base, CODE_EXT | {".md", ".txt", ".json", ".html"}):
                t = read(p, 400_000)
                total += len(t)
                parts.append(t)
                if total > 40_000_000:
                    break
            self._text[key] = "\n".join(parts)
        return self._text[key]


def likec4(args, project):
    """`npx likec4 <args>` in the project directory, for this LikeC4 project only."""
    name = likec4_name(project)
    return subprocess.run(["npx", "likec4", *args, *(["-p", name] if name else [])], cwd=project,
                          capture_output=True, text=True)


def own_file(path, project):
    """A file of this project's model (not of a foreign LikeC4 project inside .cache/ and the like)."""
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(project))
    return not rel.startswith("..") and not (set(rel.split(os.sep)[:-1]) & NOT_MODEL_DIRS)


def validate(project):
    """(errors, info) of `likec4 validate`, each error as `<file>:<line>: <message>`."""
    v = likec4(["validate", "--json"], project)
    try:
        d = json.JSONDecoder().raw_decode(v.stdout, v.stdout.index("{"))[0]
        if not isinstance(d, dict):
            raise ValueError
    except ValueError:
        if "✓ Valid" in v.stdout + v.stderr:
            return [], []
        tail = (v.stdout + v.stderr).strip().splitlines()[-3:]
        return ["likec4 validate не проходит — запустите его в каталоге проекта: " + " / ".join(tail)], []
    errors, foreign = [], 0
    for e in d.get("errors") or []:
        f = e.get("file") or ""
        if f and not own_file(f, project):
            foreign += 1
            continue
        where = f"{os.path.relpath(f, project)}:{e.get('line', '?')}" if f else "?"
        message = (e.get("message") or "").strip().splitlines() or [""]  # a parser message can list hundreds of tokens
        errors.append(f"likec4 validate ({where}): {message[0][:200]}")
    if d.get("valid") is False and not errors and not foreign:
        errors.append("likec4 validate не проходит — запустите его в каталоге проекта")
    info = [f"likec4 validate: ошибок в чужих моделях LikeC4 внутри .cache/ и т. п. — {foreign}, не учтены"
            " (collect.py отключает их likec4.config.* в клонах; в снимке источника — переименовать вручную)"] if foreign else []
    return errors, info


def export(project):
    """The compiled model of this project (`likec4 export json --skip-layout`), or None."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "model.json")
        likec4(["export", "json", "--skip-layout", "-o", out], project)
        try:
            d = json.load(open(out))
        except (OSError, ValueError):
            return None
    if isinstance(d, list):  # several LikeC4 projects in the directory: take ours
        name = likec4_name(project) or os.path.basename(project)
        d = next((x for x in d if isinstance(x, dict) and x.get("projectId") == name), None)
    return d if isinstance(d, dict) else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", help="projects/<name> (default: C4_PROJECT, the current directory or the only project)")
    ap.add_argument("--cache", help="default: <project>/.cache/c4-from-sources")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--fast", action="store_true",
                    help="skip the compiled-model check (likec4 export) — for the after-edit hook")
    a = ap.parse_args()
    try:
        project = configure(a.project)
    except collect.ConfigError as e:  # reported like any other error, so the hooks show it
        report({"repos": 0, "on_diagram": 0, "skipped": 0, "elements": 0, "relations": 0, "confirmed": 0}, [str(e)], [], [],
               a.json, {})
        sys.exit(1)
    cache = a.cache or collect.CACHE
    gen = os.path.join(project, "generated")
    fp = os.path.join(cache, "facts.json")
    # a project without a git source has no collector facts: repository checks then have nothing to compare
    facts = json.load(open(fp)) if os.path.isfile(fp) else {}
    facts.setdefault("repos", {})
    facts.setdefault("org", [])
    repos = facts["repos"]
    errors, warnings, info = [], [], []

    def tsv(name):
        rows = []
        for no, line in enumerate(read(os.path.join(gen, name)).split("\n"), 1):
            if line.strip() and not line.startswith("#") and "\t" in line:
                rows.append((no, *line.split("\t", 1)))
        return rows

    skipped = {k: v for _, k, v in tsv("_skipped.tsv")}
    ignored = {tuple(k.split("\t")[0].split(":", 1)) for _, k, _ in tsv("_ignored.tsv")}
    hosts = []
    for no, el, rx in tsv("_hosts.tsv"):
        try:
            hosts.append((el, re.compile(rx.strip())))
        except re.error as e:
            errors.append(f"Неверное регулярное выражение «{rx.strip()}» ({e}) (_hosts.tsv:{no})")
    hand_files, model_files_ = model_files(project)
    elements, rels, broken = parse_model(hand_files + model_files_)
    # generated/<repo>.c4 — one repository; generated/src-<id>.c4 — a non-git source, not a repository
    src_files = {f for f in model_files_ if os.path.splitext(os.path.basename(f))[0] in {f"src-{i}" for i in TRUST}}
    file_repo = {f: os.path.splitext(os.path.basename(f))[0] for f in model_files_
                 if not os.path.basename(f).startswith("_") and f not in src_files}
    in_gen = lambda f: os.path.dirname(f) == gen  # noqa: E731

    errors += telemetry_leaks(cache)
    for r in broken:
        errors.append(f"Связь ссылается на несуществующий элемент: {r['src']} -> {r['dst']} "
                      f"({os.path.basename(r['file'])}:{r['line']})")

    # ---- 1. every repository is accounted for
    on_diagram = set(file_repo.values())
    for repo in facts["org"]:
        where = [x for x, ok in (("схема", repo in on_diagram), ("_skipped.tsv", repo in skipped),
                                 ("архив/пустой", repo in facts.get("skipped", {}))) if ok]
        verdict = repos.get(repo, {}).get("verdict", "")
        if not where:
            errors.append(f"Репозиторий {repo} не учтён: нет ни на схеме, ни в _skipped.tsv (вердикт: {verdict or 'нет'})")
        elif len(where) > 1:
            errors.append(f"Репозиторий {repo} учтён дважды: {', '.join(where)}")
        elif where == ["_skipped.tsv"] and verdict.startswith("DEPLOYED") and not skipped[repo].startswith("решено:"):
            warnings.append(f"Репозиторий {repo} пропущен («{skipped[repo]}»), хотя вердикт сборщика: {verdict}")
        elif where == ["схема"] and verdict.startswith(("UNCLEAR", "NO DEPLOY")) and not any(
                re.search(r"(?m)^\s*//\s*Деплой:", read(f)) for f, r_ in file_repo.items() if r_ == repo):
            warnings.append(f"Репозиторий {repo} на схеме, хотя вердикт сборщика: {verdict}")
    # repos deployed by GitOps but not visible to us may be modelled from the GitOps manifests alone
    known = set(facts["org"]) | LISTED_REPOS | set(facts.get("not_visible", []))
    for repo in on_diagram - known if known else ():
        errors.append(f"Файл generated/{repo}.c4 есть, а репозитория {repo} в организации нет")
    for repo in sorted(set(skipped) - known if known else ()):
        warnings.append(f"В _skipped.tsv есть {repo}, а в организации такого репозитория нет")
    for repo in facts.get("not_visible", []):
        if repo in on_diagram:
            continue
        warnings.append(f"GitOps деплоит {repo}, но репозиторий не виден в организации — на схеме его нет")

    # ---- 2. every deployed unit is on the diagram; map units to elements
    unit_el = {}  # (repo, unit) -> fqn
    for f, repo in file_repo.items():
        mine = {q: e for q, e in elements.items() if e["file"] == f}
        systems = [q for q, e in mine.items() if "." not in q]
        containers = {e["title"]: q for q, e in mine.items() if "." in q and not e.get("store")}
        text = read(f)
        not_shown = " ".join(NOT_UNIT.findall(text))
        units = repos.get(repo, {}).get("units", {})
        live = [u for u, d in units.items() if set(d["envs"]) & {"prod", "live"}] or list(units)
        owner = systems[0] if systems else next((m.group(1) for m in re.finditer(r"extend\s+([\w.-]+)", text)), None)
        for u in units:
            if u in containers:
                unit_el[(repo, u)] = containers[u]
            elif owner and (len(live) == 1 or u == "(repo)") and not containers:
                unit_el[(repo, u)] = owner
            elif u in live and not re.search(rf"(?<![\w-]){re.escape(u)}(?![\w-])", not_shown):
                if not ((collect.UNIT_SKIP_SUFFIXES and u.endswith(collect.UNIT_SKIP_SUFFIXES)) or u == "(repo)"):
                    errors.append(f"{repo}: задеплоенный сервис {u} не вынесен на схему и не назван в строке «// Не вынесен:»")
        # storages and brokers are containers too (canonical C4), but they are not deploy units of the repo
        stores = {e["title"] for e in mine.values() if e.get("store")}
        if units and "(repo)" not in units:
            for title, q in containers.items():
                if title not in units and title not in stores and elements[q]["kind"] == "container" and not re.search(
                        r"не из этого репозитория|не через GitOps|GitHub Actions|GitLab CI|Jenkins|Cloudflare|Vercel|Netlify", elements[q].get("title", "") + text, re.I):
                    warnings.append(f"{repo}: контейнер {title} есть на схеме, но среди задеплоенных сервисов его нет")
        # repos without GitOps units: every container shares the repo-wide evidence
        if "(repo)" in units:
            for q in mine:
                unit_el.setdefault((repo, "(repo)::" + q), q)
    el_units = {}
    for (repo, u), q in unit_el.items():
        el_units.setdefault(q, []).append((repo, u.split("::")[0]))

    ev = Evidence(cache, facts)

    def el_repos(q):
        """Repositories that hold an element or its children (externals and people have none)."""
        return {file_repo[e["file"]] for x, e in elements.items()
                if (x == q or x.startswith(q + ".")) and e["file"] in file_repo}

    def el_text(q):
        """Evidence text of an element and of its children (a system speaks for its containers)."""
        out = []
        for e, us in el_units.items():
            if e == q or e.startswith(q + "."):
                out += [ev.text(r, u) for r, u in us]
        return "\n".join(out)

    def related(x, y):
        """A technical relation between x and y (or their parents/children): a C1 business arrow is not one."""
        fam = lambda p, q: p == q or p.startswith(q + ".") or q.startswith(p + ".")  # noqa: E731
        return any((fam(r["src"], x) and fam(r["dst"], y)) or (fam(r["src"], y) and fam(r["dst"], x))
                   for r in rels if r["kind"] in ("calls", "event", "data"))

    def patterns(q):
        pats = [rx for el, rx in hosts if el == q]
        if "." in q and not elements[q].get("store"):  # an internal service is also addressable by its deploy name
            t = re.escape(elements[q]["title"])
            pats.append(re.compile(rf"(?<![\w-]){t}{re.escape(collect.SVC_SUFFIX)}(?![\w-])|(?<![\w-]){t}:\d+"))
        return pats

    # ---- 3. configuration -> diagram
    for (repo, u), q in sorted(unit_el.items()):
        if "::" in u:
            continue
        env = repos[repo]["units"][u].get("env", [])
        sys_q = q.split(".")[0]
        siblings = [e for e in elements if e.startswith(sys_q + ".") and e != q and not elements[e].get("store")]
        for item in env:
            key, _, val = item.partition("=")
            if (f"{repo}/{u}", key) in ignored:
                continue
            targets = set()
            for el, rx in hosts:
                if rx.search(val) and el in elements:
                    targets.add(el)
            for s in siblings:
                t = re.escape(elements[s]["title"])
                if re.search(rf"^{t}{re.escape(collect.SVC_SUFFIX)}(\b|$)|^{t}(:\d+)?$", val):
                    targets.add(s)
            for t in targets:
                if t == q or t.split(".")[0] == q or q.startswith(t + "."):
                    continue
                if not related(q, t):
                    errors.append(f"{repo}/{u}: в конфигурации есть {item[:90]} → {t}, а связи {q} ↔ {t} на схеме нет"
                                  f" (если это не обмен данными — строка «{repo}/{u}:{key}» в _ignored.tsv)")

    # ---- 4. diagram -> evidence
    top = lambda q: q.split(".")[0]  # noqa: E731
    tech_pairs = {frozenset((top(r["src"]), top(r["dst"]))) for r in rels
                  if r["kind"] in ("calls", "event", "data") and top(r["src"]) != top(r["dst"])}
    confirmed = 0
    for r in rels:
        if not in_gen(r["file"]):
            continue  # hand-written relations are the user's own statements
        if r["kind"] == "business" and frozenset((r["src"], r["dst"])) in tech_pairs:
            continue  # rests on container-level relations, which are checked themselves
        where = f"{os.path.basename(r['file'])}:{r['line']}"
        name = f"{r['src']} -[{r['kind']}]-> {r['dst']}" + (f" '{r['label']}'" if r["label"] else "")
        ts = td = None

        def code_check():  # pattern search over clones is slow — only when no citation settles it
            nonlocal ts, td
            ts, td = el_text(r["src"]), el_text(r["dst"])
            found = any(rx.search(ts) for rx in patterns(r["dst"])) or any(rx.search(td) for rx in patterns(r["src"]))
            if r["kind"] == "event" and not found:
                for sub in SUBJ.findall(r["label"]):
                    rx = re.compile(re.escape(sub).replace(r"\*", r"[\w%*{}.-]+").replace(r"\{id\}", r"[\w%*{}.-]+"))
                    if rx.search(ts) and rx.search(td):
                        return True
            return found

        if r["kind"] == "business" and not r["cite"]:  # SKILL.md: no technical relations under it — it needs evidence
            errors.append(f"C1: бизнес-связь без технических под ней и без основания ({where}): {name}"
                          " — дописать `// основание:` или технические связи между контейнерами")
            continue
        if r["cite"]:
            ok, src, why = check_cite(r["cite"], cache)
            if ok and not r["cite"].strip().startswith("@"):
                crepo, _, rest = r["cite"].strip().partition(":")
                cpath = rest.partition(":")[0].strip()
                ends = el_repos(r["src"]) | el_repos(r["dst"])
                if re.search(r"\.(md|txt|rst|adoc)$|(^|/)docs?/", cpath, re.I):
                    ok, why = False, "основание из документации репозитория, а не из кода или конфигурации"
                elif ends and crepo.strip() not in ends and not (
                        crepo.strip() == GITOPS_REPO and ends & set(facts.get("not_visible", []))) and not any(  # the unit's deploy config kept in another repo
                        elements[q]["title"] in cpath.split("/") for q in (r["src"], r["dst"]) if q in elements and "." in q):
                    ok, why = False, f"основание из {crepo.strip()}, а концы связи живут в {', '.join(sorted(ends))}"
            if not ok:
                errors.append(f"Основание не подтверждается — {why} ({where}): {name} — «{r['cite']}»")
                continue
            confirmed += 1
            if TRUST.get(src) != "confirmed" and not code_check():  # a stronger source would have confirmed it
                info.append(f"Только со слов — источник «{src}», {TRUST_RU.get(TRUST[src], TRUST[src])} ({where}): {name}"
                            " — в коде не подтверждена, вопрос владельцу")
            continue
        if code_check():
            confirmed += 1
            if r["kind"] in ("calls", "event", "data"):  # a pattern match is a hint, not proof: the line must be cited
                warnings.append(f"Нет основания ({where}): {name} — совпадение в коде есть, строку вызова дописать в `// основание:`")
        elif r["file"] in src_files:
            errors.append(f"Нет основания ({where}): {name} — связь из источника не git пишется с `// основание: @<id>/…`")
        elif not ts and not td:
            warnings.append(f"Нет данных для проверки ({where}): {name}")
        else:
            warnings.append(f"Подтверждение не найдено ({where}): {name}")

    # ---- 4a. type heuristic: `data` labelled as an API call is usually a `calls` from the caller drawn backwards
    API_WORDS = re.compile(r"\b(REST|GET|POST|PUT|PATCH|DELETE|gRPC|GraphQL|SOAP|query|mutation|webhook|вебхук|API)\b")
    STORE_WORDS = re.compile(r"(?i)sheets|drive|s3|bucket|cdn|bundle|файл|лист|таблиц|postgres|clickhouse|mongo|redis|"
                             r"\.(json|csv|xml|gz|zip|parquet)\b")
    for r in rels:
        if (r["kind"] == "data" and in_gen(r["file"]) and API_WORDS.search(r["label"] or "")
                and not STORE_WORDS.search(r["label"] or "")):
            warnings.append(f"Тип под вопросом ({os.path.basename(r['file'])}:{r['line']}): {r['src']} -[data]-> {r['dst']} "
                            f"'{r['label']}' — подпись говорит о вызове API: если API отвечает на запрос, это `calls` от вызывающего")

    # ---- 4b. C1: business relations cover the technical ones and rest on them
    # delivery channels (#channel: messengers, mail, SMS, push) are not recipients on C1 — no business relation required
    channels = {q for q, e in elements.items() if e["kind"] == "externalSystem" and "channel" in e["tags"]}
    tech = {p for p in tech_pairs if not (p & channels)}
    c1 = [r for r in rels if r["kind"] in ("business", "plain")]
    covered = {frozenset((r["src"], r["dst"])) for r in c1}
    for r in c1:
        if r["kind"] == "business" and {r["src"], r["dst"]} & channels:
            errors.append(f"C1: канал доставки как получатель ({os.path.basename(r['file'])}:{r['line']}): {r['src']} -> {r['dst']}"
                          " — стрелку вести к человеку, канал оставить на C2")
    for pair in sorted(tech - covered, key=sorted):
        a_, b_ = sorted(pair)
        errors.append(f"C1: системы {a_} и {b_} связаны технически, а бизнес-связи между ними в _c1.c4 нет")
    seen = set()
    for r in c1:
        if r["kind"] != "business":
            continue
        where = f"{os.path.basename(r['file'])}:{r['line']}"
        twin = [t for t in rels if t["kind"] in ("calls", "event", "data") and {t["src"], t["dst"]} == {r["src"], r["dst"]}]
        if twin:
            errors.append(f"Дубль: между системами {r['src']} и {r['dst']} есть и бизнес-связь ({where}), и техническая "
                          f"({os.path.basename(twin[0]['file'])}:{twin[0]['line']}) — техническую убрать")
        if "." in r["src"] or "." in r["dst"]:
            errors.append(f"C1: бизнес-связь должна соединять системы, а не контейнеры ({where}): {r['src']} -> {r['dst']}")
        if not r["label"]:
            errors.append(f"C1: бизнес-связь без подписи ({where}): {r['src']} -> {r['dst']}")
        if (r["src"], r["dst"]) in seen:
            errors.append(f"C1: вторая бизнес-связь в ту же сторону ({where}): {r['src']} -> {r['dst']}")
        seen.add((r["src"], r["dst"]))
        if r["review"]:
            info.append(f"C1, подпись ждёт вычитки: {r['src']} -> {r['dst']} «{r['label']}»")

    # ---- 4c. every system is on a focused C1 view (the all-in-one view is too heavy to work with)
    shown = set()
    for line in read(os.path.join(gen, "_views.c4")).split("\n"):
        if line.strip().startswith("include ") and "*" not in line:
            shown |= {x.strip() for x in line.strip()[8:].split(",")}
    for q, e in sorted(elements.items()):
        if "." not in q and in_gen(e["file"]) and q not in shown:
            warnings.append(f"C1: {q} «{e['title']}» нет ни на одном виде по направлениям в _views.c4")
    # every system of ours has its own context view <id>_c1
    view_ids = set(re.findall(r"^\s*view\s+([\w-]+)", read(os.path.join(gen, "_views.c4")), re.M))
    for q, e in sorted(elements.items()):
        ours = in_gen(e["file"]) or any(x.startswith(q + ".") for x in elements)
        if "." not in q and e["kind"] == "system" and ours and f"{q}_c1" not in view_ids:
            warnings.append(f"C1: у системы {q} «{e['title']}» нет контекстного вида {q}_c1 в _views.c4")

    # ---- 5. structure
    used = {x for r in rels for x in (r["src"], r["dst"])}
    for q, e in sorted(elements.items()):
        if not in_gen(e["file"]):
            continue
        if q not in used and not any(u.startswith(q + ".") for u in used):
            info.append(f"Без связей: {q} «{e['title']}»")
    v_errors, v_info = validate(project)
    errors += v_errors
    info += v_info

    # ---- 6. nothing renders as "undefined": every relation is labelled, every element is described
    # (checked on the compiled model, so hand-written files and multi-line definitions are covered too)
    def text_of(v):  # a field is plain text or {"txt": ...} / {"md": ...}
        if isinstance(v, dict):
            v = v.get("txt") or v.get("md") or ""
        return (v or "").strip()

    def rel_at(src, dst, kind):
        """Where a compiled relation is written, for the error message."""
        r = next((r for r in rels if r["src"] == src and r["dst"] == dst and r["kind"] == (kind or "plain")), None)
        return f" ({os.path.basename(r['file'])}:{r['line']})" if r else ""

    view_file = {}
    for f in hand_files + model_files_:
        for m in re.finditer(r"(?m)^\s*view\s+([\w-]+)", read(f)):
            view_file.setdefault(m.group(1), os.path.basename(f))
    compiled = None if a.fast else export(project)
    if a.fast:
        pass  # the after-edit hook skips the compiled-model check; the full run at the end does it
    elif compiled is None:
        errors.append("Не удалось выгрузить модель (likec4 export json) — подписи связей не проверены")
    else:
        for vid, v in compiled.get("views", {}).items():  # a group that took no elements is invisible on the picture
            for n in v.get("nodes", []):
                if n.get("kind") == "@group" and not n.get("children"):
                    errors.append(f"Вид {vid}: группа «{n.get('title')}» пустая ({view_file.get(vid, '?')}) — `include *`"
                                  " стоит раньше групп или в группе нет элементов этого вида")
        for r in compiled.get("relations", {}).values():
            s, d = r["source"]["model"], r["target"]["model"]
            if not r.get("kind"):
                errors.append(f"Связь без типа (на схеме серый пунктир): {s} -> {d}{rel_at(s, d, None)}"
                              " — между системами писать -[business]->")
            if not text_of(r.get("title")):
                errors.append(f"Связь без подписи (на схеме будет undefined): {s} -> {d}"
                              f"{' [' + r['kind'] + ']' if r.get('kind') else ''}{rel_at(s, d, r.get('kind'))}")
        for q, e in sorted(compiled.get("elements", {}).items()):
            loc = f" ({os.path.basename(elements[q]['file'])}:{elements[q]['line']})" if q in elements else ""
            if not text_of(e.get("title")):
                errors.append(f"Элемент без названия: {q}{loc}")
            elif not text_of(e.get("description")):
                warnings.append(f"Элемент без описания (карточка будет пустой): {q} «{e['title']}»{loc}")

    total = sum(1 for r in rels if in_gen(r["file"])
                and (r["kind"] != "business" or frozenset((r["src"], r["dst"])) not in tech_pairs))
    summary = dict(repos=len(facts["org"]), on_diagram=len(on_diagram), skipped=len(skipped),
                   elements=sum(1 for e in elements.values() if in_gen(e["file"])),
                   relations=total, confirmed=confirmed, errors=len(errors), warnings=len(warnings))
    report(summary, errors, warnings, info, a.json,
           dict(archived=len(facts.get("skipped", {})), business=sum(1 for r in rels if r["kind"] == "business"),
                review=sum(1 for r in rels if r.get("review"))))
    sys.exit(1 if errors else 0)


def report(summary, errors, warnings, info, as_json, extra):
    if as_json:
        print(json.dumps(dict(summary=summary, errors=errors, warnings=warnings, info=info), ensure_ascii=False, indent=1))
        return
    print(f"Репозиториев: {summary['repos']} · на схеме: {summary['on_diagram']} · пропущено с причиной: {summary['skipped']}"
          f" · архивных и пустых: {extra.get('archived', 0)}")
    print(f"Элементов: {summary['elements']} · связей с проверкой по коду: {summary['relations']}, подтверждено: {summary['confirmed']}"
          f" · бизнес-связей C1: {extra.get('business', 0)}, ждут вычитки: {extra.get('review', 0)}")
    for title, items in ((f"ОШИБКИ ({len(errors)})", errors), (f"ПРОВЕРИТЬ ({len(warnings)})", warnings),
                         (f"К СВЕДЕНИЮ ({len(info)})", info)):
        print(f"\n{title}")
        for i in items:
            print("  - " + i)


if __name__ == "__main__":
    main()
