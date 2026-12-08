#!/usr/bin/env python3

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse


DEFAULT_STORAGE_ROOT = Path.home() / ".dev-memory" / "repos"
DEFAULT_WORKSPACE_STORAGE_ROOT = Path.home() / ".dev-memory" / "workspaces"
DEFAULT_LEGACY_CONTEXT_DIR = ".dev-memory"
DEV_MEMORY_ID_FILE = ".dev-memory-id"
WORKSPACE_CONFIG_NAME = ".dev-memory-workspace.json"
LEGACY_WORKSPACE_CONFIG_NAME = ".dev-assets-workspace.json"
WORKSPACE_LINKS_FILENAME = "workspace-links.json"

# Backward-compat: previous package name was `dev-assets`. We still recognize
# the old storage root, marker file, in-repo dir, and git config keys for one
# release so users can migrate without losing data. Migration script will move
# these forward; until then, reads silently fall through to the legacy paths.
LEGACY_STORAGE_ROOT = Path.home() / ".dev-assets" / "repos"
LEGACY_CONTEXT_DIR = ".dev-assets"
LEGACY_ID_FILE = ".dev-assets-id"
LEGACY_GIT_CONFIG_PREFIX = "dev-assets"
NO_GIT_BRANCH_SENTINEL = "_no_git"
AUTO_START = "<!-- AUTO-GENERATED-START -->"
AUTO_END = "<!-- AUTO-GENERATED-END -->"
PLACEHOLDER_MARKERS = ("待补充", "待刷新", "_尚未同步_")

# New v2 file layout: per-domain files instead of the old
# development/context/sources trio. `overview.md` stays because it's the
# cold-start snapshot (goal/scope/stage/constraints) and has no good home in
# the new four-category split.
MANAGED_FILES = (
    "manifest.json",
    "overview.md",
    "board.md",
    "decisions.md",
    "progress.md",
    "risks.md",
    "glossary.md",
    "unsorted.md",
    "pending-promotion.md",
    "log.md",
)

# Legacy v1 files are auto-migrated on first write/read then deleted. The list
# is kept here so list_missing_docs() and other scanners can ignore them.
LEGACY_V1_FILES = ("development.md", "context.md", "sources.md")

# Bottom-up clustering of changed-file paths into a small set of "focus
# directories". The cluster never grows larger than this many entries; a
# higher number gives finer granularity at the cost of a longer hint list.
FOCUS_AREA_LIMIT = 10


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _unquote_git_path(raw: str) -> str:
    """Decode git C-style quoted paths (e.g. \"dir/\\344\\270\\255.md\") as a fallback."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        n = len(inner)
        escapes = {"n": b"\n", "t": b"\t", "r": b"\r", "\\": b"\\", '"': b'"'}
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in escapes:
                    out.extend(escapes[nxt])
                    i += 2
                    continue
                if i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    out.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        try:
            return out.decode("utf-8")
        except UnicodeDecodeError:
            return s.strip('"')
    return s


def run_git(args, cwd, check=True):
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git command failed")
    return result


def git_stdout(args, cwd, check=True):
    return run_git(args, cwd, check=check).stdout.strip()


def git_lines(args, cwd, check=True):
    result = run_git(args, cwd, check=check)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def detect_repo_root(repo):
    return Path(git_stdout(["rev-parse", "--show-toplevel"], cwd=repo))


def detect_branch(repo_root):
    branch = git_stdout(["branch", "--show-current"], cwd=repo_root)
    if not branch:
        raise RuntimeError("current HEAD is detached; pass --branch explicitly")
    return branch


def detect_git_dir(repo_root):
    return git_stdout(["rev-parse", "--git-dir"], cwd=repo_root, check=False)


def detect_git_common_dir(repo_root):
    return git_stdout(["rev-parse", "--git-common-dir"], cwd=repo_root, check=False)


def is_worktree(repo_root):
    """True iff this checkout is a linked worktree (not the main repo).

    Distinguishes the two by comparing --git-dir (per-worktree, e.g.
    .git/worktrees/<name>) against --git-common-dir (shared, e.g. .git).
    Older git versions print --git-common-dir as '.' when they're equal —
    that's fine, the resolve() below normalizes both.
    """
    gd = detect_git_dir(repo_root)
    gcd = detect_git_common_dir(repo_root)
    if not gd or not gcd:
        return False
    base = Path(repo_root)
    gd_path = Path(gd)
    gcd_path = Path(gcd)
    gd_abs = (gd_path if gd_path.is_absolute() else base / gd_path).resolve()
    gcd_abs = (gcd_path if gcd_path.is_absolute() else base / gcd_path).resolve()
    return gd_abs != gcd_abs


_REFLOG_CREATED_FROM_RE = re.compile(r"branch:\s*Created from\s+(\S+)")


def detect_worktree_base_branch(repo_root, branch_name):
    """Best-effort: which branch was `branch_name` created from?

    Reads the oldest reflog entry of `branch_name` — for `git worktree add -b X
    path Y`, `git checkout -b X Y`, or `git switch -c X Y`, this entry reads
    `branch: Created from Y`. Returns Y if it exists as a local branch ref and
    differs from current; otherwise None (callers should fall back to seeding
    a fresh skeleton).

    Limitations:
    - If the worktree was created without an explicit source (e.g. `worktree
      add -b X path` defaults to HEAD), the reflog shows `Created from HEAD`
      and we return None — we can't reliably resolve which branch HEAD was
      pointing at at creation time.
    - If branch_name has been amended/rebased enough that the oldest reflog
      entry rolled off, we return None.
    """
    result = run_git(
        ["reflog", "show", "--format=%gs", branch_name],
        cwd=repo_root,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    if not lines:
        return None
    oldest = lines[-1]
    m = _REFLOG_CREATED_FROM_RE.search(oldest)
    if not m:
        return None
    src = m.group(1).strip()
    if not src or src == "HEAD" or src == branch_name:
        return None
    verify = run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/heads/{src}"],
        cwd=repo_root,
        check=False,
    )
    if verify.returncode != 0:
        return None
    return src


def sanitize_branch_name(branch_name):
    cleaned = branch_name.strip().replace("/", "__")
    cleaned = cleaned.replace(" ", "-")
    if not cleaned:
        raise ValueError("branch name is empty")
    return cleaned


def sanitize_repo_name(repo_name):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", repo_name.strip()).strip("-._")
    return cleaned or "repo"


def set_storage_root_config(repo_root, storage_root):
    desired = str(storage_root)

    def current_value():
        return run_git(
            ["config", "--get", "dev-memory.root"],
            cwd=repo_root,
            check=False,
        ).stdout.strip()

    if current_value() == desired:
        return False

    last_error = ""
    for attempt in range(5):
        result = run_git(
            ["config", "--local", "dev-memory.root", desired],
            cwd=repo_root,
            check=False,
        )
        if result.returncode == 0:
            return True

        last_error = result.stderr.strip() or "git config failed"
        if "config.lock" not in last_error and "could not lock config file" not in last_error:
            raise RuntimeError(last_error)

        if current_value() == desired:
            return False
        time.sleep(0.05 * (attempt + 1))

    if current_value() == desired:
        return False
    raise RuntimeError(last_error)


def get_storage_root(repo_root, explicit_value=None):
    if explicit_value:
        return Path(explicit_value).expanduser().resolve()

    env_value = (
        os.environ.get("DEV_MEMORY_ROOT", "").strip()
        or os.environ.get("DEV_ASSETS_ROOT", "").strip()
    )
    if env_value:
        return Path(env_value).expanduser().resolve()

    for key in ("dev-memory.root", "dev-assets.root"):
        configured = run_git(["config", "--get", key], cwd=repo_root, check=False)
        configured_value = configured.stdout.strip()
        if configured_value:
            return Path(configured_value).expanduser().resolve()

    for key in ("dev-memory.dir", "dev-assets.dir"):
        legacy = run_git(["config", "--get", key], cwd=repo_root, check=False)
        legacy_value = legacy.stdout.strip()
        if legacy_value and Path(legacy_value).expanduser().is_absolute():
            return Path(legacy_value).expanduser().resolve()

    default_root = DEFAULT_STORAGE_ROOT.expanduser().resolve()
    if not default_root.exists():
        legacy_root = LEGACY_STORAGE_ROOT.expanduser().resolve()
        if legacy_root.exists():
            return legacy_root
    return default_root


def get_legacy_context_dir(repo_root):
    for key in ("dev-memory.dir", "dev-assets.dir"):
        configured = run_git(["config", "--get", key], cwd=repo_root, check=False)
        value = configured.stdout.strip()
        if value:
            return value
    return DEFAULT_LEGACY_CONTEXT_DIR


def resolve_legacy_branch_dir(base_dir, branch_name, branch_key):
    candidates = [
        base_dir / branch_key,
        base_dir / Path(branch_name),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def normalize_remote_url(remote_url):
    value = remote_url.strip()
    if not value:
        return None

    if value.startswith("git@") and ":" in value:
        host_part, repo_part = value.split(":", 1)
        host = host_part.split("@", 1)[1].lower()
        normalized = f"{host}/{repo_part}"
    elif "://" in value:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        repo_part = parsed.path.lstrip("/")
        normalized = f"{host}/{repo_part}" if host else value
    else:
        normalized = value

    normalized = normalized.replace("\\", "/").rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    return normalized


def detect_repo_identity(repo_root):
    remote = run_git(["remote", "get-url", "origin"], cwd=repo_root, check=False).stdout.strip()
    if remote:
        identity = normalize_remote_url(remote)
        source = "origin"
    else:
        identity = repo_root.resolve().as_posix()
        source = "path"

    repo_slug = sanitize_repo_name(Path(identity).name or repo_root.name)
    digest = hashlib.sha1(identity.encode("utf-8")).hexdigest()[:12]
    return {
        "repo_identity": identity,
        "repo_identity_source": source,
        "repo_key": f"{repo_slug}-{digest}",
    }


def detect_no_git_mode(cwd=None):
    base = Path(cwd or ".").resolve()
    if not base.exists() or not base.is_dir():
        return False
    probe = run_git(["rev-parse", "--show-toplevel"], cwd=base, check=False)
    if probe.returncode == 0 and probe.stdout.strip():
        return False
    # Explicit marker wins over directory-structure heuristics:
    # 1. Explicit workspace mode -> not no-git.
    # 2. Explicit no-git mode or existing .dev-memory-id -> locked to no-git even
    #    if a child git repo is cloned underneath later.
    cfg = read_workspace_config(base)
    if cfg.get("mode") == "workspace":
        return False
    if cfg.get("mode") == "no-git":
        return True
    if (base / DEV_MEMORY_ID_FILE).exists() or (base / LEGACY_ID_FILE).exists():
        return True
    if (base / WORKSPACE_CONFIG_NAME).exists() or (base / LEGACY_WORKSPACE_CONFIG_NAME).exists():
        return False
    if list_repos_in_workspace(base):
        return False
    return True


def read_or_create_dev_memory_id(cwd):
    cwd_path = Path(cwd).resolve()
    id_file = cwd_path / DEV_MEMORY_ID_FILE
    legacy_id_file = cwd_path / LEGACY_ID_FILE
    if not id_file.exists() and legacy_id_file.exists():
        # Use legacy file in-place for one release; migration script renames it.
        id_file = legacy_id_file
    if id_file.exists():
        try:
            payload = json.loads(id_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict) and payload.get("id"):
            return payload
        id_file = cwd_path / DEV_MEMORY_ID_FILE
    payload = {
        "id": str(uuid.uuid4()),
        "name": cwd_path.name,
        "created_at": now_iso(),
    }
    id_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def detect_repo_identity_no_git(cwd):
    cwd_path = Path(cwd).resolve()
    payload = read_or_create_dev_memory_id(cwd_path)
    name = sanitize_repo_name(payload.get("name") or cwd_path.name)
    digest = hashlib.sha1(payload["id"].encode("utf-8")).hexdigest()[:12]
    return {
        "repo_identity": f"no-git:{payload['id']}",
        "repo_identity_source": "dev-memory-id",
        "repo_key": f"{name}-{digest}",
    }


def get_no_git_paths(cwd, context_dir=None):
    cwd_path = Path(cwd).resolve()
    if context_dir:
        storage_root = Path(context_dir).expanduser().resolve()
    else:
        env_value = (
            os.environ.get("DEV_MEMORY_ROOT", "").strip()
            or os.environ.get("DEV_ASSETS_ROOT", "").strip()
        )
        if env_value:
            storage_root = Path(env_value).expanduser().resolve()
        else:
            default_root = DEFAULT_STORAGE_ROOT.expanduser().resolve()
            legacy_root = LEGACY_STORAGE_ROOT.expanduser().resolve()
            storage_root = (
                legacy_root if (not default_root.exists() and legacy_root.exists())
                else default_root
            )
    identity = detect_repo_identity_no_git(cwd_path)
    repo_dir = storage_root / identity["repo_key"]
    # In no-git mode "branch_dir" collapses onto the repo-shared layer; the
    # rest of the code stays polymorphic via branch_name=None.
    branch_dir = repo_dir / "repo"
    return cwd_path, None, None, storage_root, identity["repo_key"], repo_dir, branch_dir


def _resolve_workspace_repo(repo):
    if not detect_workspace_mode(repo):
        return repo
    primary = (
        os.environ.get("DEV_MEMORY_PRIMARY_REPO", "").strip()
        or os.environ.get("DEV_ASSETS_PRIMARY_REPO", "").strip()
    )
    if not primary:
        cfg = read_workspace_config(repo)
        configured = cfg.get("primary_repo") or cfg.get("primaryRepo")
        if isinstance(configured, str) and configured.strip():
            primary = configured.strip()
    repos_in_ws = list_repos_in_workspace(repo)
    names = [p.name for p in repos_in_ws]
    if not primary:
        raise RuntimeError(
            f"workspace mode detected at '{repo}': run `dev-memory-cli workspace init` to enable "
            f"first-class workspace memory, or pass --repo <basename> explicitly "
            f"(one of: {names}) or set DEV_MEMORY_PRIMARY_REPO."
        )
    match = next((p for p in repos_in_ws if p.name == primary), None)
    if match is None:
        raise RuntimeError(
            f"workspace mode: primary_repo='{primary}' not found in '{repo}'. "
            f"Available: {names}."
        )
    return str(match)


def get_branch_paths(repo, context_dir=None, branch=None):
    if branch is None and detect_no_git_mode(repo):
        return get_no_git_paths(repo, context_dir)
    repo = _resolve_workspace_repo(repo)
    repo_root = detect_repo_root(repo)
    branch_name = branch or detect_branch(repo_root)
    branch_key = sanitize_branch_name(branch_name)
    storage_root = get_storage_root(repo_root, context_dir)
    identity = detect_repo_identity(repo_root)
    repo_dir = storage_root / identity["repo_key"]
    branch_dir = repo_dir / "branches" / branch_key
    return repo_root, branch_name, branch_key, storage_root, identity["repo_key"], repo_dir, branch_dir


def detect_workspace_mode(cwd=None):
    base = Path(cwd or ".").resolve()
    if not base.exists() or not base.is_dir():
        return False
    probe = run_git(["rev-parse", "--show-toplevel"], cwd=base, check=False)
    if probe.returncode == 0 and probe.stdout.strip():
        return False
    # Explicit marker wins over directory-structure heuristics.
    cfg = read_workspace_config(base)
    if cfg.get("mode") == "workspace":
        return True
    if cfg.get("mode") == "no-git":
        return False
    if (base / DEV_MEMORY_ID_FILE).exists() or (base / LEGACY_ID_FILE).exists():
        return False
    return bool(list_repos_in_workspace(base))


def list_repos_in_workspace(cwd=None):
    base = Path(cwd or ".").resolve()
    repos = []
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name)
    except (OSError, PermissionError):
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        if (entry / ".git").exists():
            repos.append(entry)
    return repos


def get_all_branch_paths(cwd=None, context_dir=None):
    result = []
    for repo_path in list_repos_in_workspace(cwd):
        try:
            result.append(get_branch_paths(str(repo_path), context_dir=context_dir))
        except Exception:
            continue
    return result


# ---------------------------------------------------------------------------
# Workspace first-class memory layer
# ---------------------------------------------------------------------------

def get_repos_storage_root(context_dir=None):
    if context_dir:
        return Path(context_dir).expanduser().resolve()
    env_value = (
        os.environ.get("DEV_MEMORY_ROOT", "").strip()
        or os.environ.get("DEV_ASSETS_ROOT", "").strip()
    )
    if env_value:
        return Path(env_value).expanduser().resolve()
    env_home = os.environ.get("DEV_MEMORY_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve() / "repos"
    default_root = DEFAULT_STORAGE_ROOT.expanduser().resolve()
    if not default_root.exists():
        legacy_root = LEGACY_STORAGE_ROOT.expanduser().resolve()
        if legacy_root.exists():
            return legacy_root
    return default_root


def get_workspace_storage_root(context_dir=None):
    env_ws = os.environ.get("DEV_MEMORY_WORKSPACES_ROOT", "").strip()
    if env_ws:
        return Path(env_ws).expanduser().resolve()
    if context_dir:
        return Path(context_dir).expanduser().resolve().parent / "workspaces"
    env_root = (
        os.environ.get("DEV_MEMORY_ROOT", "").strip()
        or os.environ.get("DEV_ASSETS_ROOT", "").strip()
    )
    if env_root:
        return Path(env_root).expanduser().resolve().parent / "workspaces"
    env_home = os.environ.get("DEV_MEMORY_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve() / "workspaces"
    return DEFAULT_WORKSPACE_STORAGE_ROOT.expanduser().resolve()


def get_workspace_links_path(context_dir=None):
    env_links = os.environ.get("DEV_MEMORY_WORKSPACE_LINKS_PATH", "").strip()
    if env_links:
        return Path(env_links).expanduser().resolve()
    return get_workspace_storage_root(context_dir).parent / WORKSPACE_LINKS_FILENAME


def workspace_archive_root_dir(workspace_storage_root):
    return Path(workspace_storage_root) / ARCHIVE_DIR_NAME


def read_workspace_config(workspace_root):
    base = Path(workspace_root).expanduser()
    for name in (WORKSPACE_CONFIG_NAME, LEGACY_WORKSPACE_CONFIG_NAME):
        cfg_path = base / name
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def write_workspace_config(workspace_root, payload):
    cfg_path = Path(workspace_root).expanduser() / WORKSPACE_CONFIG_NAME
    write_json(cfg_path, payload)
    return cfg_path


def detect_workspace_identity(workspace_root):
    ws_root = Path(workspace_root).expanduser().resolve()
    cfg = read_workspace_config(ws_root)
    existing_key = cfg.get("workspace_key")
    if isinstance(existing_key, str) and existing_key.strip():
        ws_key = existing_key.strip()
    else:
        slug = sanitize_repo_name(ws_root.name)
        digest = hashlib.sha1(ws_root.as_posix().encode("utf-8")).hexdigest()[:12]
        ws_key = f"{slug}-{digest}"
    return {
        "workspace_root": str(ws_root),
        "workspace_name": ws_root.name,
        "workspace_key": ws_key,
    }


def repo_layer_paths(repo_dir):
    repo_memory_dir = Path(repo_dir) / "repo"
    return {
        "repo_manifest": repo_memory_dir / "manifest.json",
        "repo_overview": repo_memory_dir / "overview.md",
        "repo_decisions": repo_memory_dir / "decisions.md",
        "repo_glossary": repo_memory_dir / "glossary.md",
        "repo_log": repo_memory_dir / "log.md",
        "repo_artifacts": repo_memory_dir / "artifacts",
    }


def workspace_asset_paths(workspace_dir):
    ws_dir = Path(workspace_dir)
    return {
        "manifest": ws_dir / "manifest.json",
        "overview": ws_dir / "overview.md",
        "board": ws_dir / "board.md",
        "board_state": ws_dir / "board-state.json",
        "decisions": ws_dir / "decisions.md",
        "progress": ws_dir / "progress.md",
        "risks": ws_dir / "risks.md",
        "glossary": ws_dir / "glossary.md",
        "unsorted": ws_dir / "unsorted.md",
        "pending_promotion": ws_dir / "pending-promotion.md",
        "log": ws_dir / "log.md",
        "artifacts": ws_dir / "artifacts",
        "history": ws_dir / "artifacts" / "history",
    }


@contextlib.contextmanager
def _workspace_links_lock(links_path):
    links_path = Path(links_path)
    links_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = links_path.parent / ".workspace-links.lock"
    stream = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        stream.close()


def read_workspace_links(context_dir=None):
    links_path = get_workspace_links_path(context_dir)
    if not links_path.is_file():
        return {"schema_version": 1, "updated_at": None, "links": {}}
    try:
        data = json.loads(links_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": 1, "updated_at": None, "links": {}}
    if not isinstance(data, dict) or not isinstance(data.get("links"), dict):
        return {"schema_version": 1, "updated_at": None, "links": {}}
    return data


def register_workspace_links(workspace_root, workspace_key, repos_info, context_dir=None):
    links_path = get_workspace_links_path(context_dir)
    ws_root_str = str(Path(workspace_root).expanduser().resolve())
    now = now_iso()
    with _workspace_links_lock(links_path):
        data = read_workspace_links(context_dir)
        links = dict(data.get("links") or {})
        # Drop old mappings for this workspace so removed subrepos don't linger.
        links = {
            k: v for k, v in links.items()
            if not (isinstance(v, dict) and v.get("workspace_key") == workspace_key)
        }
        registered_keys = []
        for info in repos_info or []:
            entry = {
                "workspace_key": workspace_key,
                "workspace_root": ws_root_str,
                "repo_name": info["name"],
                "logical_path": info["path"],
                "realpath": info["realpath"],
                "updated_at": now,
            }
            for key in dict.fromkeys([info["realpath"], info["path"]]):
                if key:
                    links[key] = entry
                    registered_keys.append(key)
        payload = {
            "schema_version": 1,
            "updated_at": now,
            "links": links,
        }
        write_json(links_path, payload)
        return {"links_path": str(links_path), "registered": registered_keys}


def unregister_workspace_links(*, workspace_key=None, workspace_root=None, context_dir=None):
    links_path = get_workspace_links_path(context_dir)
    ws_root_str = str(Path(workspace_root).expanduser().resolve()) if workspace_root else None
    if not links_path.is_file():
        return {"links_path": str(links_path), "removed": 0}
    with _workspace_links_lock(links_path):
        data = read_workspace_links(context_dir)
        links = dict(data.get("links") or {})
        kept = {}
        removed = 0
        for key, val in links.items():
            match = False
            if isinstance(val, dict):
                if workspace_key and val.get("workspace_key") == workspace_key:
                    match = True
                if ws_root_str and val.get("workspace_root") == ws_root_str:
                    match = True
            if match:
                removed += 1
            else:
                kept[key] = val
        if removed:
            write_json(
                links_path,
                {
                    "schema_version": 1,
                    "updated_at": now_iso(),
                    "links": kept,
                },
            )
        return {"links_path": str(links_path), "removed": removed}


def inspect_workspace_repos(workspace_root, context_dir=None):
    repos = []
    for entry in list_repos_in_workspace(workspace_root):
        try:
            real = entry.resolve()
            identity = detect_repo_identity(real)
            branch = git_stdout(["branch", "--show-current"], cwd=real, check=False) or None
            storage_root = get_storage_root(real, context_dir)
            repo_dir = storage_root / identity["repo_key"]
            repos.append({
                "name": entry.name,
                "path": str(entry),
                "realpath": str(real),
                "repo_key": identity["repo_key"],
                "branch": branch,
                "repo_dir": str(repo_dir),
                "repo_paths": repo_layer_paths(repo_dir),
            })
        except Exception:
            continue
    return repos


def _is_active_workspace_root(candidate_dir, ws_storage_root):
    if not candidate_dir.exists() or not candidate_dir.is_dir():
        return None
    cfg = read_workspace_config(candidate_dir)
    if not cfg:
        return None
    mode = cfg.get("mode")
    ws_key = cfg.get("workspace_key")
    if mode == "workspace":
        identity = detect_workspace_identity(candidate_dir)
        return identity["workspace_key"]
    if mode is not None:
        return None
    if isinstance(ws_key, str) and ws_key.strip():
        ws_dir = ws_storage_root / ws_key.strip()
        if (ws_dir / "manifest.json").is_file():
            return ws_key.strip()
    return None


def _build_workspace_target(ws_root, ws_key, ws_storage_root, context_dir=None, current_repo_hint=None):
    ws_root = Path(ws_root).expanduser().resolve()
    ws_dir = Path(ws_storage_root) / ws_key
    repos = inspect_workspace_repos(ws_root, context_dir=context_dir)
    current_repo = None
    if current_repo_hint is not None:
        hint_name = current_repo_hint.get("name")
        hint_real = current_repo_hint.get("realpath")
        hint_path = current_repo_hint.get("path")
        for item in repos:
            if (
                (hint_real and item["realpath"] == hint_real)
                or (hint_path and item["path"] == hint_path)
                or (hint_name and item["name"] == hint_name)
            ):
                current_repo = item
                break
    return {
        "mode": "workspace",
        "workspace_root": ws_root,
        "workspace_name": ws_root.name,
        "workspace_key": ws_key,
        "workspace_storage_root": Path(ws_storage_root),
        "workspace_dir": ws_dir,
        "storage_root": get_repos_storage_root(context_dir),
        "repos": repos,
        "current_repo": current_repo,
        "paths": workspace_asset_paths(ws_dir),
        "initialized": ws_dir.exists() and (ws_dir / "manifest.json").is_file(),
    }


def resolve_workspace_target(cwd, context_dir=None):
    """Resolve `cwd` to a first-class workspace memory target, or None.

    Matches in priority order:
    1. `cwd` itself is an active workspace root (`.dev-memory-workspace.json` has
       `"mode": "workspace"` or existing `workspaces/<workspace_key>/manifest.json`).
    2. An ancestor of the *logical* (non-symlink-resolved) `cwd` is an active
       workspace root (covers symlinked subrepos under featspace).
    3. `workspace-links.json` maps the current git repo root's `realpath` (or
       logical path) to an active workspace whose `workspace_root` and
       `workspaces/<workspace_key>` still exist on disk.
    """
    if not cwd:
        return None
    raw_str = os.path.abspath(os.path.expanduser(str(cwd)))
    logical_path = Path(raw_str)
    if not logical_path.exists():
        return None
    if logical_path.is_file():
        logical_path = logical_path.parent

    ws_storage_root = get_workspace_storage_root(context_dir)

    # 1. Exact workspace root match
    ws_key = _is_active_workspace_root(logical_path, ws_storage_root)
    if ws_key:
        return _build_workspace_target(logical_path, ws_key, ws_storage_root, context_dir=context_dir)

    # If cwd itself is an explicit no-git Hub/memory root (.dev-memory-id without
    # workspace config), never let an outer workspace swallow it.
    if (
        (logical_path / DEV_MEMORY_ID_FILE).exists()
        or (logical_path / LEGACY_ID_FILE).exists()
    ):
        return None

    # 2. Ancestor of logical path (preserves symlink structure; nearest boundary wins)
    home_dir = Path.home()
    for parent in logical_path.parents:
        if parent == parent.parent or parent == home_dir:
            break
        anc_key = _is_active_workspace_root(parent, ws_storage_root)
        if anc_key:
            try:
                rel = logical_path.relative_to(parent)
                top_child = parent / rel.parts[0] if rel.parts else None
            except ValueError:
                top_child = None
            hint = None
            if top_child is not None and (top_child / ".git").exists():
                hint = {
                    "name": top_child.name,
                    "path": str(top_child),
                    "realpath": str(top_child.resolve()),
                }
            else:
                # Non-subrepo path under a workspace: don't absorb an independent
                # nested git repository that is not a direct child of the workspace.
                probe_nested = run_git(["rev-parse", "--show-toplevel"], cwd=logical_path, check=False)
                if probe_nested.returncode == 0 and probe_nested.stdout.strip():
                    break
            return _build_workspace_target(
                parent,
                anc_key,
                ws_storage_root,
                context_dir=context_dir,
                current_repo_hint=hint,
            )
        # Never walk past an outer no-git Hub boundary (.dev-memory-id).
        if (parent / DEV_MEMORY_ID_FILE).exists() or (parent / LEGACY_ID_FILE).exists():
            break

    # 3. Reverse index lookup for realpath worktrees
    links = (read_workspace_links(context_dir).get("links") or {})
    if not links:
        return None

    real_path = logical_path.resolve()
    candidates = []
    probe = run_git(["rev-parse", "--show-toplevel"], cwd=real_path, check=False)
    if probe.returncode == 0 and probe.stdout.strip():
        git_top = str(Path(probe.stdout.strip()).resolve())
        candidates.append(git_top)
    candidates.extend([str(real_path), str(logical_path)])

    seen = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        entry = links.get(cand)
        if not isinstance(entry, dict):
            continue
        entry_ws_root = Path(entry.get("workspace_root") or "")
        entry_ws_key = (entry.get("workspace_key") or "").strip()
        if not entry_ws_key or not entry_ws_root.is_dir():
            continue
        ws_dir = ws_storage_root / entry_ws_key
        if not ws_dir.is_dir() or not (ws_dir / "manifest.json").is_file():
            continue
        cfg = read_workspace_config(entry_ws_root)
        if cfg and "mode" in cfg and cfg.get("mode") != "workspace":
            continue
        hint = {
            "name": entry.get("repo_name"),
            "path": entry.get("logical_path"),
            "realpath": entry.get("realpath") or cand,
        }
        return _build_workspace_target(
            entry_ws_root,
            entry_ws_key,
            ws_storage_root,
            context_dir=context_dir,
            current_repo_hint=hint,
        )

    return None


def resolve_workspace_dir_target(workspace_dir, context_dir=None):
    """Build a workspace target directly from an explicit `workspaces/<ws_key>` path."""
    ws_dir = Path(workspace_dir).expanduser().resolve()
    manifest = read_json(ws_dir / "manifest.json")
    ws_key = manifest.get("workspace_key") or ws_dir.name
    ws_root_raw = manifest.get("workspace_root")
    ws_root = Path(ws_root_raw).expanduser().resolve() if ws_root_raw else ws_dir
    repos = inspect_workspace_repos(ws_root, context_dir=context_dir) if ws_root.is_dir() and ws_root != ws_dir else []
    if not repos and isinstance(manifest.get("repos"), list):
        repos_storage = get_repos_storage_root(context_dir)
        for item in manifest["repos"]:
            if not isinstance(item, dict) or not item.get("repo_key"):
                continue
            rdir = repos_storage / item["repo_key"]
            repos.append({
                "name": item.get("name") or item["repo_key"],
                "path": item.get("path") or "",
                "realpath": item.get("realpath") or "",
                "repo_key": item["repo_key"],
                "branch": item.get("branch"),
                "repo_dir": str(rdir),
                "repo_paths": repo_layer_paths(rdir),
            })
    return {
        "mode": "workspace",
        "workspace_root": ws_root,
        "workspace_name": manifest.get("workspace_name") or ws_root.name,
        "workspace_key": ws_key,
        "workspace_storage_root": ws_dir.parent,
        "workspace_dir": ws_dir,
        "storage_root": get_repos_storage_root(context_dir),
        "repos": repos,
        "current_repo": None,
        "paths": workspace_asset_paths(ws_dir),
        "initialized": ws_dir.exists() and (ws_dir / "manifest.json").is_file(),
    }


def build_workspace_manifest(workspace_root, workspace_key, workspace_storage_root, repos_info):
    ws_root = Path(workspace_root).expanduser().resolve()
    return {
        "schema_version": 4,
        "mode": "workspace",
        "scope": "workspace",
        "storage_mode": "user-home-workspace",
        "workspace_root": str(ws_root),
        "workspace_name": ws_root.name,
        "workspace_key": workspace_key,
        "storage_root": str(workspace_storage_root),
        "repos": [
            {
                "name": r["name"],
                "path": r["path"],
                "realpath": r["realpath"],
                "repo_key": r["repo_key"],
                "branch": r["branch"],
            }
            for r in (repos_info or [])
        ],
        "initialized_at": now_iso(),
        "updated_at": now_iso(),
        "setup_completed": False,
        "setup_completed_at": None,
    }


def template_workspace_overview(workspace_name, repos_info=None):
    repo_lines = (
        render_bullets([f"{r['name']} ({r.get('branch') or 'detached'})" for r in repos_info])
        if repos_info
        else "- 待补充"
    )
    return render_title_doc(
        "概览",
        [
            ("工作区", f"- {workspace_name}"),
            ("关联仓库", repo_lines),
            ("当前目标", "- 待补充"),
            ("范围边界", "- 待补充"),
            ("关键约束", "- 待补充"),
        ],
    )


def initialize_workspace_assets(workspace_root, *, context_dir=None, write_config=True):
    ws_root = Path(workspace_root).expanduser().resolve()
    if not ws_root.exists() or not ws_root.is_dir():
        raise RuntimeError(f"workspace directory does not exist: {ws_root}")
    identity = detect_workspace_identity(ws_root)
    ws_key = identity["workspace_key"]
    ws_storage_root = get_workspace_storage_root(context_dir)
    ws_dir = ws_storage_root / ws_key
    repos_info = inspect_workspace_repos(ws_root, context_dir=context_dir)

    ws_dir.mkdir(parents=True, exist_ok=True)
    paths = workspace_asset_paths(ws_dir)
    paths["artifacts"].mkdir(exist_ok=True)
    paths["history"].mkdir(parents=True, exist_ok=True)

    defaults = build_workspace_manifest(ws_root, ws_key, ws_storage_root, repos_info)
    manifest = ensure_manifest(paths["manifest"], defaults)
    manifest["mode"] = "workspace"
    manifest["scope"] = "workspace"
    manifest["storage_mode"] = "user-home-workspace"
    manifest["workspace_root"] = str(ws_root)
    manifest["workspace_name"] = ws_root.name
    manifest["workspace_key"] = ws_key
    manifest["storage_root"] = str(ws_storage_root)
    manifest["repos"] = defaults["repos"]
    manifest["updated_at"] = now_iso()
    write_json(paths["manifest"], manifest)

    scope_label = f"workspace:{ws_root.name}"
    ensure_file(paths["overview"], template_workspace_overview(ws_root.name, repos_info))
    ensure_file(paths["decisions"], template_decisions(scope_label))
    ensure_file(paths["progress"], template_progress(scope_label))
    ensure_file(paths["risks"], template_risks(scope_label))
    ensure_file(paths["glossary"], template_glossary(scope_label))
    ensure_file(paths["unsorted"], template_unsorted())
    ensure_file(paths["pending_promotion"], template_pending_promotion())
    ensure_file(paths["log"], template_log(scope_label))

    config_path = ws_root / WORKSPACE_CONFIG_NAME
    if write_config:
        cfg = read_workspace_config(ws_root)
        cfg["mode"] = "workspace"
        cfg["workspace_key"] = ws_key
        cfg["updated_at"] = now_iso()
        config_path = write_workspace_config(ws_root, cfg)

    link_res = register_workspace_links(ws_root, ws_key, repos_info, context_dir=context_dir)
    target = _build_workspace_target(ws_root, ws_key, ws_storage_root, context_dir=context_dir)
    target["config_path"] = str(config_path)
    target["links_result"] = link_res
    return target


def ensure_workspace_paths_exist(workspace_root, context_dir=None):
    return initialize_workspace_assets(workspace_root, context_dir=context_dir, write_config=False)


def ensure_repo_shared_layer(repo_root, context_dir=None):
    real_root = Path(repo_root).expanduser().resolve()
    storage_root = get_storage_root(real_root, context_dir)
    identity = detect_repo_identity(real_root)
    repo_key = identity["repo_key"]
    repo_dir = storage_root / repo_key
    repo_memory_dir = repo_dir / "repo"
    repo_memory_dir.mkdir(parents=True, exist_ok=True)
    migrate_v1_to_v2_repo(repo_memory_dir, real_root.name)
    rpaths = repo_layer_paths(repo_dir)
    rpaths["repo_artifacts"].mkdir(exist_ok=True)
    ensure_manifest(
        rpaths["repo_manifest"],
        build_repo_manifest(real_root, storage_root, repo_key, identity, no_git=False),
    )
    ensure_file(rpaths["repo_overview"], template_repo_overview(real_root.name))
    ensure_file(rpaths["repo_decisions"], template_repo_decisions(real_root.name))
    ensure_file(rpaths["repo_glossary"], template_repo_glossary(real_root.name))
    ensure_file(rpaths["repo_log"], template_repo_log(real_root.name))
    return repo_key, repo_dir, rpaths


def resolve_memory_target(repo=".", context_dir=None, branch=None, *, workspace_dir=None, create=False):
    """Unified resolver for both workspace first-class mode and repo+branch / no-git mode.

    Returns a normalized dict:
    - mode: "workspace" | "branch" | "no-git"
    - repo_root: Path (workspace_root in workspace mode)
    - repo_key: str (workspace_key in workspace mode)
    - branch_name: str | None ("workspace:<name>" in workspace mode? No: None or label — see `scope_label`)
    - branch_key: str | None
    - storage_root: Path
    - repo_dir: Path (workspace_dir in workspace mode)
    - branch_dir: Path (workspace_dir in workspace mode)
    - paths: dict[str, Path]
    - workspace: full workspace target dict (when mode == "workspace") else None
    """
    if workspace_dir:
        ws = resolve_workspace_dir_target(workspace_dir, context_dir=context_dir)
        if create and not ws["initialized"] and ws["workspace_root"].is_dir():
            ws = initialize_workspace_assets(ws["workspace_root"], context_dir=context_dir, write_config=False)
        return {
            "mode": "workspace",
            "repo_root": ws["workspace_root"],
            "repo_key": ws["workspace_key"],
            "branch_name": f"workspace:{ws['workspace_name']}",
            "branch_key": ws["workspace_key"],
            "storage_root": ws["storage_root"],
            "workspace_storage_root": ws["workspace_storage_root"],
            "repo_dir": ws["workspace_dir"],
            "branch_dir": ws["workspace_dir"],
            "paths": ws["paths"],
            "workspace": ws,
        }

    if branch is None:
        ws = resolve_workspace_target(repo, context_dir=context_dir)
        if ws is not None:
            if create and not ws["initialized"]:
                ws = initialize_workspace_assets(ws["workspace_root"], context_dir=context_dir, write_config=False)
                # Preserve current_repo hint if resolved from a subrepo.
                ws_refreshed = resolve_workspace_target(repo, context_dir=context_dir)
                if ws_refreshed is not None:
                    ws = ws_refreshed
            return {
                "mode": "workspace",
                "repo_root": ws["workspace_root"],
                "repo_key": ws["workspace_key"],
                "branch_name": f"workspace:{ws['workspace_name']}",
                "branch_key": ws["workspace_key"],
                "storage_root": ws["storage_root"],
                "workspace_storage_root": ws["workspace_storage_root"],
                "repo_dir": ws["workspace_dir"],
                "branch_dir": ws["workspace_dir"],
                "paths": ws["paths"],
                "workspace": ws,
            }

    if create:
        repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir, paths = (
            ensure_branch_paths_exist(repo, context_dir, branch)
        )
    else:
        repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir = (
            get_branch_paths(repo, context_dir, branch)
        )
        paths = asset_paths(repo_dir, branch_dir)
    mode = "no-git" if branch_name is None else "branch"
    return {
        "mode": mode,
        "repo_root": repo_root,
        "repo_key": repo_key,
        "branch_name": branch_name,
        "branch_key": branch_key,
        "storage_root": storage_root,
        "workspace_storage_root": get_workspace_storage_root(context_dir),
        "repo_dir": repo_dir,
        "branch_dir": branch_dir,
        "paths": paths,
        "workspace": None,
    }


def build_workspace_archive_summary(ws_manifest, harvest_notes=None):
    parts = ["# 工作区归档快照", ""]
    if harvest_notes:
        parts.extend(["## Harvest 备注", "", harvest_notes.strip(), ""])
    parts.extend([
        "## 归档时元数据",
        "",
        f"- 归档时间: {now_iso()}",
        f"- 工作区: {ws_manifest.get('workspace_name') or ws_manifest.get('workspace_key', '<unknown>')}",
        f"- 工作区路径: {ws_manifest.get('workspace_root') or '<unknown>'}",
        f"- workspace_key: {ws_manifest.get('workspace_key') or '<unknown>'}",
        "",
    ])
    repos = ws_manifest.get("repos") or []
    if repos:
        parts.append("## 关联子仓库")
        parts.append("")
        for r in repos:
            parts.append(f"- `{r.get('name', '?')}` (`{r.get('repo_key', '?')}`) @ `{r.get('branch') or 'detached'}`")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def asset_paths(repo_dir, branch_dir):
    """Return a flat map of path keys for both repo and branch layers.

    Key naming convention: branch-level keys are bare ("decisions",
    "progress", ...). Repo-shared keys are prefixed with "repo_". The old v1
    keys (development/context/sources) are gone — callers that still reference
    them should be updated.
    """
    repo_memory_dir = repo_dir / "repo"
    paths = {
        "repo_manifest": repo_memory_dir / "manifest.json",
        "repo_overview": repo_memory_dir / "overview.md",
        "repo_decisions": repo_memory_dir / "decisions.md",
        "repo_glossary": repo_memory_dir / "glossary.md",
        "repo_log": repo_memory_dir / "log.md",
        "repo_artifacts": repo_memory_dir / "artifacts",
    }
    # In no-git mode, branch_dir collapses onto repo_memory_dir. Progress/risks
    # live inline at the repo layer since there's no branch concept; the other
    # v2 files reuse the repo keys rather than duplicating.
    if branch_dir == repo_memory_dir:
        paths.update({
            "manifest": paths["repo_manifest"],
            "overview": paths["repo_overview"],
            "board": repo_memory_dir / "board.md",
            "board_state": repo_memory_dir / "board-state.json",
            "decisions": paths["repo_decisions"],
            "progress": repo_memory_dir / "progress.md",
            "risks": repo_memory_dir / "risks.md",
            "glossary": paths["repo_glossary"],
            "unsorted": repo_memory_dir / "unsorted.md",
            "pending_promotion": repo_memory_dir / "pending-promotion.md",
            "log": paths["repo_log"],
            "artifacts": paths["repo_artifacts"],
            "history": repo_memory_dir / "artifacts" / "history",
        })
        return paths
    paths.update({
        "manifest": branch_dir / "manifest.json",
        "overview": branch_dir / "overview.md",
        "board": branch_dir / "board.md",
        "board_state": branch_dir / "board-state.json",
        "decisions": branch_dir / "decisions.md",
        "progress": branch_dir / "progress.md",
        "risks": branch_dir / "risks.md",
        "glossary": branch_dir / "glossary.md",
        "unsorted": branch_dir / "unsorted.md",
        "pending_promotion": branch_dir / "pending-promotion.md",
        "log": branch_dir / "log.md",
        "artifacts": branch_dir / "artifacts",
        "history": branch_dir / "artifacts" / "history",
    })
    return paths


def ensure_file(path, content):
    if not path.exists():
        atomic_write_text(path, content)


def atomic_write_text(path, content):
    """Atomically replace a UTF-8 text file without exposing partial bytes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def write_json(path, payload):
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def read_json(path):
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def ensure_manifest(path, defaults):
    existing = read_json(path)
    if not existing:
        write_json(path, defaults)
        return defaults

    # Fill missing keys only — never overwrite existing values. The previous
    # `merged.update(defaults)` order silently clobbered stateful fields like
    # `focus_areas`, `scope_summary`, `last_seen_head` with empty defaults
    # whenever ensure_branch_paths_exist ran (every capture / sync), making
    # downstream merge_focus_areas always see `existing=[]`.
    merged = dict(existing)
    for key, value in defaults.items():
        if key not in merged:
            merged[key] = value
    merged["initialized_at"] = existing.get("initialized_at", defaults.get("initialized_at"))
    # Preserve setup_completed if already true — re-running init shouldn't
    # reset user's setup progress.
    if existing.get("setup_completed"):
        merged["setup_completed"] = True
        merged["setup_completed_at"] = existing.get("setup_completed_at") or merged.get("setup_completed_at")
    write_json(path, merged)
    return merged


def render_bullets(items, empty_text="- 待补充", wrap_code=False):
    normalized = [str(item).strip() for item in (items or []) if str(item).strip()]
    if not normalized:
        return empty_text
    lines = []
    for item in normalized:
        if wrap_code and not (item.startswith("`") and item.endswith("`")):
            item = f"`{item}`"
        lines.append(f"- {item}")
    return "\n".join(lines)


def render_title_doc(doc_title, sections, intro=None):
    parts = [f"# {doc_title}"]
    if intro:
        parts.extend(["", intro.strip()])
    for title, body in sections:
        parts.extend(["", f"## {title}", "", body.strip()])
    return "\n".join(parts).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Templates (v2)
# ---------------------------------------------------------------------------

def template_overview(branch_name):
    return render_title_doc(
        "概览",
        [
            ("分支", f"- {branch_name}"),
            ("当前目标", "- 待补充"),
            ("范围边界", "- 待补充"),
            ("关键约束", "- 待补充"),
        ],
    )


def template_decisions(branch_name):
    return render_title_doc(
        "分支决策",
        [
            ("分支", f"- {branch_name}"),
            ("关键决策与原因", "- 待补充"),
        ],
    )


def template_progress(branch_name):
    return render_title_doc(
        "自动索引",
        [
            ("分支", f"- {branch_name}"),
            ("建议优先查看的目录", "- 待刷新"),
            (
                "自动同步区",
                "本区由 `dev-memory-cli capture sync-working-tree` / SessionStart hook 自动刷新，请不要手工编辑。\n\n"
                f"{AUTO_START}\n"
                "_尚未同步_\n"
                f"{AUTO_END}",
            ),
        ],
    )


def template_risks(branch_name):
    return render_title_doc(
        "阻塞与注意点",
        [
            ("分支", f"- {branch_name}"),
            ("阻塞与注意点", "- 待补充"),
            ("后续继续前要注意", "- 待补充"),
        ],
    )


def template_glossary(branch_name):
    return render_title_doc(
        "术语与源资料",
        [
            ("分支", f"- {branch_name}"),
            ("当前分支专有术语", "- 待补充"),
            ("分支源资料入口", "- 待补充"),
        ],
    )


def template_unsorted():
    return (
        "# 未分类条目\n\n"
        "本文件存放 heuristic 无法分类的内容，或用户手动甩进来尚未整理的内容。\n"
        "下次 setup 或 capture --merge 时分类到 decisions/progress/risks/glossary。\n\n"
        "## 待分类\n\n- 待补充\n"
    )


def template_pending_promotion():
    return (
        "# 候选跨分支条目\n\n"
        "本文件由 capture 在检测到内容可能跨分支复用时自动打标写入。\n"
        "graduate 时优先从此文件筛选提炼到 repo 共享层。\n\n"
        "## 候选条目\n\n- 待补充\n"
    )


def template_log(scope_label):
    """Branch-layer event log skeleton.

    Append-only. Each entry is an H2 line starting with `## [<ISO timestamp>]`
    so `grep '^## \\['` slices the timeline cleanly. Optional sub-detail
    lines start with `- ` underneath.
    """
    return (
        "# 事件日志\n\n"
        f"- scope: {scope_label}\n\n"
        "Append-only。capture / tidy / graduate 等动作落盘后追加一行。\n"
        "`grep '^## \\[' log.md | tail -20` 看最近事件。\n\n"
        "<!-- LOG ENTRIES BELOW -->\n"
    )


def template_repo_log(repo_name):
    return (
        "# 仓库共享事件日志\n\n"
        f"- repo: {repo_name}\n\n"
        "Append-only。repo-shared 写入 / graduate harvest / 归档落盘后追加一行。\n"
        "`grep '^## \\[' log.md | tail -20` 看最近事件。\n\n"
        "<!-- LOG ENTRIES BELOW -->\n"
    )


def template_progress_no_git(project_name):
    return render_title_doc(
        "自动索引（no-git 模式）",
        [
            ("项目", f"- {project_name}"),
            (
                "自动同步区",
                "本区由 capture / context 刷新。no-git 模式下无 git facts，保持最小骨架。\n\n"
                f"{AUTO_START}\n"
                "_尚未同步_\n"
                f"{AUTO_END}",
            ),
        ],
    )


def template_repo_overview(repo_name):
    return render_title_doc(
        "仓库共享概览",
        [
            ("仓库", f"- {repo_name}"),
            ("长期目标与边界", "- 待补充"),
            ("仓库级关键约束", "- 待补充"),
        ],
    )


def template_repo_decisions(repo_name):
    return render_title_doc(
        "跨分支通用决策",
        [
            ("仓库", f"- {repo_name}"),
            ("跨分支通用决策", "- 待补充"),
        ],
    )


def template_repo_glossary(repo_name):
    return render_title_doc(
        "仓库共享术语与入口",
        [
            ("仓库", f"- {repo_name}"),
            ("长期有效背景", "- 待补充"),
            ("共享入口", "- 待补充"),
            ("共享注意点", "- 待补充"),
        ],
    )


# ---------------------------------------------------------------------------
# Manifest builders
# ---------------------------------------------------------------------------

def build_repo_manifest(repo_root, storage_root, repo_key, identity, *, no_git=False):
    manifest = {
        "schema_version": 4,
        "scope": "repo",
        "storage_mode": "user-home-no-git" if no_git else "user-home-repo-plus-branch",
        "repo_root": str(repo_root),
        "repo_key": repo_key,
        "repo_identity": identity["repo_identity"],
        "repo_identity_source": identity["repo_identity_source"],
        "storage_root": str(storage_root),
        "initialized_at": now_iso(),
        "updated_at": now_iso(),
        "last_seen_branch": None,
        "last_seen_head": None,
        "default_base": None,
    }
    if no_git:
        manifest["no_git"] = True
    return manifest


def build_branch_manifest(repo_root, branch_name, branch_key, storage_root, repo_key):
    return {
        "schema_version": 4,
        "scope": "branch",
        "storage_mode": "user-home-repo-plus-branch",
        "repo_root": str(repo_root),
        "repo_key": repo_key,
        "branch": branch_name,
        "branch_key": branch_key,
        "storage_root": str(storage_root),
        "initialized_at": now_iso(),
        "updated_at": now_iso(),
        "last_seen_head": None,
        "default_base": None,
        "scope_summary": [],
        "focus_areas": [],
        # v2 additions: setup_completed flips to true when user runs setup
        # merge-unsorted flow. Lazy-init writes proceed with false.
        "setup_completed": False,
        "setup_completed_at": None,
    }


def get_setup_completed(manifest_path):
    manifest = read_json(manifest_path)
    return bool(manifest.get("setup_completed"))


def mark_setup_completed(manifest_path):
    manifest = read_json(manifest_path)
    manifest["setup_completed"] = True
    manifest["setup_completed_at"] = now_iso()
    manifest["updated_at"] = now_iso()
    write_json(manifest_path, manifest)
    return manifest


# ---------------------------------------------------------------------------
# Migration: v0 (in-repo .dev-memory/) and v1 (overview/development/context/sources)
# ---------------------------------------------------------------------------

def migrate_legacy_branch_assets(repo_root, branch_name, branch_key, branch_dir):
    """v0 → v1: pull old in-repo `.dev-memory/<branch>/` into user-home storage."""
    legacy_context_dir = get_legacy_context_dir(repo_root)
    if Path(legacy_context_dir).expanduser().is_absolute():
        legacy_root = Path(legacy_context_dir).expanduser().resolve()
    else:
        legacy_root = (repo_root / legacy_context_dir).resolve()

    legacy_branch_dir = resolve_legacy_branch_dir(legacy_root, branch_name, branch_key)
    if not legacy_branch_dir.exists() or not legacy_branch_dir.is_dir():
        return None

    branch_dir.mkdir(parents=True, exist_ok=True)
    migrated = []
    # Only copy v1-era file names (development/context/sources/overview/manifest).
    for file_name in ("manifest.json", "overview.md", "development.md", "context.md", "sources.md"):
        source = legacy_branch_dir / file_name
        target = branch_dir / file_name
        if source.exists() and not target.exists():
            shutil.copy2(source, target)
            migrated.append(file_name)

    legacy_history = legacy_branch_dir / "artifacts" / "history"
    target_history = branch_dir / "artifacts" / "history"
    if legacy_history.exists() and not target_history.exists():
        shutil.copytree(legacy_history, target_history, dirs_exist_ok=True)
        migrated.append("artifacts/history")

    return {"legacy_branch_dir": str(legacy_branch_dir), "migrated": migrated} if migrated else None


# v1 → v2 section routing: old section title → (target v2 file key, optional new section title)
# None as new_title means "keep original title".
_V1_BRANCH_SECTION_MAP = {
    # from development.md
    "建议优先查看的目录": ("progress", None),
    "当前进展": ("progress", None),
    "下一步": ("progress", None),
    "阻塞与注意点": ("risks", None),
    # "自动同步区" is handled specially (copied into progress.md as-is).
    # from context.md
    "当前有效上下文": ("glossary", "当前有效上下文"),
    "关键决策与原因": ("decisions", "关键决策与原因"),
    "后续继续前要注意": ("risks", "后续继续前要注意"),
    # from sources.md
    "当前分支优先阅读": ("glossary", "分支源资料入口"),
    "提交与代码历史": ("glossary", "提交与代码历史参考"),
    # "分支" section is header metadata, skip.
}

_V1_REPO_SECTION_MAP = {
    # from repo/context.md
    "长期有效背景": ("repo_glossary", "长期有效背景"),
    "跨分支通用决策": ("repo_decisions", "跨分支通用决策"),
    "共享注意点": ("repo_glossary", "共享注意点"),
    # from repo/sources.md
    "共享入口": ("repo_glossary", "共享入口"),
    # "仓库" section is header metadata, skip.
}


def _collect_v1_sections(path, section_map, *, default_target=None):
    """Read a v1 markdown file and bucket its sections by target v2 key.
    Returns {v2_key: [(title, body), ...]}.

    Unknown sections (not in section_map) are routed to `default_target` with
    their original title preserved. Since the migration then deletes the v1
    file, silently discarding unknowns would mean unrecoverable data loss for
    any user-authored custom sections. Branch-layer callers pass
    default_target="unsorted"; repo-layer callers pass "repo_glossary".
    Set default_target=None to opt back into the old silent-drop behavior.
    """
    if not path.exists():
        return {}
    buckets = {}
    _, sections = split_sections(path.read_text(encoding="utf-8"))
    for title, body in sections:
        t = title.strip()
        if t == "分支" or t == "仓库":
            continue
        mapping = section_map.get(t)
        if mapping:
            target_key, new_title = mapping
            new_title = new_title or t
        elif default_target is not None:
            # Preserve the original title so the user can tell what was
            # unrecognised when they clean up unsorted.md manually.
            target_key = default_target
            new_title = t
        else:
            continue
        buckets.setdefault(target_key, []).append((new_title, body))
    return buckets


def _extract_auto_block(path):
    """Return the content between AUTO_START/AUTO_END markers, or None."""
    if not path.exists():
        return None
    content = path.read_text(encoding="utf-8")
    if AUTO_START not in content or AUTO_END not in content:
        return None
    _, after_start = content.split(AUTO_START, 1)
    block, _ = after_start.split(AUTO_END, 1)
    return block.strip()


def _write_v2_file_from_buckets(target_path, doc_title, header_field, buckets, fallback_body="- 待补充"):
    """Render the v2 target file from migrated section buckets + a header."""
    sections = [header_field]
    if buckets:
        sections.extend(buckets)
    else:
        # No migrated content — let initialize_assets seed the placeholder
        # template instead of writing an empty file here.
        return False
    target_path.write_text(render_title_doc(doc_title, sections), encoding="utf-8")
    return True


def migrate_v1_to_v2_branch(branch_dir, branch_name):
    """v1 → v2: split old development/context/sources into new four-file
    structure plus unsorted/pending-promotion bootstrap. Old files are deleted
    after successful migration (single-user offline cleanup — no .legacy kept).
    Idempotent: returns None if no v1 files are present.
    """
    old_dev = branch_dir / "development.md"
    old_ctx = branch_dir / "context.md"
    old_src = branch_dir / "sources.md"

    if not any(p.exists() for p in (old_dev, old_ctx, old_src)):
        return None

    # Collect sections from all v1 files, bucketed by v2 target key. Unknown
    # sections land in "unsorted" so nothing is lost when the v1 files get
    # deleted below — the user can triage them via dev-memory-setup later.
    merged_buckets = {}
    for v1_path in (old_dev, old_ctx, old_src):
        buckets = _collect_v1_sections(v1_path, _V1_BRANCH_SECTION_MAP, default_target="unsorted")
        for k, entries in buckets.items():
            merged_buckets.setdefault(k, []).extend(entries)

    # Preserve the development.md auto-sync block as-is inside progress.md.
    auto_block = _extract_auto_block(old_dev)

    # Write v2 files if there's content; skip if bucket is empty so init's
    # placeholder template seeds the file instead.
    header = ("分支", f"- {branch_name}")
    written = []

    progress_sections = list(merged_buckets.get("progress", []))
    progress_sections = [(t, b) for t, b in progress_sections
                         if t not in ("当前进展", "下一步")]
    if auto_block is not None:
        progress_sections.append((
            "自动同步区",
            "本区由 `dev-memory-cli capture sync-working-tree` / SessionStart hook 自动刷新，请不要手工编辑。\n\n"
            f"{AUTO_START}\n{auto_block}\n{AUTO_END}",
        ))
    if progress_sections:
        target = branch_dir / "progress.md"
        target.write_text(
            render_title_doc("自动索引", [header] + progress_sections),
            encoding="utf-8",
        )
        written.append("progress.md")

    for key, doc_title in (
        ("decisions", "分支决策"),
        ("risks", "阻塞与注意点"),
        ("glossary", "术语与源资料"),
    ):
        entries = merged_buckets.get(key)
        if not entries:
            continue
        target = branch_dir / f"{key}.md"
        target.write_text(
            render_title_doc(doc_title, [header] + entries),
            encoding="utf-8",
        )
        written.append(f"{key}.md")

    # Unknown legacy sections go into unsorted.md under a dedicated
    # "legacy v1 未识别段落" group. Keeping the original section titles
    # here is the whole point — the user can see what got stranded and
    # classify properly via setup merge-unsorted.
    unsorted_entries = merged_buckets.get("unsorted")
    if unsorted_entries:
        legacy_body = "\n\n".join(
            f"### {t}\n\n{b.strip()}" for t, b in unsorted_entries
        )
        target = branch_dir / "unsorted.md"
        target.write_text(
            render_title_doc(
                "未分类条目",
                [
                    header,
                    (
                        "legacy v1 未识别段落",
                        "以下 section 在 v1 → v2 迁移时无法自动分类。"
                        "请走 `dev-memory-setup merge-unsorted` 分到 decisions / "
                        "progress / risks / glossary。\n\n" + legacy_body,
                    ),
                ],
            ),
            encoding="utf-8",
        )
        written.append("unsorted.md")

    # Delete old v1 files after successful migration.
    removed = []
    for p in (old_dev, old_ctx, old_src):
        if p.exists():
            p.unlink()
            removed.append(p.name)

    return {"migrated_files": written, "removed_legacy": removed}


def migrate_v1_to_v2_repo(repo_memory_dir, repo_name):
    """v1 → v2 for repo-shared layer: old repo/context.md + repo/sources.md
    are split into repo/decisions.md + repo/glossary.md. repo/overview.md
    stays put. Idempotent.
    """
    old_ctx = repo_memory_dir / "context.md"
    old_src = repo_memory_dir / "sources.md"

    if not any(p.exists() for p in (old_ctx, old_src)):
        return None

    # Unknown repo-layer sections fall to repo_glossary — it's the closest
    # shared-layer home and gets an explicit subsection so the user can
    # triage later.
    merged_buckets = {}
    for v1_path in (old_ctx, old_src):
        buckets = _collect_v1_sections(v1_path, _V1_REPO_SECTION_MAP, default_target="repo_glossary")
        for k, entries in buckets.items():
            merged_buckets.setdefault(k, []).extend(entries)

    header = ("仓库", f"- {repo_name}")
    written = []

    for key, doc_title, file_name in (
        ("repo_decisions", "跨分支通用决策", "decisions.md"),
        ("repo_glossary", "仓库共享术语与入口", "glossary.md"),
    ):
        entries = merged_buckets.get(key)
        if not entries:
            continue
        target = repo_memory_dir / file_name
        target.write_text(
            render_title_doc(doc_title, [header] + entries),
            encoding="utf-8",
        )
        written.append(file_name)

    removed = []
    for p in (old_ctx, old_src):
        if p.exists():
            p.unlink()
            removed.append(p.name)

    return {"migrated_files": written, "removed_legacy": removed}


# ---------------------------------------------------------------------------
# Initialize assets (lazy init entrypoint)
# ---------------------------------------------------------------------------

def initialize_assets(repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir):
    """Create the repo-shared layer + current branch layer on disk, seeding
    each v2 file with a placeholder template. Idempotent — safe to call on
    every write.

    Runs v0→v1 legacy migration (in-repo .dev-memory/ dir) then v1→v2
    migration (old 3-file layout) before seeding, so existing content is never
    clobbered.
    """
    repo_memory_dir = repo_dir / "repo"
    repo_memory_dir.mkdir(parents=True, exist_ok=True)
    no_git = branch_name is None and branch_dir == repo_memory_dir
    if not no_git:
        branch_dir.mkdir(parents=True, exist_ok=True)
        set_storage_root_config(repo_root, storage_root)

    if no_git:
        identity = detect_repo_identity_no_git(repo_root)
    else:
        identity = detect_repo_identity(repo_root)

    # v0 → v1 first (copies old in-repo files into branch_dir with v1 names)
    v0_migration = None if no_git else migrate_legacy_branch_assets(repo_root, branch_name, branch_key, branch_dir)
    # v1 → v2 next (splits old files into v2 four-file structure)
    v1_branch_migration = None if no_git else migrate_v1_to_v2_branch(branch_dir, branch_name)
    v1_repo_migration = migrate_v1_to_v2_repo(repo_memory_dir, repo_root.name)

    paths = asset_paths(repo_dir, branch_dir)
    paths["repo_artifacts"].mkdir(exist_ok=True)
    if not no_git:
        paths["artifacts"].mkdir(exist_ok=True)
        paths["history"].mkdir(parents=True, exist_ok=True)

    # Repo-shared layer seeding.
    ensure_manifest(paths["repo_manifest"], build_repo_manifest(repo_root, storage_root, repo_key, identity, no_git=no_git))
    ensure_file(paths["repo_overview"], template_repo_overview(repo_root.name))
    ensure_file(paths["repo_decisions"], template_repo_decisions(repo_root.name))
    ensure_file(paths["repo_glossary"], template_repo_glossary(repo_root.name))
    ensure_file(paths["repo_log"], template_repo_log(repo_root.name))

    if no_git:
        # In no-git mode, progress/risks/unsorted/pending live at the repo
        # layer since there's no branch. Seed them with degraded templates.
        # log/log.md collapses onto repo_log via asset_paths(); no extra seed.
        ensure_file(paths["progress"], template_progress_no_git(repo_root.name))
        ensure_file(paths["risks"], template_risks(repo_root.name))
        ensure_file(paths["unsorted"], template_unsorted())
        ensure_file(paths["pending_promotion"], template_pending_promotion())
        return paths

    # Branch layer seeding.
    ensure_manifest(paths["manifest"], build_branch_manifest(repo_root, branch_name, branch_key, storage_root, repo_key))
    ensure_file(paths["overview"], template_overview(branch_name))
    ensure_file(paths["decisions"], template_decisions(branch_name))
    ensure_file(paths["progress"], template_progress(branch_name))
    ensure_file(paths["risks"], template_risks(branch_name))
    ensure_file(paths["glossary"], template_glossary(branch_name))
    ensure_file(paths["unsorted"], template_unsorted())
    ensure_file(paths["pending_promotion"], template_pending_promotion())
    ensure_file(paths["log"], template_log(f"branch:{branch_name}"))

    # Stamp migration info onto the branch manifest so graduate/context can
    # surface it when relevant.
    any_migration = v0_migration or v1_branch_migration or v1_repo_migration
    if any_migration:
        branch_manifest = read_json(paths["manifest"])
        note = {}
        if v0_migration:
            note["legacy_v0"] = v0_migration
        if v1_branch_migration:
            note["legacy_v1_branch"] = v1_branch_migration
        if v1_repo_migration:
            note["legacy_v1_repo"] = v1_repo_migration
        branch_manifest["legacy_migration"] = note
        branch_manifest["updated_at"] = now_iso()
        write_json(paths["manifest"], branch_manifest)

    return paths


def _inherit_from_worktree_base(repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir):
    """If this checkout is a linked worktree whose branch was just created
    from another branch that already has substantive memory, copy that memory
    dir into the new branch's slot before lazy-init seeds an empty skeleton.

    Idempotent + side-effect-free no-op when:
    - DEV_MEMORY_DISABLE_WORKTREE_INHERIT env is set (escape hatch)
    - no_git mode (branch_name is None)
    - not a worktree (main repo / standalone clone)
    - reflog doesn't reveal a base branch
    - the resolved base branch's memory dir is missing or skeleton-only
    - the new branch's memory dir somehow already exists

    Returns the source branch name on success; None on no-op. The caller still
    runs `initialize_assets` afterwards, which is idempotent — it'll only fill
    in files the inherited tree didn't already have.
    """
    if os.environ.get("DEV_MEMORY_DISABLE_WORKTREE_INHERIT", "").strip():
        return None
    if branch_name is None:
        return None
    if branch_dir.exists():
        return None
    try:
        if not is_worktree(repo_root):
            return None
    except Exception:
        return None
    source_name = detect_worktree_base_branch(repo_root, branch_name)
    if not source_name:
        return None
    source_key = sanitize_branch_name(source_name)
    if source_key == branch_key:
        return None
    source_dir = repo_dir / "branches" / source_key
    if not source_dir.exists() or not source_dir.is_dir():
        return None
    # Defer skeleton check + fork mechanics to the branch CLI module so the
    # provenance stamp / metadata rewrite stays in one place. Lazy import to
    # avoid a circular dependency at module load.
    try:
        from dev_memory_branch import (
            inspect_branch_dir,
            _rewrite_branch_metadata,
            _rewrite_manifest,
            _stamp_overview_provenance,
        )
    except Exception:
        return None
    snap = inspect_branch_dir(source_dir, source_name)
    if not snap.get("exists") or snap.get("is_skeleton"):
        return None
    branch_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(source_dir), str(branch_dir))
    _rewrite_manifest(branch_dir, branch_name, source_branch_name=source_name, op="worktree-inherit")
    _rewrite_branch_metadata(branch_dir, branch_name)
    _stamp_overview_provenance(branch_dir, source_name, "worktree-inherit")
    return source_name


def ensure_branch_paths_exist(repo, context_dir=None, branch=None):
    """Lazy-init entrypoint. Returns the same tuple as get_branch_paths() plus
    a `paths` dict, creating the directory + v2 file skeleton if missing.

    This is the thing capture/context should call instead of raising on
    missing branch_dir — the whole point of the v2 design is that writes never
    require prior setup.
    """
    repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir = get_branch_paths(
        repo, context_dir, branch
    )
    if not branch_dir.exists():
        _inherit_from_worktree_base(
            repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir,
        )
        initialize_assets(repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir)
    else:
        # Branch dir exists but may be v1 — run the migration silently.
        migrate_v1_to_v2_branch(branch_dir, branch_name or repo_root.name)
        migrate_v1_to_v2_repo(repo_dir / "repo", repo_root.name)
        # And make sure v2 skeleton files exist (adds missing ones without
        # clobbering existing content).
        initialize_assets(repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir)
    paths = asset_paths(repo_dir, branch_dir)
    return repo_root, branch_name, branch_key, storage_root, repo_key, repo_dir, branch_dir, paths


# ---------------------------------------------------------------------------
# Heuristic classifier (capture routing)
# ---------------------------------------------------------------------------

# Order matters: the first pattern that matches wins.
_CLASSIFY_PATTERNS = [
    ("decision", re.compile(r"结论[:：]|决[定议][:：]|不再|改为|采用|废弃|选择.+?不选|abandoned|adopt")),
    ("risk", re.compile(r"阻塞|注意|坑|失败|风险|卡住|gotcha|caveat|warning")),
    ("glossary", re.compile(r"即[:：]|\s即\s|指的是|对应|链接|https?://|api\s*=|缩写|术语|简称|别名")),
]


def classify_content(text, *, already_setup=False):
    """Classify free-form content into decision/risk/glossary/unsorted.

    ``already_setup`` is retained for callers that still pass the setup state,
    but ambiguous content always stays in ``unsorted``. Ephemeral progress is
    intentionally derived from Git instead of being a semantic capture kind.
    """
    if not text or not text.strip():
        return "unsorted"
    for label, pattern in _CLASSIFY_PATTERNS:
        if pattern.search(text):
            return label
    return "unsorted"


# Branch-name tokens that appear in generic technical content too often to
# reliably signal "this is branch-local". Without filtering them out, a branch
# named `feature/capture-hook` would reject any lesson that says "hook" — e.g.
# "阻塞式 hook 不能做重活" — even though that's exactly the kind of cross-branch
# insight we want to stage. Keep this list to tokens that overwhelmingly appear
# as throw-away prefixes, layer names, or ubiquitous tech nouns.
_GENERIC_BRANCH_TOKENS = frozenset({
    "feature", "feat", "fix", "bug", "bugfix", "hotfix", "chore", "refactor",
    "docs", "test", "tests", "wip", "tmp", "temp", "main", "master", "dev",
    "develop", "release", "hook", "hooks", "apis", "cli", "web", "app",
    "lib", "libs", "util", "utils", "core", "base", "auth", "data", "cache",
    "user", "users", "admin", "demo", "example", "sample", "draft",
})

_CROSS_BRANCH_SIGNAL = re.compile(
    r"经验|模式|最佳实践|教训|通用|复用|以后.{0,6}都|所有.{0,10}都.{0,4}要|gotcha|pattern|lesson|repo-wide|across\s+branches",
    re.I,
)


def is_cross_branch_candidate(text, branch_name):
    """Heuristic: return True if content looks reusable across branches.

    Conservative — returns True only when:
      - content doesn't mention *branch-specific* terms (generic tech tokens
        like "hook"/"api"/"feature" are ignored via `_GENERIC_BRANCH_TOKENS`,
        so a branch named `feature/capture-hook` doesn't reject any lesson
        mentioning "hook"), AND
      - content has lesson-learned signals (经验/模式/最佳实践/教训/通用/以后都/所有
        ...都要/gotcha/pattern/lesson/repo-wide).

    Matches use word boundaries so "hook" in `hookup` doesn't falsely trigger.

    Cross-branch candidates are copied into pending-promotion.md in addition
    to their primary target file. graduate then only scans pending-promotion
    instead of every branch file.
    """
    if not text or not branch_name:
        return False
    lowered = text.lower()
    for token in branch_name.lower().replace("/", " ").replace("_", " ").replace("-", " ").split():
        if len(token) < 4 or token in _GENERIC_BRANCH_TOKENS:
            continue
        if re.search(rf"\b{re.escape(token)}\b", lowered):
            return False
    return bool(_CROSS_BRANCH_SIGNAL.search(text))


# ---------------------------------------------------------------------------
# Git-derived facts and auto-block rendering
# ---------------------------------------------------------------------------

def detect_default_base(repo_root):
    symbolic = run_git(["symbolic-ref", "refs/remotes/origin/HEAD"], cwd=repo_root, check=False)
    ref = symbolic.stdout.strip()
    if symbolic.returncode == 0 and ref:
        return ref.replace("refs/remotes/", "", 1)
    for candidate in ("origin/main", "origin/master"):
        probe = run_git(["rev-parse", "--verify", candidate], cwd=repo_root, check=False)
        if probe.returncode == 0:
            return candidate
    return None


def top_level_scope(path_str):
    parts = Path(path_str).parts
    return parts[0] if parts else "."


def summarize_scopes(paths):
    counter = Counter(top_level_scope(path) for path in paths)
    return [{"scope": scope, "files": count} for scope, count in sorted(counter.items())]


_FOCUS_EXCLUDED_PREFIXES = (
    ".claude/", ".vscode/", ".idea/", ".git/",
    "node_modules/", "__pycache__/", ".venv/",
)

_FOCUS_EXCLUDED_ROOT_FILES = {
    "go.mod", "go.sum", "go.work", "go.work.sum",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "bun.lockb",
    "tsconfig.json", "tsconfig.base.json",
    "main.go", "main.py",
    ".gitignore", ".editorconfig", ".prettierrc",
    "skills-lock.json", "eden.monorepo.json",
    "Makefile", "Dockerfile",
}


def _should_exclude_path(path_str):
    if any(path_str.startswith(prefix) or path_str == prefix.rstrip("/")
           for prefix in _FOCUS_EXCLUDED_PREFIXES):
        return True
    if "/" not in path_str and path_str in _FOCUS_EXCLUDED_ROOT_FILES:
        return True
    return False


def _initial_parent(path_str):
    """File path → its immediate parent directory key. Root-level files map to
    None (skipped by callers) since individual files are not useful focus
    directories."""
    parent = Path(path_str).parent
    if str(parent) in ("", "."):
        return None
    return parent.as_posix()


def _can_roll_up(key):
    """A bucket is rollable if its key is at depth ≥ 2 (so rolling up keeps it
    above the repo root). 1-level keys like 'lib' or 'docs' are 'isolated
    shallow' buckets — keep them as-is rather than collapse to '.'."""
    if key in ("", "."):
        return False
    return len(Path(key).parts) >= 2


def _rolled_up(key):
    return Path(key).parent.as_posix()


def _dedup_parent_child(dirs):
    """Remove wider parents when a more specific child exists."""
    result = []
    for d in dirs:
        if any(other != d and other.startswith(d + "/") for other in dirs):
            continue
        result.append(d)
    return result


def _drop_low_weight(ranked):
    """Drop weight-1 entries when higher-weight entries exist, since a single
    file change doesn't carry meaningful focus signal."""
    if not ranked:
        return ranked
    max_weight = ranked[0][1]
    if max_weight < 3:
        return ranked
    return [(k, w) for k, w in ranked if w >= 2]


def summarize_focus_areas(paths, limit=None):
    """Cluster changed-file paths into ≤ `limit` focus directories.

    Algorithm (bottom-up): start with each file's immediate parent dir as a
    bucket; while the bucket count exceeds `limit`, roll every roll-able
    bucket up one level, find the rolled-up key with the largest summed
    count (the "dominant cluster" — most files concentrated under a single
    deeper subtree), and merge only those originals into it. Buckets that
    were already at depth 1 or '.' are left untouched, so isolated shallow
    directories and root-level files survive. Tie-break: deeper rolled-up key
    wins, then lexicographic.
    """
    if limit is None:
        limit = FOCUS_AREA_LIMIT
    filtered = [p for p in paths if not _should_exclude_path(p)]
    buckets = Counter()
    for p in filtered:
        key = _initial_parent(p)
        if key is not None:
            buckets[key] += 1
    if not buckets:
        return []
    while len(buckets) > limit:
        proposals = {}  # rolled_key -> [sum_count, [original_keys...]]
        for key, count in buckets.items():
            if not _can_roll_up(key):
                continue
            new_key = _rolled_up(key)
            entry = proposals.setdefault(new_key, [0, []])
            entry[0] += count
            entry[1].append(key)
        if not proposals:
            break
        def score(item):
            new_key, (sum_count, _) = item
            depth = len(Path(new_key).parts) if new_key not in ("", ".") else 0
            return (sum_count, depth, new_key)
        winner_key, (winner_count, originals) = max(proposals.items(), key=score)
        for k in originals:
            buckets.pop(k)
        buckets[winner_key] = buckets.get(winner_key, 0) + winner_count
    ranked = sorted(buckets.items(), key=lambda kv: (-kv[1], kv[0]))
    ranked = _drop_low_weight(ranked)
    result = [k for k, _ in ranked[:limit]]
    return _dedup_parent_child(result)


# Number of recent commits whose touched files contribute to the "focus area"
# signal. The merge-base diff was previously the long-tail input here, but on
# long-lived branches it dilutes hot-spot detection. Recent commits are a
# better proxy for "what's currently being worked on" without dragging in
# branch-lifecycle history.
RECENT_COMMITS_FOR_FOCUS = 10


def _files_in_recent_commits(repo_root, count, base_ref=None):
    """Files touched by recent non-merge commits on the current branch.

    When a default base is known, bound the range to ``base..HEAD`` so noisy
    commits already merged into the base branch do not pollute focus areas.
    """
    cmd = [
        "log",
        f"-n{count}",
        "--no-merges",
        "--name-only",
        "--pretty=format:",
    ]
    if base_ref:
        cmd.append(f"{base_ref}..HEAD")
    out = git_lines(cmd, cwd=repo_root, check=False)
    seen = []
    seen_set = set()
    for line in out:
        if not line or line in seen_set:
            continue
        seen_set.add(line)
        seen.append(line)
    return seen


def collect_git_facts(repo_root, branch_name, _storage_root=None):
    working_tree_files = [_unquote_git_path(p) for p in git_lines(["diff", "--name-only"], cwd=repo_root)]
    staged_files = [_unquote_git_path(p) for p in git_lines(["diff", "--cached", "--name-only"], cwd=repo_root)]
    untracked_files = [_unquote_git_path(p) for p in git_lines(["ls-files", "--others", "--exclude-standard"], cwd=repo_root)]
    default_base = detect_default_base(repo_root)
    recent_commit_files = [_unquote_git_path(p) for p in _files_in_recent_commits(repo_root, RECENT_COMMITS_FOR_FOCUS, default_base)]

    all_paths = sorted(set(working_tree_files + staged_files + untracked_files + recent_commit_files))
    return {
        "branch": branch_name,
        "default_base": default_base,
        "last_seen_head": get_head_commit(repo_root),
        "working_tree_files": working_tree_files,
        "staged_files": staged_files,
        "untracked_files": untracked_files,
        "recent_commit_files": recent_commit_files,
        "scope_summary": summarize_scopes(all_paths),
        "focus_areas": summarize_focus_areas(all_paths),
        "updated_at": now_iso(),
    }


def merged_focus_areas(new_paths, existing, limit=None):
    """Compute focus_areas, mixing existing focus dirs with the new working
    tree signal.

    Algorithm (matches user's mental model — "specific signals over wide
    parents; stale entries disappear once current git facts no longer cover
    them"):

      1. Internally dedupe `existing`: when a wider parent dir (e.g. `apps`)
         coexists with either an existing or freshly-derived specific
         descendant (e.g. `apps/x/y/prompts`), drop the wider parent. The wider
         parent is almost always a leftover from an earlier roll-up that
         swallowed too much; the specific descendants carry the real signal.
      2. Score every surviving existing dir by how many `new_paths` it
         actually covers. 0 means stale, e.g. `.vscode` after a one-shot IDE
         write; stale entries are not carried forward.
      3. Compute `uncovered` = paths not under any active existing dir.
      4. Roll up the uncovered paths' immediate parents into ≤ remaining
         budget buckets, **forbidding roll-up into any ancestor of an
         existing dir** so the output cannot regenerate the over-wide
         parent we just removed in step 1.
      5. Merge active existing weights with the rolled-up uncovered buckets,
         sort by weight desc, truncate to `limit`.
    """
    if limit is None:
        limit = FOCUS_AREA_LIMIT
    existing = [d for d in existing
                if "/" in d and not d.startswith('"') and not _should_exclude_path(d)]
    if not existing:
        return summarize_focus_areas(new_paths, limit=limit)

    def _is_under(path, dir_):
        if dir_ in ("", "."):
            return "/" not in path
        return path == dir_ or path.startswith(dir_ + "/")

    fresh_focus = summarize_focus_areas(new_paths, limit=limit)

    def _drop_wider_parents(items):
        items = [d for d in dict.fromkeys(items) if d != "."]  # dedupe preserving order
        comparison_items = items + fresh_focus
        return [d for d in items if not any(other != d and _is_under(other, d) for other in comparison_items)]

    # (1) Drop wider parent entries inside existing.
    deduped_existing = _drop_wider_parents(existing)

    # (2) Real coverage weight per surviving existing dir. Drop stale existing
    # dirs before computing uncovered paths or slot budget; otherwise stale
    # manifest entries still force new hot spots to roll up too far.
    existing_weights = {d: sum(1 for p in new_paths if _is_under(p, d)) for d in deduped_existing}
    active_existing_weights = {d: w for d, w in existing_weights.items() if w > 0}

    # (3) Paths not yet covered by any active existing dir.
    active_existing_dirs = set(active_existing_weights)
    uncovered = [p for p in new_paths if not any(_is_under(p, d) for d in active_existing_dirs)]

    # (4) Forbidden roll-up targets = any ancestor of a surviving existing
    # dir. Without this guard the roll-up of `uncovered` could produce a
    # parent like `apps` and we'd be back where we started.
    forbidden_ancestors = set()
    for d in active_existing_dirs:
        if d in ("", "."):
            continue
        parent = Path(d).parent
        while True:
            key = parent.as_posix()
            if key in ("", "."):
                break
            forbidden_ancestors.add(key)
            if parent == parent.parent:
                break
            parent = parent.parent

    # Reserve slots for existing entries; uncovered fills the rest.
    remaining_budget = max(1, limit - len(active_existing_weights))

    new_buckets = Counter()
    for p in uncovered:
        key = _initial_parent(p)
        if key is not None and not _should_exclude_path(p):
            new_buckets[key] += 1

    while len(new_buckets) > remaining_budget:
        proposals = {}
        for key, count in new_buckets.items():
            if not _can_roll_up(key):
                continue
            new_key = _rolled_up(key)
            if new_key in forbidden_ancestors:
                # Rolling up here would regenerate a wide parent we just
                # dropped — leave the deeper buckets where they are.
                continue
            entry = proposals.setdefault(new_key, [0, []])
            entry[0] += count
            entry[1].append(key)
        if not proposals:
            # No legal roll-up move left; live with the current bucket count
            # — final ranking + limit will handle the rest.
            break

        def score(item):
            new_key, (sum_count, _) = item
            depth = len(Path(new_key).parts) if new_key not in ("", ".") else 0
            return (sum_count, depth, new_key)

        winner_key, (winner_count, originals) = max(proposals.items(), key=score)
        for k in originals:
            new_buckets.pop(k)
        new_buckets[winner_key] = new_buckets.get(winner_key, 0) + winner_count

    # (5) Quota partition so a flurry of new hot spots can't eject the
    # user's long-running focus dirs in one shot.
    #
    #   - existing_quota = ceil(limit/2)  → reserved for existing active dirs
    #   - new_quota      = floor(limit/2) → reserved for fresh buckets
    #   - either side can borrow unused slots from the other (so we never
    #     leave a slot empty just to enforce the partition).
    existing_active = sorted(
        active_existing_weights.items(),
        key=lambda kv: (-kv[1], kv[0]),
    )
    new_items = sorted(new_buckets.items(), key=lambda kv: (-kv[1], kv[0]))

    existing_quota = (limit + 1) // 2  # ceil(limit/2)
    new_quota = limit - existing_quota

    existing_take = list(existing_active[:existing_quota])
    new_take = list(new_items[:new_quota])

    # Lend leftover slots across the partition before falling back to stale.
    existing_overflow = existing_quota - len(existing_take)
    new_overflow = new_quota - len(new_take)
    if existing_overflow > 0:
        new_take.extend(new_items[new_quota:new_quota + existing_overflow])
    if new_overflow > 0:
        existing_take.extend(existing_active[existing_quota:existing_quota + new_overflow])

    selected = []
    seen = set()
    for d, weight in existing_take + new_take:
        if d in seen:
            continue
        seen.add(d)
        selected.append((d, weight))
    selected.sort(key=lambda kv: (-kv[1], kv[0]))
    selected = _drop_low_weight(selected)
    result = [d for d, _ in selected[:limit]]
    return _dedup_parent_child(result)


def build_auto_block(facts):
    base_line = facts["default_base"] or "未检测到 origin/HEAD"
    head_line = facts["last_seen_head"] or "尚未检测到 HEAD"
    if facts["default_base"]:
        history_cmd = f"git log --oneline -n {RECENT_COMMITS_FOR_FOCUS} --no-merges {facts['default_base']}..HEAD"
    else:
        history_cmd = f"git log --oneline -n {RECENT_COMMITS_FOR_FOCUS} --no-merges"
    focus_lines = render_bullets(facts["focus_areas"], empty_text="- 当前未检测到改动目录", wrap_code=True)
    scope_lines = render_bullets(
        [f"{item['scope']} ({item['files']} files)" for item in facts["scope_summary"]],
        empty_text="- 当前未检测到改动范围",
    )
    return (
        "### 自动生成\n\n"
        f"- 更新时间: {facts['updated_at']}\n"
        f"- 当前分支: {facts['branch']}\n"
        f"- 默认基线分支: {base_line}\n"
        f"- 当前 HEAD: {head_line}\n\n"
        "#### 建议优先查看的目录\n\n"
        f"{focus_lines}\n\n"
        "#### 顶层改动范围\n\n"
        f"{scope_lines}\n\n"
        "#### 按需查看提交历史\n\n"
        f"- `{history_cmd}`\n"
        "- `git diff --name-only`\n"
    )


def ensure_progress_auto_block(path):
    """Idempotently ensure progress.md has the auto-sync marker pair. Called
    before any auto-block replace/sync so freshly created files (or hand-
    edited ones that lost the markers) stay writable by sync_progress().
    """
    content = path.read_text(encoding="utf-8")
    if AUTO_START in content and AUTO_END in content:
        return content

    marker = "## 自动同步区"
    auto_section = (
        f"\n\n{marker}\n\n"
        "本区由 `dev-memory-cli capture sync-working-tree` / SessionStart hook 自动刷新，请不要手工编辑。\n\n"
        f"{AUTO_START}\n"
        "_尚未同步_\n"
        f"{AUTO_END}\n"
    )

    if marker in content:
        before, _ = content.split(marker, 1)
        updated = before.rstrip() + auto_section
    else:
        updated = content.rstrip() + auto_section

    atomic_write_text(path, updated + ("" if updated.endswith("\n") else "\n"))
    return path.read_text(encoding="utf-8")


def replace_auto_block(content, replacement):
    if AUTO_START not in content or AUTO_END not in content:
        raise RuntimeError("progress.md is missing auto-generated markers")
    before, remainder = content.split(AUTO_START, 1)
    _, after = remainder.split(AUTO_END, 1)
    return f"{before}{AUTO_START}\n{replacement.rstrip()}\n{AUTO_END}{after}"


# ---------------------------------------------------------------------------
# Section-level markdown editing
# ---------------------------------------------------------------------------

def split_sections(content):
    positions = list(re.finditer(r"^## (.+?)\n", content, re.M))
    if not positions:
        return content.rstrip(), []

    prefix = content[: positions[0].start()].rstrip()
    sections = []
    for index, match in enumerate(positions):
        end = positions[index + 1].start() if index + 1 < len(positions) else len(content)
        title = match.group(1).strip()
        body = content[match.end() : end].strip()
        sections.append((title, body))
    return prefix, sections


def join_sections(prefix, sections):
    parts = []
    prefix = prefix.rstrip()
    if prefix:
        parts.append(prefix)
    for title, body in sections:
        parts.append(f"## {title}\n\n{body.strip()}")
    return "\n\n".join(parts).rstrip() + "\n"


def upsert_markdown_section(path, title, body):
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    prefix, sections = split_sections(content)
    target = title.strip()
    updated = []
    replaced = False
    for existing_title, existing_body in sections:
        if existing_title.strip() == target:
            if not replaced:
                updated.append((title, body))
                replaced = True
            # drop duplicates if any.
        else:
            updated.append((existing_title, existing_body))
    if not replaced:
        updated.append((title, body))
    atomic_write_text(path, join_sections(prefix, updated))


def _section_is_placeholder_only(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return True
    return all(any(marker in line for marker in PLACEHOLDER_MARKERS) for line in lines)


def memory_max_entries():
    value = os.environ.get("DEV_MEMORY_MAX_ENTRIES", "200").strip()
    try:
        return max(1, int(value))
    except ValueError:
        return 200


def limit_markdown_entries(body, max_entries=None):
    """Bound an accumulated markdown section while retaining newest entries.

    Accumulation sections are stored oldest-to-newest so entry ids remain
    stable. Only top-level bullet blocks count as entries; continuation lines
    stay attached to their bullet.
    """
    limit = memory_max_entries() if max_entries is None else max(1, int(max_entries))
    lines = (body or "").strip().splitlines()
    starts = [idx for idx, line in enumerate(lines) if re.match(r"^[-*]\s+", line)]
    if len(starts) <= limit:
        return (body or "").strip(), 0
    blocks = []
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        blocks.append("\n".join(lines[start:end]).strip())
    preamble = "\n".join(lines[:starts[0]]).strip()
    kept = blocks[-limit:]
    bounded = "\n\n".join(([preamble] if preamble else []) + kept).strip()
    return bounded, len(blocks) - len(kept)


def append_to_section(path, title, body, *, max_entries=None):
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    prefix, sections = split_sections(content)
    target = title.strip()
    matched = False
    updated = []
    for existing_title, existing_body in sections:
        if existing_title.strip() == target and not matched:
            if _section_is_placeholder_only(existing_body):
                combined = body.strip()
            else:
                combined = (existing_body.rstrip() + "\n" + body.strip()).strip()
            combined, _pruned = limit_markdown_entries(combined, max_entries=max_entries)
            updated.append((existing_title, combined))
            matched = True
        else:
            updated.append((existing_title, existing_body))
    if not matched:
        bounded, _pruned = limit_markdown_entries(body.strip(), max_entries=max_entries)
        updated.append((title, bounded))
    atomic_write_text(path, join_sections(prefix, updated))


def upsert_progress_section(path, title, body):
    """upsert a section into progress.md while preserving the auto-sync block
    at the end of the file. Any non-auto-sync sections before the marker get
    normal upsert semantics.
    """
    content = ensure_progress_auto_block(path)
    marker = "## 自动同步区"
    if marker not in content:
        raise RuntimeError("progress.md is missing the auto-sync section heading")
    before, after = content.split(marker, 1)
    prefix, sections = split_sections(before.rstrip())
    target = title.strip()
    updated = []
    replaced = False
    for existing_title, existing_body in sections:
        if existing_title.strip() == target:
            if not replaced:
                updated.append((title, body))
                replaced = True
        else:
            updated.append((existing_title, existing_body))
    if not replaced:
        updated.append((title, body))
    rewritten = join_sections(prefix, updated).rstrip() + "\n\n" + marker + after
    atomic_write_text(path, rewritten)


def sync_progress(paths, facts):
    """Refresh progress.md — writes both the human-readable focus section and
    the auto-sync block. Called by capture's `sync-working-tree` subcommand
    and by context's `sync`.
    """
    upsert_progress_section(
        paths["progress"],
        "建议优先查看的目录",
        render_bullets(facts["focus_areas"], empty_text="- 当前未检测到改动目录", wrap_code=True),
    )
    current = ensure_progress_auto_block(paths["progress"])
    updated = replace_auto_block(current, build_auto_block(facts))
    atomic_write_text(paths["progress"], updated)


# ---------------------------------------------------------------------------
# Event log (append-only timeline)
# ---------------------------------------------------------------------------

# Cap on the inline summary so a runaway body doesn't produce a 5K-char log
# line. Anything longer is truncated with `…` — the full content already
# lives in the target file the entry points at.
_LOG_SUMMARY_MAX = 160


def _summarize_for_log(text):
    """Collapse multi-line text to a single-line summary suitable for the
    H2 header. Strips bullet markers and trims to _LOG_SUMMARY_MAX chars."""
    if not text:
        return ""
    first = ""
    for line in str(text).splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("- ", "* ")):
            s = s[2:].strip()
        first = s
        break
    if len(first) > _LOG_SUMMARY_MAX:
        first = first[: _LOG_SUMMARY_MAX - 1].rstrip() + "…"
    return first


def append_log_event(log_path, action, *, kind=None, summary=None, details=None):
    """Append an event line to a log.md file.

    Format:
        ## [<ISO timestamp>] <action>[ · <kind>][ | <summary>]
        - key: value      # optional
        - key: value

    `action`  — short verb: capture / rewrite-entry / tidy / graduate / etc.
    `kind`    — sub-classifier (e.g. "decision", "apply"); optional.
    `summary` — one-line content preview; multi-line input is collapsed.
    `details` — iterable of (key, value) pairs rendered as `- key: value`
                lines under the header. Values are str()-cast.

    Idempotent on file creation: ensures the file exists with a minimal
    skeleton if missing (covers callers operating on legacy branch dirs
    that pre-date this feature).
    """
    if log_path is None:
        return
    if not log_path.exists():
        log_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(log_path, template_log("unknown"))

    header_parts = [f"## [{now_iso()}] {action}"]
    if kind:
        header_parts.append(f" · {kind}")
    summary_clean = _summarize_for_log(summary) if summary else ""
    if summary_clean:
        header_parts.append(f" | {summary_clean}")
    header = "".join(header_parts)

    lines = [header]
    for key, value in (details or []):
        if value is None or value == "":
            continue
        lines.append(f"- {key}: {value}")

    block = "\n".join(lines) + "\n"
    existing = log_path.read_text(encoding="utf-8")
    if not existing.endswith("\n"):
        existing += "\n"
    atomic_write_text(log_path, existing + "\n" + block)


# ---------------------------------------------------------------------------
# Archive (graduate)
# ---------------------------------------------------------------------------

ARCHIVE_DIR_NAME = "_archived"
ARCHIVE_INDEX_NAME = "INDEX.md"


def archive_root_dir(repo_dir):
    return repo_dir / "branches" / ARCHIVE_DIR_NAME


def build_archive_summary(branch_manifest, git_log_lines, harvest_notes=None):
    parts = ["# 归档快照", ""]
    if harvest_notes:
        parts.extend(["## Harvest 备注", "", harvest_notes.strip(), ""])
    parts.extend([
        "## 归档时元数据",
        "",
        f"- 归档时间: {now_iso()}",
        f"- 分支: {branch_manifest.get('branch', '<unknown>')}",
        f"- 最终 HEAD: {branch_manifest.get('last_seen_head') or '<unknown>'}",
        f"- 默认基线: {branch_manifest.get('default_base') or '<unknown>'}",
        f"- 最近 capture 标题: {branch_manifest.get('last_session_sync_title') or '<none>'}",
        "",
    ])
    if git_log_lines:
        parts.append("## Git log (base..HEAD, oneline)")
        parts.append("")
        parts.append("```")
        parts.extend(git_log_lines)
        parts.append("```")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def archive_branch_dir(branch_dir, archive_dst):
    archive_dst.parent.mkdir(parents=True, exist_ok=True)
    if archive_dst.exists():
        raise RuntimeError(f"archive destination already exists: {archive_dst}")
    shutil.move(str(branch_dir), str(archive_dst))


def append_archive_index(index_path, line):
    if not index_path.exists():
        index_path.write_text(
            "# 归档分支索引\n\n按归档时间倒序追加。每条记录格式：\n\n"
            "`- <YYYY-MM-DD> <branch_name> (HEAD <sha>) → harvested <N> entries: <notes>`\n\n",
            encoding="utf-8",
        )
    with index_path.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip() + "\n")


# ---------------------------------------------------------------------------
# Health / metadata helpers
# ---------------------------------------------------------------------------

def list_missing_docs(paths):
    """Return keys whose file is missing or still contains placeholder text.
    Skips manifest/artifacts/history and legacy files (handled elsewhere).
    """
    missing = []
    skip_keys = {"manifest", "repo_manifest", "artifacts", "history", "repo_artifacts"}
    for key, path in paths.items():
        if key in skip_keys:
            continue
        if not path.exists():
            missing.append(key)
            continue
        content = path.read_text(encoding="utf-8")
        if any(marker in content for marker in PLACEHOLDER_MARKERS):
            missing.append(key)
    return missing


def get_head_commit(repo_root):
    sha = git_stdout(["rev-parse", "HEAD"], cwd=repo_root, check=False)
    return sha or None
