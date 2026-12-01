"""Set up a private, local LightRAG workspace and install the selected chat skills."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
from access import atomic_private, install, invoke, safe_target
from corpus import load_config, overlaps, refresh, write_json


def configure(source, workspace):
    path = safe_target(workspace / "config.json")
    if path.exists():
        config = load_config(path)
        if config.source_root != source or config.search_backend != "lightrag":
            raise ValueError("This workspace belongs to a different setup. Choose a new --workspace.")
        return config
    if (workspace / "state").exists():
        raise ValueError("The state directory already exists. Restore its config or choose a new workspace.")
    write_json(path, {"source_root": str(source), "runtime_root": str(workspace / "state"),
                      "root_id": str(uuid.uuid4()), "search_backend": "lightrag"})
    return load_config(path)


def skill_roots(client, skills_dir):
    if skills_dir:
        if client == "both":
            raise ValueError("--skills-dir applies to one client at a time.")
        return [safe_target(Path(skills_dir).expanduser())]
    roots = {"codex": Path.home() / ".agents" / "skills",
             "claude": Path.home() / ".claude" / "skills"}
    return list(roots.values()) if client == "both" else [roots[client]]


def check_targets(roots, config):
    for root in roots:
        safe_target(root)
        for folder in (PROJECT, config.source_root, config.runtime_root, config.vault_root):
            if folder and overlaps(root, folder):
                raise ValueError("Keep the skill directory separate from the project and the collection.")
        target = safe_target(root / "personal-rag")
        deployment = safe_target(target / "deployment.json")
        if deployment.exists():
            previous = json.loads(deployment.read_text())
            if previous.get("config") != str(config.config_path):
                raise ValueError("personal-rag already points to another collection. Use a separate skills directory.")
        elif target.exists() and any(target.iterdir()):
            raise ValueError("An existing personal-rag skill is unmanaged. Use a separate skills directory.")
        safe_target(root / "personal-rag-update" / "SKILL.md")


def setup(config, roots):
    args = ["--config", str(config.config_path)]
    snapshot = refresh(config)
    if not snapshot["counts"].get("included"):
        raise ValueError("No readable documents found. Add a supported text document and run setup again.")
    for script in ("scripts/prepare_model.py", "scripts/prepare_graph_model.py", "src/light_setup.py"):
        subprocess.run([sys.executable, str(PROJECT / script), *args], check=True)

    # Build first so a failed import never installs an unusable skill in a new chat.
    print("Building the local LightRAG index…", flush=True)
    deploy = {"python": sys.executable, "project_root": str(PROJECT), "config": str(config.config_path)}
    built = invoke(deploy, "light-build")
    print("Indexed documents:", built["counts"]["sources"], "· extracted links:", built["counts"]["relationships"])
    if config.vault_root:
        subprocess.run([sys.executable, str(PROJECT / "src/knowledge_nav.py"), *args, "export-vault"], check=True)
    for root in roots:
        install(config.config_path, root / "personal-rag")
        dest = safe_target(root / "personal-rag-update" / "SKILL.md")
        template = (PROJECT / "skills/personal-rag-update/SKILL.md").read_bytes()
        dest.parent.mkdir(mode=0o700, exist_ok=True)
        if not dest.exists():
            atomic_private(dest, template)
        elif dest.read_bytes() != template:
            print("Kept the existing update skill at", dest)
    print("LightRAG ready. Open a new local chat and ask personal-rag a question about your documents.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--client", choices=("codex", "claude", "both"),
                        help="Use the default skill directory for Codex, Claude Code, or both.")
    parser.add_argument("--skills-dir", type=Path,
                        help="Install into this directory. Can be used on its own for any local agent.")
    args = parser.parse_args()
    if not (args.skills_dir or args.client):
        parser.error("Choose --skills-dir for a project or --client for a default installation.")
    if not shutil.which("uv"):
        parser.exit(1, "Install uv before running setup.\n")
    from worker import probe_network_denial
    if not probe_network_denial():
        parser.exit(1, "Offline execution requires sandbox-exec on macOS or python3-seccomp in Ubuntu (WSL 2).\n")
    os.umask(0o077)
    try:
        source = safe_target(args.source.expanduser())
        workspace = safe_target(args.workspace.expanduser())
        if not source.is_dir() or overlaps(source, PROJECT):
            raise ValueError("Choose an existing document directory outside the repository.")
        if workspace == source or source in workspace.parents or overlaps(workspace, PROJECT):
            raise ValueError("Choose a workspace outside the collection and the repository.")
        if overlaps(workspace / "state", source):
            raise ValueError("The index and collection need separate directories.")
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = safe_target(workspace / ".setup.lock")
        with lock.open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Setup is already running in this workspace.") from None
            config = configure(source, workspace)
            roots = skill_roots(args.client, args.skills_dir)
            check_targets(roots, config)
            setup(config, roots)
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Setup stopped: {error}\n")


if __name__ == "__main__":
    main()
