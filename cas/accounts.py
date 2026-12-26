"""Commands about the accounts: status, use, add, login, remove, set, rename."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Optional

from . import keychain, launchd, picker, transfer
from . import profiles as prof
from .claudecode import find_claude, in_claude_code
from .config import NAME_RULES, Config, Profile, cas_home, profiles_root, state_dir, state_lock, valid_name
from .current import active_profile, get_current, set_current
from .limits import Row, gather
from .sessions import global_state, set_global
from .shellhook import shell_hook_installed
from .ui import Style, age, confirm, die, make_style, rel, table, when
from .usage import extra_summary


def print_status(cfg: Config, rows: List[Row], style: Style, now: float, mark_current: bool) -> None:
    cur = cfg.current() if mark_current else None
    head = ["", "PROFILE", "ACCOUNT", "PLAN", "5-HOUR LEFT", "WEEKLY LEFT", "LIMIT RESETS", "CREDITS", "DATA"]
    out = [[style.dim(h) for h in head]]
    for r in rows:
        p, e = r.profile, r.eff
        if not p.logged_in():
            five = week = style.dim("-")
        else:
            if e.five_pct is None:
                five = style.dim("?")
            else:
                left = max(0.0, 100 - e.five_pct)
                tail = f" until {when(e.five_resets, now)}" if e.five_resets else (" idle" if e.window == "idle" else "")
                five = style.left(left, f"{left:.0f}%") + style.dim(tail)
            if e.week_pct is None:
                week = style.dim("?")
            else:
                wl = max(0.0, 100 - e.week_pct)
                week = style.left(wl, f"{wl:.0f}%") + style.dim(f" until {when(e.week_resets, now)}" if e.week_resets else "")
        rs = r.resets.summary(now, short=True) if r.resets else style.dim("?")
        if r.resets and r.resets.has_any(now):
            rs = style.c("36", rs)
        credits = extra_summary(r.snap.extra).split(" (")[0] if r.snap and r.snap.extra else style.dim("?")
        data = style.dim(f"{e.source} {age(e.age)}" if e.source else "no data")
        if r.error and p.logged_in():
            data += style.dim(" · live: " + r.error.split(" (")[0])
        name = p.name + ("" if p.enabled else style.dim(" (off)"))
        out.append(["*" if cur and cur.name == p.name else " ", style.bold(name),
                    p.email or style.dim("not logged in"), p.plan, five, week, rs, credits, data])
    print(table(out))

    ordered, blocked = picker.rank([(r.profile, r.eff) for r in rows], cfg.settings,
                                   prefer=active_profile(cfg).name)
    print()
    if ordered:
        c = ordered[0]
        print(f"Next up: {style.bold(c.profile.name)} · {c.reason}")
    else:
        print(style.warn("No account has room right now."))
    for b in blocked:
        if b.reason == "not logged in":
            print(style.dim(f"  {b.profile.name}: not logged in → cas login {b.profile.name}"))
            continue
        msg = f"  {b.profile.name}: {b.reason}" + (f", resets {when(b.until, now)} ({rel(b.until, now)})" if b.until else "")
        row = next(r for r in rows if r.profile.name == b.profile.name)
        if row.resets and row.resets.has_any(now):
            msg += style.c("36", f" · limit reset available → cas reset {b.profile.name}")
        elif row.resets and row.resets.maybe(now):
            msg += style.dim(f" · may have a limit reset → cas reset {b.profile.name}")
        print(msg)
    if any(r.resets and r.resets.has_any(now) for r in rows):
        print(style.dim("Limit resets are only used when you ask: `cas reset <profile>` opens /limit-reset or "
                        "claude.ai's usage page, and you confirm there."))
    if shell_hook_installed():
        p, where = get_current(cfg)
        print(style.dim(f"A fresh `claude` starts on {(p or cfg.hub()).name}, the account cas last used"
                        + (f" on {where}" if where else "") + " (`cas run` picks the best one)."))
    waiting = transfer.pending(cfg.settings) if cfg.settings.get("shared_store") else []
    if waiting:
        n = len(waiting)
        print(style.c("36", f"{n} conversation{'s' if n != 1 else ''} sent from your other machines "
                            f"wait{'s' if n == 1 else ''} here: cas receive --list"))


def cmd_use(args: argparse.Namespace) -> int:
    """Make `profile` the current account without starting a session (on every machine, with cas share)."""
    cfg = Config.load()
    p = cfg.get(args.profile)
    if not p.enabled:
        return die(f"{p.name} is turned off (cas set {p.name} --enable)")
    if not p.logged_in():
        return die(f"{p.name} is not logged in (cas login {p.name})")
    set_current(cfg, p)
    where = " on all your machines" if cfg.settings.get("shared_store") else ""
    print(f"A fresh `claude` now starts on {p.name}{where}; sessions already open stay on their account.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = Config.load()
    live = True if args.live else (False if args.no_live else None)
    now = time.time()
    rows = gather(cfg, live, now)
    if args.json:
        out = []
        for r in rows:
            out.append({
                "profile": r.profile.name,
                "email": r.profile.email,
                "plan": r.profile.plan,
                "logged_in": r.profile.logged_in(),
                "five_hour": {"used_pct": r.eff.five_pct, "left_pct": r.eff.headroom, "resets_at": r.eff.five_resets,
                              "window": r.eff.window},
                "seven_day": {"used_pct": r.eff.week_pct, "resets_at": r.eff.week_resets},
                "limit_resets": r.resets.to_dict() if r.resets else None,
                "limit_resets_left": r.resets.count(now) if r.resets else None,
                "extra_usage": r.snap.extra if r.snap else None,
                "source": r.eff.source,
                "age_s": r.eff.age,
                "error": r.error,
            })
        c = picker.best([(r.profile, r.eff) for r in rows], cfg.settings, prefer=active_profile(cfg).name)
        print(json.dumps({"profiles": out, "next": c.profile.name if c else None,
                          "current": active_profile(cfg).name}, indent=2))
        return 0
    style = make_style(args.plain)
    print_status(cfg, rows, style, now, mark_current=in_claude_code() or bool(os.environ.get("CAS_PROFILE")))
    return 0


def cmd_pick(args: argparse.Namespace) -> int:
    cfg = Config.load()
    rows = gather(cfg)
    c = picker.best([(r.profile, r.eff) for r in rows], cfg.settings, exclude=args.exclude or (),
                    prefer=active_profile(cfg).name)
    if not c:
        return 1
    print(c.profile.name)
    return 0


def cmd_env(args: argparse.Namespace) -> int:
    cfg = Config.load()
    p = cfg.get(args.profile) if args.profile else active_profile(cfg)
    if p.config_dir is None:
        print("unset CLAUDE_CONFIG_DIR")
    else:
        print(f"export CLAUDE_CONFIG_DIR={shlex.quote(str(p.config_dir))}")
    print(f"export CAS_PROFILE={shlex.quote(p.name)}")
    return 0


def _login(cfg: Config, p: Profile, email: Optional[str]) -> int:
    claude = find_claude(cfg)
    cmd = [claude, "auth", "login", "--claudeai"] + (["--email", email] if email else [])
    print(f"Logging in profile '{p.name}'. A browser window opens: sign in with the account for this profile.")
    print("Tip: if the browser is already signed in to another Claude account, open the printed URL in a "
          "private window.")
    rc = subprocess.call(cmd, env=p.env())
    acct = p.oauth_account()
    if not acct.get("accountUuid"):
        print("Login did not complete. Retry with: cas login " + p.name)
        return rc or 1
    print(f"✓ {p.name}: {acct.get('emailAddress')} ({p.plan})")
    try:
        for a in keychain.settle(p)[1]:
            print(f"· {a}")
    except Exception:
        pass
    dup = [q.name for q in cfg.profile_list() if q.name != p.name and q.account_uuid == acct.get("accountUuid")]
    if dup:
        print(f"⚠ This is the same account as profile(s): {', '.join(dup)}. Sharing quota gains nothing; "
              f"log in with a different account: cas login {p.name}")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    cfg = Config.load()
    name = args.name.lower()
    if not valid_name(name):
        return die(f"profile names: {NAME_RULES}")
    if name in cfg.profiles:
        return die(f"profile '{name}' already exists (re-login with: cas login {name})")
    config_dir = Path(os.path.abspath(profiles_root() / name))
    p = Profile(name=name, config_dir=config_dir, label=args.label, model=args.model)
    for a in prof.create_dir(p):
        print(f"· {a}")
    cfg.put(p)
    cfg.save()
    print(f"Profile '{name}' created at {config_dir}")
    if args.no_login:
        print(f"Log in later with: cas login {name}")
        return 0
    return _login(cfg, p, args.email)


def cmd_login(args: argparse.Namespace) -> int:
    cfg = Config.load()
    p = cfg.get(args.name)
    if not p.is_hub:
        prof.create_dir(p)
    return _login(cfg, p, args.email)


def cmd_remove(args: argparse.Namespace) -> int:
    cfg = Config.load()
    p = cfg.get(args.name)
    if p.is_hub:
        return die("the hub profile (~/.claude) can't be removed")
    if not args.yes and not confirm(f"Remove profile '{p.name}' ({p.display()})?"):
        return 1
    launchd.remove(p.name)
    if args.purge:
        try:
            subprocess.call([find_claude(cfg), "auth", "logout"], env=p.env())
        except SystemExit:
            pass
        d = p.config_dir
        if d and d.exists() and profiles_root() in d.parents:
            for item in d.iterdir():  # unlink shared-dir symlinks first so nothing in the hub is touched
                if item.is_symlink():
                    item.unlink()
            shutil.rmtree(d)
        for f in (state_dir() / f"{p.name}.json",):
            if f.exists():
                f.unlink()
        shutil.rmtree(cas_home() / "sync-base" / p.name, ignore_errors=True)
    cfg.remove(p.name)
    cfg.save()
    print(f"Removed '{p.name}'" + (" and its files" if args.purge else f" (files kept in {p.config_dir})"))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    cfg = Config.load()
    p = cfg.get(args.name)
    if args.label is not None:
        p.label = args.label or None
    if args.model is not None:
        p.model = args.model or None
    if args.enable:
        p.enabled = True
    if args.disable:
        p.enabled = False
    cfg.put(p)
    cfg.save()
    if args.rename_hub:
        if not p.is_hub:
            return die("--rename-hub only applies to the hub profile; use: cas rename OLD NEW")
        return rename_profile(cfg, p.name, args.rename_hub.lower())
    print("ok")
    return 0


def rename_profile(cfg: Config, old: str, new: str) -> int:
    """Rename a profile. Its config dir stays where it is, so the login (keyed by that path) survives."""
    p = cfg.get(old)
    if new == old:
        print("nothing to do")
        return 0
    if not valid_name(new):
        return die(f"profile names: {NAME_RULES}")
    if new in cfg.profiles:
        return die(f"'{new}' is already a profile")
    moved = []
    try:
        if launchd.supported() and launchd.rename(old, new):
            moved.append("schedule")
    except RuntimeError as e:
        return die(f"'{old}' not renamed: {e}")
    cfg.rename(old, new)
    cfg.save()
    with state_lock():
        for src, dst in ((state_dir() / f"{old}.json", state_dir() / f"{new}.json"),
                         (cas_home() / "sync-base" / old, cas_home() / "sync-base" / new)):
            if src.exists() and not dst.exists():
                src.rename(dst)
    if global_state().get("last_profile") == old:
        set_global(last_profile=new)
    where = "~/.claude" if p.is_hub else str(p.config_dir)
    print(f"Renamed '{old}' → '{new}' ({p.email or 'not logged in'}; files stay in {where})"
          + (f"; moved its {', '.join(moved)}" if moved else ""))
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    return rename_profile(Config.load(), args.old, args.new.lower())
