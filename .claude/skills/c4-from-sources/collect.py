#!/usr/bin/env python3
"""Source adapter for a git organization (GitHub or GitLab, see `sources` in c4-project.json):
collect deployment and dependency evidence for its repositories.

Usage:
    python3 -I collect.py REPO [REPO ...]
    python3 -I collect.py --all
    python3 -I collect.py --project projects/<name> --all

Writes into <project>/.cache/c4-from-sources (override with --out): repos/<name> (shallow clones),
digest/<name>.md (one per repo), index.md (one line per repo with a deploy verdict)
and facts.json (the same facts for verify.py). A run over some repositories updates their lines
and keeps the others.

Never reads secret material: directories named secrets / sealed-secrets /
credentials / ssh_keys and key or .env files are skipped entirely, and credentials
inside values (URLs with a password, webhook tokens, keys in query strings) are masked.
"""
import argparse
import fnmatch
import glob
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict

# The repository holds only tools; the company project (config, model, clones, snapshots, digests) is projects/<name>/.
sys.dont_write_bytecode = True  # no __pycache__ inside the skill directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from c4paths import require_project, resolve_project  # noqa: E402

# Everything company-specific lives in the project, not in the skill: configure() fills these from
# projects/<name>/c4-project.json. Scripts call it after reading their arguments, so `--project` picks the project.
PROJECT = CACHE = None
CONFIG, SOURCES, CFG = {}, [], {}
PROVIDER, HOST, ORG, GITOPS, SVC_SUFFIX = "github", "", "", "", "-svc"
UNIT_SKIP_SUFFIXES, GITOPS_IGNORE, UNIT_PREFIXES = (), set(), []
FALLBACK = {}  # repository -> (deployed revision that could not be fetched, why): its facts are from the default branch
PATHS = {}  # file-safe repository name -> path in the organization (GitLab subgroups: sub/name -> sub__name)
VAL_LINK = DEPLOY_MARKERS = GH_ENV = None


class ConfigError(Exception):
    """c4-project.json is missing a project, is not JSON or has the wrong shape."""


def configure(project=None):
    """Load the company project: `project` if given, else C4_PROJECT, the current directory or the only project."""
    global PROJECT, CACHE, CONFIG, SOURCES, CFG, PROVIDER, HOST, ORG, GITOPS, SVC_SUFFIX
    global UNIT_SKIP_SUFFIXES, GITOPS_IGNORE, UNIT_PREFIXES, VAL_LINK, DEPLOY_MARKERS, GH_ENV
    try:
        PROJECT = resolve_project(project) if project else require_project()
    except SystemExit as e:
        raise ConfigError(str(e))
    CACHE = os.path.join(PROJECT, ".cache", "c4-from-sources")
    path = os.path.join(PROJECT, "c4-project.json")
    try:
        CONFIG = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
    except ValueError as e:
        raise ConfigError(f"c4-project.json: не разбирается как JSON ({e})")
    if not isinstance(CONFIG, dict):
        raise ConfigError("c4-project.json: ожидается объект JSON")
    SOURCES = [x for x in CONFIG.get("sources") or ([dict(CONFIG, id="git", type="git-org")] if CONFIG.get("org") else [])
               if isinstance(x, dict)]
    # this adapter handles the first git organization; other source types are read by the procedure in SKILL.md
    CFG = next((x for x in SOURCES if x.get("type") == "git-org"), {})
    PROVIDER = CFG.get("provider", "github")
    HOST = CFG.get("host") or {"github": "github.com", "gitlab": "gitlab.com"}.get(PROVIDER, "")
    ORG = CFG.get("org", "")
    # gh talks to github.com unless GH_HOST names the server: GitHub Enterprise is set by `host`
    GH_ENV = dict(os.environ, GH_HOST=HOST) if PROVIDER == "github" and CFG.get("host") else None
    GITOPS = CFG.get("gitops_repo") or ""  # ArgoCD repository; none — deploy is judged by CI/CD only
    SVC_SUFFIX = CFG.get("service_dns_suffix", "-svc")  # how internal services are addressed in config (name-svc)
    UNIT_SKIP_SUFFIXES = tuple(CFG.get("unit_skip_suffixes", []))  # deploy units that are not services (DB, secrets)
    GITOPS_IGNORE = set(CFG.get("gitops_ignore_repos", []))
    UNIT_PREFIXES = CFG.get("unit_name_prefixes", [])
    tlds = "|".join(["com", "app", "io", "net", "org", "dev", "ai", "cloud", "local", "co", "tech", "info", "biz"]
                    + [re.escape(t) for t in CFG.get("extra_tlds", [])])
    VAL_LINK = re.compile(rf"://|{re.escape(SVC_SUFFIX)}\b|\.svc\b|[a-z0-9-]+\.({tlds})\b")
    DEPLOY_MARKERS = [
        ("Cloudflare Pages/Workers", r"wrangler|cloudflare/pages-action"),
        ("S3 static site", r"aws s3 (sync|cp)|s3-sync-action"),
        ("CloudFront", r"cloudfront create-invalidation"),
        ("container image push", r"docker/build-push-action|docker push|amazon-ecr-login|ecr get-login"),
        ("GitOps version bump", (rf"{re.escape(ORG)}/{re.escape(GITOPS)}|" if GITOPS else "") + r"versions/.*\.yaml|argocd app"),
        ("kubectl/helm", r"\bkubectl (apply|set|rollout)|\bhelm (upgrade|install)"),
        ("GitHub Pages", r"actions/deploy-pages|peaceiris/actions-gh-pages|gh-pages"),
        ("Vercel/Netlify/Fly", r"vercel|netlify|flyctl"),
        ("SSH/rsync deploy", r"appleboy/ssh-action|appleboy/scp-action|\brsync\b|\bscp\b"),
        ("mobile store release", r"fastlane|upload-google-play|testflight|app-store-connect|firebase.*distribution|eas build"),
        ("Lambda/serverless", r"aws lambda update|serverless deploy|sam deploy"),
        ("shared deploy workflow", CFG.get("shared_deploy_workflow_regex") or r"(?!x)x"),
        ("package publish (library signal)", r"npm publish|twine upload|goreleaser|pub publish"),
    ]
    return PROJECT


SECRET_DIRS = {"secrets", "sealed-secrets", "credentials", "ssh_keys"}
SKIP_DIRS = {
    ".git", "node_modules", "vendor", "dist", "build", ".venv", "venv", "__pycache__", ".idea", "logs",
    "docs", "doc", "test", "tests", "testdata", "mocks", "mock", "fixtures", "e2e",
    "coverage", ".next", ".nuxt", "Pods", "static", "public", "assets", "migrations",
} | SECRET_DIRS
SECRET_FILE = re.compile(r"(\.pem|\.key|\.p12|\.jks|\.keystore)$|^\.env(\.(?!example|sample|template).*)?$|credential|secret", re.I)
# A LikeC4 config inside a clone makes the clone a second LikeC4 project next to the company model.
LIKEC4_CONFIG = re.compile(r"^(\.likec4rc|\.likec4\.config\.json|likec4\.config\.(json5?|[cm]?js|[cm]?ts))$")
CODE_EXT = {".go", ".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".kt", ".dart", ".rb", ".java",
            ".swift", ".yaml", ".yml", ".toml", ".example", ".sample", ".sh"}
NOISE_HOSTS = re.compile(
    r"(^|\.)(github\.com|githubusercontent\.com|golang\.org|go\.dev|w3\.org|example\.(com|org)|"
    r"npmjs\.(com|org)|apache\.org|mozilla\.org|stackoverflow\.com|opentelemetry\.io|json-schema\.org|"
    r"k8s\.io|kubernetes\.io|python\.org|pypi\.org|readthedocs\.io|wikipedia\.org|schema\.org|"
    r"shields\.io|yarnpkg\.com|nodejs\.org|vuejs\.org|quasar\.dev|vitejs\.dev|eslint\.org|"
    r"typescriptlang\.org|docker\.com|docker\.io|helm\.sh|argoproj\.io|keda\.sh|gopkg\.in|"
    r"swagger\.io|openapis\.org|creativecommons\.org|gnu\.org|opensource\.org|localhost|"
    r"astral\.sh|pydantic\.dev|sqlalche\.me|fastapi\.tiangolo\.com|mui\.com|reactjs\.org|"
    r"jetbrains\.com|xmlsoap\.org|electron\.build|visualstudio\.com|flutter\.dev|dart\.dev|pub\.dev|android\.com|apple\.com|gradle\.org)$")
URL_RE = re.compile(r"https?://([A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,})(?::\d+)?")

ENV_MAP = re.compile(r"^\s+([A-Z][A-Z0-9_]{2,}):\s*(.*?)\s*$")
ENV_NAME = re.compile(r"^\s*-\s*name:\s*([A-Z][A-Z0-9_]{2,})\s*$")
ENV_VALUE = re.compile(r"^\s*value:\s*(.*?)\s*$")
KEY_LINK = re.compile(r"(HOST|ADDR|URL|URI|ENDPOINT|DSN|BROKER|DOMAIN|WEBHOOK|SERVER|TARGET|BASE)")
KEY_MSG = re.compile(r"(JETSTREAM|NATS|KAFKA|TOPIC|SUBJECT|STREAM|CONSUMER|QUEUE|SQS|SNS|RABBIT|PUBSUB)")
KEY_STORE = re.compile(r"(POSTGRES|MYSQL|MONGO|REDIS|CLICKHOUSE|BUCKET|S3_|DB_NAME|DATABASE|ELASTIC|BIGQUERY)")
KEY_NOISE = re.compile(r"(TIMEOUT|TTL|REPLICAS|MAX_|MIN_|ACK_WAIT|POOL|RETR|ATTEMPT|DELAY|INTERVAL|"
                       r"BATCH|LEVEL|_PORT$|MIGRATION|PERIOD|BACKOFF|LIFETIME|IDLE|ENABLED$|DURATION|SIZE|LIMIT)")
SENSITIVE = re.compile(r"(PASSWORD|PASSWD|TOKEN|SECRET|_KEY$|APIKEY|PRIVATE)")
LISTEN = re.compile(r"^(0\.0\.0\.0|127\.0\.0\.1|localhost|::)?$")


def sh(*cmd, cwd=None, check=True, env=None):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return r.stdout


def read(path, limit=1_000_000):
    try:
        if os.path.getsize(path) > limit:
            return ""
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def disable_likec4(repo_dir):
    """A LikeC4 config inside a clone is a second LikeC4 project next to the company model: `likec4 validate`
    then fails on its errors and `likec4 export json` returns several projects. Rename it to <file>.c4-off."""
    for d, dirs, files in os.walk(repo_dir):
        dirs[:] = [x for x in dirs if x not in (".git", "node_modules")]
        for f in files:
            if LIKEC4_CONFIG.match(f):
                os.replace(os.path.join(d, f), os.path.join(d, f + ".c4-off"))


def clone(name, root, branch=None):
    dst = os.path.join(root, name)
    if os.path.isdir(os.path.join(dst, ".git")):
        r = subprocess.run(["git", "-C", dst, "fetch", "-q", "--depth", "1", "origin", branch or "HEAD"],
                           capture_output=True, text=True)
        if r.returncode != 0 and branch:  # the deployed revision is gone: the default branch, and say so
            FALLBACK[name] = (branch, r.stderr.strip()[:200])
            return clone(name, root)
        if r.returncode != 0:  # a stale clone would pass for the current code
            raise RuntimeError(f"fetch {name}: {r.stderr.strip()[:200]} — клон не обновлён")
        r = subprocess.run(["git", "-C", dst, "reset", "-q", "--hard", "FETCH_HEAD"], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"reset {name}: {r.stderr.strip()[:200]} — клон не обновлён")
        # files that are not in the fetched commit (left from before, renamed configs) would pass for its code
        r = subprocess.run(["git", "-C", dst, "clean", "-q", "-ffdx"], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"clean {name}: {r.stderr.strip()[:200]} — клон не обновлён")
        disable_likec4(dst)
        return dst
    if PROVIDER == "github":
        args = ["gh", "repo", "clone", f"{ORG}/{name}", dst, "--", "--depth", "1", "-q"]
    else:  # gitlab and plain git hosts: credentials come from the git credential helper
        args = ["git", "clone", "-q", "--depth", "1", f"https://{HOST}/{ORG}/{PATHS.get(name, name)}.git", dst]
    if branch:
        args += ["--branch", branch]
    r = subprocess.run(args, capture_output=True, text=True, env=GH_ENV if PROVIDER == "github" else None)
    if r.returncode != 0 and branch:
        # `clone --branch` takes only branches and tags: a commit (SHA) is fetched into a clone of the default branch
        clone(name, root)
        return clone(name, root, branch)
    if r.returncode != 0:
        raise RuntimeError(f"clone {name}: {r.stderr.strip()[:200]}")
    disable_likec4(dst)
    return dst


def list_repos():
    """Repositories of the organization: name -> lang, pushed, archived, empty, desc, branch."""
    if PROVIDER == "github":
        listing = json.loads(sh("gh", "repo", "list", ORG, "--limit", "1000", "--json",
                                "name,description,isArchived,isEmpty,primaryLanguage,pushedAt,defaultBranchRef",
                                env=GH_ENV))
        return {r["name"]: dict(lang=(r.get("primaryLanguage") or {}).get("name") or "-", pushed=(r.get("pushedAt") or "")[:10],
                                archived=r["isArchived"], empty=r["isEmpty"], desc=r.get("description") or "",
                                branch=(r.get("defaultBranchRef") or {}).get("name") or "?") for r in listing}
    if PROVIDER == "gitlab":  # `glab api` paginates and uses the host glab is logged into
        group = ORG.replace("/", "%2F")
        cmd = ["glab", "api", "--paginate", f"groups/{group}/projects?include_subgroups=true&per_page=100"]
        if CFG.get("host"):
            cmd[2:2] = ["--hostname", HOST]
        raw, listing, dec, i = sh(*cmd), [], json.JSONDecoder(), 0
        while i < len(raw):  # --paginate prints one JSON array per page, back to back
            if raw[i].isspace():
                i += 1
                continue
            page, i = dec.raw_decode(raw, i)
            listing += page
        out = {}
        for r in listing:
            path = r["path_with_namespace"][len(ORG) + 1:]
            name = path.replace("/", "__")  # subgroup/name -> one file-safe name for digests and generated/<name>.c4
            PATHS[name] = path
            out[name] = dict(lang="-", pushed=(r.get("last_activity_at") or "")[:10], archived=r.get("archived", False),
                             empty=r.get("empty_repo", False), desc=r.get("description") or "",
                             branch=r.get("default_branch") or "?")
        return out
    sys.exit(f"c4-project.json: provider {PROVIDER!r} is not supported by collect.py — read it by the procedure in SKILL.md")


def walk(root, exts=None):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".") or x == ".github"]
        for f in files:
            if SECRET_FILE.search(f) or f.endswith((".lock", ".sum", ".min.js", ".map", "_test.go", ".spec.ts", ".test.ts")):
                continue
            if exts and os.path.splitext(f)[1] not in exts:
                continue
            yield os.path.join(d, f)


# ---------- GitOps (argocd repo) ----------

def env_of(text):
    m = re.search(r"\b(prod|production|stg|stage|staging|dev\d?|qa|test)\b", text)
    if not m:
        return "live"
    return {"production": "prod", "stage": "stg", "staging": "stg"}.get(m.group(1), m.group(1))


def parse_gitops(gitops_dir):
    """Return {repo: [app, ...]}; app = dict(file, kind, name, namespace, env, revision, values, dirs, excludes)."""
    out = defaultdict(list)
    for d, dirs, files in os.walk(gitops_dir):
        dirs[:] = [x for x in dirs if x not in {".git", "versions", "branches", "deployed", ".github"} | SECRET_DIRS]
        for f in files:
            if not f.endswith((".yaml", ".yml")) or SECRET_FILE.search(f):
                continue
            path = os.path.join(d, f)
            rel = os.path.relpath(path, gitops_dir)
            for doc in re.split(r"(?m)^---\s*$", read(path)):
                kind = re.search(r"(?m)^kind:\s*(\S+)", doc)
                if not kind or kind.group(1) not in ("Application", "ApplicationSet"):
                    continue
                name = re.search(r"(?m)^  name:\s*[\"']?([^\"'\n]+)", doc)
                tmpl_name = re.search(r"(?m)^\s{4,}name:\s*[\"']?([^\"'\n]+\{\{[^\n\"']+)", doc)
                ns = re.findall(r"(?m)^\s{4,}namespace:\s*[\"']?([\w{}. -]+)", doc)
                values_all = re.findall(r"-\s*[\"']?\$(\w+)/([^\"'\n]+)", doc)
                chunks = re.split(r"(?=repoURL:)", doc)[1:]
                refs = {}
                for c in chunks:
                    repo = re.search(rf"repoURL:\s*\S*{re.escape(ORG)}/([\w./-]+?)(\.git)?\s", c)
                    ref = re.search(r"(?m)^\s+ref:\s*(\w+)", c)
                    if repo and ref:
                        refs[ref.group(1)] = repo.group(1).replace("/", "__")
                for c in chunks:
                    repo = re.search(rf"repoURL:\s*\S*{re.escape(ORG)}/([\w./-]+?)(\.git)?\s", c)
                    if not repo or repo.group(1) in ({GITOPS} | GITOPS_IGNORE):
                        continue
                    r = repo.group(1).replace("/", "__")
                    rev = re.search(r"(?:targetRevision|revision):\s*[\"']?([^\"'\n]+)", c)
                    dirs_, excl = [], []
                    for m in re.finditer(r"-\s*path:\s*[\"']?([^\"'\n]+)[\"']?(\s*\n\s*exclude:\s*true)?", c):
                        (excl if m.group(2) else dirs_).append(m.group(1).strip())
                    plain = re.search(r"(?m)^\s+path:\s*[\"']?([^\"'\n{]+?)[\"']?\s*$", c)
                    values = [p for ref, p in values_all if refs.get(ref) == r]
                    out[r].append(dict(
                        file=rel, kind=kind.group(1), name=(name.group(1).strip() if name else "?"),
                        template=(tmpl_name.group(1).strip() if tmpl_name else None),
                        namespace=(ns[-1].strip() if ns else "?"), revision=(rev.group(1).strip() if rev else "?"),
                        values=values, dirs=dirs_, excludes=excl, path=(plain.group(1).strip() if plain else None),
                        env=env_of(" ".join(values)) if env_of(" ".join(values)) != "live" else env_of(rel),
                    ))
    return out


def fill_path_params(v, p):
    """Fill ArgoCD directory-generator parameters of the directory `p` in `v`: the Go-template syntax
    ({{ .path.path }}, {{ .path.basename }}, {{ index .path.segments 1 }}) and the default one
    ({{path}}, {{path.basename}}, {{path[1]}}), used unless the ApplicationSet sets goTemplate: true."""
    segs, base = p.split("/"), p.rsplit("/", 1)[-1]
    seg = lambda m: segs[int(m.group(1))] if int(m.group(1)) < len(segs) else m.group(0)
    v = re.sub(r"\{\{\s*index\s+\.path\.segments\s+(\d+)\s*\}\}", seg, v)
    v = re.sub(r"\{\{\s*path\[(\d+)\]\s*\}\}", seg, v)
    v = re.sub(r"\{\{\s*\.?path\.basenameNormalized\s*\}\}", lambda m: re.sub(r"[^a-z0-9-]+", "-", base.lower()), v)
    v = re.sub(r"\{\{\s*\.?path\.basename\s*\}\}", lambda m: base, v)
    return re.sub(r"\{\{\s*\.?path(?:\.path)?\s*\}\}", lambda m: p, v)


def units_from_gitops(apps, repo_dir):
    """Expand apps into deployable units: {unit: {envs:set, values:{env: path}, namespace, app}}."""
    units = {}
    for a in apps:
        if "secret" in a["name"].lower():
            continue
        if a["kind"] == "ApplicationSet" and not any("*" in d for d in a["dirs"]):
            continue  # template source of the same set: units come from the generator entry
        if a["kind"] == "ApplicationSet" and any(d.endswith((".yaml", ".yml")) for d in a["dirs"]):
            for pattern in a["dirs"]:  # file generator: one unit per matched values file
                for full in sorted(glob.glob(os.path.join(repo_dir, pattern))):
                    p = os.path.relpath(full, repo_dir)
                    if any(fnmatch.fnmatch(p, x) for x in a["excludes"]) or "secrets" in p.split(os.sep):
                        continue
                    d = os.path.splitext(os.path.basename(p))[0]
                    u = units.setdefault(d, dict(envs=set(), values={}, ns={}, apps=set()))
                    u["envs"].add(a["env"]); u["apps"].add(a["file"]); u["ns"][a["env"]] = a["namespace"]
                    u["values"][a["env"]] = p
        elif a["kind"] == "ApplicationSet":
            for pattern in a["dirs"]:  # directory generator: one unit per matched directory
                pattern = pattern.strip().rstrip("/")
                segs = pattern.split("/")
                # the unit is named by the first wildcard segment: services/* -> the service, apps/*/overlays/prod -> the app
                star = next((i for i, s in enumerate(segs) if any(ch in s for ch in "*?[")), len(segs) - 1)
                matched = sorted(os.path.relpath(x, repo_dir).replace(os.sep, "/")
                                 for x in glob.glob(os.path.join(repo_dir, pattern)) if os.path.isdir(x))
                for p in matched:
                    if any(fnmatch.fnmatch(p, x.strip().rstrip("/")) for x in a["excludes"]) or "secrets" in p.split("/"):
                        continue
                    d = p.split("/")[star]
                    vals = [fill_path_params(v, p) for v in a["values"]]
                    vals = [v for v in vals if os.path.isfile(os.path.join(repo_dir, v))]
                    if a["values"] and not vals:
                        continue  # directory has no values file for this environment
                    u = units.setdefault(d, dict(envs=set(), values={}, ns={}, apps=set()))
                    u["envs"].add(a["env"]); u["apps"].add(a["file"]); u["ns"][a["env"]] = a["namespace"]
                    if vals:
                        u["values"][a["env"]] = vals[0]
        elif a["values"] or a["path"]:
            if "{{" in a["name"]:
                continue
            u = units.setdefault(a["name"], dict(envs=set(), values={}, ns={}, apps=set()))
            u["envs"].add(a["env"]); u["apps"].add(a["file"]); u["ns"][a["env"]] = a["namespace"]
            for v in a["values"]:
                if os.path.isfile(os.path.join(repo_dir, v)):
                    u["values"].setdefault(a["env"], v)
            if a["path"] and not a["values"]:
                u["values"].setdefault(a["env"], a["path"])
    return units


# ---------- signals ----------

# credentials that live inside a value: the host stays (it is the evidence), the secret goes
SECRET_URL_PATH = re.compile(r"(?i)((?:hooks\.slack\.com/(?:services|workflows|triggers)|discord(?:app)?\.com/api/webhooks"
                             r"|webhook\.office\.com/webhookb2|outlook\.office\.com/webhook)/)[^\s\"'?#]+")
# `?token=…` in a URL and `password=…` in a key=value DSN (libpq, JDBC): the key decides, not the variable name
SECRET_QUERY = re.compile(r"(?i)((?:^|[?&;\s])[\w.-]*(?:key|token|secret|passw(?:or)?d|pwd|sig(?:nature)?|auth|credential|session)"
                          r"[\w.-]*=)[^&#\s\"']+")
SECRET_TOKEN = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+|(?:(?<=bot)|\b)\d{6,}:[\w-]{30,}"  # JWT, Telegram bot token
                          r"|\b(?:[spr]k_(?:live|test)_\w{10,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{20,}"
                          r"|xox[abposr]-[\w-]{10,}|AKIA[0-9A-Z]{16})"  # Stripe, GitHub, GitLab, Slack, AWS keys
                          r"|\b[0-9a-f]{32,}\b"  # hex key
                          # a random-looking run (mixed case and digits); names of hosts, bases, paths are not like that
                          r"|(?<![\w+/=-])(?=[A-Za-z0-9+=]*\d)(?=[A-Za-z0-9+=]*[a-z])(?=[A-Za-z0-9+=]*[A-Z])"
                          r"[A-Za-z0-9+=]{24,}(?![\w+/=-])")


def mask(v):
    v = v.strip().strip("\"'")
    v = re.sub(r"(?<=://)[^/@\s]+@", "***@", v)  # user:password@ and token@, an empty user too (redis://:password@)
    v = SECRET_URL_PATH.sub(r"\1***", v)
    v = SECRET_QUERY.sub(r"\1***", v)
    v = SECRET_TOKEN.sub("***", v)
    return v if len(v) <= 110 else v[:107] + "..."


def env_signals(path):
    """Classify env lines of a helm values / compose / manifest file."""
    links, msg, store, exposed = [], [], [], []
    pending = None
    text = read(path)
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        k = v = None
        m = ENV_NAME.match(line)
        if m:
            pending = m.group(1)
            continue
        m2 = ENV_VALUE.match(line)
        if pending and m2:
            k, v, pending = pending, m2.group(1), None
        else:
            m3 = ENV_MAP.match(line)
            if m3:
                k, v = m3.group(1), m3.group(2)
        if not k or v is None:
            continue
        v = mask(re.sub(r"\s+#.*$", "", v))
        if not v or LISTEN.match(v):
            continue
        if SENSITIVE.search(k):
            v = "***"
        v = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "***@***", v)
        item = f"{k}={v}"
        if KEY_MSG.search(k) and not KEY_NOISE.search(k):
            msg.append(item)
        elif KEY_STORE.search(k) and not KEY_NOISE.search(k):
            store.append(item)
        elif (KEY_LINK.search(k) or VAL_LINK.search(v)) and not KEY_NOISE.search(k):
            links.append(item)
    for h in re.findall(r"(?m)^\s*-?\s*host:\s*[\"']?([A-Za-z0-9.*-]+\.[a-z]{2,})", text):
        exposed.append(h)
    return links, msg, store, sorted(set(exposed))


def code_hosts(root, top=25):
    hosts, sample = Counter(), {}
    for p in walk(root, CODE_EXT):
        for h in URL_RE.findall(read(p, 400_000)):
            h = h.lower().rstrip(".")
            if NOISE_HOSTS.search(h):
                continue
            hosts[h] += 1
            sample.setdefault(h, os.path.relpath(p, root))
    return [(h, n, sample[h]) for h, n in hosts.most_common(top)]


CODE_ENV = [
    re.compile(r'env:"([A-Z][A-Z0-9_]+)"[^`\n]*?(?:env-default|envDefault|default):"([^"]+)"'),
    re.compile(r'envconfig:"([A-Z][A-Z0-9_]+)"[^`\n]*?default:"([^"]+)"'),
    re.compile(r'(?:getenv|environ\.get)\(\s*["\']([A-Z][A-Z0-9_]+)["\']\s*,\s*["\']([^"\']+)["\']'),
    re.compile(r'^\s*([A-Z][A-Z0-9_]+)\s*:\s*\w+\s*=\s*["\']([^"\']+)["\']', re.M),
    re.compile(r'process\.env\.([A-Z][A-Z0-9_]+)\s*(?:\|\||\?\?)\s*["\']([^"\']+)["\']'),
]
MSG_PATH = re.compile(r"(nats|jetstream|kafka|rabbit|sqs|pubsub|event|publish|consum|subscrib|messag|queue|outbox|stream)", re.I)
SUBJECT = re.compile(r'"([a-z][a-z0-9_]*(?:\.[a-z0-9_*>%{}-]+){1,5})"')
NOT_SUBJECT = re.compile(r"\.(go|py|js|ts|json|ya?ml|sql|com|io|org|proto|html|pdf|xml|png|jpe?g|csv|txt|total|duration|count|seconds|bytes)$|^(github|google|go|pb|v\d|www|api)\.")
PUB = re.compile(r"publish|produc|emit|outbox|send", re.I)
SUB = re.compile(r"consum|subscrib|handler|listen|worker|receiv", re.I)


def code_env(root, known):
    """Env defaults declared in code that the values file does not override."""
    out, seen = [], set(known)
    for p in walk(root, {".go", ".py", ".ts", ".js"}):
        if not re.search(r"(config|settings|env)", os.path.relpath(p, root), re.I):
            continue
        text = read(p, 400_000)
        for rx in CODE_ENV:
            for k, v in rx.findall(text):
                if k in seen or KEY_NOISE.search(k) or LISTEN.match(v):
                    continue
                if KEY_MSG.search(k) or KEY_LINK.search(k) or VAL_LINK.search(v):
                    seen.add(k)
                    out.append(f"{k}={'***' if SENSITIVE.search(k) else mask(v)}")
    return out[:40]


def code_subjects(root):
    """Message subjects/topics mentioned in messaging-related code, tagged pub / sub by file path."""
    found = {}
    for p in walk(root, {".go", ".py", ".ts", ".js", ".kt"}):
        rel = os.path.relpath(p, root)
        if not MSG_PATH.search(rel):
            continue
        role = "pub" if PUB.search(rel) else "sub" if SUB.search(rel) else "?"
        for subj in SUBJECT.findall(read(p, 400_000)):
            if NOT_SUBJECT.search(subj):
                continue
            found.setdefault(subj, set()).add(role)
    return [f"{k} [{'/'.join(sorted(v))}]" for k, v in sorted(found.items())][:40]


CI_FILES = [".gitlab-ci.yml", "Jenkinsfile", "bitbucket-pipelines.yml", ".drone.yml", "azure-pipelines.yml"]


def workflows(repo_dir):
    """CI/CD pipelines: GitHub Actions, GitLab CI (with local includes), Jenkins, Bitbucket and others."""
    out, files = [], []
    wf = os.path.join(repo_dir, ".github", "workflows")
    if os.path.isdir(wf):
        files += [os.path.join(".github", "workflows", f) for f in sorted(os.listdir(wf))]
    files += [f for f in CI_FILES if os.path.isfile(os.path.join(repo_dir, f))]
    for d in (".gitlab-ci", ".gitlab"):
        if os.path.isdir(os.path.join(repo_dir, d)):
            files += [os.path.join(d, f) for f in sorted(os.listdir(os.path.join(repo_dir, d))) if f.endswith((".yml", ".yaml"))]
    for f in files:
        text = read(os.path.join(repo_dir, f))
        hits = [label for label, rx in DEPLOY_MARKERS if re.search(rx, text, re.I | re.M)]
        trig = re.findall(r"(?m)^\s{2}(push|pull_request|schedule|workflow_dispatch|workflow_call|release):", text)
        out.append((f, sorted(set(trig)), hits))
    return out


def layout(repo_dir):
    facts = defaultdict(list)
    for d, dirs, files in os.walk(repo_dir):
        dirs[:] = [x for x in dirs if x not in {".git", "node_modules", "vendor", ".venv", "dist", "build"} | SECRET_DIRS]
        rel = os.path.relpath(d, repo_dir)
        if rel.count(os.sep) > 3:
            dirs[:] = []
            continue
        for f in files:
            if SECRET_FILE.search(f):
                continue
            p = os.path.normpath(os.path.join(rel, f))
            if f.startswith("Dockerfile"):
                facts["dockerfiles"].append(p)
            elif re.match(r"(docker-)?compose.*\.ya?ml$", f):
                facts["compose"].append(p)
            elif f in ("Chart.yaml", "kustomization.yaml", "serverless.yml", "wrangler.toml", "vercel.json",
                       "netlify.toml", "fly.toml", "Procfile", "app.json", "pubspec.yaml", "build.gradle.kts",
                       "build.gradle", "codemagic.yaml", "Fastfile"):
                facts["deploy_files"].append(p)
            elif f in ("go.mod", "package.json", "pyproject.toml", "requirements.txt", "setup.py", "Cargo.toml"):
                facts["manifests"].append(p)
    for p in walk(repo_dir, {".yaml", ".yml"}):
        # a file may hold several documents: judge by every `kind:`, not by the first one
        kinds = set(re.findall(r"(?m)^kind:\s*(Application|ApplicationSet|CronJob)\s*$", read(p, 200_000)))
        if kinds & {"Application", "ApplicationSet"}:
            facts["in_repo_argocd"].append(os.path.relpath(p, repo_dir))
        if "CronJob" in kinds:
            facts["in_repo_cronjobs"].append(os.path.relpath(p, repo_dir))
    for d in ("cmd", "apps", "services", "k8s", "deploy", "deployment", "helm", "charts", "infra", "terraform"):
        if os.path.isdir(os.path.join(repo_dir, d)):
            facts["dirs"].append(d + "/: " + ", ".join(sorted(os.listdir(os.path.join(repo_dir, d)))[:60]))
    return facts


def find_source(repo_dir, unit):
    short = re.sub(r"^(" + "|".join(map(re.escape, UNIT_PREFIXES)) + r")", "", unit) if UNIT_PREFIXES else unit
    for base in ("services", "apps", "cmd", "src", ""):
        for n in (unit, short, unit.replace("-", "_"), short.replace("-", "_")):
            p = os.path.join(repo_dir, base, n)
            if os.path.isdir(p) and any(True for _ in walk(p, {".go", ".py", ".ts", ".js", ".kt", ".rb"})):
                return os.path.relpath(p, repo_dir)
    return None


def best_env(values):
    for e in ("prod", "live", "stg", "dev"):
        if e in values:
            return e
    return sorted(values)[0] if values else None


# ---------- digest ----------

FACTS = {}  # machine-readable twin of the digests, read by verify.py


def digest(name, meta, repo_dir, apps):
    FACTS[name] = dict(verdict="", units={})
    L = [f"# {name}", ""]
    L.append(f"- language: {meta.get('lang')} · pushed: {meta.get('pushed')} · archived: {meta.get('archived')}"
             f" · default branch: {meta.get('branch')}")
    if meta.get("desc"):
        L.append(f"- description: {meta['desc']}")
    readme = next((os.path.join(repo_dir, f) for f in ("README.md", "readme.md", "README.rst")
                   if os.path.isfile(os.path.join(repo_dir, f))), None)
    if readme:
        head = [x.strip() for x in read(readme).splitlines() if x.strip() and not x.startswith(("![", "[!["))][:6]
        L.append("- README head: " + " | ".join(h[:140] for h in head))

    units = units_from_gitops(apps, repo_dir)
    wfs = workflows(repo_dir)
    facts = layout(repo_dir)
    wf_deploy = sorted({h for _, _, hits in wfs for h in hits if "library signal" not in h})
    lib = sorted({h for _, _, hits in wfs for h in hits if "library signal" in h})
    envs = sorted({e for u in units.values() for e in u["envs"]})
    if units and ("prod" in envs or "live" in envs):
        verdict = "DEPLOYED (GitOps, " + ("prod" if "prod" in envs else "single unlabelled environment") + ")"
    elif units:
        verdict = f"DEPLOYED NON-PROD ONLY (GitOps: {', '.join(envs)})"
    elif apps:
        verdict = "REFERENCED BY GITOPS (no unit resolved — read the argocd file)"
    elif wf_deploy:
        verdict = "LIKELY DEPLOYED (workflow: " + ", ".join(wf_deploy) + ")"
    elif facts["in_repo_argocd"]:
        verdict = "LIKELY DEPLOYED (ArgoCD Application kept in the repo itself)"
    elif any(f.endswith(("codemagic.yaml", "Fastfile")) for f in facts["deploy_files"]):
        verdict = "LIKELY DEPLOYED (mobile store release config)"
    elif facts["dockerfiles"] or facts["deploy_files"]:
        verdict = "UNCLEAR (has Dockerfile/deploy files, no pipeline found)"
    else:
        verdict = "NO DEPLOY EVIDENCE"
    L += ["", f"## Verdict hint: {verdict}", ""]

    L.append("## Deploy evidence")
    shown, seen, others = [], set(), set()
    for a in apps:
        if "secret" in a["name"].lower() or (a["kind"] == "ApplicationSet" and not a["dirs"]):
            continue
        if a["env"] not in ("prod", "live", "stg") and any(x["env"] in ("prod", "live") for x in apps):
            others.add(a["env"])
            continue
        if (a["file"], a["name"]) not in seen:
            seen.add((a["file"], a["name"])); shown.append(a)
    for a in shown:
        L.append(f"- argocd/{a['file']}: {a['kind']} `{a['name']}`"
                 + (f" template `{a['template']}`" if a["template"] else "")
                 + f" ns={a['namespace']} env={a['env']} rev={a['revision']}"
                 + (f" dirs={a['dirs']} exclude={a['excludes']}" if a["dirs"] else "")
                 + (f" values={a['values']}" if a["values"] else "")
                 + (f" path={a['path']}" if a["path"] and not a["values"] else ""))
    if others:
        L.append("- argocd: also deployed to " + ", ".join(sorted(others)))
    if not apps:
        L.append("- argocd: not referenced")
    for f, trig, hits in wfs:
        L.append(f"- workflow {f} on={','.join(trig) or '?'}: {', '.join(hits) or 'no deploy markers'}")
    for k in ("in_repo_argocd", "in_repo_cronjobs", "dockerfiles", "compose", "deploy_files", "manifests", "dirs"):
        if facts[k]:
            L.append(f"- {k}: " + "; ".join(facts[k][:40]) + (" …" if len(facts[k]) > 40 else ""))
    if lib:
        L.append("- library signals: " + ", ".join(lib))

    L += ["", f"## Deployable units ({len(units)})"]
    if not units:
        L.append("- none resolved from GitOps; treat the repo as a single unit if the verdict says deployed")
        targets = {"(repo)": dict(envs=set(), values={}, ns={}, apps=set())}
    else:
        targets = units
    for u in sorted(targets):
        info = targets[u]
        e = best_env(info["values"])
        vf = info["values"].get(e) if e else None
        src = find_source(repo_dir, u) if u != "(repo)" else ""
        if src is None and len(targets) == 1:
            src = ""
        L += ["", f"### {u}",
              f"- envs: {', '.join(sorted(info['envs'])) or '-'} · namespace: {info['ns'].get(e, '?')}"
              f" · values: {vf or '-'} · source: {(src or '(repo root)') if src is not None else 'not found'}"]
        known = []
        fact = FACTS[name]["units"][u] = dict(envs=sorted(info["envs"]), values=vf, source=src, env=[])
        if vf and os.path.isfile(os.path.join(repo_dir, vf)):
            links, msg, store, exposed = env_signals(os.path.join(repo_dir, vf))
            fact["env"] = links + msg + store
            known = [i.split("=", 1)[0] for i in links + msg + store]
            if exposed:
                L.append("- exposed hosts: " + ", ".join(exposed))
            for title, items in (("links (hosts/URLs)", links), ("messaging", msg), ("storage", store)):
                if items:
                    L.append(f"- {title}:")
                    L += [f"    - {i}" for i in items[:60]]
        if src is not None:
            sdir = os.path.join(repo_dir, src) if src else repo_dir
            defaults = code_env(sdir, known)  # one scan of the sources for both the facts and the digest
            fact["env"] += defaults
            for title, items in (("env defaults in code (not overridden)", defaults),
                                 ("message subjects in code [pub/sub by file path]", code_subjects(sdir))):
                if items:
                    L.append(f"- {title}:")
                    L += [f"    - {i}" for i in items]
            hosts = code_hosts(sdir)
            if hosts:
                L.append("- hosts in code (count, first file):")
                L += [f"    - {h} ({n}, {s})" for h, n, s in hosts]
    for c in facts["compose"][:3]:
        links, msg, store, _ = env_signals(os.path.join(repo_dir, c))
        if links or msg or store:
            L += ["", f"## Env in {c}"] + [f"- {i}" for i in (links + msg + store)[:40]]
    return verdict, len(units), "\n".join(L) + "\n"


def old_index(path):
    """Rows of an index.md written before facts.json kept them (`index`)."""
    rows = {}
    for line in read(path).splitlines():
        m = re.match(r"^\| (\S+) \| [^|]* \| [^|]* \| (.*?) \| (\d+) \|$", line)
        if m and m.group(1) != "repo":
            rows[m.group(1)] = dict(verdict=m.group(2), units=int(m.group(3)))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repos", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--project", help="projects/<name> (default: C4_PROJECT, the current directory or the only project)")
    ap.add_argument("--out", help="default: <project>/.cache/c4-from-sources")
    a = ap.parse_args()
    if not a.repos and not a.all:
        ap.error("give repository names or --all")
    try:
        configure(a.project)
    except ConfigError as e:
        sys.exit(str(e))
    out = a.out or CACHE
    root = os.path.join(out, "repos")
    os.makedirs(root, exist_ok=True)
    os.makedirs(os.path.join(out, "digest"), exist_ok=True)

    if not ORG:
        sys.exit("c4-project.json: no source of type git-org with an org")
    meta = list_repos()
    names = sorted(meta) if a.all else a.repos
    unknown = [n for n in names if n not in meta]
    if unknown:
        sys.exit(f"not in {ORG}: {', '.join(unknown)}")

    try:
        gitops = parse_gitops(clone(GITOPS, root)) if GITOPS else {}
    except RuntimeError as e:
        sys.exit(f"GitOps repository {GITOPS}: {e}")
    rows = []
    for n in names:
        if n in (GITOPS,):
            continue
        m = meta[n]
        if m["archived"] or m["empty"]:
            rows.append((n, "SKIPPED (archived)" if m["archived"] else "SKIPPED (empty)", 0))
            continue
        apps = gitops.get(n, [])
        revs = [x["revision"] for x in apps if "{" not in x["revision"] and x["revision"] not in ("?", "HEAD")]
        prod_revs = [x["revision"] for x in apps if x["env"] == "prod" and x["revision"] in revs]
        branch = (prod_revs or revs or [None])[0]
        try:
            FALLBACK.pop(n, None)
            d = clone(n, root, branch if branch != m["branch"] else None)
            verdict, count, text = digest(n, m, d, apps)
            FACTS[n]["verdict"] = verdict
            if n in FALLBACK:
                want, why = FALLBACK[n]
                FACTS[n]["revision_fallback"] = dict(requested=want, actual=m["branch"], error=why)
                text = (f"> WARNING: deployed revision `{want}` could not be fetched ({why}); "
                        f"the facts below are from the default branch `{m['branch']}`, not from what is deployed.\n\n"
                        + text)
                print(f"{n}: WARNING deployed revision {want} not fetched — facts from {m['branch']}", flush=True)
        except Exception as e:  # keep going: one broken repo must not hide the rest
            FACTS.pop(n, None)  # a half-built entry must not replace the last good one
            rows.append((n, f"ERROR {e}", 0))
            continue
        with open(os.path.join(out, "digest", n + ".md"), "w") as f:
            f.write(text)
        rows.append((n, verdict, count))
        print(f"{n}: {verdict} · units={count}", flush=True)

    facts_path = os.path.join(out, "facts.json")
    facts = json.load(open(facts_path)) if os.path.isfile(facts_path) else {}
    run = {n for n, _, _ in rows}
    skipped_now = {n: v for n, v, _ in rows if v.startswith("SKIPPED")}
    # what this run saw replaces what earlier runs said; repositories gone from the organization leave the facts
    repos = {n: f for n, f in facts.get("repos", {}).items() if n in meta and n not in skipped_now}
    repos.update(FACTS)
    facts["repos"] = repos
    facts["skipped"] = {**{n: v for n, v in facts.get("skipped", {}).items() if n in meta and n not in run}, **skipped_now}
    index = {n: r for n, r in (facts.get("index") or old_index(os.path.join(out, "index.md"))).items()
             if n in meta and n not in run}
    index.update({n: dict(verdict=v, units=c) for n, v, c in rows})
    facts["index"] = index
    facts["not_visible"] = sorted(set(gitops) - set(meta))
    facts["org"] = sorted(n for n in meta if n != GITOPS)
    facts["source"] = CFG.get("id", "git")
    tmp = facts_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(facts, f, ensure_ascii=False, indent=1)
    os.replace(tmp, facts_path)

    with open(os.path.join(out, "index.md"), "w") as f:  # every repository collected so far, not only this run's
        f.write("| repo | lang | pushed | verdict hint | units |\n|---|---|---|---|---|\n")
        for n in sorted(index):
            f.write(f"| {n} | {meta[n]['lang']} | {meta[n]['pushed']} | {index[n]['verdict']} | {index[n]['units']} |\n")
        if facts["not_visible"]:
            f.write("\nReferenced by GitOps but not visible in the org (private, renamed or deleted): "
                    + ", ".join(facts["not_visible"]) + "\n")
            print("referenced by GitOps, not visible: " + ", ".join(facts["not_visible"]))
    bad = [r for r in rows if r[1].startswith("ERROR")]
    print(f"\nindex: {os.path.join(out, 'index.md')} · digests: {len(rows) - len(bad)} · errors: {len(bad)}")
    for n in sorted(FALLBACK):
        print(f"  {n}: facts from the default branch — deployed revision {FALLBACK[n][0]} not fetched")
    for n, v, _ in bad:
        print(f"  {n}: {v}")


if __name__ == "__main__":
    main()
