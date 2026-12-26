"""At the limit: which account to go on with, for how long to avoid one, and how a reset gets used."""

import io
import json
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from cas import cli, picker, resets, usage
from cas.config import DEFAULT_SETTINGS, Config, Profile
from cas.usage import Effective
from tests.helpers import PRO_ACCOUNT, IsolatedHome

HOUR = 3600.0
DAY = 24 * HOUR


class FreesUpTest(unittest.TestCase):
    def test_both_windows_used_up_frees_up_at_the_later_reset(self):
        """It counted as free at its 5-hour reset, days before the weekly one."""
        now = time.time()
        both = Effective(five_pct=100, five_resets=now + HOUR, week_pct=99, week_resets=now + 3 * DAY, window="active")
        five = Effective(five_pct=100, five_resets=now + 4 * HOUR, week_pct=20, week_resets=now + DAY, window="active")
        with mock.patch.object(Profile, "logged_in", lambda self: True):
            _, blocked = picker.rank([(Profile("both"), both), (Profile("five"), five)], dict(DEFAULT_SETTINGS))
        self.assertEqual([(b.profile.name, b.until) for b in blocked], [("five", now + 4 * HOUR), ("both", now + 3 * DAY)])
        self.assertIn("weekly", blocked[1].reason)


class LimitBase(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        for target, value in (("prime_others", []), ("refresh_in_background", []), ("find_claude", "claude"),
                              ("ensure_login", None)):
            p = mock.patch.object(cli, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        # any way to start the real claude or open a browser fails the test
        p = mock.patch.object(cli.subprocess, "call", side_effect=AssertionError("must not start anything"))
        p.start()
        self.addCleanup(p.stop)

    def add_profile(self, name="work"):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["add", name, "--no-login"]), 0)
        p = Config.load().get(name)
        data = self.read_json(p.global_json)
        data["oauthAccount"] = dict(PRO_ACCOUNT, accountUuid=f"acct-{name}", emailAddress=f"{name}@example.com")
        self.write_json(p.global_json, data)
        return p

    def config(self):
        cfg = Config.load()
        cfg.settings["live_usage"] = "never"
        return cfg

    def reading(self, name, five, five_in, week=10.0, week_in=3 * DAY, at=None):
        """What the account's usage reads, `*_in` seconds from now."""
        at = self.now if at is None else at
        snap = usage.Snapshot(at, "live", usage.Window(five, self.now + five_in),
                              usage.Window(week, self.now + week_in), "acct-hub" if name == "default" else f"acct-{name}")

        def put(st):
            st["usage"] = snap.to_dict()
        usage.change_state(name, put)

    def say_limit(self, session, text):
        d = self.hub / "projects" / cli.sanitize(cli.cwd_candidates()[0])
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{session}.jsonl").write_text(json.dumps(
            {"type": "assistant", "isApiErrorMessage": True, "message": {"content": text}}) + "\n")

    def loop(self, cfg, steps, mode="auto", target="default", args=(), answers=None):
        """run_loop with claude replaced by `steps`, one function(args) per start. Returns (starts, output)."""
        starts, steps = [], list(steps)

        def claude(_claude, args, p):
            starts.append((p.name, list(args)))
            self.assertTrue(steps, f"one start too many: {starts}")
            steps.pop(0)(args)
            return 0
        answers = list(answers or [])
        with mock.patch.object(cli, "run_claude", claude), \
                mock.patch("sys.stdin.isatty", return_value=bool(answers)), \
                mock.patch("builtins.input", side_effect=lambda *_: answers.pop(0)), \
                redirect_stdout(io.StringIO()) as out:
            cli.run_loop(cfg, target, list(args), mode, cli.Style(False))
        return starts, out.getvalue()


class LimitExpiresTest(LimitBase):
    def test_an_account_whose_window_reset_is_offered_again(self):
        """An account that hit its limit stayed excluded for the whole run, however long it lasted."""
        self.add_profile()

        def first(_):
            self.reading("default", 95, HOUR)
            self.reading("work", 10, 2 * HOUR)

        def hours_later(_):
            self.now += 2 * HOUR
            clock.return_value = self.now
            self.reading("work", 96, 4 * HOUR)
        with mock.patch("time.time", return_value=self.now) as clock:
            starts, out = self.loop(self.config(), [first, hours_later, lambda _: self.reading("default", 5, 5 * HOUR)])
        self.assertEqual([s[0] for s in starts], ["default", "work", "default"], out)

    def test_not_handed_back_before_its_reset_when_its_usage_reads_lower(self):
        self.add_profile()

        def first(args):
            self.reading("default", 60, HOUR)  # below the threshold, yet Claude Code reported the limit
            self.reading("work", 10, 2 * HOUR)
            self.say_limit(args[1], "You've hit your session limit")
        starts, out = self.loop(self.config(), [first, lambda _: self.reading("work", 96, 4 * HOUR)])
        self.assertEqual([s[0] for s in starts], ["default", "work"], out)

    def test_a_reported_weekly_limit_lasts_until_the_weekly_reset(self):
        self.add_profile()

        def first(args):
            self.reading("default", 60, HOUR, week=90, week_in=2 * DAY)
            self.reading("work", 10, 2 * HOUR)
            self.say_limit(args[1], "You've hit your weekly limit · resets Monday")

        def hours_later(_):
            self.now += 2 * HOUR
            clock.return_value = self.now
            self.reading("work", 96, 4 * HOUR)
        with mock.patch("time.time", return_value=self.now) as clock:
            starts, out = self.loop(self.config(), [first, hours_later])
        self.assertEqual([s[0] for s in starts], ["default", "work"], out)
        self.assertNotIn("handoff: auto → default", out)

    def test_without_a_known_reset_time_the_limit_lasts_one_window(self):
        lim = picker.Limit("five_hour", None, seen=self.now)
        self.assertFalse(lim.over(self.now + 4 * HOUR))
        self.assertTrue(lim.over(self.now + 5 * HOUR))
        self.assertFalse(picker.Limit("seven_day", None, seen=self.now).over(self.now + 6 * DAY))


class OpenAndWaitTest(LimitBase):
    def test_opens_on_the_account_that_frees_up_first_even_if_it_hit_its_limit_in_this_run(self):
        """It offered a 4 h wait on the current account with another one free in 30 minutes."""
        self.add_profile()

        def first(_):
            self.reading("default", 95, HOUR / 2)
            self.reading("work", 10, 2 * HOUR)
        starts, out = self.loop(self.config(), [first, lambda _: self.reading("work", 95, 4 * HOUR), lambda _: None],
                                mode="ask", answers=["1", "", "2"])
        self.assertEqual([s[0] for s in starts], ["default", "work", "default"], out)
        self.assertIn(f"open Claude Code on default anyway and wait for {cli.when(self.now + HOUR / 2)}", out)

    def test_the_menu_describes_the_limit_claude_code_reported(self):
        def first(args):
            self.reading("default", 60, HOUR, week=90, week_in=2 * DAY)
            self.say_limit(args[1], "You've hit your weekly limit")
            resets.record("default", resets.parse_status({"eligible": True, "grants": [
                {"id": "g1", "resets_left": 1, "clears": ["five_hour"], "type": "session"}]}))
        _, out = self.loop(self.config(), [first], mode="ask")
        self.assertIn("default reached its weekly limit", out)
        self.assertIn(f"stop here and wait for {cli.when(self.now + 2 * DAY)}", out)
        self.assertNotIn("use 5-hour reset", out, "it wouldn't clear the weekly limit")
