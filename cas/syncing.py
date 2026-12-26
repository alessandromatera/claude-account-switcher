"""`cas sync` and `cas share`, and the Claude Code hooks that keep machines in sync (the sync: shared.py)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, List, Optional

from . import keychain, shared, transfer
from . import profiles as prof
from .config import (
    Config,
    Unreadable,
    cas_command,
    cas_home,
    hub_dir,
    logs_dir,
    new_backup,
    read_json,
    read_json_strict,
    write_json_atomic,
)
from .ui import age, die


def cmd_sync(args: argparse.Namespace) -> int:
    try:
        cfg = Config.load()
    except Unreadable:
        if args.hook:
            return 0  # a hook must never get in the way of Claude Code; every other command says it
        raise
    if args.hook:
        return hook_sync(cfg, args.quick)
    targets = cfg.profile_list() if not args.profile else [cfg.get(args.profile)]
    acts = prof.sync_all(targets)
    for a in acts:
        print(a)
    n = len(acts)
    for p in targets:
        if p.is_hub or not p.dir.exists():
            continue
        for a in prof.ensure_links(p):
            print(f"{p.name}: {a}")
            n += 1
        m = prof.sync_mcp(p) if cfg.settings.get("sync_mcp", True) else None
        if m:
            print(m)
            n += 1
    for p in targets:
        if p.dir.exists():
            for a in keychain.settle(p)[1]:
                print(f"{p.name}: {a}")
                n += 1
    if cfg.settings.get("shared_store"):
        acts = shared.sync(cfg.settings, quick=args.quick)
        _log_share(acts)
        for a in acts:
            print(f"machines: {a}")
        n += len(acts)
        for a in prof.sync_all(targets) if acts else ():  # what came from the other machine
            print(a)
    if not n:
        print("everything in sync")
    return 0


def _log_share(actions: List[str]) -> None:
    if not actions:
        return
    log = logs_dir() / "share.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(log, "a", encoding="utf-8") as fh:
        for a in actions:
            fh.write(f"{stamp} {a}\n")


def hook_sync(cfg: Config, quick: bool) -> int:
    """Claude Code hook entry point. Prints nothing (SessionStart output would reach the model)."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not cfg.settings.get("shared_store"):
        return 0
    if data.get("cwd") and Path(data["cwd"]).resolve() == (cas_home() / "ping-workdir").resolve():
        return 0  # a priming ping: nothing to share
    key = Path(data["transcript_path"]).parent.name if quick and data.get("transcript_path") else None
    try:
        _log_share(shared.sync(cfg.settings, quick=quick, only_key=key, wait=False))
    except Exception as e:  # a failing hook must never get in the way of Claude Code
        _log_share([f"sync failed: {e.__class__.__name__}: {e}"])
    return 0


SHARE_HOOKS = (("SessionStart", False), ("Stop", True))


def _is_share_hook(entry: Any) -> bool:
    return isinstance(entry, dict) and any(
        isinstance(h, dict) and "bin/cas" in str(h.get("command", "")) and "sync --hook" in str(h.get("command", ""))
        for h in entry.get("hooks") or [])


def set_share_hooks(enable: bool, script: Optional[Path] = None) -> str:
    path = hub_dir() / "settings.json"
    try:
        data = read_json_strict(path) or {}
    except Unreadable:
        return f"skipped hooks: {path} is not valid JSON"
    if not isinstance(data, dict):
        return f"skipped hooks: {path} is not a JSON object"
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    before = json.dumps(hooks, sort_keys=True)
    for event, quick in SHARE_HOOKS:
        entries = [e for e in (hooks.get(event) or []) if not _is_share_hook(e)]
        if enable:
            cmd = f"{cas_command(script)} sync --hook" + (" --quick" if quick else "")
            entries.append({"hooks": [{"type": "command", "command": cmd, "timeout": 60}]})
        if entries:
            hooks[event] = entries
        else:
            hooks.pop(event, None)
    if json.dumps(hooks, sort_keys=True) == before:
        return "sync hooks already " + ("installed" if enable else "absent")
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    if path.exists():
        shutil.copy2(path, new_backup("settings.json.before-share-hooks"))
    write_json_atomic(path, data)
    return "sync hooks " + ("installed (session start: everything; after each reply: that project's memory)"
                            if enable else "removed")


def share_hooks_installed() -> bool:
    data = read_json(hub_dir() / "settings.json", {}) or {}
    hooks = data.get("hooks") if isinstance(data, dict) else None
    return isinstance(hooks, dict) and all(any(_is_share_hook(e) for e in hooks.get(ev) or []) for ev, _ in SHARE_HOOKS)


def cmd_share(args: argparse.Namespace) -> int:
    cfg = Config.load()
    s = cfg.settings
    if args.off:
        print("· " + set_share_hooks(False))
        s["shared_store"] = None
        cfg.save()
        print("Sharing between machines is off. The shared folder and local files are untouched.")
        return 0
    if args.status:
        store = shared.store_path(s)
        if not store:
            print("Not sharing memory between machines. Turn it on with: cas share --store <a folder your machines keep in sync>")
            return 0
        print(f"Shared folder: {store}")
        print(f"Projects root: {shared.projects_root(s)}")
        print(f"Hooks:         {'installed' if share_hooks_installed() else 'missing (cas share)'}")
        for m in shared.machines(store):
            print(f"  {m.get('host')}: {m.get('home')} · last sync {age(time.time() - float(m.get('synced_at', 0)))}")
        n = len(list((store / 'memory').iterdir())) if (store / "memory").is_dir() else 0
        print(f"Projects with shared memory: {n}")
        waiting = transfer.pending(s) + transfer.pending(s, own=True)
        print(f"Conversations waiting:       {len(waiting)}" + (" (cas receive --list)" if waiting else ""))
        return 0

    store_arg = args.store or s.get("shared_store")
    if not store_arg:
        return die("say where: cas share --store <a folder your machines keep in sync>")
    if args.projects_root:
        s["projects_root"] = args.projects_root
    root = shared.projects_root(s)
    store = Path(os.path.expanduser(store_arg))
    if not root.is_dir():
        return die(f"{root} doesn't exist; pass --projects-root")
    if not store.parent.is_dir():
        return die(f"{store.parent} doesn't exist (is the shared folder synced to this machine?)")
    first = not shared.base_root().exists()
    if first:
        print(f"· backup of this machine's memory: {shared.backup(s)}")
    s["shared_store"] = store_arg
    cfg.save()
    acts = shared.sync(s)
    _log_share(acts)
    if not args.no_hooks:
        print("· " + set_share_hooks(True))
    print(f"· shared folder: {store}")
    for a in acts[:20]:
        print(f"  {a}")
    if len(acts) > 20:
        print(f"  … {len(acts) - 20} more (all in {logs_dir() / 'share.log'})")
    others = [m for m in shared.machines(store) if m.get("host") != shared.host()]
    print(f"Done: {len(acts)} change(s)." + ("" if others else " Run `cas share --store <same folder>` on the other "
                                                               "machine once the folder has synced there."))
    return 0
