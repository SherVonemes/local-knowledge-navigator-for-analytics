"""Fail-closed string/pattern audit of local Git objects. No network or shell."""
from collections import Counter
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

from corpus import SENSITIVE_NAME, open_directory, overlaps, private_dir, write_json

ROOT_FILES = {".gitignore", "README.md", "AGENTS.md", "pyproject.toml", "uv.lock"}
DEV_SUFFIXES = {"src": {".py"}, "tests": {".py"}, "scripts": {".py", ".sh"}, "docs": {".md"}}
PRIVATE_PARTS = {".planning", "runtime", "generations", "documents", "notes", "vault", "indexes", "index", "private", "credentials", "secrets", "__pycache__", "node_modules"}
MAX_AUDIT_BYTES = 64 * 1024**2
PATTERNS = {
    "credential": re.compile(rb"(?i)(?:api[_-]?key|access[_-]?token|password|secret)\s*[=:]\s*['\"]?[a-z0-9_+/=-]{16,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|(?:gh[pousr]_[a-zA-Z0-9]{30,})"),
    "user_path": re.compile(rb"/(?:Users|home)/[^/\s'\"]+/|[A-Z]:\\Users\\[^\\\s]+\\"),
}


def allowed_path(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        return False
    if any(part.lower() in PRIVATE_PARTS or part.lower().startswith(".env") for part in path.parts):
        return False
    if name in ROOT_FILES or name in {"skills/personal-rag/SKILL.md", "skills/personal-rag-update/SKILL.md"}:
        return True
    if any(SENSITIVE_NAME.search(part) for part in path.parts):
        return False
    return len(path.parts) > 1 and path.parts[0] in DEV_SUFFIXES and path.suffix in DEV_SUFFIXES[path.parts[0]]


def audit(config, repo=None, history=False):
    repo = Path(repo or Path.cwd()).resolve()
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}

    def git(*args):
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=env, timeout=60)
        if result.returncode:
            raise RuntimeError("git_audit_failed")
        return result.stdout

    repo = Path(os.fsdecode(git("rev-parse", "--show-toplevel")).strip()).resolve()
    if any(overlaps(repo, root) for root in (config.source_root, config.runtime_root) + ((config.vault_root,) if config.vault_root else ())):
        raise ValueError("audit_root_overlap")
    private_dir(config.runtime_root)
    findings = []
    inspected = Counter()
    forbidden = tuple(s.encode() for s in config.forbidden_strings) + tuple(str(p).encode() for p in (config.source_root, config.runtime_root, config.config_path, config.vault_root) if p)

    def flag(surface, location, reason):
        findings.append({"surface": surface, "location": location, "reason": reason})

    def scan(data, surface, location):
        inspected[surface] += 1
        if any(value in data for value in forbidden):
            flag(surface, location, "forbidden_string")
        for reason, pattern in PATTERNS.items():
            if pattern.search(data):
                flag(surface, location, reason)

    def path_check(name, surface):
        scan(name.encode("utf-8", errors="surrogateescape"), surface + "_path", name)
        if not allowed_path(name):
            flag(surface, name, "disallowed_path")

    scanned_objects = set()

    def object_scan(oid, surface, location):
        # Scan once per surface, so staged and history coverage remain explicit.
        key = (surface, oid)
        if key in scanned_objects:
            return
        scanned_objects.add(key)
        size = int(git("cat-file", "-s", oid))
        if size > MAX_AUDIT_BYTES:
            flag(surface, location, "unscanned_size_limit")
            return
        scan(git("cat-file", "-p", oid), surface, location)

    tracked = set()
    for entry in git("ls-files", "--stage", "-z").split(b"\0"):
        if not entry:
            continue
        meta, encoded_path = entry.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        name = os.fsdecode(encoded_path)
        tracked.add(name)
        path_check(name, "staged")
        if mode != "100644" and mode != "100755":
            flag("staged", name, "unsupported_file_mode")
        else:
            object_scan(oid, "staged", name)
        if stage != "0":
            flag("staged", name, "unmerged_index")

    for name in sorted(tracked):
        path_check(name, "tracked")
        parent_fd = None
        try:
            path = repo / name
            parent_fd = open_directory(path.parent)
            info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                flag("tracked", name, "unsupported_file_mode")
                continue
            if info.st_size > MAX_AUDIT_BYTES:
                flag("tracked", name, "unscanned_size_limit")
                continue
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as stream:
                data = stream.read(MAX_AUDIT_BYTES + 1)
            if len(data) > MAX_AUDIT_BYTES:
                flag("tracked", name, "unscanned_size_limit")
            else:
                scan(data, "tracked", name)
        except FileNotFoundError:
            # Deleted worktree files are still fully scanned from the index.
            inspected["tracked_deleted"] += 1
        except OSError:
            flag("tracked", name, "unreadable_file")
        finally:
            if parent_fd is not None:
                os.close(parent_fd)

    commits = git("rev-list", "--all").decode("ascii").splitlines() if history else []
    for commit in commits:
        object_scan(commit, "history_commit", commit)
        for entry in git("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not entry:
                continue
            meta, encoded_path = entry.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split()
            name = os.fsdecode(encoded_path)
            path_check(name, "history")
            if kind != "blob" or mode not in {"100644", "100755"}:
                flag("history", commit + ":" + name, "unsupported_file_mode")
            else:
                object_scan(oid, "history_blob", commit + ":" + name)

    summary = {"ok": not findings, "findings": len(findings), "reasons": dict(Counter(f["reason"] for f in findings)),
               "inspected": dict(inspected), "history_requested": history, "history_commits": len(commits)}
    write_json(config.runtime_root / "privacy-report.json", {"summary": summary, "findings": findings})
    return summary
