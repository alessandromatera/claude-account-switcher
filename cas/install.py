"""Setting cas up on this machine: init, install, doctor, uninstall."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import __version__, keychain, launchd, shared
from . import profiles as prof
from .accounts import rename_profile
from .claudecode import find_claude
from .config import (
    SCRIPT,
    Config,
    Unreadable,
    cas_command,
    cas_home,
    home,
    hub_dir,
    new_backup,
    read_json,
    read_json_strict,
    write_json_atomic,
    write_text_atomic,
)
from .current import active_profile
from .shellhook import install_shell_hook, remove_shell_hook, shell_hook_installed
from .syncing import set_share_hooks, share_hooks_installed
from .ui import die, make_style, when

MARKER = "managed by claude-account-switcher"


def statusline_command() -> str:
    try:
        data = read_json_strict(hub_dir() / "settings.json") or {}
    except Unreadable:
        return ""
    sl = data.get("statusLine") if isinstance(data, dict) else None
    return sl.get("command", "") if isinstance(sl, dict) else ""


def is_our_statusline(cmd: str) -> bool:
    return "bin/cas" in cmd and cmd.rstrip().endswith("statusline")


def install_statusline(cfg: Config, script: Optional[Path] = None) -> str:
    path = hub_dir() / "settings.json"
    try:
        data = read_json_strict(path) or {}
    except Unreadable:
        return f"skipped status line: {path} is not valid JSON"
    if not isinstance(data, dict):
        return f"skipped status line: {path} is not a JSON object"
    want = f"{cas_command(script)} statusline"
    cur = data.get("statusLine")
    cur_cmd = cur.get("command", "") if isinstance(cur, dict) else ""
    if cur_cmd == want:
        return "status line already installed"
    ours = is_our_statusline(cur_cmd)
    if cur_cmd and not ours:
        cfg.settings["statusline_chain"] = cur_cmd
    if path.exists():
        shutil.copy2(path, new_backup("settings.json.before-cas"))
    data["statusLine"] = {"type": "command", "command": want, "padding": 0}
    write_json_atomic(path, data)
    return "status line installed" + (" (your previous one still runs first)" if cur_cmd and not ours else "")


ACCOUNTS_MD = """---
description: What's left on each Claude account (5-hour, weekly, limit resets) and which to use next
allowed-tools: Bash({cmd} status:*)
---
<!-- {marker} -->
!`{cmd} status --plain`

Above is the usage of my Claude accounts from claude-account-switcher (`*` marks the account this \
session runs on). In at most five short lines tell me how much this account has left and when it \
resets, which account to use next, and whether a limit reset is available. Do not use a limit reset \
and do not run any command. If this account is at or near its limit, remind me that I can exit and \
run `cas handoff` to continue this conversation on the next account, or `cas reset` to use a limit \
reset (Claude Code asks me to confirm).
"""


def accounts_command_installed() -> bool:
    f = hub_dir() / "commands" / "accounts.md"
    return f.exists() and MARKER in f.read_text(encoding="utf-8", errors="replace")


def install_command(script: Optional[Path] = None) -> str:
    script = script or SCRIPT
    d = hub_dir() / "commands"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "accounts.md"
    if f.exists() and MARKER not in f.read_text(encoding="utf-8", errors="replace"):
        return f"skipped /accounts: {f} exists and isn't ours"
    on_path = shutil.which("cas")
    cmd = "cas" if on_path and Path(on_path).resolve() == script else shlex.quote(str(script))
    write_text_atomic(f, ACCOUNTS_MD.format(cmd=cmd, marker=MARKER), 0o644)
    return "/accounts command installed"


def link_cli() -> str:
    bindir = home() / ".local" / "bin"
    link = bindir / "cas"
    if link.is_symlink() and Path(os.path.realpath(link)) == SCRIPT:
        return f"{link} already points here"
    if link.exists() or link.is_symlink():
        return f"skipped: {link} exists and is something else"
    bindir.mkdir(parents=True, exist_ok=True)
    os.symlink(str(SCRIPT), str(link))
    on_path = str(bindir) in os.environ.get("PATH", "").split(":")
    return f"linked {link}" + ("" if on_path else f" (add {bindir} to your PATH)")


INSTALL_MARK = "installed.json"  # in the installed copy: where it came from and when


def install_dir() -> Path:
    """Where `cas install` copies cas, so editing the source folder never changes the cas you use."""
    return home() / ".local" / "share" / "claude-account-switcher"


def source_files(src: Path) -> List[Path]:
    """What `cas install` copies, relative to the source folder: the program and nothing else."""
    return sorted(p.relative_to(src) for p in (src / "cas").glob("*.py")) + [Path("bin") / "cas"]


def git_version(src: Path) -> Optional[str]:
    try:
        head = subprocess.run(["git", "-C", str(src), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10)
        if head.returncode != 0:
            return None
        dirty = subprocess.run(["git", "-C", str(src), "status", "--porcelain", "--", "bin", "cas"],
                               capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return head.stdout.strip() + (" + uncommitted changes" if dirty.stdout.strip() else "")


def install_differs(src: Path, dest: Path) -> List[str]:
    """Source files the installed copy lacks or has in another version."""
    out = []
    for name in source_files(src):
        try:
            if not (dest / name).is_file() or (src / name).read_bytes() != (dest / name).read_bytes():
                out.append(str(name))
        except OSError:
            out.append(str(name))
    return out


def point_link(target: Path) -> str:
    link = home() / ".local" / "bin" / "cas"
    if link.is_symlink() and Path(os.path.realpath(link)) == target:
        return f"{link} already points to the installed copy"
    if link.exists() and not link.is_symlink():
        return f"skipped: {link} exists and isn't a link"
    if link.is_symlink() and Path(os.path.realpath(link)).name != "cas":
        return f"skipped: {link} points to something else"
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(".cas.tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(str(target), str(tmp))
    os.replace(tmp, link)  # never a moment without `cas`
    return f"{link} → installed copy"


def repoint_setup(cfg: Config, script: Path) -> List[str]:
    """Point what cas set up (the `cas` link, status line, /accounts, sync hooks, scheduled pings)
    at `script`.
    Pieces you chose not to have (cas init --no-statusline, ...) stay out."""
    steps = [point_link(script)]
    if is_our_statusline(statusline_command()):
        steps.append(install_statusline(cfg, script))
    if accounts_command_installed():
        steps.append(install_command(script))
    if share_hooks_installed():
        steps.append(set_share_hooks(True, script))
    if launchd.supported():
        try:
            moved = launchd.repoint(str(script))
        except (OSError, RuntimeError) as e:
            steps.append(f"scheduled pings not moved: {e}")
        else:
            if moved:
                steps.append(f"scheduled pings of {', '.join(moved)} → installed copy")
    return steps


def cmd_install(_args: argparse.Namespace) -> int:
    dest = install_dir()
    src = SCRIPT.parent.parent
    if src == dest.resolve():
        # This is the installed copy: install again from the folder it came from, with that folder's
        # own installer (it may be newer than this copy's).
        mark = read_json(dest / INSTALL_MARK, {}) or {}
        origin = Path(str(mark.get("source") or ""))
        if not mark.get("source") or not (origin / "bin" / "cas").is_file():
            return die("this is the installed copy and the folder it came from is gone; "
                       "run `<source folder>/bin/cas install`")
        return subprocess.call([shutil.which("python3") or sys.executable, str(origin / "bin" / "cas"), "install"])
    files = source_files(src)
    try:
        for name in files:  # each file replaced whole, so none is ever half-written; the entry point last
            out = dest / name
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(f".{out.name}.tmp")
            shutil.copyfile(src / name, tmp)  # not copy2: a new mtime makes Python recompile it
            os.chmod(tmp, 0o755 if name.parts[0] == "bin" else 0o644)
            os.replace(tmp, out)
        for old in (dest / "cas").glob("*.py"):
            if Path("cas") / old.name not in files:
                old.unlink()  # gone from the source
    except OSError as e:
        return die(f"could not install into {dest}: {e}")
    version = git_version(src)
    write_json_atomic(dest / INSTALL_MARK, {"source": str(src), "version": version, "installed_at": time.time()},
                      0o644)
    print(f"✓ installed {version or 'cas ' + __version__} from {src} into {dest}")
    for s in repoint_setup(Config.load(), (dest / "bin" / "cas").resolve()):
        print(f"· {s}")
    print("Edits to the source folder no longer change the cas you use. To update, run `cas install` again "
          "(on each machine).")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    cfg = Config.load()
    if args.name and args.name.lower() != cfg.hub().name:
        rc = rename_profile(cfg, cfg.hub().name, args.name.lower())
        if rc:
            return rc
        cfg = Config.load()
    cfg.settings["claude_bin"] = find_claude(cfg)
    hub = cfg.hub()
    steps = [link_cli()]
    if not args.no_statusline:
        steps.append(install_statusline(cfg))
    if not args.no_commands:
        steps.append(install_command())
    if not args.no_shell:
        steps.append(install_shell_hook())
    cfg.save()
    for s in steps:
        print(f"· {s}")
    print(f"· hub profile '{hub.name}' = ~/.claude ({hub.email or 'not logged in'})")
    print()
    print("Next:")
    print("  cas add <name>     log in another account (its own profile, shared memory)")
    print("  cas status         what's left on every account")
    print("  cas run            start Claude Code on the best account")
    print("  cas plan           preview a schedule that opens 5-hour windows before you start working")
    return 0


def uninstall(args: argparse.Namespace) -> int:
    cfg = Config.load()
    path = hub_dir() / "settings.json"
    try:
        data = read_json_strict(path) or {}
    except Unreadable:
        data = None
    if isinstance(data, dict):
        sl = data.get("statusLine")
        cur = sl.get("command", "") if isinstance(sl, dict) else ""
        if "bin/cas" in cur:
            chain = cfg.settings.get("statusline_chain")
            if chain:
                data["statusLine"] = {"type": "command", "command": chain}
            else:
                data.pop("statusLine", None)
            write_json_atomic(path, data)
            print("· status line removed" + (" (previous one restored)" if chain else ""))
    if share_hooks_installed() or cfg.settings.get("shared_store"):
        print("· " + set_share_hooks(False))
    f = hub_dir() / "commands" / "accounts.md"
    if f.exists() and MARKER in f.read_text(encoding="utf-8", errors="replace"):
        f.unlink()
        print("· /accounts removed")
    if launchd.supported():
        for n in launchd.remove_all():
            print(f"· schedule removed: {n}")
    for s in remove_shell_hook():
        print(f"· {s} (plain `claude` is back on ~/.claude in new terminals)")
    link = home() / ".local" / "bin" / "cas"
    installed_script = (install_dir() / "bin" / "cas").resolve()
    if link.is_symlink() and Path(os.path.realpath(link)) in (SCRIPT, installed_script):
        link.unlink()
        print(f"· {link} removed")
    if install_dir().is_dir():
        shutil.rmtree(install_dir(), ignore_errors=True)
        print(f"· installed copy removed ({install_dir()})")
    print(f"Profiles and logins are kept in {cas_home()}; `cas remove <name> --purge` deletes one.")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = Config.load()
    style = make_style()
    ok, bad = style.good("✓"), style.bad("✗")
    problems = 0
    try:
        claude = find_claude(cfg)
        v = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        print(f"{ok} claude: {claude} ({v})")
    except SystemExit:
        print(f"{bad} claude not found")
        problems += 1
    print(f"{ok} python: {sys.executable} ({sys.version.split()[0]})")
    dest = install_dir()
    if SCRIPT.parent.parent == dest.resolve():
        mark = read_json(dest / INSTALL_MARK, {}) or {}
        origin = Path(str(mark.get("source") or ""))
        stale = install_differs(origin, dest) if mark.get("source") and (origin / "cas").is_dir() else []
        at = when(float(mark.get("installed_at") or 0) or None)
        print(f"{style.warn('!') if stale else ok} cas: installed copy of {mark.get('version') or '?'} ({at}) "
              f"from {origin}" + (f"; the source changed since ({len(stale)} files) → cas install" if stale else ""))
    else:
        print(f"{ok} cas: running from the source folder {SCRIPT.parent.parent}" +
              ("; `cas` on PATH may be the installed copy" if dest.is_dir() else
               "; `cas install` copies it out, so edits here don't change the cas you use"))
    on_path = shutil.which("cas")
    print(f"{ok if on_path else bad} cas on PATH: {on_path or 'no (run cas init)'}")
    try:
        st = read_json_strict(hub_dir() / "settings.json") or {}
    except Unreadable:
        st = {}
        print(f"{bad} {hub_dir() / 'settings.json'} is not valid JSON")
        problems += 1
    slc = st.get("statusLine") if isinstance(st, dict) else None
    sl = slc.get("command", "") if isinstance(slc, dict) else ""
    print(f"{ok if 'bin/cas' in sl else bad} status line: {'installed' if 'bin/cas' in sl else 'not installed (cas init)'}")
    if shell_hook_installed():
        print(f"{ok} plain claude: starts on the current account, now {active_profile(cfg).name}")
    else:
        print(f"{bad} plain claude: always on ~/.claude ({cfg.hub().name}); `cas init` makes it follow the "
              "current account")
    if keychain.supported():
        locked = keychain.is_locked()
        if locked:
            print(f"{ok} Keychain: locked (usual over SSH). Logins made now go to .credentials.json; one kept in "
                  "the Keychain can't be used until it's unlocked")
        elif locked is False:
            how = keychain.autolock()
            print(f"{ok} Keychain: unlocked" + (f"; locks again {how}, and a session open then can't renew a "
                                                 "login kept there" if how else ""))
    seen: Dict[str, str] = {}
    for p in cfg.profile_list():
        label = f"profile {p.name} ({p.dir})"
        if not p.dir.exists():
            print(f"{bad} {label}: directory missing")
            problems += 1
            continue
        issues = prof.link_problems(p)
        if not p.logged_in():
            issues.append("not logged in (cas login %s)" % p.name)
        login = keychain.check(p) if p.logged_in() else None
        if login is not None:
            if login.in_keychain is False and not login.in_file:
                issues.append(f"no stored login found (cas login {p.name})")
            elif login.stranded:
                issues.append("its login is in the locked Keychain: Claude Code can't read or renew it "
                              "(security unlock-keychain, or log in again)")
            elif login.stale_keychain_copy:
                issues.append("an older copy of its login is in the Keychain and takes over when the Keychain "
                              "unlocks (cas sync removes it)")
        if p.account_uuid and p.account_uuid in seen:
            issues.append(f"same account as {seen[p.account_uuid]}")
        if p.account_uuid:
            seen[p.account_uuid] = p.name
        if issues:
            problems += 1
            print(f"{bad} {label}: " + "; ".join(issues))
        else:
            print(f"{ok} {label}: {p.email} ({p.plan})" + (f", login in {login.where()}" if login else ""))
    if launchd.supported():
        inst = launchd.installed()
        print(f"{ok} schedule: " + (", ".join(f"{n} ({len(e)}/week)" for n, e in inst.items()) if inst else "none"))
    store = shared.store_path(cfg.settings)
    if store:
        hooks_ok = share_hooks_installed()
        print(f"{ok if store.is_dir() and hooks_ok else bad} machine sharing: {store}"
              + ("" if hooks_ok else " (hooks missing: cas share)"))
        problems += 0 if store.is_dir() and hooks_ok else 1
    else:
        print(f"{ok} machine sharing: off")
    if problems:
        print(f"\n{problems} problem(s). `cas sync` fixes shared links and files.")
    return 1 if problems else 0
