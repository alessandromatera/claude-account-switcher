"""Claude Code itself: finding the program, starting it on an account, and reading its arguments."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any, List, Optional, Sequence

from . import keychain
from .config import Config, Profile, home
from .ui import Style, confirm, die

# Flags carried over when a conversation moves to another account (others, like a prompt, are not).
CARRY_FLAGS_NOARG = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--chrome", "--verbose"}
CARRY_FLAGS_ARG = {"--model", "--permission-mode", "--agent", "--settings", "--mcp-config", "--effort"}
CARRY_FLAGS_MULTI = {"--add-dir"}


def in_claude_code() -> bool:
    return os.environ.get("CLAUDECODE") == "1"


def find_claude(cfg: Config) -> str:
    cand = cfg.settings.get("claude_bin")
    if cand and os.access(cand, os.X_OK):
        return cand
    found = shutil.which("claude")
    if found:
        return found
    fallback = home() / ".local" / "bin" / "claude"
    if os.access(fallback, os.X_OK):
        return str(fallback)
    raise SystemExit(die("claude not found on PATH; install Claude Code first"))


CLAUDE_SUBCOMMANDS = {"agents", "attach", "auth", "auto-mode", "doctor", "gateway", "import", "install", "logs",
                      "mcp", "plugin", "plugins", "purge", "respawn", "rm", "setup-token", "stop", "kill",
                      "ultrareview", "update", "upgrade"}


def carry_flags(args: Sequence[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        key = a.split("=", 1)[0]
        if key in CARRY_FLAGS_NOARG:
            out.append(a)
        elif key in CARRY_FLAGS_ARG:
            if "=" in a:
                out.append(a)
            elif i + 1 < len(args):
                out += [a, args[i + 1]]
                i += 1
        elif key in CARRY_FLAGS_MULTI:
            out.append(a)
            while i + 1 < len(args) and not args[i + 1].startswith("-"):
                out.append(args[i + 1])
                i += 1
        i += 1
    return out


def message_in(args: Sequence[str]) -> Optional[str]:
    """The message among some claude args, when it is where people put it: first or last. A last value that
    may belong to the flag before it doesn't count."""
    if args and not args[0].startswith("-"):
        return args[0]
    if len(args) > 1 and not args[-1].startswith("-") and (
            not args[-2].startswith("-") or "=" in args[-2] or args[-2] in CARRY_FLAGS_NOARG | {"--", "-c", "--continue"}):
        return args[-1]
    return None


def has_flag(args: Sequence[str], flag: str) -> bool:
    return any(a == flag or a.startswith(flag + "=") for a in args)


def ensure_login(p: Profile, style: Style, interactive: bool, out: Any = None) -> None:
    """Before Claude Code starts on `p`: one login per account, and one Claude Code can use.

    Over SSH the macOS Keychain is usually locked, and a login kept there can't be read or
    renewed (see keychain.py). A stale Keychain copy is removed without asking; a login only
    the locked Keychain holds needs it unlocked, which macOS asks the password for.
    """
    out = out or sys.stdout
    try:
        login, actions = keychain.settle(p)
    except Exception:  # never stop Claude Code from starting over this
        return
    for a in actions:
        print(style.dim(f"· {p.name}: {a}"), file=out)
    if login is None or not login.stranded:
        return
    print(style.warn(f"{p.name}'s login is in the macOS Keychain, which is locked (usual over SSH). Claude Code "
                     "can't read or renew it there, so it would ask you to log in again."), file=out)
    if not (interactive and sys.stdin.isatty()):
        print(style.dim("  Unlock it with `security unlock-keychain`, or log in again: a login made while the "
                        "Keychain is locked goes to .credentials.json and keeps working."), file=out)
        return
    if not confirm("Unlock the Keychain now? macOS asks for your Mac password.", default=True):
        print(style.dim("  Starting anyway. If Claude Code asks, /login: with the Keychain locked the login goes to "
                        ".credentials.json, and cas drops the old Keychain copy next time."), file=out)
        return
    if not keychain.unlock():
        print(style.warn("  The Keychain is still locked."), file=out)
        return
    print(style.good("✓ Keychain unlocked"), file=out)
    how = keychain.autolock()
    if how:
        print(style.dim(f"  It locks again {how}. A session still open then can't renew its login and asks you "
                        "to log in again."), file=out)
        if confirm("Keep it unlocked until you log out or restart the Mac? (security set-keychain-settings)",
                   default=False):
            print(style.good("✓ The Keychain no longer locks by itself") if keychain.keep_unlocked()
                  else style.warn("  Could not change the Keychain settings."), file=out)


def run_claude(claude: str, args: List[str], p: Profile) -> int:
    try:
        return subprocess.call([claude, *args], env=p.env())
    except KeyboardInterrupt:
        return 130
