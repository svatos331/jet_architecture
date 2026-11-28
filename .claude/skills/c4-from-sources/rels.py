#!/usr/bin/env python3
"""Snapshot the relations of the model and list what changed since — for the re-check of fixed relations.

Usage:
    python3 -I rels.py snapshot NAME     # before the fixers start: <cache>/rels-NAME.json
    python3 -I rels.py diff NAME         # after them: changed and added relations by file, with line numbers

The project is C4_PROJECT, the current directory or the only one in projects/, as for verify.py.
Relations are grouped by (source, kind, target), and the relations of one group (an event per topic between
the same two containers) are compared as a list, so an edit of any of them is listed. A relation counts as
changed when its label or evidence changed. Removed relations are listed separately (nothing to re-check
in the files, but the reviewer should know).
"""
import json
import os
import sys

sys.dont_write_bytecode = True  # no __pycache__ inside the skill directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402
from verify import model_files, parse_model  # noqa: E402


def current():
    hand, gen = model_files(collect.PROJECT)
    _, rels, _ = parse_model(hand + gen)
    out = {}
    for r in rels:
        out.setdefault(f"{r['src']} -[{r['kind']}]-> {r['dst']}", []).append(dict(
            file=os.path.relpath(r["file"], collect.PROJECT), line=r["line"], label=r["label"] or "",
            cite=(r["cite"] or "").strip()))
    return out


def unmatched(items, others):
    """Entries of `items` with no equal (label, evidence) left in `others`, each match used once."""
    rest = [(o["label"], o["cite"]) for o in others]
    out = []
    for x in items:
        if (x["label"], x["cite"]) in rest:
            rest.remove((x["label"], x["cite"]))
        else:
            out.append(x)
    return out


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("snapshot", "diff"):
        sys.exit(__doc__)
    try:
        collect.configure()
    except collect.ConfigError as e:
        sys.exit(str(e))
    path = os.path.join(collect.CACHE, f"rels-{sys.argv[2]}.json")
    if sys.argv[1] == "snapshot":
        os.makedirs(collect.CACHE, exist_ok=True)
        with open(path, "w") as f:
            json.dump(current(), f, ensure_ascii=False, indent=1)
        print(f"snapshot: {path}")
        return
    old = {k: v if isinstance(v, list) else [v] for k, v in json.load(open(path)).items()}  # older snapshots: one per key
    new = current()
    label = lambda x: f" '{x['label']}'" if x["label"] else ""  # noqa: E731
    by_file, removed = {}, []
    for k, items in new.items():
        for v in unmatched(items, old.get(k, [])):
            by_file.setdefault(v["file"], []).append((v["line"], "новая" if k not in old else "изменена", k + label(v)))
    for k, items in old.items():
        gone = unmatched(items, new.get(k, []))
        # an edited relation is listed above as changed; only what has no counterpart any more is removed
        for o in gone[len(unmatched(new.get(k, []), items)):]:
            removed.append(f"{k}{label(o)} (было в {o['file']})")
    total = sum(len(x) for x in by_file.values())
    print(f"Изменено и добавлено связей: {total} в {len(by_file)} файлах; удалено: {len(removed)}\n")
    for f in sorted(by_file):
        print(f"## {f}")
        for line, what, k in sorted(by_file[f]):
            print(f"- строка {line} ({what}): {k}")
        print()
    if removed:
        print("## Удалены")
        for k in sorted(removed):
            print(f"- {k}")


if __name__ == "__main__":
    main()
