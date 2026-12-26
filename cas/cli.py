"""cas: run Claude Code on several accounts with one shared memory.

  cas init                     set up (status line, /accounts command, `cas` on PATH)
  cas add <name>               new profile + browser login for another account
  cas status                   what's left on every account: 5-hour, weekly, limit resets, credits
  cas run [name|auto] [args]   start Claude Code on an account; offers a handoff at the limit
  cas handoff [name]           resume the last conversation here on another account
  cas send / cas receive       move a conversation to another machine (through the `cas share` folder)
  cas reset [name]             use a limit reset (opens Claude Code's /limit-reset; you confirm)
  cas ping <name|all>          open a 5-hour window now with a tiny message
  cas plan / cas schedule      plan and schedule window-opening pings (launchd)
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional, Sequence, Tuple

from . import __version__
from .accounts import cmd_add, cmd_env, cmd_login, cmd_pick, cmd_remove, cmd_rename, cmd_set, cmd_status, cmd_use
from .background import REFRESH_CMD, cmd_refresh
from .config import UnknownProfile, Unreadable
from .install import cmd_doctor, cmd_init, cmd_install, uninstall
from .move import cmd_receive, cmd_send
from .runner import cmd_claude, cmd_handoff, cmd_reset, cmd_run
from .schedule import cmd_ping, cmd_plan, cmd_schedule
from .syncing import cmd_share, cmd_sync
from .ui import damaged_file, die


# --------------------------------------------------------------------------- installed copy


def cmd_statusline(_args: argparse.Namespace) -> int:
    from . import statusline

    try:
        raw = sys.stdin.read()
    except OSError:
        raw = ""
    try:
        print(statusline.main(raw))
    except Unreadable as e:
        print(f"cas: can't read {str(e).splitlines()[0]}")
    except Exception as e:  # a broken status line must never break Claude Code
        print(f"cas: {e.__class__.__name__}")
    return 0


# --------------------------------------------------------------------------- argparse

# Options of the commands that also take arguments for claude: (without a value, with a value).
_RESUME_FLAGS = {"-h", "--help", "-y", "--yes", "--no-agents"}
OWN_FLAGS = {"handoff": (_RESUME_FLAGS, {"--session"}),
             "receive": (_RESUME_FLAGS | {"--list", "--discard"}, {"--session"})}


def split_claude_args(cmd: str, argv: Sequence[str]) -> Tuple[List[str], List[str]]:
    """(cas's own arguments, claude's). cas's flags count on either side of the account name, up to
    `--`; the name comes before anything meant for claude."""
    plain, valued = OWN_FLAGS[cmd]
    name: List[str] = []
    own: List[str] = []
    rest: List[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        key = a.split("=", 1)[0]
        if a == "--":
            rest += argv[i + 1:]
            break
        if key in valued and "=" not in a:
            own += argv[i:i + 2]
            i += 1
        elif key in valued or a in plain:
            own.append(a)
        elif not name and not rest and not a.startswith("-"):
            name.append(a)
        else:
            rest.append(a)
        i += 1
    return name + own, rest


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"cas {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    s = sub.add_parser("init", help="install status line, /accounts command and the cas link")
    s.add_argument("--name", help="name for the existing ~/.claude account (default: default)")
    s.add_argument("--no-statusline", action="store_true")
    s.add_argument("--no-commands", action="store_true")
    s.add_argument("--no-shell", action="store_true", help="leave plain `claude` on ~/.claude (no shell function)")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("install", help="run cas from a copy, so edits to its source don't change it (again to update)")
    s.set_defaults(fn=cmd_install)

    s = sub.add_parser("add", help="create a profile for another account and log in")
    s.add_argument("name")
    s.add_argument("--email", help="prefill the login page")
    s.add_argument("--label", help="display name")
    s.add_argument("--model", help="default --model for this profile")
    s.add_argument("--no-login", action="store_true")
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("login", help="(re)log in a profile")
    s.add_argument("name")
    s.add_argument("--email")
    s.set_defaults(fn=cmd_login)

    s = sub.add_parser("remove", help="forget a profile (--purge also logs out and deletes its files)")
    s.add_argument("name")
    s.add_argument("--purge", action="store_true")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(fn=cmd_remove)

    s = sub.add_parser("rename", help="rename a profile (keeps its login and files)")
    s.add_argument("old")
    s.add_argument("new")
    s.set_defaults(fn=cmd_rename)

    s = sub.add_parser("set", help="change a profile's label, model or enabled state")
    s.add_argument("name")
    s.add_argument("--label")
    s.add_argument("--model")
    s.add_argument("--enable", action="store_true")
    s.add_argument("--disable", action="store_true")
    s.add_argument("--rename-hub", metavar="NEW")
    s.set_defaults(fn=cmd_set)

    s = sub.add_parser("status", aliases=["list", "ls"], help="what's left on every account")
    s.add_argument("--live", action="store_true", help="query the usage endpoint for every account now")
    s.add_argument("--no-live", action="store_true", help="only use cached data")
    s.add_argument("--json", action="store_true")
    s.add_argument("--plain", action="store_true", help="no colors")
    s.set_defaults(fn=cmd_status)

    sub.add_parser("run", help="start Claude Code on an account (cas run --help)")

    s = sub.add_parser("handoff", help="resume this directory's last conversation on another account",
                       usage="%(prog)s [options] [profile] [--] [claude args...]")
    s.add_argument("profile", nargs="?")
    s.add_argument("--session", help="conversation id (default: latest here)")
    s.add_argument("-y", "--yes", action="store_true", help="later handoffs without asking")
    s.add_argument("--no-agents", action="store_true",
                   help="don't ask Claude to continue the agents the last session stopped")
    s.set_defaults(fn=cmd_handoff, claude_args=[])

    s = sub.add_parser("send", help="put this directory's last conversation in the shared folder, for another machine")
    s.add_argument("--session", help="conversation id or its start (default: this session, or the latest here)")
    s.set_defaults(fn=cmd_send)

    s = sub.add_parser("receive", help="continue here a conversation another machine sent (cas send)",
                       usage="%(prog)s [options] [profile] [--] [claude args...]")
    s.add_argument("profile", nargs="?", help="account to run it on (default: the one cas run would pick)")
    s.add_argument("--session", help="conversation id or its start (default: the one sent for this folder)")
    s.add_argument("--list", action="store_true", help="show what's waiting in the shared folder")
    s.add_argument("--discard", action="store_true", help="remove it from the shared folder without resuming it")
    s.add_argument("-y", "--yes", action="store_true", help="later handoffs without asking")
    s.add_argument("--no-agents", action="store_true",
                   help="don't ask Claude to continue the agents the last session stopped")
    s.set_defaults(fn=cmd_receive, claude_args=[])

    s = sub.add_parser("reset", help="use a limit reset after showing what's left, or record the ones you have")
    s.add_argument("profile", nargs="?")
    s.add_argument("--kind", choices=["session", "weekly", "full"], help="reset kind (with --set, default full)")
    s.add_argument("--set", type=int, metavar="N", help="record how many resets claude.ai shows (0 clears)")
    s.add_argument("--expires", metavar="DATE", help="with --set: when the first one expires (YYYY-MM-DD [HH:MM])")
    s.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the last conversation here")
    s.set_defaults(fn=cmd_reset)

    s = sub.add_parser("pick", help="print the best profile name (for scripts)")
    s.add_argument("--exclude", action="append")
    s.set_defaults(fn=cmd_pick)

    sub.add_parser("claude", help="start Claude Code on the current account (what plain `claude` runs after init)")

    s = sub.add_parser("use", help="make an account the current one, where fresh sessions start (all machines)")
    s.add_argument("profile")
    s.set_defaults(fn=cmd_use)

    s = sub.add_parser("env", help="print shell exports to use a profile with plain `claude`")
    s.add_argument("profile", nargs="?", help="default: the current account")
    s.set_defaults(fn=cmd_env)

    s = sub.add_parser("sync", help="repair shared links, sync settings/CLAUDE.md/MCP servers and machine memory")
    s.add_argument("profile", nargs="?")
    s.add_argument("--quick", action="store_true", help="machines: only memory")
    s.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_sync)

    s = sub.add_parser("share", help="share memory with your other machines through a folder they keep in sync")
    s.add_argument("--store", help="a folder your machines keep in sync")
    s.add_argument("--projects-root", help="projects at the same path relative to this folder share memory (default ~)")
    s.add_argument("--no-hooks", action="store_true", help="don't sync automatically from Claude Code")
    s.add_argument("--status", action="store_true")
    s.add_argument("--off", action="store_true")
    s.set_defaults(fn=cmd_share)

    s = sub.add_parser("ping", help="open a 5-hour window now with a tiny message")
    s.add_argument("profile", help="profile name or 'all'")
    s.add_argument("--model")
    s.add_argument("--force", action="store_true", help="ping even if a window is already open")
    s.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_ping)

    def sched_opts(x: argparse.ArgumentParser) -> None:
        x.add_argument("--start", help="work start, HH:MM")
        x.add_argument("--end", help="work end, HH:MM")
        x.add_argument("--days", help="mon-fri, daily, weekends, mon,wed,fri ...")
        x.add_argument("--strategy", choices=["stagger", "align"])
        x.add_argument("--profiles", help="comma-separated (default: all logged-in)")
        x.add_argument("--first-reset-after", help="first window resets this long after start (default 2h)")
        x.add_argument("--min-useful", help="skip windows overlapping work hours less than this (default 60m)")

    s = sub.add_parser("plan", help="preview when to open each account's window")
    sched_opts(s)
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("schedule", help="install/show/remove the window-opening pings (launchd)")
    s.add_argument("action", choices=["apply", "show", "remove"], nargs="?", default="show")
    s.add_argument("-y", "--yes", action="store_true")
    sched_opts(s)
    s.set_defaults(fn=cmd_schedule)

    s = sub.add_parser("doctor", help="check the setup")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("uninstall", help="remove status line, /accounts and schedules (keeps profiles)")
    s.set_defaults(fn=uninstall)

    s = sub.add_parser("statusline", help="status line command (Claude Code runs it; reads JSON on stdin)")
    s.set_defaults(fn=cmd_statusline)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return _main(argv)
    except (UnknownProfile, Unreadable) as e:
        return die(damaged_file(e) if isinstance(e, Unreadable) else str(e))


def _main(argv: List[str]) -> int:
    if argv and argv[0] == "run":
        return cmd_run(argv[1:])
    if argv and argv[0] == "claude":
        return cmd_claude(argv[1:])
    if argv and argv[0] == REFRESH_CMD:
        return cmd_refresh(argv[1:])
    claude_args: List[str] = []
    if argv and argv[0] in OWN_FLAGS:
        own, claude_args = split_claude_args(argv[0], argv[1:])
        argv = [argv[0], *own]
    ap = build_parser()
    args = ap.parse_args(argv)
    if claude_args:
        args.claude_args = claude_args
    if not getattr(args, "fn", None):
        ap.print_help()
        return 0
    try:
        return int(args.fn(args) or 0)
    except KeyboardInterrupt:
        return 130
