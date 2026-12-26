"""Conversations on this machine: which one to continue, how it ended, and the agents it left unfinished."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import agents, renew
from .config import Config, Profile, home, hub_dir
from .transcripts import project_dir, read_entries
from .ui import Style, age, choose
from .usage import load_state, parse_time, update_state


def cwd_candidates() -> List[str]:
    out = [os.getcwd()]
    pwd = os.environ.get("PWD")
    if pwd and pwd not in out:
        out.append(pwd)
    return out


def latest_session(cfg: Config, cwds: Sequence[str], since: Optional[float] = None) -> Optional[str]:
    cands: List[Tuple[float, str]] = []
    for p in cfg.profile_list():
        last = load_state(p.name).get("last_session") or {}
        if last.get("id") and last.get("cwd") in cwds and (since is None or float(last.get("ts", 0)) >= since):
            cands.append((float(last.get("ts", 0)), last["id"]))
    for cwd in cwds:
        d = project_dir(cwd)
        if d.is_dir():
            for f in d.glob("*.jsonl"):
                try:
                    m = f.stat().st_mtime
                except OSError:
                    continue
                if since is None or m >= since:
                    cands.append((m, f.stem))
    return max(cands)[1] if cands else None


def session_from_args(args: Sequence[str]) -> Tuple[Optional[str], bool]:
    """(session id these claude args will use, whether they already pick a session)."""
    picks, sid = False, None
    for i, a in enumerate(args):
        key, _, val = a.partition("=")
        if key in ("-c", "--continue", "--fork-session"):
            picks, sid = True, None
            if key == "--fork-session":
                return None, True
        elif key in ("-r", "--resume", "--session-id"):
            picks = True
            nxt = val or (args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith("-") else "")
            sid = nxt or None
    return sid, picks


def session_profile(cfg: Config, session: str) -> Optional[Profile]:
    """The account a conversation last ran on, from what the status line recorded."""
    best: Optional[Tuple[float, Profile]] = None
    for p in cfg.profile_list():
        st = load_state(p.name)
        seen = []
        if (st.get("last_session") or {}).get("id") == session:
            seen.append(float(st["last_session"].get("ts", 0)))
        recent = st.get("recent_sessions")
        if isinstance(recent, dict) and session in recent:
            seen.append(float(recent[session]))
        if seen and (best is None or max(seen) > best[0]):
            best = (max(seen), p)
    if best:
        return best[1]
    last = global_state().get("last_profile")
    return cfg.profiles.get(last) if last in cfg.profiles else None


def transcript_path(session: str) -> Optional[Path]:
    hits = list((hub_dir() / "projects").glob(f"*/{session}.jsonl"))
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def first_prompt(path: Path, limit: int = 60) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(200), fh):
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "user":
                    continue
                content = (obj.get("message") or {}).get("content")
                if isinstance(content, list):
                    content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                text = " ".join(str(content or "").split())
                if text and not text.startswith("<"):
                    return text[:limit] + ("…" if len(text) > limit else "")
    except OSError:
        pass
    return "(no prompt)"


def sessions_here(cwds: Sequence[str], within_s: float = 86400) -> List[Tuple[float, str, Path]]:
    """(last activity, id, transcript) of this directory's conversations, newest first."""
    now, seen, out = time.time(), set(), []
    for cwd in cwds:
        d = project_dir(cwd)
        if not d.is_dir():
            continue
        for f in d.glob("*.jsonl"):
            try:
                m = f.stat().st_mtime
            except OSError:
                continue
            if now - m <= within_s and f.stem not in seen:
                seen.add(f.stem)
                out.append((m, f.stem, f))
    return sorted(out, reverse=True)


def choose_session(cfg: Config, cwds: Sequence[str], style: Style) -> Optional[str]:
    """The conversation to hand off: ask when several in this directory were used recently."""
    recent = sessions_here(cwds)
    if not recent:
        return latest_session(cfg, cwds)
    now = time.time()
    busy = [r for r in recent if now - r[0] < 6 * 3600]
    if len(busy) <= 1 or not sys.stdin.isatty():
        if len(busy) > 1:
            print(style.dim(f"{len(busy)} recent conversations here; taking the latest ({recent[0][1][:8]}). "
                            "Pick another with --session <id>."))
        return recent[0][1]
    print("Conversations in this directory:")
    idx = choose([f"{sid[:8]}  {age(now - m):>8}  {first_prompt(path)}" +
                  (style.warn(" · open right now?") if now - m < 90 else "") for m, sid, path in busy])
    return None if idx is None else busy[idx][1]


def transcript_says_limit(session: Optional[str], cwds: Sequence[str], since: float) -> Optional[str]:
    """The window (five_hour | seven_day) whose limit stopped the session, as Claude Code reported it, if any."""
    if not session:
        return None
    found = transcript_path(session)
    for f in ([found] if found else [project_dir(c) / f"{session}.jsonl" for c in cwds]):
        if not f.exists():
            continue
        try:
            last = read_entries(f, 256 * 1024)[-80:]
        except OSError:
            return None
        for obj in reversed(last):
            ts = parse_time(obj.get("timestamp"))
            if ts is not None and ts < since:
                continue
            if agents.limit_error(obj):
                return agents.limit_window(obj)
            if agents.answered(obj):
                return None  # it went on after any earlier limit
    return None


def agents_to_continue(cfg: Config, session: Optional[str], since: Optional[float] = None) -> List[agents.Agent]:
    """The agents a closed session stopped (by its end or by the limit), for the next one to continue.

    `since`: when that session started; unknown, an hour before the conversation's last message."""
    if not session or not cfg.settings.get("resume_agents", True):
        return []
    t = transcript_path(session)
    if t is None:
        return []
    try:
        found = agents.session_agents(t)
        if found and since is None:
            since = agents.last_at(t) - agents.HANDOFF_WINDOW_S
        return agents.cut_off(found, since or 0)
    except OSError:
        return []


def agents_prompt(cut: Sequence[agents.Agent], account: Optional[str], style: Style,
                  machine: Optional[str] = None) -> List[str]:
    """The opening message that has Claude continue `cut` on `account`, or here after a move from
    `machine` (none when there are none)."""
    if not cut:
        return []
    n = len(cut)
    where = "here" if machine else f"on {account}"
    print(style.dim(f"· {n} agent{'s' if n != 1 else ''} stopped before finishing; Claude continues "
                    f"{'them' if n != 1 else 'it'} {where}: " + ", ".join(a.name() for a in cut)))
    return [agents.resume_prompt(cut, account, machine)]


def global_state() -> Dict[str, Any]:
    return load_state("_global")


def set_global(**kv: Any) -> None:
    update_state("_global", **kv)


def agents_hint(cut: Sequence[agents.Agent], style: Style) -> None:
    """The session opens on /limit-reset, not on a prompt: say how to get the stopped agents going."""
    if cut:
        n = len(cut)
        print(style.dim(f"{n} agent{'s' if n != 1 else ''} stopped before finishing "
                        f"({', '.join(a.name() for a in cut)}). After the reset, ask Claude to continue "
                        f"{'them' if n != 1 else 'it'} with SendMessage."))


def last_activity(t: Path) -> float:
    """When a conversation, or one of its unfinished agents, last wrote to disk."""
    try:
        own = t.stat().st_mtime
    except OSError:
        return 0.0
    return max([own] + [a.mtime() for a in agents.session_agents(t) if not a.finished])


def open_elsewhere(cfg: Config, session: str, t: Path) -> bool:
    """Whether a conversation may still be open in a running Claude Code, so that carrying it on
    would make two writers. Claude Code keeps `<config dir>/sessions/<pid>.json` for every running
    session: with that, the answer is exact (your own handover, moments after you exit, is not
    "open"). Without it (an older Claude Code), a transcript written in the last 90s counts as open."""
    seen = False
    for d in [p.dir for p in cfg.profile_list()] + [hub_dir()]:
        running = renew.claude_running(d, session)
        if running:
            return True
        seen = seen or running is not None
    return False if seen else time.time() - last_activity(t) < 90


def short_path(p: Path) -> str:
    h, s = str(home()).rstrip("/"), str(p)
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s


def size_text(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 100_000 else f"{max(1, round(n / 1000))} kB"


def find_transcript(session: str) -> Tuple[Optional[str], Optional[Path]]:
    """(full id, transcript) of a conversation on this machine, from its id or the start of it."""
    t = transcript_path(session)
    if t:
        return session, t
    hits = {p.stem: p for p in (hub_dir() / "projects").glob(f"*/{glob_escape(session)}*.jsonl")}
    if len(hits) == 1:
        sid = next(iter(hits))
        return sid, transcript_path(sid)
    return None, None


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)
