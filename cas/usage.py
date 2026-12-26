"""Per-account usage: where it comes from, how fresh it is, and what it means right now.

Sources, freshest wins:
  statusline  Claude Code passes rate_limits.five_hour/seven_day to the status line command on
              every refresh; `cas statusline` records them for the profile it runs under.
  claude      Claude Code caches the /api/oauth/usage response as `cachedUsageUtilization`
              in each config dir's .claude.json.
  live        cas calls GET /api/oauth/usage itself with the profile's OAuth token (read from
              where Claude Code keeps it, never printed; an expired one is renewed: renew.py).
  ping        after a priming ping, cas records that a window just opened.

A window whose reset time has passed is treated as reset (0%), so an account idle for
5+ hours shows as fresh even if nothing refreshed its data.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__, renew
from .config import Profile, change_json, read_json, state_dir

FIVE_HOURS = 5 * 3600
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


# --------------------------------------------------------------------------- parsing

def parse_time(v: Any) -> Optional[float]:
    """ISO-8601 string, epoch seconds or epoch milliseconds -> epoch seconds."""
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        return x / 1000.0 if x > 1e11 else x
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"\d+(\.\d+)?", s):
            return parse_time(float(s))
        s = s.replace("Z", "+00:00").replace("z", "+00:00")
        m = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", s)
        if m:
            frac = m.group(2)
            frac = (frac[:7]).ljust(7, "0") if frac else ""
            s = m.group(1) + frac + m.group(3)
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


@dataclass
class Window:
    pct: Optional[float] = None
    resets_at: Optional[float] = None


@dataclass
class Snapshot:
    fetched_at: float
    source: str
    five_hour: Window = field(default_factory=Window)
    seven_day: Window = field(default_factory=Window)
    account_uuid: Optional[str] = None
    # Extra usage ("usage credits" that cover you past the plan limits, if you enable them):
    # {"enabled": bool, "limit": float, "used": float, "currency": "USD", "disabled_reason": str|None}
    extra: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> Optional["Snapshot"]:
        try:
            return cls(
                fetched_at=float(d["fetched_at"]),
                source=str(d.get("source", "?")),
                five_hour=Window(**(d.get("five_hour") or {})),
                seven_day=Window(**(d.get("seven_day") or {})),
                account_uuid=d.get("account_uuid"),
                extra=d.get("extra") if isinstance(d.get("extra"), dict) else None,
            )
        except (KeyError, TypeError, ValueError):
            return None


def parse_extra_usage(d: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(d, dict):
        return None
    try:
        scale = 10 ** int(d.get("decimal_places") or 0)
        limit = d.get("monthly_limit")
        used = d.get("used_credits")
        return {
            "enabled": bool(d.get("is_enabled")),
            "limit": float(limit) / scale if isinstance(limit, (int, float)) else None,
            "used": float(used) / scale if isinstance(used, (int, float)) else None,
            "currency": d.get("currency") or "USD",
            "disabled_reason": d.get("disabled_reason"),
        }
    except (TypeError, ValueError):
        return None


def extra_summary(extra: Optional[Dict[str, Any]]) -> str:
    if not extra:
        return "?"
    sym = "$" if extra.get("currency") == "USD" else f"{extra.get('currency')} "
    if not extra.get("enabled"):
        why = extra.get("disabled_reason")
        return "off" + (f" ({why.replace('_', ' ')})" if why else "")
    limit, used = extra.get("limit"), extra.get("used")
    if limit is None:
        return "on"
    return f"{sym}{max(0.0, limit - (used or 0)):.2f} of {sym}{limit:.2f} left"


def _window(d: Any) -> Optional[Window]:
    if not isinstance(d, dict):
        return None
    pct = d.get("utilization", d.get("used_percentage"))
    pct = float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None
    return Window(pct, parse_time(d.get("resets_at")))


def snapshot_from_api(data: Any, source: str, fetched_at: Optional[float] = None,
                      account_uuid: Optional[str] = None) -> Optional[Snapshot]:
    """Shape of /api/oauth/usage (and of the status line's rate_limits object)."""
    if not isinstance(data, dict):
        return None
    five, seven = _window(data.get("five_hour")), _window(data.get("seven_day"))
    if five is None and seven is None:
        return None
    return Snapshot(fetched_at or time.time(), source, five or Window(), seven or Window(), account_uuid,
                    parse_extra_usage(data.get("extra_usage")))


def snapshot_from_claude_cache(profile: Profile) -> Optional[Snapshot]:
    data = profile.account_data()
    cached = data.get("cachedUsageUtilization")
    if not isinstance(cached, dict):
        return None
    acct = (data.get("oauthAccount") or {}).get("accountUuid")
    if cached.get("accountUuid") and acct and cached["accountUuid"] != acct:
        return None  # cache belongs to a previous login
    fetched = parse_time(cached.get("fetchedAtMs"))
    if not fetched:
        return None  # of unknown age: it would pass for the newest reading forever
    return snapshot_from_api(cached.get("utilization"), "claude", fetched, cached.get("accountUuid") or acct)


# --------------------------------------------------------------------------- state

def state_path(name: str):
    return state_dir() / f"{name}.json"


def load_state(name: str) -> Dict[str, Any]:
    st = read_json(state_path(name), {})
    return st if isinstance(st, dict) else {}


def change_state(name: str, change: Callable[[Dict[str, Any]], Any], quick: bool = False) -> bool:
    """The only way to write a state file: see config.change_json."""
    return change_json(state_path(name), change, quick)


def update_state(name: str, **kv: Any) -> None:
    change_state(name, lambda st: st.update(kv))


RESET_DEBOUNCE_S = 600  # one reset can show up as several drops while readings settle
PING_SETTLE_S = 120  # the usage endpoint takes a few seconds to count the window a ping opened


def _repeats_older(old: Snapshot, snap: Snapshot) -> bool:
    """A status line reading that is older than `old`, whatever its time says.

    Claude Code gives the status line the numbers of that session's last response, however long
    ago that was, and runs it again on its own (when a window resets, for one). So a session left
    idle reports this morning's usage as if it were now. Within a window usage only grows, unless
    a limit reset was used, and the status line alone can't tell the two apart: a reading that
    went down is dropped, and the usage endpoint says which it was (statusline.refresh_usage).
    One case is clear: any use counts in both windows, so if only the week went down, it was reset.
    """
    if old.account_uuid and snap.account_uuid and old.account_uuid != snap.account_uuid:
        return False
    o5, n5 = old.five_hour.resets_at, snap.five_hour.resets_at
    if o5 is not None and n5 is None:
        return True  # Claude Code leaves out a window that has ended: its last response predates that
    if old.source == "ping" and n5 is not None and n5 > old.fetched_at:
        return False  # the window the ping opened: its end was only a guess (now + 5h)
    if o5 is not None and n5 is not None and abs(n5 - o5) >= 120:
        return n5 < o5  # windows follow each other: the later one is the newer reading
    o_pct, n_pct = old.five_hour.pct, snap.five_hour.pct
    if o5 is not None and o_pct is not None and n_pct is not None and n_pct >= o_pct and reset_used(old, snap):
        return False
    for o, n in ((old.five_hour, snap.five_hour), (old.seven_day, snap.seven_day)):
        if o.resets_at is None or n.resets_at is None:
            continue
        if n.resets_at < o.resets_at - 120:
            return True
        if n.resets_at < o.resets_at + 120 and o.pct is not None and n.pct is not None and n.pct < o.pct - 1:
            return True  # (1 point: the sources round differently)
    return False


def record_snapshot(name: str, snap: Snapshot, quick: bool = False) -> bool:
    """Keep `snap` as this account's latest reading, unless it is older or stale. True if kept."""
    uses: List[Tuple[str, float, float]] = []
    kept = change_state(name, lambda st: _apply_snapshot(st, snap, uses), quick)
    if kept and uses:
        from . import resetlog  # it takes the state lock too, so only once ours is released

        resetlog.note_use(*uses[0])
    return kept


def _apply_snapshot(st: Dict[str, Any], snap: Snapshot, uses: List[Tuple[str, float, float]]) -> bool:
    """Put `snap` in `st`; False to leave it as it is. A reset it shows was used is added to `uses`
    as (account, before, after): it happened between these two readings."""
    old = Snapshot.from_dict(st["usage"]) if isinstance(st.get("usage"), dict) else None
    if old is not None and old.fetched_at > snap.fetched_at:
        return False
    cleared = [float(w) for w in st.get("reset_windows") or []]
    r = snap.five_hour.resets_at
    if snap.source == "live":
        # The endpoint knows: a window it reports was not cleared, whatever an earlier reading suggested.
        if r is not None and any(abs(r - w) < 120 for w in cleared):
            cleared = [w for w in cleared if abs(r - w) >= 120]
            st["reset_windows"] = cleared
    elif r is not None and r > snap.fetched_at and any(abs(r - w) < 120 for w in cleared):
        # Still describes the window a reset cleared: a stale reading (the status line repeats
        # Claude Code's last response headers until its next request). Recording it would flip
        # usage back up and make the next fresh reading look like another reset.
        return False
    if snap.source == "statusline" and old is not None and _repeats_older(old, snap):
        return False
    if (old is not None and old.source == "ping" and r is None and old.five_hour.resets_at is not None
            and old.five_hour.resets_at > snap.fetched_at and snap.fetched_at - old.fetched_at < PING_SETTLE_S):
        # Taken before the usage endpoint counted the ping that just opened a window: it shows no
        # 5-hour window yet. Recording it would replace the window the ping opened with "5h: ?"
        # until something fetched again.
        return False
    if snap.extra is None and old is not None and old.extra is not None:
        snap.extra = old.extra  # the status line doesn't carry credits; keep the last known
    used = old is not None and reset_used(old, snap)
    count_it = used and snap.fetched_at - float(st.get("last_reset_at") or 0) > RESET_DEBOUNCE_S
    if used:
        st["last_reset_at"] = snap.fetched_at
        o5, n5 = old.five_hour.resets_at, snap.five_hour.resets_at
        if o5 is not None and (n5 is None or abs(n5 - o5) >= 120):  # only when it tells old and new apart
            st["reset_windows"] = (cleared + [o5])[-5:]
    st["usage"] = snap.to_dict()
    account = snap.account_uuid or (old.account_uuid if old is not None else None)
    if count_it and account:
        uses.append((account, old.fetched_at, snap.fetched_at))
    return True


def reset_used(old: Snapshot, new: Snapshot) -> bool:
    """Usage fell sharply while its window was still open: a limit reset was used."""
    for o, n in ((old.five_hour, new.five_hour), (old.seven_day, new.seven_day)):
        still_open = o.resets_at is not None and o.resets_at - new.fetched_at > 600
        if still_open and o.pct is not None and n.pct is not None and n.pct + 15 <= o.pct:
            return True
    return False


def best_snapshot(profile: Profile) -> Optional[Snapshot]:
    candidates = []
    st = load_state(profile.name)
    if isinstance(st.get("usage"), dict):
        s = Snapshot.from_dict(st["usage"])
        if s:
            candidates.append(s)
    c = snapshot_from_claude_cache(profile)
    if c:
        candidates.append(c)
    acct = profile.account_uuid
    if acct:
        candidates = [s for s in candidates if not s.account_uuid or s.account_uuid == acct]
    if not candidates:
        return None
    candidates.sort(key=lambda s: s.fetched_at, reverse=True)
    best = candidates[0]
    if best.extra is None:  # the status line carries no credit info; borrow the latest known
        best.extra = next((s.extra for s in candidates if s.extra is not None), None)
    return best


# --------------------------------------------------------------------------- effective view

@dataclass
class Effective:
    five_pct: Optional[float] = None
    five_resets: Optional[float] = None
    week_pct: Optional[float] = None
    week_resets: Optional[float] = None
    window: str = "unknown"  # active | idle | unknown
    age: Optional[float] = None
    source: Optional[str] = None
    estimated: bool = False

    @property
    def headroom(self) -> Optional[float]:
        return None if self.five_pct is None else max(0.0, 100.0 - self.five_pct)


def effective(snap: Optional[Snapshot], now: Optional[float] = None) -> Effective:
    now = time.time() if now is None else now
    if snap is None:
        return Effective()
    e = Effective(age=max(0.0, now - snap.fetched_at), source=snap.source)
    f, w = snap.five_hour, snap.seven_day
    if f.resets_at is not None and f.resets_at <= now:
        e.five_pct, e.five_resets, e.window, e.estimated = 0.0, None, "idle", True
    elif f.resets_at is not None:
        e.five_pct, e.five_resets, e.window = f.pct, f.resets_at, "active"
    elif f.pct is not None:
        e.five_pct, e.window = f.pct, ("idle" if f.pct <= 0 else "active")
    if w.resets_at is not None and w.resets_at <= now:
        e.week_pct, e.week_resets, e.estimated = 0.0, None, True
    else:
        e.week_pct, e.week_resets = w.pct, w.resets_at
    return e


# --------------------------------------------------------------------------- live fetch

def read_oauth(profile: Profile) -> Optional[Dict[str, Any]]:
    """The profile's claudeAiOauth credentials, or None. Never logged by cas."""
    _, data = renew.read_store(profile)
    oauth = (data or {}).get("claudeAiOauth")
    return oauth if isinstance(oauth, dict) else None


def fetch_live(profile: Profile, timeout: float = 8.0, renew_login: bool = True
               ) -> Tuple[Optional[Snapshot], Optional[str]]:
    oauth = read_oauth(profile)
    if not oauth or not oauth.get("accessToken"):
        from . import keychain

        login = keychain.check(profile)
        if login is not None and login.stranded:
            return None, "login is in the locked Keychain (security unlock-keychain)"
        return None, "not logged in"
    exp = parse_time(oauth.get("expiresAt"))
    if exp is not None and exp < time.time() + 60:
        if not renew_login:
            return None, "token expired (Claude Code renews it next time it runs on this account; renew_logins)"
        oauth, why = renew.renew(profile)
        if oauth is None:
            return None, f"token expired, not renewed: {why}"
    headers = {
        "Authorization": f"Bearer {oauth['accessToken']}",
        "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json",
        "User-Agent": f"claude-account-switcher/{__version__}",
    }
    data, err, asked_resets = None, None, False
    # `cedar_ember=1` adds the limit-reset status block; fall back to the plain call if refused.
    for url in (USAGE_URL + "?cedar_ember=1", USAGE_URL):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
                data = json.load(resp)
            asked_resets = "cedar_ember" in url
            break
        except urllib.error.HTTPError as e:
            err = f"usage endpoint answered HTTP {e.code}"
            if e.code in (401, 403):
                break
        except (urllib.error.URLError, OSError, ValueError) as e:
            err = f"usage endpoint unreachable ({e.__class__.__name__})"
            break
    if data is None:
        return None, err
    now = time.time()
    snap = snapshot_from_api(data, "live", now, profile.account_uuid)
    if snap is None:
        return None, "usage endpoint returned no plan limits"
    if not record_snapshot(profile.name, snap):
        snap = best_snapshot(profile) or snap  # the reading was stale: hand back what was kept
    if asked_resets and isinstance(data, dict) and "cedar_ember" in data:
        from . import resets  # local import: resets depends on this module

        status = resets.parse_status(data.get("cedar_ember"), now, "live")
        if status is None and data.get("cedar_ember") is None:
            status = resets.ResetStatus(fetched_at=now, source="live", eligible=False,
                                        ineligible_reason="none offered")
        if status is not None:
            resets.record(profile.name, status)
    return snap, None


def live_due(snap: Optional[Snapshot], settings: Dict[str, Any], now: Optional[float] = None) -> bool:
    """Whether `live_usage` says to fetch live data, given the best reading cas has."""
    mode = settings.get("live_usage", "auto")
    now = time.time() if now is None else now
    return mode == "always" or (
        mode == "auto" and (snap is None or now - snap.fetched_at > settings.get("live_max_age_s", 300))
    )


def refresh(profile: Profile, settings: Dict[str, Any], live: Optional[bool] = None
            ) -> Tuple[Optional[Snapshot], Optional[str]]:
    """Best snapshot, fetching live data when settings (or `live`) say so."""
    snap = best_snapshot(profile)
    if live is None:
        live = live_due(snap, settings)
    if not live or not profile.logged_in():
        return snap, None
    fresh, err = fetch_live(profile, renew_login=bool(settings.get("renew_logins", True)))
    return (fresh or snap), err
