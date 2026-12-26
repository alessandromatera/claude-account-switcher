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
