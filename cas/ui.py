"""What cas's output and questions have in common: colours, tables, times, yes/no and numbered menus."""

from __future__ import annotations

import os
import re
import sys
import time
from typing import List, Optional, Sequence

from .config import Unreadable


# --------------------------------------------------------------------------- colours and tables

def left_color(left: float) -> str:
    """The colour of what's left of a limit, in percent."""
    return "32" if left > 40 else ("33" if left > 15 else "31")


class Style:
    def __init__(self, enabled: bool):
        self.on = enabled

    def c(self, code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if self.on else s

    def dim(self, s: str) -> str:
        return self.c("2", s)

    def bold(self, s: str) -> str:
        return self.c("1", s)

    def warn(self, s: str) -> str:
        return self.c("33", s)

    def bad(self, s: str) -> str:
        return self.c("31", s)

    def good(self, s: str) -> str:
        return self.c("32", s)

    def left(self, left: Optional[float], s: str) -> str:
        if left is None:
            return self.dim(s)
        return self.c(left_color(left), s)


def make_style(plain: bool = False) -> Style:
    return Style(not plain and sys.stdout.isatty() and not os.environ.get("NO_COLOR"))


ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def vlen(s: str) -> int:
    return len(ANSI_RE.sub("", s))


def table(rows: List[List[str]], gap: int = 2) -> str:
    widths = [max(vlen(r[i]) for r in rows) for i in range(len(rows[0]))]
    out = []
    for r in rows:
        out.append((" " * gap).join(cell + " " * (widths[i] - vlen(cell)) for i, cell in enumerate(r)).rstrip())
    return "\n".join(out)


# --------------------------------------------------------------------------- times

def when(ts: Optional[float], now: Optional[float] = None) -> str:
    """`14:20` today, `Fri 22:00` later in the week, `Dec 5` after that."""
    if not ts:
        return "-"
    now = time.time() if now is None else now
    lt, ln = time.localtime(ts + 30), time.localtime(now)  # to the nearest minute
    if lt.tm_yday == ln.tm_yday and lt.tm_year == ln.tm_year:
        return time.strftime("%H:%M", lt)
    if ts - now < 6 * 86400:
        return time.strftime("%a %H:%M", lt)
    return time.strftime("%b %d", lt).replace(" 0", " ")


def day_or_time(ts: Optional[float], now: float) -> str:
    """`14:20` for later today, `Dec 5` otherwise: for dates that are days away."""
    if not ts:
        return "?"
    lt = time.localtime(ts)
    if ts - now < 20 * 3600 and lt.tm_yday == time.localtime(now).tm_yday:
        return time.strftime("%H:%M", lt)
    return time.strftime("%b %d", lt).replace(" 0", " ")


def hhmm(ts: Optional[float]) -> str:
    return time.strftime("%H:%M", time.localtime(ts + 30)) if ts else "?"  # to the nearest minute


def rel(ts: Optional[float], now: Optional[float] = None) -> str:
    if not ts:
        return ""
    now = time.time() if now is None else now
    d = int(ts - now)
    if d <= 60:
        return "now"
    h, m = divmod(d // 60, 60)
    if h >= 48:
        return f"in {h // 24}d"
    return f"in {h}h{m:02d}m" if h else f"in {m}m"


def age(sec: Optional[float]) -> str:
    if sec is None:
        return "no data"
    sec = int(sec)
    if sec < 90:
        return f"{sec}s ago"
    if sec < 5400:
        return f"{sec // 60}m ago"
    if sec < 172800:
        return f"{sec // 3600}h ago"
    return f"{sec // 86400}d ago"


# --------------------------------------------------------------------------- questions

def confirm(question: str, default: bool = False) -> bool:
    if not sys.stdin.isatty():
        return default
    hint = "[Y/n]" if default else "[y/N]"
    try:
        ans = input(f"{question} {hint} ").strip().lower()
    except EOFError:
        return default
    return default if not ans else ans in ("y", "yes", "s", "si", "sì")


def choose(labels: Sequence[str], question: str = "Which one?", default: int = 0) -> Optional[int]:
    """Show a numbered menu and return the index of the choice, None for an answer that isn't on it."""
    for i, label in enumerate(labels, 1):
        print(f"  [{i}] {label}")
    try:
        ans = input(f"{question} (Enter = {default + 1}): ").strip()
    except EOFError:
        ans = ""
    try:
        idx = int(ans) - 1 if ans else default
    except ValueError:
        return None
    return idx if 0 <= idx < len(labels) else None


def die(msg: str, code: int = 1) -> int:
    print(f"cas: {msg}", file=sys.stderr)
    return code


def damaged_file(e: Unreadable) -> str:
    return f"can't read {e}. Nothing was written to it: repair it, or restore it from a backup"
