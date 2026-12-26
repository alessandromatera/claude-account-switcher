"""config.json and the state files: nothing that was in them may be lost."""

import contextlib
import fcntl
import io
import json
import threading
import time
from unittest import mock

from cas import cli, current, resetlog, resets, statusline, usage
from cas.config import Config, Unreadable, config_path, state_dir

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


class StateTest(IsolatedHome):
    def snap(self, at, pct=10):
        return usage.Snapshot(at, "live", usage.Window(pct, at + 3600), usage.Window(5, at + 86400), "acct-hub")

    @contextlib.contextmanager
    def held(self):
        """Another process is in the middle of writing a state file (or was stopped there)."""
        state_dir().mkdir(parents=True, exist_ok=True)
        with open(state_dir() / ".lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield

    def test_simultaneous_writers_all_survive(self):
        n, now = 25, time.time()
        cfg = Config.load()
        status = resets.parse_status({"eligible": False, "ineligible_reason": "surface"})

        def session(i):
            statusline._record(cfg.hub(), {"session_id": f"s{i}", "cwd": "/x"}, now + i)

        writers = [lambda i: usage.update_state("default", **{f"k{i}": i}),
                   session,
                   lambda i: usage.record_snapshot("default", self.snap(now + i)),
                   lambda i: resets.record("default", status),
                   lambda i: resetlog.note_use("acct-hub", i, i + 0.5),
                   lambda i: cli.set_global(**{f"g{i}": i}),
                   lambda i: current.set_current(cfg, cfg.hub(), now + i)]
        errors = []

        def work(f):
            try:
                for i in range(n):
                    f(i)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=work, args=(f,)) for f in writers]
        with mock.patch("cas.config.LOCK_QUICK_S", 30):  # so that no write is skipped here
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        st, glob = usage.load_state("default"), usage.load_state("_global")
        self.assertEqual([i for i in range(n) if f"k{i}" not in st], [])
        self.assertEqual([i for i in range(n) if f"s{i}" not in st["recent_sessions"]], [])
        self.assertEqual(st["usage"]["fetched_at"], now + n - 1)
        self.assertIn("resets", st)
        self.assertEqual([i for i in range(n) if f"g{i}" not in glob], [])
        self.assertEqual(glob["last_profile_at"], now + n - 1)
        self.assertEqual(len(resetlog._load_local()["acct-hub"]["uses"]), n)

    def test_status_line_skips_the_write_rather_than_wait(self):
        cfg, now = Config.load(), time.time()
        data = {"session_id": "s", "cwd": "/x", "rate_limits": {
            "five_hour": {"used_percentage": 40, "resets_at": now + 3600}}}
        with self.held():
            t = time.time()
            out = statusline.main(json.dumps(data), cfg)
            self.assertLess(time.time() - t, 2)
        self.assertTrue(out)
        self.assertEqual(usage.load_state("default"), {})
        statusline.main(json.dumps(data), cfg)
        self.assertEqual(usage.load_state("default")["last_session"]["id"], "s")

    def test_a_stuck_writer_does_not_block_a_command_forever(self):
        with self.held(), mock.patch("cas.config.LOCK_WAIT_S", 0.2):
            usage.update_state("default", a=1)
        self.assertEqual(usage.load_state("default"), {"a": 1})

    def test_damaged_state_file_is_kept_aside(self):
        path = resetlog._local_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"acct": {"set": {"count": 4')
        resetlog.note_use("acct", 1, 2)
        self.assertEqual((path.parent / "_resets.json.broken").read_text(), '{"acct": {"set": {"count": 4')
        self.assertEqual(self.read_json(path)["acct"]["uses"], [[1.0, 2.0]])
