"""Profile directories and the memory they share with the hub (~/.claude).

Directories are shared by symlink: profile/<dir> -> ~/.claude/<dir>. That covers conversation
transcripts and auto-memory (projects/), so a conversation started on one account can be
resumed on another, plus skills, agents, commands, plugins, todos, plans and file history.

Single files are synced instead of symlinked, because Claude Code refuses to write settings
through a symlink. Sync is three-way: cas keeps the last synced version as a base, so it knows
which side changed. For JSON files a key-level merge resolves edits made on both sides; for text,
and for the same JSON key, the newer file wins and the other is backed up. Deleting a file in the
hub deletes it in every profile, with a backup; hub.py makes sure that a wiped hub doesn't.

Per account (never shared): .claude.json (login, caches, project trust), credentials,
sessions/daemon/jobs (background agents), shell snapshots, history.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import (
    Profile,
    Unreadable,
    cas_home,
    copy_atomic,
    hub_dir,
    hub_json,
    new_backup,
    read_json,
    read_json_strict,
    write_json_atomic,
    write_text_atomic,
)
from .hub import forget_if_wiped

SHARED_DIRS = [
    "projects",       # transcripts (resume across accounts) + per-project auto-memory
    "agents",
    "commands",
    "skills",
    "rules",          # since 2.1.347 a session with CLAUDE_CONFIG_DIR doesn't read ~/.claude/rules
    "skill",
    "plugins",
    "output-styles",
    "hooks",
    "file-history",   # checkpoints, so /rewind works after resuming elsewhere
    "todos",
    "plans",
    "agent-memory",
]
ESSENTIAL_DIRS = {"projects", "agents", "commands", "skills"}  # created in the hub if missing
SYNCED_FILES = ["settings.json", "CLAUDE.md", "keybindings.json"]
JSON_FILES = {"settings.json", "keybindings.json"}

# Copied once from ~/.claude.json into a new profile so it skips onboarding.
SEED_KEYS = ["theme", "installMethod", "autoUpdates", "lastOnboardingVersion", "editorMode"]


def _sha(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _base_path(profile: Profile, name: str) -> Path:
    return cas_home() / "sync-base" / profile.name / name


def _backup(path: Path, name: str) -> Path:
    dst = new_backup(name)
    shutil.copy2(path, dst)
    return dst


# --------------------------------------------------------------------------- links

def _merge_dir_into(src: Path, dst: Path, conflicts: Path, actions: List[str]) -> None:
    """Move src's contents into dst without overwriting anything in dst."""
    for child in list(src.iterdir()):
        target = dst / child.name
        if not target.exists() and not target.is_symlink():
            shutil.move(str(child), str(target))
        elif child.is_dir() and not child.is_symlink() and target.is_dir():
            _merge_dir_into(child, target, conflicts / child.name, actions)
        else:
            conflicts.mkdir(parents=True, exist_ok=True)
            shutil.move(str(child), str(conflicts / child.name))
            actions.append(f"kept hub copy of {target}; profile copy moved to {conflicts / child.name}")
    try:
        src.rmdir()
    except OSError:
        pass


def ensure_links(profile: Profile) -> List[str]:
    """Make every shared directory of `profile` a symlink into the hub. Returns what changed."""
    if profile.is_hub:
        return []
    actions: List[str] = []
    hub = hub_dir()
    profile.dir.mkdir(parents=True, exist_ok=True)
    for item in SHARED_DIRS:
        src, dst = hub / item, profile.dir / item
        if dst.is_symlink():
            if os.path.realpath(dst) == os.path.realpath(src) and src.is_dir():
                continue
            dst.unlink()
            actions.append(f"relinked {item}")
        elif dst.is_dir():
            if not src.exists():
                shutil.move(str(dst), str(src))
                actions.append(f"moved {item}/ into the hub")
            else:
                _merge_dir_into(dst, src, profile.dir / ".cas-conflicts" / item, actions)
                if dst.exists():
                    shutil.rmtree(dst)  # only empty dirs can remain after the merge
                actions.append(f"merged {item}/ into the hub")
        elif dst.exists():
            conflicts = profile.dir / ".cas-conflicts"
            conflicts.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(conflicts / item))
            actions.append(f"moved stray file {item} to {conflicts}")
        if not src.exists():
            if item not in ESSENTIAL_DIRS:
                continue
            src.mkdir(parents=True, exist_ok=True)
        os.symlink(str(src), str(dst))
    return actions


# --------------------------------------------------------------------------- file sync

def _merge_json(base: Any, hub: Dict[str, Any], prof: Dict[str, Any], hub_newer: bool,
                clashes: List[str], path: str = "") -> Dict[str, Any]:
    """Three-way merge of JSON objects, key by key. An edit beats a deletion; of two edits the newer
    file's wins, and the key goes in `clashes`."""
    base = base if isinstance(base, dict) else {}
    out: Dict[str, Any] = {}
    for k in list(hub) + [k for k in prof if k not in hub]:
        b, h, p = base.get(k, _MISSING), hub.get(k, _MISSING), prof.get(k, _MISSING)
        if h == p or p == b:
            v = h
        elif h == b or h is _MISSING:
            v = p
        elif p is _MISSING:
            v = h
        elif isinstance(h, dict) and isinstance(p, dict):
            v = _merge_json(b, h, p, hub_newer, clashes, f"{path}{k}.")
        else:
            v = h if hub_newer else p
            clashes.append(path + k)
        if v is not _MISSING:
            out[k] = v
    return out


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


_MISSING = _Missing()


def sync_file(profile: Profile, name: str) -> Optional[str]:
    """Bring `name` in sync between hub and profile. Returns a description if anything changed.

    The base is always written last: interrupted halfway, a sync is simply done again. A file missing
    in the profile is restored: only deleting it in the hub deletes it everywhere.
    """
    hub_f, prof_f, base_f = hub_dir() / name, profile.dir / name, _base_path(profile, name)
    if hub_f.is_symlink() and not hub_f.exists():
        return f"{name}: {hub_f} points to a missing file; not synced"
    hub_f = Path(os.path.realpath(hub_f))  # through a link (dotfiles), never replacing it
    if prof_f.is_symlink():  # older layouts symlinked files; Claude Code can't write through them
        prof_f.unlink()
    h, p, b = _sha(hub_f), _sha(prof_f), _sha(base_f)

    def remember(src: Path) -> None:
        copy_atomic(src, base_f)

    if h is None and p is None:
        if b:
            base_f.unlink()  # or the same file, made again later, would look deleted in the hub
        return None
    if h == p:
        if b != h:
            remember(hub_f)
        return None
    if p is None:
        copy_atomic(hub_f, prof_f)
        remember(hub_f)
        return f"{name}: hub -> {profile.name}"
    if h is None and p == b:
        saved = _backup(prof_f, f"{name}.{profile.name}")
        prof_f.unlink()
        base_f.unlink()
        return f"{name}: deleted from {profile.name} too, as in {hub_dir()} (backup in {saved})"
    if h is None:  # new in the profile, or edited there since: an edit beats a deletion
        copy_atomic(prof_f, hub_f)
        remember(prof_f)
        return f"{name}: {profile.name} -> hub"
    if b == h:  # only the profile changed
        copy_atomic(prof_f, hub_f)
        remember(prof_f)
        return f"{name}: {profile.name} -> hub"
    if b == p:  # only the hub changed
        copy_atomic(hub_f, prof_f)
        remember(hub_f)
        return f"{name}: hub -> {profile.name}"

    # Both changed (or no base yet).
    h_time, p_time = hub_f.stat().st_mtime, prof_f.stat().st_mtime
    loser = prof_f if h_time >= p_time else hub_f
    backup_name = f"{name}.{profile.name if loser == prof_f else 'hub'}"
    if name in JSON_FILES:
        try:
            hub_d, prof_d = read_json_strict(hub_f), read_json_strict(prof_f)
        except Unreadable:
            hub_d = prof_d = None
        if isinstance(hub_d, dict) and isinstance(prof_d, dict):
            clashes: List[str] = []
            merged = _merge_json(read_json(base_f), hub_d, prof_d, h_time >= p_time, clashes)
            done = f"{name}: merged edits from hub and {profile.name}"
            if clashes:
                done += (f"; both changed {', '.join(clashes)}: kept the newer, backup of the other in "
                         f"{_backup(loser, backup_name)}")
            write_text_atomic(hub_f, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
            os.utime(hub_f, (max(h_time, p_time),) * 2)  # as old as its last edit, for the next account's turn
            copy_atomic(hub_f, prof_f)
            remember(hub_f)
            return done
    winner = hub_f if loser == prof_f else prof_f
    saved = _backup(loser, backup_name)
    copy_atomic(winner, loser)
    remember(winner)
    return f"{name}: both sides changed; kept the newer one, backup of the other in {saved}"


def sync_files(profile: Profile) -> List[str]:
    if profile.is_hub:
        return []
    out = []
    for name in SYNCED_FILES:
        r = sync_file(profile, name)
        if r:
            out.append(r)
    return out


def sync_all(profiles: List[Profile]) -> List[str]:
    """Sync the files of these accounts through the hub. The first pass collects what each of them
    changed; the second gives it to those whose turn came before."""
    try:
        actions = forget_if_wiped()
    except OSError as e:
        return [f"files not synced: {e}"]
    for _ in range(2):
        fresh: List[str] = []
        for p in profiles:
            if p.is_hub or not p.dir.exists():
                continue
            try:
                fresh += sync_files(p)
            except OSError as e:
                fresh.append(f"could not sync {p.name}: {e}")
        if not fresh:
            break
        actions += [a for a in fresh if a not in actions]
    return actions


# --------------------------------------------------------------------------- .claude.json

def _mcp_digests(servers: Dict[str, Any]) -> Dict[str, str]:
    """What cas copied, to recognise it later. Not the servers themselves: their env can hold secrets."""
    return {n: hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest() for n, v in servers.items()}


def sync_mcp(profile: Profile) -> Optional[str]:
    """Copy user-scope MCP servers from ~/.claude.json into the profile (one way), and remove those
    cas had copied that aren't there any more. Servers added or edited in the profile stay."""
    if profile.is_hub:
        return None
    try:
        hub_data, data = read_json_strict(hub_json()), read_json_strict(profile.global_json)
    except Unreadable:
        return None  # never rewrite a config we could not parse: it holds the login
    # Claude Code leaves "mcpServers": {} after the last one is removed; without the key, the file is
    # missing or new, which doesn't mean that they were removed.
    servers = hub_data.get("mcpServers") if isinstance(hub_data, dict) else None
    if not isinstance(servers, dict) or not isinstance(data, dict):
        return None  # or the profile isn't initialised yet; seed_profile_json handles it
    cur = data.get("mcpServers")
    cur = cur if isinstance(cur, dict) else {}
    base_f = _base_path(profile, "mcp.json")
    base = read_json(base_f, {})
    base = base if isinstance(base, dict) else {}
    digests = _mcp_digests(cur)
    copied = {n for n in cur if base.get(n) == digests[n]}
    added, removed = sorted(set(servers) - set(cur)), sorted(copied - set(servers))
    edited = [n for n in cur if n in servers and cur[n] != servers[n] and n not in copied]
    merged = {n: v for n, v in cur.items() if n not in removed}
    merged.update(servers)
    notes = []
    if added:
        notes.append(f"+{', '.join(added)}")
    if removed:
        notes.append(f"-{', '.join(removed)}")
    if removed or edited:
        saved = new_backup(f"mcp-servers.{profile.name}.json")
        write_json_atomic(saved, {n: cur[n] for n in removed + edited}, 0o600)
        notes.append(f"backup in {saved}")
    if merged != cur:
        data["mcpServers"] = merged
        write_json_atomic(profile.global_json, data, 0o600)
    if base != _mcp_digests(servers):
        write_json_atomic(base_f, _mcp_digests(servers), 0o600)
    if merged == cur:
        return None
    return f"MCP servers synced to {profile.name}" + (f" ({'; '.join(notes)})" if notes else "")


def seed_profile_json(profile: Profile) -> bool:
    """Create the profile's .claude.json so it skips onboarding and trusts the same projects."""
    if profile.is_hub or profile.global_json.exists():
        return False
    hub = read_json(hub_json(), {}) or {}
    data: Dict[str, Any] = {"hasCompletedOnboarding": True}
    for k in SEED_KEYS:
        if k in hub:
            data[k] = hub[k]
    if isinstance(hub.get("mcpServers"), dict):
        data["mcpServers"] = hub["mcpServers"]
    trusted = {
        path: {"hasTrustDialogAccepted": True}
        for path, cfg in (hub.get("projects") or {}).items()
        if isinstance(cfg, dict) and cfg.get("hasTrustDialogAccepted")
    }
    if trusted:
        data["projects"] = trusted
    write_json_atomic(profile.global_json, data, 0o600)
    write_json_atomic(_base_path(profile, "mcp.json"), _mcp_digests(data.get("mcpServers") or {}), 0o600)
    return True


# --------------------------------------------------------------------------- lifecycle

def create_dir(profile: Profile) -> List[str]:
    assert profile.config_dir is not None
    profile.config_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile.config_dir, 0o700)
    actions = sync_all([profile])  # before anything writes in sync-base: see hub.forget_if_wiped
    if seed_profile_json(profile):
        actions.append("seeded .claude.json")
    actions += ensure_links(profile)
    return actions


def prepare(target: Profile, all_profiles: List[Profile], sync_mcp_servers: bool = True) -> List[str]:
    """Before launching Claude on `target`: fix links, sync files for everyone, push MCP servers."""
    actions = sync_all(all_profiles)
    if not target.is_hub:
        actions += ensure_links(target)
        if sync_mcp_servers:
            r = sync_mcp(target)
            if r:
                actions.append(r)
    return actions


def link_problems(profile: Profile) -> List[str]:
    if profile.is_hub:
        return []
    out = []
    for item in SHARED_DIRS:
        src, dst = hub_dir() / item, profile.dir / item
        if not src.exists():
            if item in ESSENTIAL_DIRS:
                out.append(f"hub has no {item}/")
            continue
        if not dst.is_symlink() or os.path.realpath(dst) != os.path.realpath(src):
            out.append(f"{item}/ is not shared")
    for name in SYNCED_FILES:
        if _sha(hub_dir() / name) != _sha(profile.dir / name):
            out.append(f"{name} out of sync")
    return out
