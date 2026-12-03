"""Where the company project lives.

The repository holds only tools (skills, agents, hooks, LikeC4 setup). Everything about one company —
its sources config, model, decisions, icons, caches, reviews — lives in `projects/<name>/`, which is
git-ignored. Any company clones the repository and creates its own `projects/<name>/`.

The project is found, in order:
  1. the `projects/<name>/` that contains a given path (a hook passes the edited file, facts.py its model.json):
     a path names its project more precisely than the environment does;
  2. env C4_PROJECT (absolute, or relative to the repository root);
  3. the `projects/<name>/` that contains the current directory;
  4. the only `projects/<name>/` with a `c4-project.json`.
"""
import glob
import os

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
PROJECTS = os.path.join(REPO, "projects")


def _owner(path):
    rel = os.path.relpath(os.path.abspath(path), PROJECTS)
    if rel.startswith("..") or rel == ".":
        return None
    return os.path.join(PROJECTS, rel.split(os.sep)[0])


def all_projects():
    return sorted(os.path.dirname(p) for p in glob.glob(os.path.join(PROJECTS, "*", "c4-project.json")))


def project_dir(hint=None):
    if hint and _owner(hint):
        return _owner(hint)
    env = os.environ.get("C4_PROJECT")
    if env:
        return os.path.abspath(env if os.path.isabs(env) else os.path.join(REPO, env))
    if _owner(os.getcwd()):
        return _owner(os.getcwd())
    found = all_projects()
    return found[0] if len(found) == 1 else None


def require_project(hint=None):
    p = project_dir(hint)
    if not p:
        found = all_projects()
        raise SystemExit("Не выбран проект компании: " + (
            "несколько в projects/ — укажите C4_PROJECT=projects/<имя> (" + ", ".join(os.path.basename(x) for x in found) + ")"
            if found else "создайте projects/<имя>/c4-project.json (раздел «Источники» скилла c4-from-sources)"))
    return p


def resolve_project(path):
    """An explicitly named project (`--project`): relative to the current directory, else to the repository root."""
    if os.path.isabs(path) or os.path.isdir(path):
        return os.path.abspath(path)
    return os.path.abspath(os.path.join(REPO, path))


def likec4_name(project):
    """The LikeC4 project name from <project>/likec4.config.json (for `likec4 … -p <name>`), or None."""
    import json
    try:
        name = json.load(open(os.path.join(project, "likec4.config.json"), encoding="utf-8")).get("name")
    except (OSError, ValueError, AttributeError):
        return None
    return name if isinstance(name, str) and name else None
