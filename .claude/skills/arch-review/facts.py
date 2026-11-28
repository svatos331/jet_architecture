#!/usr/bin/env python3
"""Сводка фактов о модели LikeC4 для архитектурного ревью.

Читает выгрузку `likec4 export json --skip-layout` и исходники *.c4, пишет facts.md —
единый вход для проверок arch-check-*. Ничего не оценивает: только собирает и считает.

Работает по проекту компании `projects/<имя>/`: ищет *.c4 только в нём. Проект берётся из пути
к model.json, иначе — как у скриптов c4-from-sources (C4_PROJECT=projects/<имя> или единственный проект).
Аналитические системы (для раздела о направлении потоков) — список id в `analytical_systems`
файла `c4-project.json` проекта: это знание о компании, а не о скилле.

Запуск из корня репозитория:
    npx likec4 export json --skip-layout -p <имя> projects/<имя>/ -o projects/<имя>/.cache/arch-review/model.json
    python3 -I .claude/skills/arch-review/facts.py projects/<имя>/.cache/arch-review/model.json > projects/<имя>/.cache/arch-review/facts.md
Без аргумента model.json берётся из projects/<имя>/.cache/arch-review/model.json.
"""
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ inside the skill directories
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "c4-from-sources"))
from c4paths import REPO, likec4_name, require_project  # noqa: E402
from verify import model_files, parse_model  # noqa: E402

REPO = Path(REPO)
ROOT = None  # каталог проекта компании, задаётся в main()
# Системы, которые по смыслу аналитические: данные должны течь В них, а не из них в операционные.
# Список — `analytical_systems` в c4-project.json проекта, задаётся в main().
ANALYTICAL = set()
DB_RE = re.compile(
    r"\b(MongoDB|Mongo|Postgres(?:QL)?|ClickHouse|MySQL|MariaDB|Redis|Valkey|SQLite|S3)\b"
    r"(?:\s+([A-Za-z_][\w\-]*))?"
)
DB_STOP = {"and", "for", "with", "cluster", "bucket", "buckets", "cache"}
TODO_RE = re.compile(r"уточнить|проверить|\?\s*$|todo|tbd", re.I)
SPRAWL_WORDS = ["dashboard", "dash", "bot", "monitor", "script", "cron", "loader", "updater", "sync", "bridge"]


def load(path):
    d = json.loads(Path(path).read_text())
    if isinstance(d, list):  # the export found several LikeC4 projects (a clone with its own model): take ours
        name = likec4_name(str(ROOT)) or ROOT.name
        d = next((x for x in d if isinstance(x, dict) and x.get("projectId") == name), None)
        if d is None:
            sys.exit(f"{path}: в выгрузке нет проекта LikeC4 «{name}» — выгрузи с `-p {name}`")
    return d["elements"], list(d["relations"].values()), d.get("views", {})


def system_of(fqn):
    return fqn.split(".")[0]


def desc(el):
    dsc = el.get("description")
    return (dsc.get("txt") or dsc.get("md") or "") if isinstance(dsc, dict) else (dsc or "")


def rel(f):
    """Путь для отчёта — от корня репозитория (projects/<имя>/...)."""
    try:
        return f.resolve().relative_to(REPO)
    except ValueError:
        return f


def c4_files():
    """Файлы модели проекта — те же, что читает verify.py (без .cache/, node_modules/, dist/ и вложенных проектов LikeC4)."""
    hand, gen = model_files(str(ROOT))
    return [Path(f) for f in hand + gen]


def locate(elements, files):
    """id элемента -> 'file:line' его объявления: по полному id из разбора модели (как в verify.py),
    а не по короткому имени — у контейнеров разных систем короткие имена совпадают."""
    texts = {f: f.read_text().splitlines() for f in files}
    parsed, _, _ = parse_model([str(f) for f in files])
    loc = {fqn: f"{rel(Path(parsed[fqn]['file']))}:{parsed[fqn]['line']}" for fqn in elements if fqn in parsed}
    return loc, texts


def header_notes(texts):
    """Начальные комментарии каждого файла — там описано то, что не нарисовано."""
    out = {}
    for f, lines in texts.items():
        block = []
        for line in lines:
            s = line.strip()
            if s.startswith("//"):
                block.append(s[2:].strip())
            elif s == "" and not block:
                continue
            else:
                break
        if block:
            out[str(rel(f))] = block
    return out


def todo_marks(texts):
    out = []
    for f, lines in texts.items():
        for i, line in enumerate(lines, 1):
            if "// проверить" in line or "уточнить" in line:
                out.append(f"{rel(f)}:{i}: {line.strip()[:200]}")
    return out


def sccs(nodes, edges):
    """Компоненты сильной связности (Тарьян), только размером > 1."""
    idx, low, on, st, res, counter = {}, {}, set(), [], [], [0]
    sys.setrecursionlimit(10000)

    def visit(v):
        idx[v] = low[v] = counter[0]
        counter[0] += 1
        st.append(v)
        on.add(v)
        for w in sorted(edges.get(v, ())):  # sorted: the same model gives the same report
            if w not in idx:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], idx[w])
        if low[v] == idx[v]:
            comp = []
            while True:
                w = st.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                res.append(sorted(comp))

    for n in nodes:
        if n not in idx:
            visit(n)
    return res


def longest_chain(edges, cyc_nodes):
    """Самая длинная цепочка синхронных вызовов (узлы из циклов пропускаем)."""
    memo = {}

    def go(v, seen):
        if v in memo:
            return memo[v]
        best = [v]
        for w in sorted(edges.get(v, ())):  # sorted: among chains of one length the same one is reported every time
            if w in seen or w in cyc_nodes:
                continue
            cand = [v] + go(w, seen | {w})
            if len(cand) > len(best):
                best = cand
        memo[v] = best
        return best

    best = []
    for v in sorted(edges):
        if v in cyc_nodes:
            continue
        c = go(v, {v})
        if len(c) > len(best):
            best = c
    return best


# Стрелка — от инициатора (кто вызывает, читает, пишет), а не по движению данных: `dwh.etl -[data]-> shop.db
# 'чтение: orders'` — данные идут из shop в DWH. Куда идут сами данные, говорят тип и подпись.
READS = re.compile(r"(?<!\w)(чтение|читает|read|reads|получение|скачивание)(?!\w)", re.I)
WRITES = re.compile(r"(?<!\w)(запись|пишет|write|writes|выгрузка|отправка|публикация)(?!\w)", re.I)


def payload(r):
    """(откуда, куда) идут данные по связи, или None, если это не установить: event — от издателя;
    подпись «чтение: …» — от цели к инициатору, «запись: …» — от инициатора к цели; иначе неизвестно."""
    s, t = r["source"]["model"], r["target"]["model"]
    if r.get("kind") == "event":
        return s, t
    text = (r.get("title") or "") + " " + (r.get("technology") or "")
    rd, wr = READS.search(text), WRITES.search(text)
    if rd and not wr:
        return t, s
    if wr and not rd:
        return s, t
    return None


def analytical_systems():
    try:
        cfg = json.loads((ROOT / "c4-project.json").read_text())
    except (OSError, ValueError):
        return set()
    return set(cfg.get("analytical_systems") or []) if isinstance(cfg, dict) else set()


def main():
    global ROOT, ANALYTICAL
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg in ("-h", "--help"):
        print(__doc__)
        return
    ROOT = Path(require_project(arg))
    ANALYTICAL = analytical_systems()
    elements, rels, views = load(arg or ROOT / ".cache" / "arch-review" / "model.json")
    files = c4_files()
    loc, texts = locate(elements, files)
    p = print

    kinds = defaultdict(int)
    for e in elements.values():
        kinds[e["kind"]] += 1
    rkinds = defaultdict(int)
    for r in rels:
        rkinds[r.get("kind", "-")] += 1

    p("# Факты о модели (сгенерировано facts.py — не править руками)\n")
    p(f"Элементы: {dict(kinds)}. Связи: {dict(rkinds)}. Видов: {len(views)}.\n")
    p("Типы связей: calls — синхронный вызов; event — асинхронное событие; data — перенос/чтение данных; "
      "business — связь уровня C1.\n")

    # --- Элементы
    p("## 1. Элементы\n")
    p("| id | kind | title | technology | description | где |")
    p("|---|---|---|---|---|---|")
    for fqn, e in sorted(elements.items()):
        p(f"| `{fqn}` | {e['kind']} | {e.get('title','')} | {e.get('technology','') or '—'} | "
          f"{desc(e).replace('|','/')[:160] or '—'} | {loc.get(fqn,'?')} |")

    # --- Связи
    p("\n## 2. Связи\n")
    by_kind = defaultdict(list)
    for r in rels:
        by_kind[r.get("kind", "-")].append(r)
    for k in ("business", "calls", "event", "data", "-"):
        if not by_kind.get(k):
            continue
        p(f"\n### {k} ({len(by_kind[k])})\n")
        for r in sorted(by_kind[k], key=lambda r: (r["source"]["model"], r["target"]["model"])):
            t = r.get("title", "") or "∅ без подписи"
            tech = f" [{r['technology']}]" if r.get("technology") else ""
            p(f"- `{r['source']['model']}` → `{r['target']['model']}`: {t}{tech}")

    # --- Хранилища
    p("\n## 3. Хранилища данных (из поля technology)\n")
    stores = defaultdict(set)
    for fqn, e in elements.items():
        for eng, name in DB_RE.findall(e.get("technology", "") or ""):
            eng = {"Mongo": "MongoDB", "PostgreSQL": "Postgres"}.get(eng, eng)
            key = f"{eng} {name}" if name and name.lower() not in DB_STOP else f"{eng} (без имени)"
            stores[key].add(fqn)
    p("| хранилище | контейнеры |")
    p("|---|---|")
    for k, v in sorted(stores.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        mark = " **← несколько владельцев**" if len(v) > 1 and "(без имени)" not in k else ""
        p(f"| {k} | {', '.join(f'`{x}`' for x in sorted(v))}{mark} |")
    db_reads = [r for r in rels if r.get("kind") == "data" and re.search(
        r"mongo|postgres|clickhouse|mysql|select|чтение.*(бд|баз)|из (бд|базы)|реплик", (r.get("title", "") + " " + r.get("technology", "")), re.I)]
    p("\nСвязи data, похожие на прямое чтение чужой БД:")
    for r in db_reads:
        p(f"- `{r['source']['model']}` → `{r['target']['model']}`: {r.get('title','')} {r.get('technology','')}")
    if not db_reads:
        p("- нет")

    # --- Граф синхронных вызовов
    p("\n## 4. Связность\n")
    ours = {k for k, e in elements.items() if e["kind"] in ("system", "container")}
    # Только наши элементы: вебхуки внешних провайдеров дают «циклы», которые циклами связности не являются.
    calls = defaultdict(set)
    for r in rels:
        s, t = r["source"]["model"], r["target"]["model"]
        if r.get("kind") == "calls" and s in ours and t in ours:
            calls[s].add(t)
    nodes = set(calls) | {t for ts in calls.values() for t in ts}
    cyc = sccs(sorted(nodes), calls)
    p("### Циклы синхронных вызовов между нашими контейнерами (calls)\n")
    for c in cyc:
        cs = set(c)
        edges = [f"{a}→{b}" for a in c for b in sorted(calls.get(a, ())) if b in cs]
        p(f"- {len(c)} узлов: {', '.join(f'`{x}`' for x in c)}")
        p(f"  - рёбра: {'; '.join(edges)}")
    if not cyc:
        p("- нет")
    chain = longest_chain(calls, {x for c in cyc for x in c})
    p(f"\n### Самая длинная цепочка calls без циклов: {len(chain)} узлов\n")
    p(" → ".join(f"`{x}`" for x in chain))

    fan_in, fan_out = defaultdict(set), defaultdict(set)
    for r in rels:
        if r.get("kind") in ("calls", "event", "data"):
            fan_out[r["source"]["model"]].add(r["target"]["model"])
            fan_in[r["target"]["model"]].add(r["source"]["model"])
    p("\n### Больше всего входящих (calls/event/data) — кандидаты в единую точку отказа\n")
    for k, v in sorted(fan_in.items(), key=lambda kv: -len(kv[1]))[:12]:
        p(f"- `{k}` ({elements.get(k,{}).get('kind','?')}): {len(v)} — {', '.join(sorted(v))[:300]}")
    p("\n### Больше всего исходящих — кандидаты в «божественный сервис»\n")
    for k, v in sorted(fan_out.items(), key=lambda kv: -len(kv[1]))[:12]:
        p(f"- `{k}`: {len(v)} — {', '.join(sorted(v))[:300]}")

    p("\n### Синхронные вызовы между контейнерами разных наших систем\n")
    cross = [r for r in rels if r.get("kind") == "calls"
             and r["source"]["model"] in ours and r["target"]["model"] in ours
             and system_of(r["source"]["model"]) != system_of(r["target"]["model"])]
    for r in cross:
        p(f"- `{r['source']['model']}` → `{r['target']['model']}`: {r.get('title','')}")
    if not cross:
        p("- нет")

    # --- Направление потоков
    p("\n## 5. Потоки из аналитических систем в операционные\n")
    unknown = sorted(ANALYTICAL - set(elements))
    p(f"Аналитические системы: {', '.join(sorted(ANALYTICAL)) or 'не заданы'}"
      + (f" (в модели нет: {', '.join(unknown)})" if unknown else "") + ".\n")
    if not ANALYTICAL:
        p("- раздел пуст: список id аналитических систем (DWH, аналитическая платформа) — `analytical_systems`"
          " в c4-project.json проекта\n")
    def operational(fqn):
        return system_of(fqn) not in ANALYTICAL and elements.get(fqn, {}).get("kind") in ("system", "container")

    rev, unknown_dir = [], []
    for r in rels:
        s, t = r["source"]["model"], r["target"]["model"]
        flow = payload(r)
        if flow:
            if system_of(flow[0]) in ANALYTICAL and operational(flow[1]):
                rev.append(r)
        elif system_of(s) in ANALYTICAL and operational(t):
            unknown_dir.append(r)
    p("Данные идут из аналитической системы в операционную (по типу и подписи связи; стрелка — от инициатора):")
    for r in rev:
        p(f"- [{r.get('kind')}] `{r['source']['model']}` → `{r['target']['model']}`: {r.get('title','')}")
    if not rev:
        p("- нет")
    p("\nАналитическая система — инициатор, а куда идут данные, по подписи не понять (уточнить по коду или основанию):")
    for r in unknown_dir:
        p(f"- [{r.get('kind')}] `{r['source']['model']}` → `{r['target']['model']}`: {r.get('title','')}")
    if not unknown_dir:
        p("- нет")

    # --- Внешние системы
    p("\n## 6. Внешние системы: сколько наших контейнеров ходят к ним напрямую\n")
    ext = {k for k, e in elements.items() if e["kind"] == "externalSystem"}
    touch = defaultdict(set)
    for r in rels:
        if r.get("kind") == "business":
            continue
        s, t = r["source"]["model"], r["target"]["model"]
        if t in ext and s in ours:
            touch[t].add(s)
        if s in ext and t in ours:
            touch[s].add(t)
    for k, v in sorted(touch.items(), key=lambda kv: -len(kv[1])):
        p(f"- `{k}` ({elements[k].get('title','')}): {len(v)} — {', '.join(sorted(v))}")

    # --- Похожие по назначению
    p("\n## 7. Контейнеры, похожие по назначению (по словам в id/названии)\n")
    groups = defaultdict(list)
    for fqn, e in elements.items():
        if e["kind"] != "container":
            continue
        hay = (fqn + " " + e.get("title", "")).lower()
        for w in SPRAWL_WORDS:
            if re.search(rf"(^|[\W_.-]){w}", hay):
                groups[w].append(fqn)
                break
    for w, v in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(v) < 2:
            continue
        p(f"\n**{w}** ({len(v)}):")
        for fqn in sorted(v):
            p(f"- `{fqn}` — {desc(elements[fqn])[:160]}")

    # --- Гигиена
    p("\n## 8. Гигиена модели\n")
    rel_nodes = {r["source"]["model"] for r in rels} | {r["target"]["model"] for r in rels}
    orphans = [k for k, e in elements.items() if e["kind"] in ("container", "externalSystem") and k not in rel_nodes]
    p("Элементы без связей: " + (", ".join(f"`{x}`" for x in sorted(orphans)) or "нет"))
    nodesc = [k for k, e in elements.items() if not desc(e)]
    p("\nЭлементы без описания: " + (", ".join(f"`{x}`" for x in sorted(nodesc)) or "нет"))
    notech = [k for k, e in elements.items() if e["kind"] == "container" and not e.get("technology")]
    p("\nКонтейнеры без technology: " + (", ".join(f"`{x}`" for x in sorted(notech)) or "нет"))
    vague = [r for r in rels if not r.get("title") or TODO_RE.search(r.get("title", ""))]
    p("\nСвязи без подписи или с пометкой «уточнить»:")
    for r in vague:
        p(f"- [{r.get('kind')}] `{r['source']['model']}` → `{r['target']['model']}`: {r.get('title') or '∅'}")
    if not vague:
        p("- нет")
    systems = [k for k, e in elements.items() if e["kind"] == "system"]
    empty = [s for s in systems if not any(k.startswith(s + ".") for k in elements)]
    p("\nСистемы без контейнеров (не разобраны на C2): " + (", ".join(f"`{x}`" for x in empty) or "нет"))
    p("\nПометки в исходниках («// проверить», «уточнить»):")
    for m in todo_marks(texts):
        p(f"- {m}")

    # --- Заметки из комментариев
    p("\n## 9. Заметки из шапок файлов (то, что известно, но не нарисовано)\n")
    for f, block in sorted(header_notes(texts).items()):
        p(f"\n**{f}**")
        for line in block:
            p(f"> {line}")


if __name__ == "__main__":
    main()
