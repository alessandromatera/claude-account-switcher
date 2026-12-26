"""Sessions on an account: `cas run`, plain `claude`, `cas handoff` and `cas reset`."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import agents, keychain, picker, resets, transfer
from . import profiles as prof
from .background import prime_others, refresh_in_background
from .claudecode import (
    CLAUDE_SUBCOMMANDS,
    carry_flags,
    ensure_login,
    find_claude,
    has_flag,
    in_claude_code,
    message_in,
    run_claude,
)
from .config import Config, Profile, UnknownProfile, Unreadable
from .current import active_profile, set_current
from .limits import Action, Row, decide, gather, left_line, limit_hit
from .sessions import (
    agents_hint,
    agents_prompt,
    agents_to_continue,
    choose_session,
    cwd_candidates,
    latest_session,
    open_elsewhere,
    session_from_args,
    session_profile,
    transcript_path,
    transcript_says_limit,
)
from .ui import Style, age, confirm, damaged_file, die, make_style, when
from .usage import effective, refresh


def resolve_target(cfg: Config, target: str, style: Style) -> Tuple[Optional[Profile], List[str]]:
    """Returns (profile, extra claude args). Extra args are set when the choice is a limit reset."""
    if target != "auto":
        p = cfg.get(target)
        if not p.logged_in():
            print(style.warn(f"{p.name} is not logged in; Claude Code will ask you to log in."))
        return p, []
    rows = gather(cfg)
    ordered, _ = picker.rank([(r.profile, r.eff) for r in rows], cfg.settings, prefer=active_profile(cfg).name)
    if ordered:
        c = ordered[0]
        print(style.dim(f"auto → {c.profile.name} · {c.reason}"))
        return c.profile, []
    a = decide(cfg, rows, style, None, "ask")
    if a.kind in ("switch", "start"):
        return a.profile, []
    if a.kind == "reset":
        opening = use_reset(cfg, a, style)
        return (None, []) if opening is None else (a.profile, opening)
    return None, []


def run_loop(cfg: Config, target: str, claude_args: List[str], mode: str, style: Style,
             prompt: Sequence[str] = ()) -> int:
    if in_claude_code():
        return die("you are inside a Claude Code session; exit it first, then run this from your terminal")
    claude = find_claude(cfg)
    cwds = cwd_candidates()
    rc = 0
    pending: List[str] = list(prompt)  # one-shot trailing prompt, e.g. "/limit-reset"
    # accounts that hit their limit during this run: don't hand back to them before it resets
    limited: Dict[str, picker.Limit] = {}
    reset_offered: List[str] = []  # offer a limit reset at most once per account per run
    sub = bool(claude_args) and claude_args[0] in CLAUDE_SUBCOMMANDS  # `mcp list`: a command, not a session
    if sub and target == "auto":
        target = active_profile(cfg).name
    while True:
        p, extra = resolve_target(cfg, target, style)
        if p is None:
            return rc
        for a in prof.prepare(p, cfg.profile_list(), cfg.settings.get("sync_mcp", True)):
            print(style.dim(f"· {a}"))
        ensure_login(p, style, interactive=True)
        args = list(claude_args)
        if p.model and not sub and not has_flag(args, "--model"):
            args = ["--model", p.model] + args
        opening, pending = extra + pending, []
        resetting = bool(opening) and opening[0].startswith("/limit-reset")
        if resetting:
            # claude takes one message, the first: before yours, and before a flag that would swallow it
            mine = message_in(args)
            if mine:
                print(style.dim(f"Claude Code opens on one message: send yours after the reset: {mine}"))
            args = opening + args
        else:
            args += opening
        # Name the conversation ourselves, so the handoff resumes exactly this one even when
        # other Claude Code sessions are open in the same directory.
        own, picks = session_from_args(args)
        if not picks and not sub:
            own = str(uuid.uuid4())
            args = ["--session-id", own] + args
        started = time.time()
        if not sub:
            set_current(cfg, p, started)
            primed = prime_others(cfg, p, style, started)
            refresh_in_background(cfg, skip=primed, now=started)
        print(style.dim(f"→ Claude Code on {p.name} ({p.display()})"))
        rc = run_claude(claude, args, p)
        try:
            for a in prof.sync_all(cfg.profile_list()):
                print(style.dim(f"· {a}"))
        except OSError as e:
            print(style.dim(f"· sync failed: {e}"))
        if mode == "off" or sub:
            return rc
        session = own if own and transcript_path(own) else latest_session(cfg, cwds, since=started - 5)
        # after a reset even a recent reading may be from before it
        ask = resetting and cfg.settings.get("live_usage") != "never"
        snap, _ = refresh(p, cfg.settings, live=True if ask else None)
        now = time.time()
        hit = limit_hit(effective(snap, now), transcript_says_limit(session, cwds, started), cfg.settings, now)
        if hit is None:
            return rc
        limited[p.name] = hit
        rows = gather(cfg)
        action = decide(cfg, rows, style, p, mode, limited=limited, no_reset_for=reset_offered)
        resume = ["--resume", session] if session else ["--continue"]
        cut = agents_to_continue(cfg, session, since=started - 5) if action.profile else []
        if action.kind in ("switch", "start") and action.profile:
            target, claude_args = action.profile.name, carry_flags(claude_args) + resume
            pending = agents_prompt(cut, target, style)
            continue
        if action.kind == "reset" and action.profile:
            target = action.profile.name
            reset_offered.append(target)
            opening = use_reset(cfg, action, style, cut)
            if opening is None:
                return rc
            # /limit-reset needs no conversation: without one to resume, open a new one
            fresh = not session and opening[:1] and opening[0].startswith("/limit-reset")
            claude_args = carry_flags(claude_args) + ([] if fresh else resume)
            pending = opening
            limited.pop(target, None)  # it may have room again after the reset
            continue
        return rc


def use_reset(cfg: Config, action: Action, style: Style, cut: Sequence[agents.Agent] = ()) -> Optional[List[str]]:
    """Use the limit reset chosen in the menu, where the menu said it would happen.

    Returns the message Claude Code should open with: /limit-reset, which asks you to confirm, or, after
    a reset on claude.ai, the one that continues the `cut` agents (if any). None when nothing was used."""
    p = action.profile
    rs = resets.best_status(p)
    if rs is not None and rs.via_claude_code:
        print(style.dim("Opening /limit-reset in Claude Code. Nothing is used until you confirm there "
                        "(if no dialog appears, type /limit-reset)."))
        agents_hint(cut, style)
        return resets.limit_reset_arg(action.grant)
    if use_reset_on_web(p, cfg.settings, style):
        return agents_prompt(cut, p.name, style)
    return None


def use_reset_on_web(p: Profile, settings: Dict[str, Any], style: Style) -> bool:
    """Resets that Claude Code can't use are used on claude.ai: open the page, the user clicks."""
    print(f"Opening {resets.WEB_USAGE_URL}. Check it's signed in as {p.email or p.name}, then click "
          "“Reset for free” on the limit reset you want.")
    try:
        subprocess.call(["open", resets.WEB_USAGE_URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
    if not confirm("Did you use the reset?", default=False):
        print("Nothing used.")
        return False
    refresh(p, settings, live=True)  # a sharp drop in usage marks the reset as used
    return True


def split_run_args(argv: List[str], cfg: Config) -> Tuple[Dict[str, Any], str, List[str]]:
    opts: Dict[str, Any] = {"mode": None}
    i = 0
    while i < len(argv) and argv[i] in ("-y", "--yes", "--no-handoff", "--ask", "-h", "--help"):
        a = argv[i]
        if a in ("-h", "--help"):
            opts["help"] = True
        elif a in ("-y", "--yes"):
            opts["mode"] = "auto"
        elif a == "--no-handoff":
            opts["mode"] = "off"
        else:
            opts["mode"] = "ask"
        i += 1
    target = "auto"
    if i < len(argv) and not argv[i].startswith("-") and (argv[i] in cfg.profiles or argv[i] == "auto"):
        target = argv[i]
        i += 1
    if i < len(argv) and argv[i] == "--":
        i += 1
    return opts, target, argv[i:]


RUN_HELP = """usage: cas run [-y|--no-handoff|--ask] [PROFILE|auto] [--] [claude args...]

Start Claude Code on PROFILE (default: auto = the account whose quota expires soonest and
still has room). Everything after the profile goes to claude unchanged.

When Claude exits because the account hit its limit, cas shows what's left on every account
and offers to continue the same conversation on another one, to use a limit reset (through
Claude Code's own /limit-reset, which asks you to confirm), or to wait.

  -y, --yes       hand off to the next account without asking (never uses a limit reset)
  --no-handoff    just run claude
  --ask           ask before handing off (default; see `handoff` in config)
"""


def cmd_run(argv: List[str]) -> int:
    cfg = Config.load()
    opts, target, rest = split_run_args(argv, cfg)
    if opts.get("help"):
        print(RUN_HELP)
        return 0
    mode = opts["mode"] or cfg.settings.get("handoff", "ask")
    style = make_style()
    waiting_hint(cfg, style)
    try:
        return run_loop(cfg, target, rest, mode, style)
    except UnknownProfile as e:
        return die(str(e))


# `claude` subcommands that manage what cas spreads from ~/.claude to every profile (MCP servers,
# plugins) or the install itself: they keep running on ~/.claude.
HUB_SUBCOMMANDS = {"mcp", "plugin", "plugins", "install", "update", "upgrade", "doctor"}


def cmd_claude(argv: List[str]) -> int:
    """Plain `claude`, through the shell function `cas init` installs: start on the current account.

    No handoff loop and no background pings (that's `cas run`): the profile is prepared the same
    way, then claude replaces this process. An account chosen already (CLAUDE_CONFIG_DIR or
    CAS_PROFILE set, e.g. by `cas env` or inside a session) is kept.
    """
    damaged = None
    try:
        cfg = Config.load()
    except Unreadable as e:
        damaged, cfg = e, Config({})
        print(f"cas: {damaged_file(e)}\ncas: starting Claude Code without choosing an account", file=sys.stderr)
    claude = find_claude(cfg)
    args = list(argv)
    env = dict(os.environ)
    sub = args[0] if args and args[0] in CLAUDE_SUBCOMMANDS else None
    chosen = env.get("CLAUDE_CONFIG_DIR") or env.get("CAS_PROFILE") or in_claude_code()
    if not damaged and not chosen and sub not in HUB_SUBCOMMANDS:
        talk = sub is None and sys.stdin.isatty() and sys.stderr.isatty() \
            and not (has_flag(args, "-p") or has_flag(args, "--print"))
        style = Style(talk and not os.environ.get("NO_COLOR"))
        p = active_profile(cfg)
        try:
            for a in prof.prepare(p, cfg.profile_list(), cfg.settings.get("sync_mcp", True)):
                if talk:
                    print(style.dim(f"· {a}"), file=sys.stderr)
        except Exception as e:  # a failed sync must never stop claude from starting
            if talk:
                print(style.dim(f"· sync failed: {e}"), file=sys.stderr)
        if talk:
            ensure_login(p, style, interactive=True, out=sys.stderr)
        else:
            try:
                keychain.settle(p)
            except Exception:
                pass
        if p.model and sub is None and not has_flag(args, "--model"):
            args = ["--model", p.model] + args
        env = p.env(env)
        if talk:
            refresh_in_background(cfg)  # for the status line, which only reads what cas recorded
            waiting_hint(cfg, style, out=sys.stderr)
            print(style.dim(f"→ Claude Code on {p.name} ({p.display()})"), file=sys.stderr)
    try:
        os.execve(claude, [claude, *args], env)
    except OSError as e:
        return die(f"could not start {claude}: {e}")
    return 0  # unreachable: execve only returns by raising


def cmd_handoff(args: argparse.Namespace) -> int:
    cfg = Config.load()
    style = make_style()
    session = args.session or choose_session(cfg, cwd_candidates(), style)
    if not session:
        return die("no conversation found for this directory; run `cas run` instead")
    t = transcript_path(session)
    if t and open_elsewhere(cfg, session, t) and \
            not confirm(f"{session[:8]} looks still open elsewhere; if it is, both would "
                        "write to it. Continue?", default=False):
        return 1
    cut = [] if args.no_agents else agents_to_continue(cfg, session)
    src = session_profile(cfg, session)
    target = args.profile
    claude_args = list(args.claude_args or [])
    opening: Optional[List[str]] = None  # what Claude Code opens with after a reset
    if not target:
        rows = gather(cfg)
        c = picker.best([(r.profile, r.eff) for r in rows], cfg.settings, exclude={src.name} if src else ())
        src_row = next((r for r in rows if src and r.profile.name == src.name), None)
        if c:
            target = c.profile.name
            print(style.dim(f"handoff {src.name if src else '?'} → {target} · {c.reason}"))
        elif src_row and not picker.exhausted(src_row.eff, cfg.settings):
            left = "?" if src_row.eff.five_pct is None else f"{100 - src_row.eff.five_pct:.0f}%"
            print(f"No other account has room right now; {src.name}, where this conversation ran, still has "
                  f"{left} of its 5-hour window.")
            if not confirm(f"Resume it on {src.name}?", default=True):
                return 0
            target = src.name
        else:
            a = decide(cfg, rows, style, src, "ask")
            if a.kind == "reset" and a.profile:
                opening = use_reset(cfg, a, style, cut)
                if opening is None:
                    return 0
                if opening[:1] and opening[0].startswith("/limit-reset"):
                    claude_args = carry_flags(claude_args)  # it takes the place of a message
            elif a.kind not in ("switch", "start") or not a.profile:
                return 0
            target = a.profile.name
    mode = "auto" if args.yes else cfg.settings.get("handoff", "ask")
    if opening is None:
        opening = agents_prompt(cut, target, style)
    # last of the flags: the opening message comes next, and `--add-dir ../x` would take it as one more folder
    end = claude_args.index("--") if "--" in claude_args else len(claude_args)
    claude_args[end:end] = ["--resume", session]
    return run_loop(cfg, target, claude_args, mode, style, prompt=opening)


def waiting_hint(cfg: Config, style: Style, out: Any = None) -> None:
    """Say that another machine sent a conversation for this folder (cas receive continues it)."""
    if not cfg.settings.get("shared_store"):
        return
    try:
        pkgs = transfer.waiting_here(cfg.settings, os.getcwd())
    except Exception:  # an offline shared folder must not get in the way of starting claude
        return
    if pkgs:
        p = pkgs[0]
        more = f" (and {len(pkgs) - 1} more)" if len(pkgs) > 1 else ""
        print(style.warn(f"· {p.host} sent a conversation for this folder {age(time.time() - p.sent_at)}: "
                         f"“{p.label}”{more}. To continue it: exit, then cas receive"), file=out)


def cmd_reset(args: argparse.Namespace) -> int:
    cfg = Config.load()
    style = make_style()
    now = time.time()
    p = cfg.get(args.profile) if args.profile else active_profile(cfg)
    if args.set is not None:
        ends = None
        if args.expires:
            try:
                fmt = "%Y-%m-%d %H:%M" if " " in args.expires.strip() else "%Y-%m-%d"
                ends = time.mktime(time.strptime(args.expires.strip(), fmt))
                ends += 0 if " " in args.expires.strip() else 86399  # a date means: until the end of that day
            except ValueError:
                return die("--expires takes YYYY-MM-DD or 'YYYY-MM-DD HH:MM'")
        try:
            resets.set_manual(p, args.set, args.kind or "full", ends)
        except ValueError as e:
            return die(str(e))
        rs = resets.best_status(p, now)
        print(f"{p.name}: limit resets → {rs.summary(now) if rs else 'none'}")
        return 0
    snap, err = refresh(p, cfg.settings, live=True)
    row = Row(p, snap, effective(snap, now), resets.best_status(p, now), err)
    print(f"{style.bold(p.name)} ({p.display()})")
    print("  " + left_line(row, style, now))
    rs = row.resets
    via_cc = bool(rs and rs.via_claude_code)
    if err:
        print(style.dim(f"  live data unavailable: {err}"))
    unknown = rs is None or rs.maybe(now)
    if not unknown and not rs.has_any(now):
        print("No limit reset on this account: " + rs.summary(now) + ".")
        return 1
    if unknown:
        print("  cas can't see this account's limit resets (the server doesn't share them with it). " + (
            "/limit-reset in Claude Code shows them." if via_cc else
            f"claude.ai → Settings → Usage shows them; record them with: cas reset {p.name} --set N "
            "--expires YYYY-MM-DD"))
    grants = rs.usable(now) if rs else []
    for g in grants:
        notes = []
        if g.clears:
            notes.append("clears " + ", ".join(resets.WINDOW_NAMES.get(c, c) for c in g.clears))
        if g.ends_at:
            notes.append(f"use by {when(g.ends_at, now)}")
        if g.requires_limit and not g.usable_now:
            notes.append("only usable once you hit the limit")
        if g.unavailable_reason:
            notes.append(f"unavailable now: {g.unavailable_reason.replace('_', ' ')}")
        print(f"  ⟲ {g.left}× {g.name}" + (style.dim(" · " + " · ".join(notes)) if notes else ""))
    week_low = row.eff.week_pct is not None and row.eff.week_pct >= 85
    if week_low:
        print(style.warn(f"  Only {100 - row.eff.week_pct:.0f}% of the weekly limit is left "
                         f"(until {when(row.eff.week_resets, now)}): a full or weekly reset clears that too."))
    elif row.eff.five_pct is not None and row.eff.five_pct < float(cfg.settings.get("switch_threshold", 90)):
        print(style.warn(f"  This account still has {100 - row.eff.five_pct:.0f}% of its 5-hour window; "
                         "a reset is usually worth keeping for when you hit the limit."))
    others = picker.best([(r.profile, r.eff) for r in gather(cfg)], cfg.settings, exclude={p.name})
    if others:
        print(style.dim(f"  Alternative that costs nothing: {others.profile.name} ({others.reason})."))
    if not via_cc:
        if not confirm("Open claude.ai's usage page to use one? (you click Reset there)"):
            print("Nothing used.")
            return 0
        if use_reset_on_web(p, cfg.settings, style) and args.cont:
            return run_loop(cfg, p.name, ["--continue"], cfg.settings.get("handoff", "ask"), style)
        return 0
    if not confirm("Open Claude Code's /limit-reset on this account? (you confirm the reset there)"):
        print("Nothing used.")
        return 0
    grant = next((g for g in grants if g.kind == args.kind), grants[0] if grants else None) if args.kind else None
    claude_args = (["--continue"] if args.cont else []) + resets.limit_reset_arg(grant)
    return run_loop(cfg, p.name, claude_args, cfg.settings.get("handoff", "ask"), style)
