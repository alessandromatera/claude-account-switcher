"""Work cas starts and doesn't wait for: refreshing every account's usage, opening windows on the others."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

from . import picker
from .config import SCRIPT, Config, Profile, logs_dir
from .ui import Style
from .usage import best_snapshot, change_state, effective, live_due, load_state, refresh, update_state


def prime_others(cfg: Config, target: Profile, style: Style, now: Optional[float] = None) -> List[str]:
    """Background-ping every other account with no open window, so its clock starts now.

    It can't hurt: the ping is one tiny message and only goes to accounts whose window is closed,
    and an earlier window start means an earlier reset if you switch to that account later.
    """
    if not cfg.settings.get("prime_others_on_start", True):
        return []
    now = time.time() if now is None else now
    started = []
    for q in cfg.profile_list():
        if q.name == target.name or not q.enabled or not q.logged_in():
            continue
        e = effective(best_snapshot(q), now)
        if e.window == "active" or picker.exhausted(e, cfg.settings):
            continue
        last = load_state(q.name).get("prime_spawned_at", 0)
        if now - float(last) < 600:  # one already on its way
            continue
        log = logs_dir() / f"prime-{q.name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(log, "a") as fh:
                subprocess.Popen([sys.executable, str(SCRIPT), "ping", q.name], stdin=subprocess.DEVNULL,
                                 stdout=fh, stderr=subprocess.STDOUT, start_new_session=True, env=os.environ.copy())
        except OSError as ex:
            print(style.dim(f"· could not open {q.name}'s window: {ex}"))
            continue
        update_state(q.name, prime_spawned_at=now)
        started.append(q.name)
    if started:
        print(style.dim(f"· opening the 5-hour window of {', '.join(started)} in the background "
                        "(its reset comes sooner if you switch; prime_others_on_start)"))
    return started


def refresh_in_background(cfg: Config, skip: Sequence[str] = (), now: Optional[float] = None) -> List[str]:
    """Bring out-of-date usage up to date without waiting for it (`live_usage` decides what is).

    Runs when a session starts and from the status line during it: the status line only reads what
    cas has recorded, so its `next:` would otherwise show "?" or a percentage from long ago. An
    account is fetched at most once per `live_max_age_s`, even when its fetch fails.
    """
    now = time.time() if now is None else now
    gap = float(cfg.settings.get("live_max_age_s", 300))

    def waited(spawned: Dict[str, Any], names: Sequence[str]) -> List[str]:
        return [n for n in names if now - float(spawned.get(n) or 0) >= gap]

    due = waited(load_state("_refresh"), [q.name for q in cfg.profile_list()
                                          if q.enabled and q.logged_in() and q.name not in skip
                                          and live_due(best_snapshot(q), cfg.settings, now)])
    if not due:
        return []

    def claim(spawned: Dict[str, Any]) -> bool:
        due[:] = waited(spawned, due)  # another session's status line may have just started it
        spawned.update({n: now for n in due})
        return bool(due)

    if not change_state("_refresh", claim, quick=True):
        return []  # nothing left to do, or another writer is busy: the next status line tries again
    log = logs_dir() / "refresh.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "w") as fh:  # only the last run: this happens every time a session starts
            subprocess.Popen([sys.executable, str(SCRIPT), REFRESH_CMD, *due], stdin=subprocess.DEVNULL,
                             stdout=fh, stderr=subprocess.STDOUT, start_new_session=True, env=os.environ.copy())
    except OSError:
        return []
    return due


REFRESH_CMD = "_refresh"  # internal: the background half of refresh_in_background


def cmd_refresh(names: Sequence[str]) -> int:
    cfg = Config.load()
    for n in names:
        p = cfg.profiles.get(n)
        if p is None or not p.logged_in():
            continue
        _, err = refresh(p, cfg.settings)  # checks again: another process may have just done it
        if err:
            _log(f"{p.name}: {err}")
    return 0


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)
