"""`cas send` and `cas receive`: carry a conversation on another machine (packages: transfer.py)."""

from __future__ import annotations

import argparse
import os
import sys
import tarfile
import time
from pathlib import Path
from typing import List, Optional

from . import agents, shared, transfer
from .claudecode import in_claude_code
from .config import Config
from .runner import run_loop
from .sessions import (
    agents_prompt,
    agents_to_continue,
    choose_session,
    cwd_candidates,
    find_transcript,
    first_prompt,
    open_elsewhere,
    session_profile,
    short_path,
    size_text,
    transcript_path,
)
from .transcripts import project_dir
from .ui import Style, age, choose, confirm, die, make_style

NO_STORE = ("a conversation moves to another machine through the folder `cas share` uses; turn that on first: "
            "cas share --store <a folder your machines keep in sync>")


def cmd_send(args: argparse.Namespace) -> int:
    """Put a conversation in the shared folder, for `cas receive` on another machine."""
    cfg = Config.load()
    style = make_style()
    store = shared.store_path(cfg.settings)
    if not store:
        return die(NO_STORE)
    inside = os.environ.get("CLAUDE_CODE_SESSION_ID") if in_claude_code() else None
    if args.session:
        session, t = find_transcript(args.session)
        if not session:
            return die(f"no conversation {args.session} on this machine")
    else:
        session = inside if inside and transcript_path(inside) else choose_session(cfg, cwd_candidates(), style)
        t = transcript_path(session) if session else None
        if not session or not t:
            return die("no conversation found for this directory (--session <id> picks one)")
    if t is None:
        return die(f"no transcript for {session} on this machine")
    still_open = session == inside
    now = time.time()
    if not still_open and open_elsewhere(cfg, session, t) and not confirm(
            f"{session[:8]} looks still open. If it is, what happens there from now on stays "
            "on this machine. Send it anyway?", default=False):
        return 1
    src = session_profile(cfg, session)
    try:
        pkg = transfer.pack(cfg.settings, session, t, label=transfer.title(t) or first_prompt(t),
                            still_open=still_open, profile=src.name if src else None,
                            account=src.account_uuid if src else None, now=now)
    except (OSError, ValueError, tarfile.TarError) as e:
        return die(f"could not send {session[:8]}: {e}")
    print(style.good("✓") + f" Sent {session[:8]} “{pkg.label}” ({size_text(int(pkg.manifest['size']))}) "
          f"to your other machines, through {short_path(store)}.")
    rel = pkg.manifest.get("project")
    root = str(cfg.settings.get("projects_root") or "~").rstrip("/")
    there = (root if rel == "." else f"{root}/{rel}") if rel is not None else pkg.cwd
    print(f"  On the other machine: cas receive. It continues there in {there}"
          + ("" if rel is not None else " (the same path)") + ", on the account cas picks.")
    if still_open:
        print(style.warn("  This session is still open: exit it now. What happens here from now on stays on this "
                         "machine (cas send again updates what you sent)."))
        busy = agents.running(agents.session_agents(t), now)
        if busy:
            n = len(busy)
            print(style.warn(f"  {n} agent{'s are' if n != 1 else ' is'} still at work; what "
                             f"{'they do' if n != 1 else 'it does'} from now on stays here too. To take it along, "
                             "wait until they finish, then cas send again."))
    if not any(m.get("host") != shared.host() for m in shared.machines(store)):
        print(style.dim("  No other machine uses this shared folder yet: run `cas share --store <the same folder>` "
                        "there first."))
    return 0


def describe_package(cfg: Config, p: transfer.Package, now: float) -> str:
    return f"{p.session[:8]}  from {p.host}, {age(now - p.sent_at)}  {short_path(p.local_dir(cfg.settings))}  {p.label}"


def choose_package(cfg: Config, pkgs: List[transfer.Package], style: Style) -> Optional[transfer.Package]:
    """The conversation to receive: the one sent for this folder, else ask among all of them."""
    here = os.path.realpath(os.getcwd())
    mine = [p for p in pkgs if os.path.realpath(str(p.local_dir(cfg.settings))) == here]
    if len(mine) == 1:
        return mine[0]
    cands = mine or pkgs
    if len(cands) == 1 or not sys.stdin.isatty():
        if len(cands) > 1:
            print(style.dim(f"{len(cands)} conversations waiting; taking the latest ({cands[0].session[:8]}). "
                            "Pick another with --session <id>."))
        return cands[0]
    now = time.time()
    print("Conversations sent from your other machines" + (" for this folder:" if mine else ":"))
    idx = choose([describe_package(cfg, p, now) for p in cands])
    return None if idx is None else cands[idx]


def cmd_receive(args: argparse.Namespace) -> int:
    """Continue a conversation another machine sent (cas send): put it in place here and resume it."""
    cfg = Config.load()
    style = make_style()
    s = cfg.settings
    if not shared.store_path(s):
        return die(NO_STORE)
    now = time.time()
    pkgs, own = transfer.pending(s), transfer.pending(s, own=True)
    if args.list:
        if not pkgs and not own:
            print("No conversation is waiting in the shared folder.")
        for p in pkgs:
            print(f"  {describe_package(cfg, p, now)}")
        for p in own:
            print(style.dim(f"  {p.session[:8]}  sent from this machine {age(now - p.sent_at)}, for another one  "
                            f"{p.label}"))
        return 0
    if in_claude_code() and not args.discard:
        return die("you are inside a Claude Code session; exit it first, then run this from your terminal")
    pool = pkgs + own if args.discard else pkgs  # what you sent yourself can be withdrawn too
    if args.session:
        hits = [p for p in pool if p.session.startswith(args.session)]
        if len(hits) != 1:
            return die(f"no conversation {args.session} is waiting" if not hits
                       else f"{args.session} matches several; give more of its id")
        pkg: Optional[transfer.Package] = hits[0]
    elif not pool:
        if own:
            n = len(own)
            return die(f"nothing is waiting from your other machines; the {n if n > 1 else ''}"
                       f"{' conversations' if n > 1 else 'conversation'} sent from this one "
                       f"wait{'s' if n == 1 else ''} for another machine: run cas receive there")
        return die("nothing is waiting from your other machines. On the machine you're leaving: cas send")
    else:
        pkg = choose_package(cfg, pool, style)
    if pkg is None:
        return 1
    if args.discard:
        transfer.discard(pkg)
        print(f"Discarded {pkg.session[:8]} “{pkg.label}”, sent from {pkg.host}. Its own machine still has it.")
        return 0
    problem = pkg.problem()
    if problem:
        return die(f"{pkg.session[:8]} from {pkg.host}: {problem}")
    where = pkg.local_dir(s)
    here = Path(os.getcwd())
    if not where.is_dir():
        print(f"{pkg.session[:8]} ran in {pkg.cwd} on {pkg.host}; this machine has no {short_path(where)}.")
        if not confirm(f"Continue it here, in {short_path(here)}?", default=False):
            return 1
        where = here
    print(style.dim(f"{pkg.session[:8]} from {pkg.host}, sent {age(now - pkg.sent_at)}: {pkg.label}"))
    if os.path.realpath(str(where)) != os.path.realpath(str(here)):
        print(style.dim(f"→ in {short_path(where)}"))
    if pkg.manifest.get("open"):
        print(style.dim(f"  (sent from inside its session: anything done after that stays on {pkg.host})"))
    mine = project_dir(os.path.realpath(str(where))) / f"{pkg.session}.jsonl"
    if mine.exists() and open_elsewhere(cfg, pkg.session, mine) and not confirm(
            f"This machine's copy of {pkg.session[:8]} looks open here; if it is, both would "
            "write to it. Replace it anyway (the current one goes to a backup)?", default=False):
        return 1
    try:
        _, acts = transfer.unpack(s, pkg, str(where))
    except (OSError, ValueError, tarfile.TarError) as e:
        return die(f"could not receive {pkg.session[:8]}: {e}")
    for a in acts:
        print(style.dim(f"· {a}"))
    os.chdir(where)
    os.environ["PWD"] = str(where)
    cut = [] if args.no_agents else agents_to_continue(cfg, pkg.session)
    mode = "auto" if args.yes else s.get("handoff", "ask")
    return run_loop(cfg, args.profile or "auto", ["--resume", pkg.session] + list(args.claude_args or []), mode,
                    style, prompt=agents_prompt(cut, None, style, machine=pkg.host))
