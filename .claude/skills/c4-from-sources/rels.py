#!/usr/bin/env python3
"""Snapshot the relations of the model and list what changed since — for the re-check of fixed relations.

Usage:
    python3 -I rels.py snapshot NAME     # before the fixers start: <cache>/rels-NAME.json
    python3 -I rels.py diff NAME         # after them: changed and added relations by file, with line numbers

A relation is identified by (source, kind, target); it counts as changed when its label or evidence changed.
Removed relations are listed separately (nothing to re-check in the files, but the reviewer should know).
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect import PROJECT, CACHE  # noqa: E402
from verify import parse_model  # noqa: E402


def current():
    gen = os.path.join(PROJECT, "generated")
    files = sorted(os.path.join(gen, f) for f in os.listdir(gen) if f.endswith(".c4"))
    hand = sorted(os.path.join(PROJECT, f) for f in os.listdir(PROJECT) if f.endswith(".c4"))
    _, rels, _ = parse_model(hand + files)
    out = {}
    for r in rels:
        key = f"{r['src']} -[{r['kind']}]-> {r['dst']}"
        out[key] = dict(file=os.path.relpath(r["file"], PROJECT), line=r["line"], label=r["label"] or "", cite=(r["cite"] or "").strip())
    return out


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("snapshot", "diff"):
        sys.exit(__doc__)
    path = os.path.join(CACHE, f"rels-{sys.argv[2]}.json")
    if sys.argv[1] == "snapshot":
        os.makedirs(CACHE, exist_ok=True)
        json.dump(current(), open(path, "w"), ensure_ascii=False, indent=1)
        print(f"snapshot: {path}")
        return
    old, new = json.load(open(path)), current()
    by_file = {}
    for k, v in new.items():
        o = old.get(k)
        if o is None or (o["label"], o["cite"]) != (v["label"], v["cite"]):
            by_file.setdefault(v["file"], []).append((v["line"], "новая" if o is None else "изменена", k))
    removed = sorted(k for k in old if k not in new)
    total = sum(len(x) for x in by_file.values())
    print(f"Изменено и добавлено связей: {total} в {len(by_file)} файлах; удалено: {len(removed)}\n")
    for f in sorted(by_file):
        print(f"## {f}")
        for line, what, k in sorted(by_file[f]):
            print(f"- строка {line} ({what}): {k}")
        print()
    if removed:
        print("## Удалены")
        for k in removed:
            print(f"- {k} (было в {old[k]['file']})")


if __name__ == "__main__":
    main()
