#!/usr/bin/env python3
"""Manifest-driven installer for agent-cli tools and agent wiring.

Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

REQUIRED_TOOL_KEYS = (
    "id",
    "summary",
    "version",
    "files_sha256",
    "bin",
    "files",
    "skills",
    "docs",
    "required_python",
    "setup_steps",
    "check_command",
)

SECRET_REDACT_RE = re.compile(r"\b(ntn_[A-Za-z0-9_-]{8,}|secret_[A-Za-z0-9_-]{8,})\b")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def expand_home(raw: str) -> Path:
    return Path(os.path.expanduser(raw))


def parse_version_tuple(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in raw.strip().split("."):
        m = re.match(r"(\d+)", piece)
        if m:
            parts.append(int(m.group(1)))
    return tuple(parts or [0])


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def hash_directory(root: Path) -> dict[str, str]:
    """Return {relative_posix_path: sha256} for all regular files under root."""
    out: dict[str, str] = {}
    if not root.is_dir() or root.is_symlink():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for fname in sorted(filenames):
            if fname == ".DS_Store" or fname.endswith((".pyc", ".pyo")):
                continue
            full = Path(dirpath) / fname
            if full.is_file() and not full.is_symlink():
                rel = full.relative_to(root).as_posix()
                out[rel] = sha256_file(full)
    return out


def hash_tool_files(repo_root: Path, tool: dict[str, Any], *, with_skills: bool = False) -> dict[str, str]:
    """Return {relative_posix_path: sha256} for tool['files'], and for its bundled skills if asked."""
    out: dict[str, str] = {}
    rels = list(tool["files"])
    if with_skills:
        rels += [sk["path"] for sk in tool.get("skills", [])]
    for rel in rels:
        target = repo_root / rel
        rel_posix = Path(rel).as_posix()
        if target.is_file() and not target.is_symlink():
            out[rel_posix] = sha256_file(target)
        elif target.is_dir() and not target.is_symlink():
            for sub_rel, digest in hash_directory(target).items():
                out[f"{rel_posix}/{sub_rel}"] = digest
    return dict(sorted(out.items()))


def compute_files_hash(file_hashes: dict[str, str]) -> str:
    """Compute one deterministic SHA-256 digest over a {rel_path: sha256} map."""
    h = hashlib.sha256()
    for rel in sorted(file_hashes):
        h.update(f"{rel}\0{file_hashes[rel]}\n".encode("utf-8"))
    return h.hexdigest()


def atomic_write_text(path: Path, text: str, mode: int | None = None, *, follow_symlink: bool = False) -> None:
    target = path.resolve() if (follow_symlink and path.is_symlink()) else path
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp_path, mode)
        elif target.exists():
            os.chmod(tmp_path, target.stat().st_mode & 0o777)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_copy_file(src: Path, dest: Path, mode: int | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(dest.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src, tmp_path)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_symlink(target: str, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        os.symlink(target, tmp_link)
        os.replace(tmp_link, link_path)
    except Exception:
        if tmp_link.is_symlink() or tmp_link.exists():
            try:
                tmp_link.unlink()
            except OSError:
                pass
        raise


def resolve_share_dir(dest: Path, dest_was_explicit: bool) -> Path:
    env_share = os.environ.get("AGENT_CLI_SHARE_DIR", "").strip()
    if env_share:
        return expand_home(env_share).resolve()
    default_bin = (Path.home() / ".local" / "bin").resolve()
    if not dest_was_explicit or dest.resolve() == default_bin:
        return (Path.home() / ".local" / "share" / "agent-cli").resolve()
    if dest.name == "bin":
        return (dest.parent / "share" / "agent-cli").resolve()
    return (dest / ".agent-cli-share").resolve()


def load_tools(repo_root: Path) -> list[dict[str, Any]]:
    tools_dir = repo_root / "tools"
    if not tools_dir.is_dir():
        raise RuntimeError(f"Tools directory not found: {tools_dir}")
    manifests: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for mf_path in sorted(tools_dir.glob("*/tool.json")):
        raw = json.loads(mf_path.read_text(encoding="utf-8"))
        missing = [k for k in REQUIRED_TOOL_KEYS if k not in raw]
        if missing:
            raise RuntimeError(f"Manifest {mf_path} missing required keys: {', '.join(missing)}")
        tid = str(raw["id"])
        if tid in seen_ids:
            raise RuntimeError(f"Duplicate tool id in manifests: {tid}")
        seen_ids.add(tid)
        raw["_manifest_path"] = str(mf_path)
        manifests.append(raw)
    manifests.sort(key=lambda t: t["id"])
    return manifests


def load_agent_specs(repo_root: Path) -> dict[str, Any]:
    agents_file = repo_root / "installer" / "agents.json"
    if not agents_file.is_file():
        raise RuntimeError(f"Agents data file not found: {agents_file}")
    return json.loads(agents_file.read_text(encoding="utf-8"))


def discover_agents(repo_root: Path) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """Return (detected_agents, all_known_by_id, custom_spec)."""
    spec = load_agent_specs(repo_root)
    detected: list[dict[str, Any]] = []
    known: dict[str, dict[str, Any]] = {}

    for entry in spec.get("agents", []):
        aid = entry["id"]
        detect_path = expand_home(entry["detect"])
        is_det = detect_path.is_dir()
        item = {
            "id": aid,
            "label": entry["label"],
            "detect": str(detect_path),
            "skills_dir": str(expand_home(entry["skills_dir"])),
            "instructions_file": str(expand_home(entry["instructions_file"])),
            "detected": is_det,
        }
        known[aid] = item
        if is_det:
            detected.append(item)

        profiles_dir_raw = entry.get("profiles_dir")
        if profiles_dir_raw:
            pdir = expand_home(profiles_dir_raw)
            if pdir.is_dir():
                ignore = set(entry.get("profile_ignore", []))
                prefix = entry.get("profile_id_prefix", f"{aid}:")
                sk_sub = entry.get("profile_skills_subpath", "skills")
                inst_sub = entry.get("profile_instructions_subpath", "SOUL.md")
                for child in sorted(pdir.iterdir(), key=lambda p: p.name):
                    if not child.is_dir():
                        continue
                    if child.name.startswith(".") or child.name in ignore:
                        continue
                    pid = f"{prefix}{child.name}"
                    p_item = {
                        "id": pid,
                        "label": f"{entry['label'].split(' (')[0]} ({child.name})",
                        "detect": str(child),
                        "skills_dir": str(child / sk_sub),
                        "instructions_file": str(child / inst_sub),
                        "detected": True,
                    }
                    known[pid] = p_item
                    detected.append(p_item)

    return detected, known, spec.get("custom", {})


def resolve_agent_target(
    agent_id: str,
    known: dict[str, dict[str, Any]],
    custom_spec: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if agent_id in known:
        return known[agent_id]
    custom_prefix = custom_spec.get("prefix", "custom:")
    if agent_id.startswith(custom_prefix):
        raw_dir = agent_id[len(custom_prefix) :].strip()
        if not raw_dir:
            raise RuntimeError("Custom agent path cannot be empty (use custom:/path/to/dir).")
        base = expand_home(raw_dir).resolve()
        canon_id = f"{custom_prefix}{base}"
        return {
            "id": canon_id,
            "label": f"Custom ({base})",
            "detect": str(base),
            "skills_dir": str(base / custom_spec.get("skills_subpath", "skills")),
            "instructions_file": str(base / custom_spec.get("instructions_subpath", "AGENTS.md")),
            "detected": base.is_dir(),
        }
    spec = load_agent_specs(repo_root)
    for entry in spec.get("agents", []):
        prefix = entry.get("profile_id_prefix")
        if prefix and agent_id.startswith(prefix):
            pname = agent_id[len(prefix) :].strip()
            if not pname or "/" in pname or pname.startswith("."):
                raise RuntimeError(f"Invalid profile agent id: {agent_id}")
            pdir = expand_home(entry["profiles_dir"]) / pname
            return {
                "id": agent_id,
                "label": f"{entry['label'].split(' (')[0]} ({pname})",
                "detect": str(pdir),
                "skills_dir": str(pdir / entry.get("profile_skills_subpath", "skills")),
                "instructions_file": str(pdir / entry.get("profile_instructions_subpath", "SOUL.md")),
                "detected": pdir.is_dir(),
            }
    valid = ", ".join(sorted(known.keys()))
    raise RuntimeError(f"Unknown agent '{agent_id}'. Known agents: {valid}, {custom_prefix}<dir>, none")


def load_installed_state(share_dir: Path) -> dict[str, Any]:
    state_path = share_dir / "installed.json"
    if not state_path.is_file():
        return {"schema_version": 1, "tools": {}, "agents": {}}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    data.setdefault("schema_version", 1)
    data.setdefault("tools", {})
    data.setdefault("agents", {})
    return data


def save_installed_state(share_dir: Path, state: dict[str, Any]) -> None:
    state_path = share_dir / "installed.json"
    atomic_write_text(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def _is_managed_launcher(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        head = path.read_bytes()[:512]
    except OSError:
        return False
    return b"Managed by agent-cli." in head


def detect_legacy_binary(tool: dict[str, Any], dest: Path, state: dict[str, Any]) -> bool:
    tid = tool["id"]
    if tid in state.get("tools", {}):
        return False
    launcher = dest / tid
    return launcher.exists() and not launcher.is_symlink() and launcher.is_file() and not _is_managed_launcher(launcher)


def _has_interrupted_legacy_backup(tool: dict[str, Any], share_dir: Path, state: dict[str, Any]) -> bool:
    tid = tool["id"]
    if tid in state.get("tools", {}):
        return False
    return (share_dir / tid / "legacy-backup" / tid).is_file()


def generate_launcher_script(tool: dict[str, Any], version_dir: Path) -> str:
    tid = tool["id"]
    ver = tool["version"]
    entry_module = tool.get("entry_module")
    entry_func = tool.get("entry_func", "main")
    if entry_module:
        src_dir = str((version_dir / "src").resolve())
        return (
            "#!/usr/bin/env python3\n"
            f'"""Installed launcher for {tid} ({ver}). Managed by agent-cli."""\n\n'
            "from __future__ import annotations\n\n"
            "import sys\n\n"
            f"SRC_DIR = {src_dir!r}\n"
            "if SRC_DIR not in sys.path:\n"
            "    sys.path.insert(0, SRC_DIR)\n\n"
            f"from {entry_module} import {entry_func} as _main\n\n"
            'if __name__ == "__main__":\n'
            "    _main()\n"
        )
    target_bin = str((version_dir / tool["bin"]).resolve())
    return (
        "#!/usr/bin/env python3\n"
        f'"""Installed launcher for {tid} ({ver}). Managed by agent-cli."""\n\n'
        "from __future__ import annotations\n\n"
        "import os\n"
        "import sys\n\n"
        f"TARGET = {target_bin!r}\n"
        'if __name__ == "__main__":\n'
        "    os.execv(TARGET, [TARGET, *sys.argv[1:]])\n"
    )


def check_python_requirement(tool: dict[str, Any]) -> None:
    req = str(tool.get("required_python", "3.9"))
    req_tuple = parse_version_tuple(req)
    cur_tuple = (sys.version_info.major, sys.version_info.minor)
    if cur_tuple < req_tuple[:2]:
        raise RuntimeError(
            f"Tool '{tool['id']}' requires Python >= {req}, found {cur_tuple[0]}.{cur_tuple[1]}"
        )


def check_python_syntax_in_memory(py_path: Path) -> None:
    source = py_path.read_text(encoding="utf-8")
    try:
        compile(source, str(py_path), "exec")
    except SyntaxError as exc:
        raise RuntimeError(f"Syntax check failed for {py_path}: {exc}") from exc


def validate_tool_source(repo_root: Path, tool: dict[str, Any]) -> None:
    """Validate manifest, syntax (in-memory, zero repo mutation), and --help."""
    check_python_requirement(tool)
    bin_path = repo_root / tool["bin"]
    if not bin_path.is_file():
        raise RuntimeError(f"Tool binary not found: {bin_path}")
    for rel in tool["files"]:
        p = repo_root / rel
        if not p.exists():
            raise RuntimeError(f"Tool file missing from repo: {p}")
    for sk in tool.get("skills", []):
        sk_dir = repo_root / sk["path"]
        if not (sk_dir / "SKILL.md").is_file():
            raise RuntimeError(f"Skill SKILL.md not found: {sk_dir / 'SKILL.md'}")
    for doc_rel in tool.get("docs", []):
        if not (repo_root / doc_rel).is_file():
            raise RuntimeError(f"Doc file not found: {repo_root / doc_rel}")

    first_line = bin_path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
    shebang = first_line[0] if first_line else ""
    if "python" in shebang:
        check_python_syntax_in_memory(bin_path)
    elif any(sh in shebang for sh in ("sh", "bash", "zsh")):
        res = subprocess.run(["bash", "-n", str(bin_path)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Shell syntax check failed for {bin_path}: {res.stderr.strip()}")

    for rel in tool["files"]:
        p = repo_root / rel
        if p.is_dir():
            for py_file in sorted(p.rglob("*.py")):
                check_python_syntax_in_memory(py_file)

    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    help_res = subprocess.run([str(bin_path), "--help"], env=env, capture_output=True, text=True)
    if help_res.returncode != 0:
        raise RuntimeError(f"Help check failed for {bin_path}: {help_res.stderr.strip()}")

    actual_hash = compute_files_hash(hash_tool_files(repo_root, tool, with_skills=True))
    recorded_hash = str(tool.get("files_sha256") or "").strip()
    if recorded_hash != actual_hash:
        raise RuntimeError(
            f"Tool '{tool['id']}' files changed without updating manifest "
            f"(files_sha256 is {recorded_hash!r}, repo files hash to {actual_hash!r}). "
            f"Bump 'version' and update 'files_sha256' in tools/{tool['id']}/tool.json."
        )

    _check_git_version_bump(repo_root, tool, actual_hash)


def _check_git_version_bump(repo_root: Path, tool: dict[str, Any], actual_hash: str) -> None:
    """Fail if tool files differ from git merge-base origin/main while version stayed the same."""
    if not (repo_root / ".git").exists():
        return
    mb = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "HEAD", "origin/main"],
        capture_output=True,
        text=True,
    )
    if mb.returncode != 0:
        return
    base_sha = mb.stdout.strip()
    if not base_sha:
        return
    rel_manifest = f"tools/{tool['id']}/tool.json"
    show = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{base_sha}:{rel_manifest}"],
        capture_output=True,
        text=True,
    )
    if show.returncode != 0:
        return
    try:
        base_manifest = json.loads(show.stdout)
    except json.JSONDecodeError:
        return
    base_hash = str(base_manifest.get("files_sha256") or "").strip()
    base_ver = str(base_manifest.get("version") or "").strip()
    cur_ver = str(tool.get("version") or "").strip()
    if base_hash and base_ver == cur_ver and base_hash != actual_hash:
        raise RuntimeError(
            f"Tool '{tool['id']}' files changed since origin/main without bumping 'version' (still {cur_ver})."
        )


def _has_restorable_version(tool_share: Path, prev_rec: dict[str, Any] | None, target_ver: str) -> str | None:
    if not prev_rec:
        return None
    prev_ver = prev_rec.get("version")
    if prev_ver and prev_ver != target_ver:
        if prev_ver == "legacy-backup":
            lf = prev_rec.get("legacy_backup_file")
            if lf and Path(lf).is_file():
                return "legacy-backup"
        elif prev_rec.get("mode") == "copy" and (tool_share / str(prev_ver)).is_dir():
            return str(prev_ver)
    # Fall back to prior recorded previous_version if still valid
    older = prev_rec.get("previous_version")
    if older == "legacy-backup":
        lf = prev_rec.get("legacy_backup_file")
        if lf and Path(lf).is_file():
            return "legacy-backup"
    if older and older != target_ver and (tool_share / str(older)).is_dir():
        return str(older)
    return None


def _snapshot_path_state(path: Path) -> tuple[str, Any]:
    if path.is_symlink():
        return ("symlink", os.readlink(path))
    if path.is_file():
        return ("file", (path.read_bytes(), path.stat().st_mode & 0o777))
    return ("absent", None)


def _restore_path_state(path: Path, snap: tuple[str, Any]) -> None:
    kind, val = snap
    if kind == "symlink":
        atomic_symlink(val, path)
    elif kind == "file":
        data, mode = val
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
    else:
        if path.is_symlink() or path.is_file():
            path.unlink()


def _resolve_legacy_backup(
    tool: dict[str, Any],
    dest: Path,
    tool_share: Path,
    state: dict[str, Any],
    prev_rec: dict[str, Any] | None,
    version: str,
) -> tuple[str | None, str | None]:
    tid = tool["id"]
    launcher = dest / tid
    legacy_dst = tool_share / "legacy-backup" / tid
    previous_version = _has_restorable_version(tool_share, prev_rec, version)
    legacy_backup_file = prev_rec.get("legacy_backup_file") if prev_rec else None

    if prev_rec is not None:
        return previous_version, legacy_backup_file

    if detect_legacy_binary(tool, dest, state):
        # Never overwrite an existing legacy backup: a different original gets its own file.
        digest = sha256_file(launcher)
        if legacy_dst.is_file() and sha256_file(legacy_dst) != digest:
            legacy_dst = legacy_dst.with_name(f"{tid}.{digest[:12]}")
        if not legacy_dst.is_file():
            atomic_copy_file(launcher, legacy_dst)
    if legacy_dst.is_file():
        # Also covers a first upgrade that stopped after it replaced the launcher.
        return "legacy-backup", str(legacy_dst)
    return previous_version, legacy_backup_file


def install_tool_binary(
    repo_root: Path,
    tool: dict[str, Any],
    dest: Path,
    share_dir: Path,
    state: dict[str, Any],
    mode: str,
) -> dict[str, Any]:
    """Install one tool (copy with versioned staging + bytecode compile, or symlink)."""
    check_python_requirement(tool)
    tid = tool["id"]
    version = str(tool["version"])
    dest.mkdir(parents=True, exist_ok=True)
    launcher = dest / tid
    tool_share = share_dir / tid
    prev_rec = state["tools"].get(tid)

    if mode == "link":
        src_bin = (repo_root / tool["bin"]).resolve()
        if not os.access(src_bin, os.X_OK):
            os.chmod(src_bin, 0o755)
        # Validate source BEFORE replacing live launcher
        pre_chk = subprocess.run([str(src_bin), "--help"], capture_output=True, text=True)
        if pre_chk.returncode != 0:
            raise RuntimeError(f"Tool '{tid}' failed --help before linking: {pre_chk.stderr.strip()}")

        previous_version, legacy_backup_file = _resolve_legacy_backup(
            tool, dest, tool_share, state, prev_rec, version
        )

        launcher_snap = _snapshot_path_state(launcher)
        atomic_symlink(str(src_bin), launcher)
        res = subprocess.run([str(launcher), "--help"], capture_output=True, text=True)
        if res.returncode != 0:
            _restore_path_state(launcher, launcher_snap)
            raise RuntimeError(f"Installed symlink failed --help: {res.stderr.strip()}")

        repo_files = hash_tool_files(repo_root, tool)
        state["tools"][tid] = {
            "id": tid,
            "version": version,
            "mode": "link",
            "launcher": str(launcher),
            "target": str(src_bin),
            "files_sha256": compute_files_hash(repo_files),
            "previous_version": previous_version,
            "legacy_backup_file": legacy_backup_file,
            "entry_module": tool.get("entry_module"),
            "entry_func": tool.get("entry_func", "main"),
            "bin": tool["bin"],
            "installed_at": utc_now_iso(),
        }
        return {"id": tid, "version": version, "launcher": str(launcher), "mode": "link"}

    tool_share.mkdir(parents=True, exist_ok=True)
    staging = tool_share / f".staging-{version}-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    try:
        staging.mkdir(parents=True, exist_ok=False)
        for rel in tool["files"]:
            src = repo_root / rel
            dst = staging / rel
            if src.is_dir():
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                if rel == tool["bin"]:
                    os.chmod(dst, 0o755)

        # Compile Python bytecode inside staging BEFORE touching live target
        comp = subprocess.run(
            [sys.executable, "-m", "compileall", "-q", "-f", str(staging)],
            capture_output=True,
            text=True,
        )
        if comp.returncode != 0:
            raise RuntimeError(f"Bytecode compilation failed for {tid}: {(comp.stdout + comp.stderr).strip()}")

        # Verify staged tool executes --help cleanly before moving into place
        staged_launcher = staging / f".test-launcher-{uuid.uuid4().hex[:8]}"
        staged_launcher.write_text(generate_launcher_script(tool, staging), encoding="utf-8")
        os.chmod(staged_launcher, 0o755)
        try:
            chk = subprocess.run([str(staged_launcher), "--help"], capture_output=True, text=True)
            if chk.returncode != 0:
                raise RuntimeError(f"Staged tool '{tid}' failed --help: {chk.stderr.strip()}")
        finally:
            staged_launcher.unlink()

        # Back up unmanaged legacy single-file binary if upgrading for the first time
        previous_version, legacy_backup_file = _resolve_legacy_backup(
            tool, dest, tool_share, state, prev_rec, version
        )

        # Snapshot live state so any live_chk failure restores prior install cleanly
        current_link = tool_share / "current"
        launcher_snap = _snapshot_path_state(launcher)
        current_snap = _snapshot_path_state(current_link)

        ver_dir = tool_share / version
        old_same_ver: Path | None = None
        if ver_dir.exists():
            old_same_ver = tool_share / f".old-{version}-{uuid.uuid4().hex[:8]}"
            os.replace(ver_dir, old_same_ver)

        try:
            os.replace(staging, ver_dir)
            atomic_symlink(version, current_link)
            launcher_text = generate_launcher_script(tool, ver_dir)
            atomic_write_text(launcher, launcher_text, mode=0o755)

            live_chk = subprocess.run([str(launcher), "--help"], capture_output=True, text=True)
            if live_chk.returncode != 0:
                raise RuntimeError(f"Installed launcher '{launcher}' failed --help: {live_chk.stderr.strip()}")
        except Exception:
            _restore_path_state(launcher, launcher_snap)
            _restore_path_state(current_link, current_snap)
            if ver_dir.exists():
                shutil.rmtree(ver_dir, ignore_errors=True)
            if old_same_ver and old_same_ver.exists():
                os.replace(old_same_ver, ver_dir)
            raise

        if old_same_ver and old_same_ver.exists():
            shutil.rmtree(old_same_ver, ignore_errors=True)

        files_hashes = hash_directory(ver_dir)
        state["tools"][tid] = {
            "id": tid,
            "version": version,
            "mode": "copy",
            "launcher": str(launcher),
            "launcher_sha256": sha256_file(launcher),
            "version_dir": str(ver_dir),
            "files": files_hashes,
            "files_sha256": compute_files_hash(files_hashes),
            "previous_version": previous_version,
            "legacy_backup_file": legacy_backup_file,
            "entry_module": tool.get("entry_module"),
            "entry_func": tool.get("entry_func", "main"),
            "bin": tool["bin"],
            "installed_at": utc_now_iso(),
        }
        return {"id": tid, "version": version, "launcher": str(launcher), "mode": "copy", "version_dir": str(ver_dir)}
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def backup_instructions_file(share_dir: Path, agent_id: str, inst_file: Path) -> str | None:
    if not inst_file.is_file():
        return None
    safe_agent = re.sub(r"[^A-Za-z0-9._-]+", "_", agent_id).strip("_") or "agent"
    bdir = share_dir / "backups" / safe_agent
    bdir.mkdir(parents=True, exist_ok=True)
    bpath = bdir / f"{inst_file.name}.{utc_stamp()}.{uuid.uuid4().hex[:6]}.bak"
    shutil.copy2(inst_file, bpath)
    return str(bpath)


def render_marked_block(tool: dict[str, Any], newline: str = "\n") -> str:
    tid = tool["id"]
    body = tool.get("instructions") or f"Use `{tid}`: {tool['summary']}"
    lines = [
        f"<!-- agent-cli:begin {tid} -->",
        f"## agent-cli: {tid}",
        body,
        f"<!-- agent-cli:end {tid} -->",
    ]
    return newline.join(lines) + newline


def _read_text_preserve_newlines(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def upsert_marked_block(share_dir: Path, agent_id: str, inst_file: Path, tool: dict[str, Any]) -> dict[str, Any]:
    tid = tool["id"]
    existing = _read_text_preserve_newlines(inst_file) if inst_file.is_file() else ""
    nl = "\r\n" if "\r\n" in existing else "\n"
    block = render_marked_block(tool, newline=nl)
    pat = re.compile(
        rf"(?ms)^<!-- agent-cli:begin {re.escape(tid)} -->\r?\n.*?^<!-- agent-cli:end {re.escape(tid)} -->(?:\r?\n)?"
    )
    if pat.search(existing):
        updated = pat.sub(lambda _m: block, existing, count=1)
        if updated == existing:
            return {"file": str(inst_file), "action": "unchanged", "backup": None}
        action = "updated"
    else:
        prefix = existing
        if prefix and not prefix.endswith(("\n", "\r\n")):
            prefix += nl
        sep = nl if prefix.strip() else ""
        updated = prefix + sep + block
        action = "added"
    backup_path = backup_instructions_file(share_dir, agent_id, inst_file)
    atomic_write_text(inst_file, updated, follow_symlink=True)
    return {"file": str(inst_file), "action": action, "backup": backup_path}


def remove_marked_block(share_dir: Path, agent_id: str, inst_file: Path, tool_id: str) -> dict[str, Any]:
    if not inst_file.is_file():
        return {"file": str(inst_file), "action": "absent", "backup": None}
    existing = _read_text_preserve_newlines(inst_file)
    pat = re.compile(
        rf"(?ms)(?:\r?\n)?^<!-- agent-cli:begin {re.escape(tool_id)} -->\r?\n.*?^<!-- agent-cli:end {re.escape(tool_id)} -->(?:\r?\n)?"
    )
    m = pat.search(existing)
    if not m:
        return {"file": str(inst_file), "action": "absent", "backup": None}
    backup_path = backup_instructions_file(share_dir, agent_id, inst_file)
    before = existing[: m.start()]
    after = existing[m.end() :]
    if not before:
        updated = after.lstrip("\r\n")
    elif not after:
        nl = "\r\n" if "\r\n" in existing else "\n"
        updated = before.rstrip("\r\n") + nl if before.strip() else ""
    else:
        updated = before + after
    atomic_write_text(inst_file, updated, follow_symlink=True)
    return {"file": str(inst_file), "action": "removed", "backup": backup_path}


def copy_skill_safely(
    src_dir: Path,
    dest_dir: Path,
    skill_name: str,
    tool_id: str,
    agent_id: str,
    agent_state: dict[str, Any],
) -> dict[str, Any]:
    skills_rec = agent_state.setdefault("skills", {})
    rec = skills_rec.get(skill_name)

    if dest_dir.exists() or dest_dir.is_symlink():
        if dest_dir.is_symlink():
            status = "skipped_modified" if (rec and rec.get("tool") == tool_id) else "skipped_external"
            return {
                "skill": skill_name,
                "path": str(dest_dir),
                "status": status,
                "message": (
                    f"Skipped skill '{skill_name}' for {agent_id} ({dest_dir}): "
                    "target is a symlink and is not overwritten by agent-cli."
                ),
            }
        if rec is None or rec.get("tool") != tool_id:
            return {
                "skill": skill_name,
                "path": str(dest_dir),
                "status": "skipped_external",
                "message": (
                    f"Skipped skill '{skill_name}' for {agent_id} ({dest_dir}): "
                    "already exists and is not managed by agent-cli."
                ),
            }
        current_hashes = hash_directory(dest_dir)
        recorded_hashes = rec.get("files", {})
        if current_hashes != recorded_hashes:
            return {
                "skill": skill_name,
                "path": str(dest_dir),
                "status": "skipped_modified",
                "message": (
                    f"Skipped skill '{skill_name}' for {agent_id} ({dest_dir}): "
                    "modified locally since install."
                ),
            }

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = dest_dir.parent / f".{skill_name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    old_dir: Path | None = None
    try:
        shutil.copytree(src_dir, tmp_dir, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        if dest_dir.exists():
            old_dir = dest_dir.parent / f".{skill_name}.old.{uuid.uuid4().hex[:8]}"
            os.replace(dest_dir, old_dir)
        os.replace(tmp_dir, dest_dir)
        if old_dir and old_dir.exists():
            shutil.rmtree(old_dir, ignore_errors=True)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if old_dir and old_dir.exists() and not dest_dir.exists():
            os.replace(old_dir, dest_dir)
        raise

    new_hashes = hash_directory(dest_dir)
    skills_rec[skill_name] = {
        "tool": tool_id,
        "path": str(dest_dir),
        "files": new_hashes,
        "installed_at": utc_now_iso(),
    }
    return {
        "skill": skill_name,
        "path": str(dest_dir),
        "status": "installed",
        "message": f"Installed skill {skill_name} -> {dest_dir}",
    }


def _same_path(a: str | Path, b: str | Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def claim_skill_record(
    state: dict[str, Any], agent_id: str, skill_name: str, tool_id: str, dest_dir: Path
) -> str | None:
    """Make this agent's record match dest_dir. Return a message if an old copy was handled.

    - The agent's folder moved: remove the old copy if it is unchanged, or keep it if it was edited.
    - Another agent-cli record owns dest_dir: move that record here, so that updates continue.
    """
    skills_rec = state["agents"][agent_id].setdefault("skills", {})
    rec = skills_rec.get(skill_name)
    message = None
    if rec and rec.get("tool") == tool_id and not _same_path(rec["path"], dest_dir):
        del skills_rec[skill_name]
        old = Path(rec["path"])
        if old.is_dir() and not old.is_symlink() and hash_directory(old) == rec.get("files", {}):
            shutil.rmtree(old)
            message = f"Removed old copy of skill {skill_name} ({old})"
        elif old.exists() or old.is_symlink():
            message = f"Kept modified skill '{skill_name}' in the old folder ({old}); not deleted."
    if skill_name not in skills_rec:
        for other_id, other in list(state["agents"].items()):
            other_rec = other.get("skills", {}).get(skill_name)
            if other_id == agent_id or not other_rec or other_rec.get("tool") != tool_id:
                continue
            if _same_path(other_rec["path"], dest_dir):
                skills_rec[skill_name] = other["skills"].pop(skill_name)
                if not other.get("skills") and not other.get("blocks"):
                    del state["agents"][other_id]
                break
    return message


def wire_tool_for_agent(
    repo_root: Path,
    share_dir: Path,
    tool: dict[str, Any],
    agent: dict[str, Any],
    state: dict[str, Any],
) -> dict[str, Any]:
    aid = agent["id"]
    tid = tool["id"]
    agent_state = state["agents"].setdefault(
        aid,
        {
            "id": aid,
            "label": agent["label"],
            "skills_dir": agent["skills_dir"],
            "instructions_file": agent["instructions_file"],
            "skills": {},
            "blocks": [],
        },
    )
    agent_state["skills_dir"] = agent["skills_dir"]
    agent_state["instructions_file"] = agent["instructions_file"]

    skill_results: list[dict[str, Any]] = []
    skills_dir = Path(agent["skills_dir"])
    for sk in tool.get("skills", []):
        sk_name = sk["name"]
        sk_src = repo_root / sk["path"]
        moved = claim_skill_record(state, aid, sk_name, tid, skills_dir / sk_name)
        if moved:
            print(moved)
        res = copy_skill_safely(sk_src, skills_dir / sk_name, sk_name, tid, aid, agent_state)
        skill_results.append(res)

    inst_res = upsert_marked_block(share_dir, aid, Path(agent["instructions_file"]), tool)
    blocks = set(agent_state.get("blocks", []))
    blocks.add(tid)
    agent_state["blocks"] = sorted(blocks)

    return {"agent": aid, "skills": skill_results, "instructions": inst_res}


def copy_skills_to_dir(repo_root: Path, tool: dict[str, Any], skills_dir: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    sk_root = skills_dir.resolve()
    aid = f"skills-dir:{sk_root}"
    agent_state = state["agents"].setdefault(
        aid,
        {
            "id": aid,
            "label": f"Skills folder ({sk_root})",
            "skills_dir": str(sk_root),
            "instructions_file": None,
            "skills": {},
            "blocks": [],
        },
    )
    results: list[dict[str, Any]] = []
    for sk in tool.get("skills", []):
        sk_name = sk["name"]
        sk_src = repo_root / sk["path"]
        claim_skill_record(state, aid, sk_name, tool["id"], sk_root / sk_name)
        results.append(copy_skill_safely(sk_src, sk_root / sk_name, sk_name, tool["id"], aid, agent_state))
    return results


def run_tool_check(tool: dict[str, Any], launcher: Path) -> dict[str, Any]:
    tid = tool["id"]
    cmd = [str(launcher), *tool.get("check_command", ["--help"])]
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return {
            "tool": tid,
            "status": "timeout",
            "exit_code": None,
            "summary": "check timed out after 15s",
            "next_step": tool.get("token_missing_hint"),
        }
    combined = SECRET_REDACT_RE.sub("<redacted>", (res.stdout + "\n" + res.stderr).strip())
    first_line = next((ln.strip() for ln in combined.splitlines() if ln.strip()), "")
    if res.returncode == 0:
        return {"tool": tid, "status": "ok", "exit_code": 0, "summary": first_line or "OK", "next_step": None}

    lower = combined.lower()
    is_missing_token = any(k in lower for k in ("token", "credential", "keychain", "not set", "missing", "auth"))
    hint = tool.get("token_missing_hint") or (tool.get("setup_steps") or [None])[0]
    return {
        "tool": tid,
        "status": "missing_token" if is_missing_token else "failed",
        "exit_code": res.returncode,
        "summary": first_line or f"exit code {res.returncode}",
        "next_step": hint if is_missing_token else None,
        "setup_steps": tool.get("setup_steps", []) if is_missing_token else [],
    }


def skills_need_update(repo_root: Path, tool: dict[str, Any], state: dict[str, Any]) -> bool:
    """True if a managed skill copy that the user did not edit differs from the repo."""
    for sk in tool.get("skills", []):
        repo_hashes = hash_directory(repo_root / sk["path"])
        for arec in state["agents"].values():
            rec = arec.get("skills", {}).get(sk["name"])
            if not rec or rec.get("tool") != tool["id"] or rec.get("files", {}) == repo_hashes:
                continue
            if hash_directory(Path(rec["path"])) == rec.get("files", {}):
                return True
    return False


def build_plan(repo_root: Path, dest: Path, share_dir: Path) -> dict[str, Any]:
    tools = load_tools(repo_root)
    detected_agents, _known, custom_spec = discover_agents(repo_root)
    state = load_installed_state(share_dir)

    tools_out: list[dict[str, Any]] = []
    q1_options: list[dict[str, Any]] = []
    for t in tools:
        tid = t["id"]
        rec = state["tools"].get(tid)
        legacy = detect_legacy_binary(t, dest, state) or _has_interrupted_legacy_backup(t, share_dir, state)
        installed = rec is not None or legacy
        inst_ver = rec.get("version") if rec else ("legacy" if legacy else None)
        repo_files = hash_tool_files(repo_root, t)
        files_differ = False
        if rec is not None:
            if rec.get("mode") == "copy":
                vdir_raw = rec.get("version_dir")
                vdir = Path(vdir_raw) if vdir_raw else None
                if vdir and vdir.is_dir():
                    files_differ = hash_directory(vdir) != repo_files
                else:
                    files_differ = True
            elif rec.get("mode") == "link":
                files_differ = Path(rec.get("target", "")) != (repo_root / t["bin"]).resolve()
            else:
                files_differ = True
        elif legacy:
            files_differ = True
        files_differ = files_differ or skills_need_update(repo_root, t, state)
        update_avail = installed and (inst_ver != t["version"] or files_differ)
        tools_out.append(
            {
                "id": tid,
                "summary": t["summary"],
                "version": t["version"],
                "skills": [s["name"] for s in t.get("skills", [])],
                "docs": t.get("docs", []),
                "required_python": t["required_python"],
                "installed": installed,
                "installed_version": inst_ver,
                "legacy_detected": legacy,
                "files_differ": files_differ,
                "update_available": update_avail,
                "setup_steps": t.get("setup_steps", []),
                "check_command": t.get("check_command", []),
            }
        )
        if installed:
            marker = f" (installed: {inst_ver}, update available)" if update_avail else f" (installed: {inst_ver})"
        else:
            marker = ""
        q1_options.append(
            {
                "id": tid,
                "label": f"{tid} — {t['summary']}{marker}",
                "installed": installed,
                "selected_by_default": False,
            }
        )

    if len(tools) == 1:
        t0 = tools_out[0]
        if t0["installed"]:
            marker = (
                f" (installed: {t0['installed_version']}, update available)"
                if t0["update_available"]
                else f" (installed: {t0['installed_version']})"
            )
        else:
            marker = ""
        q1_single_options = [
            {"id": t0["id"], "label": f"Install {t0['id']}{marker}", "installed": t0["installed"], "selected_by_default": False},
            {"id": "skip", "label": "Skip", "installed": False, "selected_by_default": False},
        ]
    else:
        q1_single_options = q1_options

    agents_out: list[dict[str, Any]] = []
    q2_options: list[dict[str, Any]] = []
    for a in detected_agents:
        aid = a["id"]
        arec = state["agents"].get(aid, {})
        wired_tools = sorted(set(arec.get("blocks", [])))
        agents_out.append(
            {
                "id": aid,
                "label": a["label"],
                "skills_dir": a["skills_dir"],
                "instructions_file": a["instructions_file"],
                "detected": True,
                "wired_tools": wired_tools,
            }
        )
        w_mark = f" (wired: {', '.join(wired_tools)})" if wired_tools else ""
        q2_options.append(
            {
                "id": aid,
                "label": f"{a['label']} ({aid}){w_mark}",
                "wired_tools": wired_tools,
                "selected_by_default": False,
            }
        )

    q2_options.append(
        {
            "id": f"{custom_spec.get('prefix', 'custom:')}<path>",
            "label": "Custom folder (pass custom:/path/to/dir)",
            "wired_tools": [],
            "selected_by_default": False,
        }
    )
    q2_options.append(
        {
            "id": "none",
            "label": "None (install CLI only, wire no agent)",
            "wired_tools": [],
            "selected_by_default": False,
        }
    )

    return {
        "dest": str(dest),
        "share_dir": str(share_dir),
        "tools": tools_out,
        "agents": agents_out,
        "installed": {
            "tools": {
                tid: {
                    "version": r.get("version"),
                    "mode": r.get("mode"),
                    "launcher": r.get("launcher"),
                    "previous_version": r.get("previous_version"),
                }
                for tid, r in state["tools"].items()
            },
            "agents": {
                aid: {
                    "blocks": r.get("blocks", []),
                    "skills": sorted(r.get("skills", {}).keys()),
                }
                for aid, r in state["agents"].items()
            },
        },
        "questions": [
            {
                "id": "tools",
                "question": "Which tools do you want to install?",
                "multi_select": len(tools) > 1,
                "options": q1_single_options,
            },
            {
                "id": "agents",
                "question": "Which agents should use them?",
                "multi_select": True,
                "options": q2_options,
            },
        ],
        "next_command_template": "./install.sh --tools <tool_ids> --agents <agent_ids>",
    }


def cmd_status(repo_root: Path, dest: Path, share_dir: Path, as_json: bool) -> int:
    state = load_installed_state(share_dir)
    tools = load_tools(repo_root)
    detected_agents, _known, _custom = discover_agents(repo_root)
    tools_status: dict[str, Any] = {}
    for tid, rec in sorted(state["tools"].items()):
        launcher = Path(rec.get("launcher", str(dest / tid)))
        tools_status[tid] = {
            "version": rec.get("version"),
            "mode": rec.get("mode"),
            "launcher": str(launcher),
            "launcher_exists": launcher.exists() or launcher.is_symlink(),
            "previous_version": rec.get("previous_version"),
        }
    for t in tools:
        tid = t["id"]
        if tid not in tools_status and detect_legacy_binary(t, dest, state):
            tools_status[tid] = {
                "version": "legacy",
                "mode": "legacy",
                "launcher": str(dest / tid),
                "launcher_exists": True,
                "previous_version": None,
            }

    agents_status: dict[str, Any] = {}
    for aid, arec in sorted(state["agents"].items()):
        sk_stat: dict[str, str] = {}
        for sk_name, srec in sorted(arec.get("skills", {}).items()):
            sk_path = Path(srec["path"])
            if sk_path.is_symlink():
                sk_stat[sk_name] = "modified"
            elif not sk_path.exists():
                sk_stat[sk_name] = "missing"
            elif hash_directory(sk_path) == srec.get("files", {}):
                sk_stat[sk_name] = "ok"
            else:
                sk_stat[sk_name] = "modified"
        agents_status[aid] = {
            "blocks": arec.get("blocks", []),
            "skills": sk_stat,
            "instructions_file": arec.get("instructions_file"),
        }

    payload = {
        "dest": str(dest),
        "share_dir": str(share_dir),
        "tools": tools_status,
        "agents": agents_status,
        "detected_agents": [a["id"] for a in detected_agents],
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    if not tools_status:
        print("No tools installed.")
    else:
        print("Installed tools:")
        for tid, info in tools_status.items():
            prev = f" (rollback: {info['previous_version']})" if info.get("previous_version") else ""
            print(f"  - {tid} {info['version']} [{info['mode']}] -> {info['launcher']}{prev}")
    if agents_status:
        print("Wired agents:")
        for aid, info in agents_status.items():
            sk_desc = ", ".join(f"{k}:{v}" for k, v in info["skills"].items()) or "none"
            print(f"  - {aid}: blocks={','.join(info['blocks']) or 'none'} skills={sk_desc}")
    print("Detected agents:", ", ".join(payload["detected_agents"]) or "none")
    return 0


def cmd_rollback(tool_id: str, dest: Path, share_dir: Path) -> int:
    state = load_installed_state(share_dir)
    rec = state["tools"].get(tool_id)
    if not rec:
        print(f"Error: tool '{tool_id}' is not installed.", file=sys.stderr)
        return 1
    prev = rec.get("previous_version")
    if not prev:
        print(f"Error: no previous version recorded for '{tool_id}'.", file=sys.stderr)
        return 1

    launcher = Path(rec.get("launcher", str(dest / tool_id)))
    tool_share = share_dir / tool_id
    cur_ver = rec.get("version")
    next_prev = cur_ver if (rec.get("mode") == "copy" and cur_ver and (tool_share / str(cur_ver)).is_dir()) else None

    if prev == "legacy-backup":
        legacy_file = Path(rec.get("legacy_backup_file", ""))
        if not legacy_file.is_file():
            print(f"Error: legacy backup file missing: {legacy_file}", file=sys.stderr)
            return 1
        atomic_copy_file(legacy_file, launcher)
        rec["version"] = "legacy-backup"
        rec["mode"] = "legacy"
        rec["previous_version"] = next_prev
        rec["launcher_sha256"] = sha256_file(launcher)
        rec["rolled_back_at"] = utc_now_iso()
        save_installed_state(share_dir, state)
        print(f"Rolled back {tool_id} -> legacy-backup ({launcher})")
        return 0

    prev_dir = tool_share / prev
    if not prev_dir.is_dir():
        print(f"Error: previous version directory missing: {prev_dir}", file=sys.stderr)
        return 1

    pseudo_tool = {
        "id": tool_id,
        "version": prev,
        "entry_module": rec.get("entry_module"),
        "entry_func": rec.get("entry_func", "main"),
        "bin": rec.get("bin", f"bin/{tool_id}"),
    }
    atomic_symlink(prev, tool_share / "current")
    atomic_write_text(launcher, generate_launcher_script(pseudo_tool, prev_dir), mode=0o755)
    rec["version"] = prev
    rec["mode"] = "copy"
    rec["previous_version"] = next_prev
    rec["version_dir"] = str(prev_dir)
    rec["launcher_sha256"] = sha256_file(launcher)
    rec["rolled_back_at"] = utc_now_iso()
    save_installed_state(share_dir, state)
    print(f"Rolled back {tool_id} -> {prev} ({launcher})")
    return 0


def cmd_remove(tool_id: str, dest: Path, share_dir: Path) -> int:
    state = load_installed_state(share_dir)
    rec = state["tools"].get(tool_id)
    if not rec:
        print(f"Error: tool '{tool_id}' is not installed.", file=sys.stderr)
        return 1

    launcher = Path(rec.get("launcher", str(dest / tool_id)))
    if launcher.is_symlink() or launcher.is_file():
        launcher.unlink()
        print(f"Removed launcher {launcher}")

    for aid in list(state["agents"].keys()):
        arec = state["agents"][aid]
        inst_file = arec.get("instructions_file")
        if inst_file:
            blk_res = remove_marked_block(share_dir, aid, Path(inst_file), tool_id)
            if blk_res["action"] == "removed":
                print(f"Removed {tool_id} block from {inst_file}")
        arec["blocks"] = [b for b in arec.get("blocks", []) if b != tool_id]

        skills_map = arec.get("skills", {})
        for sk_name in list(skills_map.keys()):
            srec = skills_map[sk_name]
            if srec.get("tool") != tool_id:
                continue
            sk_path = Path(srec["path"])
            if sk_path.is_symlink():
                print(f"Kept symlinked skill '{sk_name}' for {aid} ({sk_path}); not deleted.")
                del skills_map[sk_name]
                continue
            if not sk_path.exists():
                del skills_map[sk_name]
                continue
            if hash_directory(sk_path) != srec.get("files", {}):
                print(f"Kept modified skill '{sk_name}' for {aid} ({sk_path}); not deleted.")
                del skills_map[sk_name]
                continue
            shutil.rmtree(sk_path)
            del skills_map[sk_name]
            print(f"Removed skill {sk_name} from {aid} ({sk_path})")

        if not arec.get("blocks") and not arec.get("skills"):
            del state["agents"][aid]

    tool_share = share_dir / tool_id
    if tool_share.is_dir():
        shutil.rmtree(tool_share)
    del state["tools"][tool_id]
    save_installed_state(share_dir, state)
    print(f"Removed {tool_id}")
    return 0


def execute_install(
    repo_root: Path,
    tool_ids: list[str],
    agent_ids: list[str],
    dest: Path,
    share_dir: Path,
    mode: str,
    run_checks: bool = True,
    skills_dir: str | None = None,
) -> int:
    tools = load_tools(repo_root)
    by_id = {t["id"]: t for t in tools}
    for tid in tool_ids:
        if tid not in by_id:
            print(f"Error: unknown tool '{tid}'. Available: {', '.join(sorted(by_id))}", file=sys.stderr)
            return 2

    _detected, known_agents, custom_spec = discover_agents(repo_root)
    resolved_agents: list[dict[str, Any]] = []
    for aid in agent_ids:
        if aid.lower() == "none" or not aid:
            continue
        try:
            resolved_agents.append(resolve_agent_target(aid, known_agents, custom_spec, repo_root))
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    state = load_installed_state(share_dir)

    for tid in tool_ids:
        tool = by_id[tid]
        try:
            info = install_tool_binary(repo_root, tool, dest, share_dir, state, mode)
        except Exception as exc:
            print(f"Error installing {tid}: {exc}", file=sys.stderr)
            return 1
        save_installed_state(share_dir, state)
        print(f"Installed {tid} -> {info['launcher']} ({info['mode']}, {info['version']})")

        for agent in resolved_agents:
            wres = wire_tool_for_agent(repo_root, share_dir, tool, agent, state)
            save_installed_state(share_dir, state)
            for sres in wres["skills"]:
                print(sres["message"])
            ires = wres["instructions"]
            print(f"Wired {tid} instructions ({ires['action']}) -> {ires['file']}")

        if skills_dir:
            for sres in copy_skills_to_dir(repo_root, tool, expand_home(skills_dir), state):
                save_installed_state(share_dir, state)
                print(sres["message"])

        if run_checks:
            cres = run_tool_check(tool, Path(info["launcher"]))
            if cres["status"] == "ok":
                print(f"Check {tid}: OK ({cres['summary']})")
            elif cres["status"] == "missing_token":
                print(f"Check {tid}: token missing ({cres['summary']}).")
                next_step = cres.get("next_step")
                if next_step:
                    print(f"Run in your own terminal: {next_step}")
                for step in cres.get("setup_steps", []):
                    if not (next_step and next_step in step):
                        print(f"  Setup: {step}")
            else:
                print(f"Check {tid}: {cres['status']} ({cres['summary']})")

    return 0


def cmd_update(
    repo_root: Path,
    tool_ids_filter: list[str] | None,
    dest: Path,
    share_dir: Path,
    mode_override: str | None,
) -> int:
    tools = load_tools(repo_root)
    by_id = {t["id"]: t for t in tools}
    state = load_installed_state(share_dir)

    installed_ids = set(state["tools"].keys())
    for t in tools:
        if detect_legacy_binary(t, dest, state) or _has_interrupted_legacy_backup(t, share_dir, state):
            installed_ids.add(t["id"])

    if tool_ids_filter:
        for tid in tool_ids_filter:
            if tid not in by_id:
                print(f"Error: unknown tool '{tid}'. Available: {', '.join(sorted(by_id))}", file=sys.stderr)
                return 2
            if tid not in installed_ids:
                print(f"Error: tool '{tid}' is not installed. Use --tools {tid} to install it.", file=sys.stderr)
                return 1
        targets = list(dict.fromkeys(tool_ids_filter))
    else:
        targets = sorted(tid for tid in installed_ids if tid in by_id)

    if not targets:
        print("No installed tools to update.")
        return 1

    for tid in targets:
        prev_mode = state["tools"].get(tid, {}).get("mode", "copy")
        eff_mode = mode_override or (prev_mode if prev_mode in ("copy", "link") else "copy")
        wired_agents = [
            aid for aid, arec in sorted(state["agents"].items())
            if tid in arec.get("blocks", []) and arec.get("instructions_file") is not None
        ]
        rc = execute_install(repo_root, [tid], wired_agents, dest, share_dir, eff_mode, run_checks=True)
        if rc != 0:
            return rc
    return 0


def run_interactive_menu(repo_root: Path, dest: Path, share_dir: Path, mode: str) -> int:
    plan = build_plan(repo_root, dest, share_dir)
    q1 = plan["questions"][0]
    q2 = plan["questions"][1]

    print(q1["question"])
    for idx, opt in enumerate(q1["options"], 1):
        print(f"  {idx}. {opt['label']}")
    try:
        raw1 = input("Select number(s) separated by comma (blank to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled. Nothing installed.")
        return 0
    if not raw1:
        print("Cancelled. Nothing installed.")
        return 0
    selected_tools: list[str] = []
    for tok in raw1.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if not tok.isdigit() or not (1 <= int(tok) <= len(q1["options"])):
            print(f"Invalid choice: {tok}", file=sys.stderr)
            return 2
        oid = q1["options"][int(tok) - 1]["id"]
        if oid == "skip":
            print("Skipped. Nothing installed.")
            return 0
        if oid not in selected_tools:
            selected_tools.append(oid)
    if not selected_tools:
        print("Cancelled. Nothing installed.")
        return 0

    print("\n" + q2["question"])
    for idx, opt in enumerate(q2["options"], 1):
        print(f"  {idx}. {opt['label']}")
    try:
        raw2 = input("Select number(s) separated by comma (blank to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled. Nothing installed.")
        return 0
    if not raw2:
        print("Cancelled. Nothing installed.")
        return 0
    tokens2 = [tok.strip() for tok in raw2.split(",") if tok.strip()]
    if not tokens2:
        print("Cancelled. Nothing installed.")
        return 0
    selected_agents: list[str] = []
    for tok in tokens2:
        if not tok.isdigit() or not (1 <= int(tok) <= len(q2["options"])):
            print(f"Invalid choice: {tok}", file=sys.stderr)
            return 2
        oid = q2["options"][int(tok) - 1]["id"]
        if oid == "none":
            selected_agents = []
            break
        if oid.startswith("custom:"):
            try:
                cpath = input("Enter custom agent folder path: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nCancelled. Nothing installed.")
                return 0
            if not cpath:
                print("Cancelled. Nothing installed.")
                return 0
            oid = f"custom:{cpath}"
        if oid not in selected_agents:
            selected_agents.append(oid)

    return execute_install(repo_root, selected_tools, selected_agents, dest, share_dir, mode, run_checks=True)


def run_legacy_install(
    repo_root: Path,
    dest: Path,
    share_dir: Path,
    mode: str,
    skills_dir: str | None,
) -> int:
    tools = load_tools(repo_root)
    if not tools:
        print("No tools found.", file=sys.stderr)
        return 1
    state = load_installed_state(share_dir)
    for tool in tools:
        info = install_tool_binary(repo_root, tool, dest, share_dir, state, mode)
        save_installed_state(share_dir, state)
        print(f"Installed {tool['id']} -> {info['launcher']} ({info['mode']})")

    if skills_dir:
        sk_root = expand_home(skills_dir)
        for tool in tools:
            for sres in copy_skills_to_dir(repo_root, tool, sk_root, state):
                save_installed_state(share_dir, state)
                print(sres["message"])
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="./install.sh",
        description="Manifest-driven installer for agent-cli tools and agent wiring.",
    )
    p.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]), help=argparse.SUPPRESS)
    p.add_argument("--plan", action="store_true", help="Print available tools, detected agents, and install questions")
    p.add_argument("--json", action="store_true", help="Output JSON (for --plan or --status)")
    p.add_argument("--tools", help="Comma-separated tool IDs to install (non-interactive)")
    p.add_argument("--agents", help="Comma-separated agent IDs to wire (or 'none')")
    p.add_argument("--status", action="store_true", help="Show installed tools, versions, and wired agents")
    p.add_argument("--update", action="store_true", help="Update already-installed tools")
    p.add_argument("--rollback", metavar="TOOL", help="Roll back TOOL to its previous version")
    p.add_argument("--remove", metavar="TOOL", help="Remove TOOL, its managed skills, and its instruction blocks")
    p.add_argument("--check", action="store_true", help="Validate tool manifests, syntax, and --help without installing")
    p.add_argument("--dest", help="Install destination for CLIs (default: ~/.local/bin)")
    p.add_argument("--skills-dir", help="Also copy bundled skills safely into DIR (hash-protected)")
    p.add_argument("--copy", dest="mode", action="store_const", const="copy", help="Versioned atomic install (default)")
    p.add_argument("--link", dest="mode", action="store_const", const="link", help="Symlink ~/.local/bin/<tool> -> repo")
    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    user_args: list[str] = []
    i = 0
    while i < len(raw_argv):
        if raw_argv[i] == "--repo-root":
            i += 2
            continue
        if raw_argv[i].startswith("--repo-root="):
            i += 1
            continue
        user_args.append(raw_argv[i])
        i += 1

    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)
    repo_root = Path(args.repo_root).resolve()
    dest_was_explicit = args.dest is not None
    dest = (expand_home(args.dest) if args.dest else (Path.home() / ".local" / "bin")).resolve()
    share_dir = resolve_share_dir(dest, dest_was_explicit)
    mode = args.mode or "copy"

    if args.check:
        tools = load_tools(repo_root)
        if not tools:
            print(f"No tools found in {repo_root / 'tools'}", file=sys.stderr)
            return 1
        try:
            for t in tools:
                validate_tool_source(repo_root, t)
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        check_python_syntax_in_memory(Path(__file__).resolve())
        print(f"OK: validated {len(tools)} tool(s) in {repo_root / 'tools'}")
        return 0

    if args.plan:
        plan = build_plan(repo_root, dest, share_dir)
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print("Available tools:")
            for t in plan["tools"]:
                if t["installed"]:
                    mark = (
                        f" [installed: {t['installed_version']}, update available]"
                        if t["update_available"]
                        else f" [installed: {t['installed_version']}]"
                    )
                else:
                    mark = ""
                print(f"  - {t['id']} ({t['version']}){mark}: {t['summary']}")
            print("Detected agents:")
            for a in plan["agents"]:
                print(f"  - {a['id']} ({a['label']})")
            print(f"Next: {plan['next_command_template']}")
        return 0

    if args.status:
        return cmd_status(repo_root, dest, share_dir, args.json)

    if args.rollback:
        return cmd_rollback(args.rollback, dest, share_dir)

    if args.remove:
        return cmd_remove(args.remove, dest, share_dir)

    if args.update:
        flt = [x.strip() for x in args.tools.split(",") if x.strip()] if args.tools else None
        return cmd_update(repo_root, flt, dest, share_dir, args.mode)

    if args.tools is not None:
        tool_ids = [x.strip() for x in args.tools.split(",") if x.strip()]
        if not tool_ids:
            print("Error: --tools requires at least one tool id.", file=sys.stderr)
            return 2
        agent_ids = [x.strip() for x in (args.agents or "").split(",") if x.strip()]
        return execute_install(
            repo_root,
            tool_ids,
            agent_ids,
            dest,
            share_dir,
            mode,
            run_checks=True,
            skills_dir=args.skills_dir,
        )

    if dest_was_explicit or args.skills_dir is not None or args.mode is not None:
        return run_legacy_install(repo_root, dest, share_dir, mode, args.skills_dir)

    if not user_args:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_interactive_menu(repo_root, dest, share_dir, mode)
        state = load_installed_state(share_dir)
        tools = load_tools(repo_root)
        has_installed = bool(state["tools"]) or any(
            detect_legacy_binary(t, dest, state) or _has_interrupted_legacy_backup(t, share_dir, state) for t in tools
        )
        if has_installed:
            return cmd_update(repo_root, None, dest, share_dir, args.mode)
        plan = build_plan(repo_root, dest, share_dir)
        print("Non-interactive run with no tools installed yet. Nothing was installed.")
        print("Available tools:")
        for t in plan["tools"]:
            print(f"  - {t['id']} ({t['version']}): {t['summary']}")
        print("Detected agents:")
        for a in plan["agents"]:
            print(f"  - {a['id']} ({a['label']})")
        print("Run: ./install.sh --tools <tool_ids> --agents <agent_ids>")
        return 10

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
