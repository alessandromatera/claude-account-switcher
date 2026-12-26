"""Command-line flags, and the small fixes of the 2026-12 review."""

import argparse
import io
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from cas import cli, launchd, resets, usage
from cas.config import Config
from tests.helpers import PRO_ACCOUNT, IsolatedHome


def run(*argv):
    """(exit code, stdout, stderr) of a cas command; a traceback fails the test."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


class Base(IsolatedHome):
    def add_profile(self, name="work"):
        self.assertEqual(run("add", name, "--no-login")[0], 0)
        p = Config.load().get(name)
        data = self.read_json(p.global_json)
        data["oauthAccount"] = dict(PRO_ACCOUNT, accountUuid=f"acct-{name}", emailAddress=f"{name}@example.com")
        self.write_json(p.global_json, data)
        return p


class SessionFlagsTest(Base):
    """cas's own flags work on either side of the account name; the rest goes to claude."""

    def parse(self, *argv):
        with mock.patch.object(cli, f"cmd_{argv[0]}", return_value=0) as cmd:
            rc, _, err = run(*argv)
        self.assertEqual(rc, 0, err)
        return cmd.call_args[0][0]

    def test_own_flags_before_or_after_the_name(self):
        for argv in (("work", "--session", "s1", "-y", "--no-agents"), ("--session=s1", "-y", "--no-agents", "work"),
                     ("-y", "work", "--no-agents", "--session", "s1")):
            for cmd in ("handoff", "receive"):
                a = self.parse(cmd, *argv)
                self.assertEqual((a.profile, a.session, a.yes, a.no_agents, a.claude_args),
                                 ("work", "s1", True, True, []), (cmd, argv))
        self.assertTrue(self.parse("receive", "work", "--list").list)
        self.assertTrue(self.parse("receive", "work", "--discard").discard)

    def test_other_flags_go_to_claude_in_order(self):
        a = self.parse("handoff", "work", "--model", "opus", "-y", "--session-id", "x", "go on")
        self.assertEqual((a.profile, a.yes, a.session, a.claude_args),
                         ("work", True, None, ["--model", "opus", "--session-id", "x", "go on"]))
        a = self.parse("handoff", "--model", "opus")
        self.assertEqual((a.profile, a.claude_args), (None, ["--model", "opus"]), "opus is not the account")
        a = self.parse("handoff", "work", "--list")
        self.assertEqual(a.claude_args, ["--list"], "only receive has --list")

    def test_double_dash_ends_cas_flags(self):
        a = self.parse("handoff", "work", "--", "-y", "--session", "x")
        self.assertEqual((a.profile, a.yes, a.session, a.claude_args), ("work", False, None, ["-y", "--session", "x"]))
        a = self.parse("handoff", "--", "work")
        self.assertEqual((a.profile, a.claude_args), (None, ["work"]))

    def test_errors_and_help(self):
        rc, _, err = run("handoff", "work", "--session")
        self.assertEqual(rc, 2)
        self.assertIn("--session", err)
        rc, out, _ = run("receive", "work", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("--discard", out)

    def test_every_option_of_the_parser_is_known(self):
        """split_claude_args must not send a flag added to the parser later to claude."""
        sub = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        for cmd, (plain, valued) in cli.OWN_FLAGS.items():
            acts = [a for a in sub.choices[cmd]._actions if a.option_strings]
            self.assertEqual(plain, {o for a in acts if a.nargs == 0 for o in a.option_strings})
            self.assertEqual(valued, {o for a in acts if a.nargs != 0 for o in a.option_strings})


class ScheduleErrorsTest(Base):
    def test_bad_times_and_days_are_normal_errors(self):
        self.add_profile()
        for cmd in (("plan",), ("schedule", "apply", "-y")):
            for flag, value in (("--start", "25:00"), ("--start", "nine"), ("--end", "10:xx"), ("--days", "foo"),
                                ("--days", "mon-")):
                with mock.patch.object(launchd, "_launchctl", side_effect=AssertionError("must not schedule")):
                    rc, _, err = run(*cmd, flag, value)
                self.assertEqual(rc, 1, (cmd, flag, value))
                self.assertIn(f"'{value}'", err)
                self.assertNotIn("invalid literal", err)
        self.assertNotEqual((Config.load().settings.get("schedule") or {}).get("start"), "25:00")

    def test_launchd_refusal_is_a_normal_error(self):
        self.add_profile()
        no = mock.Mock(returncode=5, stderr="Input/output error", stdout="")
        with mock.patch.object(launchd, "_launchctl", return_value=no), \
                mock.patch.object(launchd, "supported", return_value=True), \
                mock.patch.object(cli, "find_claude", return_value="/bin/echo"):
            rc, out, err = run("schedule", "apply", "-y")
            self.assertEqual(rc, 1)
            self.assertIn("Input/output error", err)
            self.assertIn("prime.work", err, "every account is tried")
            self.assertNotIn("✓", out)
            rc, _, err = run("rename", "work", "job")
        self.assertEqual(rc, 1)
        self.assertIn("Input/output error", err)


class ResetCountTest(Base):
    def cache(self, holds, checked_at):
        data = self.read_json(self.hub_json)
        data["unusedLimitResetStatusCache"] = {"accountUuid": "acct-hub", "holdsUnusedReset": holds,
                                               "checkedAt": int(checked_at * 1000)}
        self.write_json(self.hub_json, data)

    def test_a_newer_yes_or_no_only_replaces_a_count_it_contradicts(self):
        hub, later = Config.load().hub(), time.time() + 60
        resets.set_manual(hub, 4)
        self.cache(True, later)
        self.assertEqual(resets.best_status(hub).count(), 4, "yes says nothing against 4")
        self.cache(False, later)
        self.assertEqual(resets.best_status(hub).has_any(), False, "none left: the 4 were used elsewhere")
        resets.set_manual(hub, 0)
        self.assertEqual(resets.best_status(hub).count(), 0)
        self.cache(True, later)
        rs = resets.best_status(hub)
        self.assertEqual((rs.has_any(), rs.count()), (True, None), "a new one was granted since")


class ClaudeCacheAgeTest(Base):
    def test_usage_without_a_time_is_not_taken_as_fresh(self):
        hub = Config.load().hub()
        now = time.time()
        usage.record_snapshot(hub.name, usage.Snapshot(now - 60, "live", usage.Window(80, now + 3600),
                                                       usage.Window(10, now + 86400), "acct-hub"))
        data = self.read_json(self.hub_json)
        data["cachedUsageUtilization"] = {"accountUuid": "acct-hub", "utilization": {
            "five_hour": {"utilization": 5, "resets_at": None}, "seven_day": {"utilization": 5, "resets_at": None}}}
        self.write_json(self.hub_json, data)
        s = usage.best_snapshot(hub)
        self.assertEqual((s.source, s.five_hour.pct), ("live", 80))


class RunSubcommandTest(Base):
    def test_claude_subcommands_run_once_and_unchanged(self):
        """`cas run work mcp list` got --model in front, and could end in the limit menu."""
        self.add_profile()
        self.assertEqual(run("set", "work", "--model", "opus")[0], 0)
        now = time.time()
        usage.record_snapshot("work", usage.Snapshot(now, "live", usage.Window(100, now + 3600),
                                                     usage.Window(10, now + 86400), "acct-work"))
        with mock.patch.object(cli, "find_claude", return_value="/bin/echo"), \
                mock.patch.object(cli, "run_claude", return_value=3) as claude, \
                mock.patch.object(cli, "prime_others", return_value=[]) as prime, \
                mock.patch.object(cli, "refresh_in_background", return_value=[]), \
                mock.patch.object(cli, "set_current") as current, \
                mock.patch.object(cli, "decide", side_effect=AssertionError("no menu")):
            rc, _, _ = run("run", "work", "mcp", "list")
        self.assertEqual(rc, 3)
        self.assertEqual(claude.call_args[0][1], ["mcp", "list"])
        self.assertEqual(claude.call_args[0][2].name, "work")
        prime.assert_not_called()
        current.assert_not_called()


class AccountsCommandTest(Base):
    def test_a_path_with_spaces_is_quoted(self):
        cli.install_command(self.home / "my tools" / "bin" / "cas")
        text = (self.hub / "commands" / "accounts.md").read_text()
        quoted = f"'{self.home}/my tools/bin/cas' status"
        self.assertIn(f"!`{quoted} --plain`", text)
        self.assertIn(f"Bash({quoted}:*)", text)
