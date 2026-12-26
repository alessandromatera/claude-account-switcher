"""What's left on every account, and the choices when one hits its limit."""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import picker, resets
from .config import Config, Profile
from .ui import Style, choose, rel, when
from .usage import Effective, Snapshot, best_snapshot, effective, extra_summary, refresh


@dataclass
class Row:
    profile: Profile
    snap: Optional[Snapshot]
    eff: Effective
    resets: Optional[resets.ResetStatus]
    error: Optional[str]


def gather(cfg: Config, live: Optional[bool] = None, now: Optional[float] = None) -> List[Row]:
    rows = []
    for p in cfg.profile_list():
        if p.logged_in() and p.enabled:
            snap, err = refresh(p, cfg.settings, live)
        else:
            snap, err = best_snapshot(p), None
        t = time.time() if now is None else now
        rows.append(Row(p, snap, effective(snap, t), resets.best_status(p, t), err))
    return rows


def limit_hit(e: Effective, reported: Optional[str], settings: Dict[str, Any], now: float) -> Optional[picker.Limit]:
    """The limit an account is at, by its usage or by what Claude Code reported (usage can read lower)."""
    lim = picker.limit_of(e, settings)
    if reported and (lim is None or (reported == "seven_day" and lim.window != reported)):
        lim = picker.Limit(reported, e.week_resets if reported == "seven_day" else e.five_resets)
    if lim:
        lim.seen = now
    return lim


def left_line(r: Row, style: Style, now: float) -> str:
    e = r.eff
    if not r.profile.logged_in():
        return style.dim("not logged in")
    bits = []
    if e.five_pct is None:
        bits.append(style.dim("5h: ?"))
    else:
        left = max(0.0, 100 - e.five_pct)
        t = f"5h: {left:.0f}% left"
        if e.five_resets:
            t += f" (resets {when(e.five_resets, now)}, {rel(e.five_resets, now)})"
        elif e.window == "idle":
            t += " (no window open)"
        bits.append(style.left(left, t))
    if e.week_pct is not None:
        wl = max(0.0, 100 - e.week_pct)
        bits.append(style.left(wl, f"week: {wl:.0f}% left") + (style.dim(f" (resets {when(e.week_resets, now)})") if e.week_resets else ""))
    if r.resets:
        bits.append("limit resets: " + r.resets.summary(now))
    if r.snap and r.snap.extra:
        bits.append("credits: " + extra_summary(r.snap.extra))
    return " · ".join(bits)


@dataclass
class Action:
    kind: str  # switch | reset | wait | start
    profile: Optional[Profile] = None
    grant: Optional[resets.Grant] = None


@dataclass
class Menu:
    """What can be done at a limit."""
    options: List[Tuple[Action, str]]  # with the text shown for each
    recommended: int  # index in options
    until: Optional[float]  # when waiting ends: the current account's reset, or the first of any
    window: Optional[str] = None  # the current account's limit; None when starting with no account free


def _reset_option(rows: Sequence[Row], limits: Dict[str, picker.Limit], now: float
                  ) -> Optional[Tuple[Row, Optional[resets.Grant], bool]]:
    """The limit reset to offer: (account, grant if known, whether cas is sure there is one)."""
    unsure = None
    for r in rows:
        if not r.resets:
            continue
        need = limits[r.profile.name].window
        grants = [g for g in r.resets.usable(now) if not g.clears or need in g.clears]
        if grants:
            return r, grants[0], True
        if r.resets.count(now) is None and r.resets.has_any(now):
            return r, None, True
        if r.resets.maybe(now) and unsure is None:
            unsure = r, None, False  # /limit-reset in Claude Code, or claude.ai, will show them
    return unsure


def _reset_label(r: Row, g: Optional[resets.Grant], sure: bool, now: float) -> str:
    via_cc = bool(r.resets and r.resets.via_claude_code)
    if not sure:
        return f"check for a limit reset on {r.profile.name}: " + (
            "opens /limit-reset in Claude Code, which shows what you have and asks before using one" if via_cc
            else "opens claude.ai's usage page, where you see them and click Reset yourself")
    extra = f", {g.left} left" + (f", use by {when(g.ends_at, now)}" if g.ends_at else "") if g else ""
    return f"use {g.name if g else 'a limit reset'} on {r.profile.name}{extra}: " + (
        "opens Claude Code's /limit-reset, you confirm there" if via_cc
        else "opens claude.ai's usage page, you click Reset there")


def limit_menu(rows: Sequence[Row], settings: Dict[str, Any], current: Optional[Profile], now: float,
               limited: Optional[Dict[str, picker.Limit]] = None, no_reset_for: Sequence[str] = ()) -> Menu:
    """The options at a limit and the one to recommend. Prints nothing.

    `current`: the account that hit its limit; None when starting and no account has room.
    `limited`: accounts known to be at their limit, whatever their usage reads."""
    limited = {n: x for n, x in (limited or {}).items() if not x.over(now)}
    limits = {r.profile.name: limited.get(r.profile.name) or picker.limit_of(r.eff, settings)
              or picker.Limit("five_hour", r.eff.five_resets) for r in rows}
    cur = current.name if current else None
    ordered, blocked = picker.rank([(r.profile, r.eff) for r in rows], settings, {cur, *limited})
    # `blocked` leaves out the excluded accounts: the current one and those that hit their limit earlier
    waiting = [r for r in rows if r.profile.name == cur or any(b.profile is r.profile for b in blocked)
               or (r.profile.name in limited and r.profile.enabled)]
    reset = _reset_option([r for r in waiting if r.profile.name not in no_reset_for and cur in (None, r.profile.name)],
                          limits, now)
    if cur:
        until = limits[cur].until
    else:
        soon = picker.soonest_unblock(blocked)
        until = soon.until if soon else None

    options: List[Tuple[Action, str]] = []
    if ordered:
        alt = ordered[0]
        options.append((Action("switch", alt.profile),
                        f"{'continue this conversation on' if cur else 'start on'} {alt.profile.name} ({alt.reason})"))
    if reset:
        options.append((Action("reset", reset[0].profile, reset[1]), _reset_label(*reset, now)))
    # Nothing to switch to: Claude Code can still be opened (to read the conversation, queue the next
    # prompt, see its own reset time) on the account that frees up first, instead of leaving you at a prompt.
    openable = [] if ordered else [r.profile for r in waiting if r.profile.logged_in()]
    if openable:
        first = min(openable, key=lambda p: limits[p.name].until or float("inf"))
        at = limits[first.name].until
        options.append((Action("start", first),
                        f"open Claude Code on {first.name} anyway and wait" + (f" for {when(at, now)}" if at else "")))
    options.append((Action("wait"), "do nothing" if not cur else
                    "stop here and wait" + (f" for {when(until, now)}" if until else "")))

    # Switching is free. A reset is for a long wait, or when it would expire anyway, and never one cas
    # can't confirm exists. Otherwise wait, in Claude Code if possible.
    rec = len(options) - (2 if openable else 1)
    if ordered:
        rec = 0
    elif reset and reset[2]:
        ends = reset[1].ends_at if reset[1] else None
        if until is None or until - now > 45 * 60 or (ends is not None and ends < until + 3600):
            rec = 0
    return Menu(options, rec, until, limits[cur].window if cur else None)


def decide(cfg: Config, rows: List[Row], style: Style, current: Optional[Profile], mode: str,
           now: Optional[float] = None, limited: Optional[Dict[str, picker.Limit]] = None,
           no_reset_for: Sequence[str] = ()) -> Action:
    """At a limit: show what's left everywhere, then switch account, use a limit reset, or wait."""
    now = time.time() if now is None else now
    menu = limit_menu(rows, cfg.settings, current, now, limited, no_reset_for)
    at = f"{when(menu.until, now)} ({rel(menu.until, now)})" if menu.until else ""
    if current:
        print()
        print(style.warn(f"⚠ {current.name} reached its {resets.WINDOW_NAMES[menu.window]} limit") +
              (f" · resets {at}" if at else ""))
    else:
        print(style.warn("⚠ Every account is at its limit") + (f" · first one frees up {at}" if at else ""))
    print("What's left:")
    w = max(len(r.profile.name) for r in rows)
    for r in rows:
        print(f"  {r.profile.name.ljust(w)}  {left_line(r, style, now)}")

    first = menu.options[0][0]
    if mode == "auto" and first.kind == "switch":
        print(style.dim(f"handoff: auto → {first.profile.name}"))
        return first
    if not sys.stdin.isatty():
        print("Options:")
        for _, label in menu.options:
            print(f"  - {label}")
        return Action("wait")
    print()
    idx = choose([label + (style.good(" (recommended)") if i == menu.recommended else "")
                  for i, (_, label) in enumerate(menu.options)], f"Choose 1-{len(menu.options)}", menu.recommended)
    return Action("wait") if idx is None else menu.options[idx][0]
