#!/usr/bin/env python3
"""Check the generated LikeC4 model against what the repositories actually say.

Usage:
    python3 -I verify.py [--project DIR] [--cache DIR] [--json]

Reads DIR/generated/*.c4, _skipped.tsv, _hosts.tsv, _ignored.tsv and the collector output
(facts.json and the clones). Exit code 1 when there are errors.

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
  6. the model passes `likec4 validate`;
  7. no relation is left without a label and no element without a title or description
     (LikeC4 renders the gap as `undefined`).
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect import read, walk, CODE_EXT, PROJECT, CACHE, SOURCES, CFG, SVC_SUFFIX, UNIT_SKIP_SUFFIXES  # noqa: E402

# trust of a source: as set in c4-project.json, otherwise by its type (see «Уровни доверия» in SKILL.md)
TRUST_BY_TYPE = {"git-org": "confirmed", "git-repo": "confirmed", "spec": "intended"}
TRUST = {x.get("id"): x.get("trust") or TRUST_BY_TYPE.get(x.get("type"), "claimed") for x in SOURCES}
GITOPS_REPO = CFG.get("gitops_repo") or ""
GIT_SOURCE = next((x.get("id") for x in SOURCES if x.get("type") in ("git-org", "git-repo")), None)
# repositories listed one by one (git-repo) count as part of the organization for the bookkeeping checks
LISTED_REPOS = {re.sub(r"\.git$", "", u.rstrip("/").rsplit("/", 1)[-1])
                for x in SOURCES if x.get("type") == "git-repo" for u in x.get("repos", [])}
TRUST_RU = {"intended": "задумано (спецификация)", "claimed": "со слов (документ, диаграмма, макет)"}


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

EL = re.compile(r"^\s*([\w-]+)\s*=\s*(\w+)\s+'([^']*)'\s*(\{)?\s*$")
EXTEND = re.compile(r"^\s*extend\s+([\w.-]+)\s*\{\s*$")
REL = re.compile(r"^\s*([\w.-]+)\s+(?:-\[(\w+)\]->|->)\s+([\w.-]+)(?:\s+'([^']*)')?\s*(?:\{)?\s*"
                 r"(?://\s*проверить\s*)?(?://\s*основание:\s*(.+))?$")
SUBJ = re.compile(r"[a-z_]+(?:\.[a-z_*{}]+)+")
NOT_UNIT = re.compile(r"//\s*Не вынесен[ы]?:\s*(.+)")


def parse_model(files):
    """Return elements {fqn: {title, kind, file}} and relations [{src, dst, kind, label, cite, file, line}]."""
    elements, raw = {}, []
    for path in files:
        stack, in_model = [], False
        for no, line in enumerate(read(path).split("\n"), 1):
            code = line.split("//")[0] if "основание:" not in line else line
            if re.match(r"^\s*(model|views|specification)\s*\{", code):
                in_model = code.strip().startswith("model")
                continue
            if not in_model:
                continue
            if re.search(r"\bshape\s+(storage|queue)\b", code):  # storages and brokers are containers, not services
                cur = ".".join(x for x in stack if x)
                if cur in elements:
                    elements[cur]["store"] = True
            m = EL.match(code)
            if m:
                fqn = ".".join([s for s in stack if s] + [m.group(1)])
                elements[fqn] = dict(title=m.group(3), kind=m.group(2), file=path)
                if m.group(4):
                    stack.append(m.group(1))
                continue
            m = EXTEND.match(code)
            if m:
                stack.append(m.group(1))
                continue
            m = REL.match(code)
            if m:
                raw.append(dict(src=m.group(1), dst=m.group(3), kind=m.group(2) or "plain", label=m.group(4) or "",
                                review="// проверить" in line,
                                cite=m.group(5), scope=".".join(s for s in stack if s), file=path, line=no))
                if line.split("//")[0].rstrip().endswith("{"):  # not a "{" at the end of an evidence comment
                    stack.append("")
                continue
            if code.strip().endswith("{"):
                stack.append("")
            elif code.strip() == "}" and stack:
                stack.pop()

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=PROJECT)
    ap.add_argument("--cache", default=CACHE)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--fast", action="store_true",
                    help="skip the compiled-model check (likec4 export, ~25 s) — for the after-edit hook")
    a = ap.parse_args()
    gen = os.path.join(a.project, "generated")
    fp = os.path.join(a.cache, "facts.json")
    # a project without a git source has no collector facts: repository checks then have nothing to compare
    facts = json.load(open(fp)) if os.path.isfile(fp) else {"repos": {}, "org": []}
    repos = facts["repos"]

    def tsv(name):
        rows = []
        for line in read(os.path.join(gen, name)).split("\n"):
            if line.strip() and not line.startswith("#") and "\t" in line:
                rows.append(line.split("\t", 1))
        return rows

    skipped = dict(tsv("_skipped.tsv"))
    ignored = {tuple(k.split("\t")[0].split(":", 1)) for k, _ in tsv("_ignored.tsv")}
    hosts = [(el, re.compile(rx)) for el, rx in tsv("_hosts.tsv")]
    model_files = sorted(os.path.join(gen, f) for f in os.listdir(gen) if f.endswith(".c4"))
    hand_files = sorted(os.path.join(a.project, f) for f in os.listdir(a.project) if f.endswith(".c4"))
    elements, rels, broken = parse_model(hand_files + model_files)
    # generated/<repo>.c4 — one repository; generated/src-<id>.c4 — a non-git source, not a repository
    src_files = {f for f in model_files if os.path.basename(f)[:-3] in {f"src-{i}" for i in TRUST}}
    file_repo = {f: os.path.basename(f)[:-3] for f in model_files
                 if not os.path.basename(f).startswith("_") and f not in src_files}
    errors, warnings, info = [], [], []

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
                if not ((UNIT_SKIP_SUFFIXES and u.endswith(UNIT_SKIP_SUFFIXES)) or u == "(repo)"):
                    errors.append(f"{repo}: задеплоенный сервис {u} не вынесен на схему и не назван в строке «// Не вынесен:»")
        # storages and brokers are containers too (canonical C4), but they are not deploy units of the repo
        stores = set(re.findall(r"container '([^']*)' \{[^{}]*?style \{[^}]*shape (?:storage|queue)", text))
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

    ev = Evidence(a.cache, facts)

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
        fam = lambda p, q: p == q or p.startswith(q + ".") or q.startswith(p + ".")
        return any((fam(r["src"], x) and fam(r["dst"], y)) or (fam(r["src"], y) and fam(r["dst"], x)) for r in rels)

    def patterns(q):
        pats = [rx for el, rx in hosts if el == q]
        if "." in q and not elements[q].get("store"):  # an internal service is also addressable by its deploy name
            t = re.escape(elements[q]["title"])
            pats.append(re.compile(rf"(?<![\w-]){t}{re.escape(SVC_SUFFIX)}(?![\w-])|(?<![\w-]){t}:\d+"))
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
                if re.search(rf"^{t}{re.escape(SVC_SUFFIX)}(\b|$)|^{t}(:\d+)?$", val):
                    targets.add(s)
            for t in targets:
                if t == q or t.split(".")[0] == q or q.startswith(t + "."):
                    continue
                if not related(q, t):
                    errors.append(f"{repo}/{u}: в конфигурации есть {item[:90]} → {t}, а связи {q} ↔ {t} на схеме нет"
                                  f" (если это не обмен данными — строка «{repo}/{u}:{key}» в _ignored.tsv)")

    # ---- 4. diagram -> evidence
    top = lambda q: q.split(".")[0]
    tech_pairs = {frozenset((top(r["src"]), top(r["dst"]))) for r in rels
                  if r["kind"] in ("calls", "event", "data") and top(r["src"]) != top(r["dst"])}
    confirmed = 0
    for r in rels:
        if os.path.dirname(r["file"]) != gen:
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

        if r["cite"]:
            ok, src, why = check_cite(r["cite"], a.cache)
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
        if (r["kind"] == "data" and os.path.dirname(r["file"]) == gen and API_WORDS.search(r["label"] or "")
                and not STORE_WORDS.search(r["label"] or "")):
            warnings.append(f"Тип под вопросом ({os.path.basename(r['file'])}:{r['line']}): {r['src']} -[data]-> {r['dst']} "
                            f"'{r['label']}' — подпись говорит о вызове API: если API отвечает на запрос, это `calls` от вызывающего")

    # ---- 4b. C1: business relations cover the technical ones and rest on them
    # delivery channels (#channel: messengers, mail, SMS, push) are not recipients on C1 — no business relation required
    channels = {m.group(1) for f in hand_files + model_files
                for m in re.finditer(r"(?m)^\s*([\w-]+)\s*=\s*externalSystem\s+'[^']*'\s*\{([^{}]*)", read(f))
                if re.search(r"#channel\b", m.group(2))}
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
            errors.append(f"Дубль: между системами {r['src']} и {r['dst']} есть и бизнес-связь, и техническая "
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
        if "." not in q and os.path.dirname(e["file"]) == gen and q not in shown:
            warnings.append(f"C1: {q} «{e['title']}» нет ни на одном виде по направлениям в _views.c4")
    # every system of ours has its own context view <id>_c1
    view_ids = set(re.findall(r"^\s*view\s+([\w-]+)", read(os.path.join(gen, "_views.c4")), re.M))
    for q, e in sorted(elements.items()):
        ours = os.path.dirname(e["file"]) == gen or any(x.startswith(q + ".") for x in elements)
        if "." not in q and e["kind"] == "system" and ours and f"{q}_c1" not in view_ids:
            warnings.append(f"C1: у системы {q} «{e['title']}» нет контекстного вида {q}_c1 в _views.c4")

    # ---- 5. structure
    used = {x for r in rels for x in (r["src"], r["dst"])}
    for q, e in sorted(elements.items()):
        if os.path.dirname(e["file"]) != gen:
            continue
        if q not in used and not any(u.startswith(q + ".") for u in used):
            info.append(f"Без связей: {q} «{e['title']}»")
    v = subprocess.run(["npx", "likec4", "validate"], cwd=a.project, capture_output=True, text=True)
    if "✓ Valid" not in v.stdout + v.stderr:
        errors.append("likec4 validate не проходит — запустите его в каталоге проекта")

    # ---- 6. nothing renders as "undefined": every relation is labelled, every element is described
    # (checked on the compiled model, so hand-written files and multi-line definitions are covered too)
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
      if a.fast:
        compiled = None
      else:
        out = os.path.join(tmp, "model.json")
        subprocess.run(["npx", "likec4", "export", "json", "-o", out], cwd=a.project, capture_output=True, text=True)
        try:
            compiled = json.load(open(out))
        except (OSError, ValueError):
            compiled = None
    def text_of(v):  # a field is plain text or {"txt": ...} / {"md": ...}
        if isinstance(v, dict):
            v = v.get("txt") or v.get("md") or ""
        return (v or "").strip()

    if compiled is None and a.fast:
        pass  # the after-edit hook skips the compiled-model check; the full run at the end does it
    elif compiled is None:
        errors.append("Не удалось выгрузить модель (likec4 export json) — подписи связей не проверены")
    else:
        for vid, v in compiled.get("views", {}).items():  # a group that took no elements is invisible on the picture
            for n in v.get("nodes", []):
                if n.get("kind") == "@group" and not n.get("children"):
                    errors.append(f"Вид {vid}: группа «{n.get('title')}» пустая — `include *` стоит раньше групп или в группе нет элементов этого вида")
        for r in compiled.get("relations", {}).values():
            if not r.get("kind"):
                errors.append(f"Связь без типа (на схеме серый пунктир): {r['source']['model']} -> {r['target']['model']}"
                              " — между системами писать -[business]->")
            if not text_of(r.get("title")):
                errors.append(f"Связь без подписи (на схеме будет undefined): {r['source']['model']} -> {r['target']['model']}"
                              f"{' [' + r['kind'] + ']' if r.get('kind') else ''}")
        for q, e in sorted(compiled.get("elements", {}).items()):
            if not text_of(e.get("title")):
                errors.append(f"Элемент без названия: {q}")
            elif not text_of(e.get("description")):
                warnings.append(f"Элемент без описания (карточка будет пустой): {q} «{e['title']}»")

    total = sum(1 for r in rels if os.path.dirname(r["file"]) == gen
                and (r["kind"] != "business" or frozenset((r["src"], r["dst"])) not in tech_pairs))
    business = sum(1 for r in rels if r["kind"] == "business")
    summary = dict(repos=len(facts["org"]), on_diagram=len(on_diagram), skipped=len(skipped),
                   elements=sum(1 for e in elements.values() if os.path.dirname(e["file"]) == gen),
                   relations=total, confirmed=confirmed, errors=len(errors), warnings=len(warnings))
    if a.json:
        print(json.dumps(dict(summary=summary, errors=errors, warnings=warnings, info=info), ensure_ascii=False, indent=1))
    else:
        print(f"Репозиториев: {summary['repos']} · на схеме: {summary['on_diagram']} · пропущено с причиной: {summary['skipped']}"
              f" · архивных и пустых: {len(facts.get('skipped', {}))}")
        print(f"Элементов: {summary['elements']} · связей с проверкой по коду: {total}, подтверждено: {confirmed}"
              f" · бизнес-связей C1: {business}, ждут вычитки: {sum(1 for r in rels if r.get('review'))}")
        for title, items in ((f"ОШИБКИ ({len(errors)})", errors), (f"ПРОВЕРИТЬ ({len(warnings)})", warnings),
                             (f"К СВЕДЕНИЮ ({len(info)})", info)):
            print(f"\n{title}")
            for i in items:
                print("  - " + i)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
