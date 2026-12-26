"""`cas ping`, `cas plan` and `cas schedule`: open 5-hour windows, now or at set times."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from . import keychain, launchd, planner
from . import profiles as prof
from .background import _log
from .claudecode import find_claude
from .config import SCRIPT, Config, Profile, cas_home, home, logs_dir
from .ui import confirm, die, when
from .usage import FIVE_HOURS, Snapshot, Window, best_snapshot, effective, record_snapshot, refresh

PING_PROMPT = "Reply with exactly one word: ok"
PING_SETTLE_WAITS = (0, 3, 5, 10)  # seconds before each try at reading the window a ping opened


def cmd_ping(args: argparse.Namespace) -> int:
    cfg = Config.load()
    names = [p.name for p in cfg.profile_list() if p.enabled and p.logged_in()] if args.profile == "all" else [args.profile]
    rc = 0
    for n in names:
        ok = do_ping(cfg, cfg.get(n), args.model, args.force, args.scheduled)
        rc = rc or (0 if ok else 1)
    return rc


def schedule_settings(cfg: Config) -> Dict[str, Any]:
    return dict(cfg.settings.get("schedule") or {})


def scheduled_profiles(cfg: Config, sch: Dict[str, Any]) -> List[str]:
    names = sch.get("profiles")
    if names:
        return [n for n in names if n in cfg.profiles]
    return [p.name for p in cfg.profile_list() if p.enabled and p.logged_in()]


def build_plan(cfg: Config, sch: Dict[str, Any]) -> Tuple[Dict[str, List[int]], int, int, List[int]]:
    start, end = planner.parse_hhmm(sch["start"]), planner.parse_hhmm(sch["end"])
    pl = planner.plan(scheduled_profiles(cfg, sch), start, end, sch.get("strategy", "stagger"),
                      int(sch.get("first_reset_after_min", 120)), int(sch.get("min_useful_min", 60)))
    return pl, start, end, planner.parse_days(sch.get("days", "mon-fri"))


def do_ping(cfg: Config, p: Profile, model: Optional[str], force: bool, scheduled: bool) -> bool:
    s = cfg.settings
    now = time.time()
    if scheduled:
        pl, start, end, days = build_plan(cfg, schedule_settings(cfg))
        if not planner.worth_pinging(time.localtime(now), days, pl.get(p.name, []), start, end):
            _log(f"{p.name}: skipped (outside scheduled hours; the Mac was probably asleep)")
            return True
    if not p.logged_in():
        _log(f"{p.name}: not logged in, cannot open a window (cas login {p.name})")
        return False
    try:
        login, fixed = keychain.settle(p)
    except Exception:
        login, fixed = None, []
    for a in fixed:
        _log(f"{p.name}: {a}")
    if login is not None and login.stranded:
        _log(f"{p.name}: its login is in the macOS Keychain, which is locked; cannot open a window "
             "(unlock it with `security unlock-keychain`)")
        return False
    snap, _ = refresh(p, s)
    e = effective(snap, now)
    if not force and e.window == "active" and e.five_resets and e.five_resets - now > 10 * 60:
        _log(f"{p.name}: window already open until {when(e.five_resets)}; nothing to do")
        return True
    claude = find_claude(cfg)
    model = model or s.get("prime_model", "haiku")
    workdir = cas_home() / "ping-workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    if not p.is_hub:
        prof.ensure_links(p)
    attempts = [
        [claude, "-p", PING_PROMPT, "--model", model, "--tools", "", "--no-session-persistence",
         "--strict-mcp-config", "--disable-slash-commands"],
        [claude, "-p", PING_PROMPT, "--model", model, "--no-session-persistence"],
    ]
    ok, detail, form = False, "", ""
    for form, cmd in zip(("minimal", "fallback"), attempts):
        try:
            r = subprocess.run(cmd, env=p.env(), cwd=str(workdir), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as ex:
            detail = str(ex)
            continue
        if r.returncode == 0:
            ok, detail = True, (r.stdout.strip().splitlines() or [""])[-1][:60]
            break
        detail = (r.stderr.strip() or r.stdout.strip()).splitlines()[-1:] or ["exit %d" % r.returncode]
        detail = detail[0][:200]
        if re.search(r"log ?in|auth|credential", detail, re.I):
            break
    if not ok:
        _log(f"{p.name}: ping failed: {detail}")
        return False
    if e.window != "active":
        five = Window(pct=e.five_pct or 0.0, resets_at=time.time() + FIVE_HOURS)
    else:
        five = Window(e.five_pct, e.five_resets)
    record_snapshot(p.name, Snapshot(time.time(), "ping", five, Window(e.week_pct, e.week_resets),
                                     p.account_uuid, snap.extra if snap else None))
    if s.get("live_usage") != "never":
        # The ping refreshed the token: get the exact reset. The usage endpoint takes a few seconds
        # to count the ping, and a reading taken before that is dropped (record_snapshot), so ask
        # again until one shows the window.
        for wait in PING_SETTLE_WAITS:
            time.sleep(wait)
            _, err = refresh(p, s, live=True)
            cur = best_snapshot(p)
            if err or cur is None or cur.source != "ping":
                break
    snap2 = best_snapshot(p)
    e2 = effective(snap2)
    _log(f"{p.name}: window open (model {model}, {form} flags, reply '{detail}'), resets {when(e2.five_resets)}")
    return True


def _schedule_from_args(cfg: Config, args: argparse.Namespace) -> Dict[str, Any]:
    sch = schedule_settings(cfg)
    if args.start:
        sch["start"] = args.start
    if args.end:
        sch["end"] = args.end
    if args.days:
        sch["days"] = args.days
    if args.strategy:
        sch["strategy"] = args.strategy
    if args.profiles:
        sch["profiles"] = [x.strip() for x in args.profiles.split(",") if x.strip()]
    if args.first_reset_after is not None:
        sch["first_reset_after_min"] = _minutes(args.first_reset_after)
    if args.min_useful is not None:
        sch["min_useful_min"] = _minutes(args.min_useful)
    try:
        build_plan(cfg, sch)
    except ValueError as e:
        raise SystemExit(die(str(e)))
    return sch


def _minutes(v: str) -> int:
    v = str(v).strip().lower()
    m = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m?)?", v)
    if not m or not (m.group(1) or m.group(2)):
        raise SystemExit(die(f"bad duration '{v}' (e.g. 90, 90m, 2h, 1h30m)"))
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def print_plan(cfg: Config, sch: Dict[str, Any]) -> Dict[str, List[int]]:
    pl, start, end, days = build_plan(cfg, sch)
    if not pl:
        print("No logged-in profiles to schedule. Add one with: cas add <name>")
        return pl
    dn = ",".join(planner.DAY_NAMES[d] for d in days)
    print(f"Work hours {sch['start']}–{sch['end']} on {dn} · strategy {sch.get('strategy')} · "
          f"first reset {sch.get('first_reset_after_min')} min after start · model {cfg.settings.get('prime_model')}")
    print()
    print(planner.render(pl, start, end))
    print()
    for name, anchors in pl.items():
        wins = ", ".join(f"{planner.fmt_hhmm(a)}–{planner.fmt_hhmm(a + planner.WINDOW_MIN)}" for a in anchors)
        print(f"  {name}: windows {wins or '-'}")
    return pl


def cmd_plan(args: argparse.Namespace) -> int:
    cfg = Config.load()
    print_plan(cfg, _schedule_from_args(cfg, args))
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    cfg = Config.load()
    if args.action == "remove":
        gone = launchd.remove_all() if launchd.supported() else []
        print("Removed: " + (", ".join(gone) if gone else "nothing scheduled"))
        return 0
    if args.action == "show":
        inst = launchd.installed() if launchd.supported() else {}
        if not inst:
            print("No pings scheduled. Preview a plan with `cas plan`, install it with `cas schedule apply`.")
            return 0
        for name, entries in inst.items():
            byday: Dict[str, List[str]] = {}
            for e in entries:
                byday.setdefault(f"{e['Hour']:02d}:{e['Minute']:02d}", []).append(planner.DAY_NAMES[e["Weekday"] % 7])
            print(f"{name}: " + "; ".join(f"{t} ({','.join(d)})" for t, d in sorted(byday.items())))
        print(f"Logs: {logs_dir()}")
        return 0

    sch = _schedule_from_args(cfg, args)
    cfg.settings["schedule"] = sch
    pl = print_plan(cfg, sch)
    if not pl:
        return 1
    if not launchd.supported():
        print("\nlaunchd is macOS only. Add these lines with `crontab -e` instead:")
        _, _, _, days = build_plan(cfg, sch)
        for name, anchors in pl.items():
            for e in planner.calendar_entries(anchors, days):
                print(f"{e['Minute']} {e['Hour']} * * {e['Weekday']} {shlex.quote(str(SCRIPT))} ping {name} --scheduled")
        cfg.save()
        return 0
    if not args.yes and not confirm("\nInstall these pings as launchd jobs?", default=True):
        return 1
    cfg.save()
    _, _, _, days = build_plan(cfg, sch)
    python = shutil.which("python3") or sys.executable
    claude = find_claude(cfg)
    path_env = ":".join(dict.fromkeys([os.path.dirname(claude), os.path.dirname(python), str(home() / ".local/bin"),
                                       "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    rc = 0
    for name, anchors in pl.items():
        entries = planner.calendar_entries(anchors, days)
        if entries:
            try:
                path = launchd.install(name, entries, python, str(SCRIPT), path_env)
            except RuntimeError as e:
                rc = die(f"{name} not scheduled: {e}")
                continue
            print(f"✓ {name}: {len(entries)} pings/week → {path.name}")
    for name in set(launchd.installed()) - set(pl):
        launchd.remove(name)
        print(f"✓ removed old schedule for {name}")
    first = min((a for v in pl.values() for a in v), default=None)
    if first is not None:
        wake = planner.fmt_hhmm(first - 3)
        print(f"\nIf the Mac sleeps at {planner.fmt_hhmm(first)}, the ping runs when it wakes. To wake it on time "
              f"(needs admin, plugged in):\n  sudo pmset repeat wakeorpoweron MTWRFSU {wake}:00")
    return rc
