"""config.json and the state files: nothing that was in them may be lost."""

import contextlib
import io
import json
from unittest import mock

from cas import cli, resetlog
from cas.config import Config, Unreadable, config_path

from .helpers import IsolatedHome


class DamagedConfigTest(IsolatedHome):
    BROKEN = '{"profiles": {"work": {"config_dir": "/x"}'

    def damage(self, text=BROKEN):
        config_path().parent.mkdir(parents=True, exist_ok=True)
        config_path().write_text(text)

    def run_cas(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("sys.stdin", io.StringIO(stdin)):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_missing_file_means_defaults(self):
        self.assertEqual(list(Config.load().profiles), ["default"])

    def test_damaged_file_is_an_error_not_an_empty_config(self):
        for text in (self.BROKEN, "", "null", "[]", '{"profiles": []}', '{"profiles": {"a": 1}}',
                     '{"settings": "x"}'):
            with self.subTest(text):
                self.damage(text)
                with self.assertRaises(Unreadable) as cm:
                    Config.load()
                self.assertIn(str(config_path()), str(cm.exception))

    def test_commands_stop_and_leave_the_file_alone(self):
        self.damage()
        for argv in (["add", "new", "--no-login"], ["list"], ["init"], ["run", "work"], ["_refresh", "work"]):
            with self.subTest(argv):
                with mock.patch("cas.cli.run_claude", side_effect=AssertionError("must not start claude")):
                    rc, _, err = self.run_cas(*argv)
                self.assertEqual(rc, 1)
                self.assertIn(str(config_path()), err)
                self.assertEqual(config_path().read_text(), self.BROKEN)

    def test_plain_claude_still_starts(self):
        self.damage()
        with mock.patch("cas.cli.find_claude", return_value="/bin/claude"), \
                mock.patch("os.execve") as run, mock.patch("cas.cli.refresh_in_background"):
            _, out, err = self.run_cas("claude", "-p", "hi")
        self.assertEqual(run.call_args[0][:2], ("/bin/claude", ["/bin/claude", "-p", "hi"]))
        self.assertNotIn("CLAUDE_CONFIG_DIR", run.call_args[0][2])
        self.assertEqual(out, "")
        self.assertIn(str(config_path()), err)

    def test_status_line_prints_one_line(self):
        self.damage()
        rc, out, _ = self.run_cas("statusline", stdin="{}")
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("config.json", out)

    def test_hook_is_silent(self):
        self.damage()
        self.assertEqual(self.run_cas("sync", "--hook", stdin="{}"), (0, "", ""))

    def test_recording_a_reset_survives_damage_during_a_run(self):
        self.damage()
        resetlog.note_use("acct", 1, 2)
        self.assertEqual(json.loads(resetlog._local_path().read_text())["acct"]["uses"], [[1.0, 2.0]])
