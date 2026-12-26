import io
import json
import os
import subprocess
import time
import unittest
import urllib.error
from unittest import mock

from cas import renew, usage
from cas.config import Config
from tests.helpers import IsolatedHome

GOT = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 28800,
       "scope": "user:inference user:profile"}


def login(expires_at, **extra):
    return {"claudeAiOauth": dict({"accessToken": "old-access", "refreshToken": "old-refresh",
                                   "expiresAt": int(expires_at * 1000), "scopes": ["user:inference", "user:profile"],
                                   "subscriptionType": "pro", "rateLimitTier": "default"}, **extra),
            "mcpOAuth": {"srv": {"token": "keep"}}}


class RenewTest(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.p = Config.load().get("default")
        (self.p.dir / "sessions").mkdir()  # Claude Code's registry: no session running
        self.cred = self.p.dir / ".credentials.json"

    def post(self, got=GOT, err=None):
        return mock.patch("cas.renew._post", return_value=(got, err))

    def test_renews_an_expired_login_in_the_file_and_keeps_the_rest(self):
        self.write_json(self.cred, login(time.time() - 3600))
        with self.post() as post:
            new, err = renew.renew(self.p)
        self.assertIsNone(err)
        self.assertEqual(post.call_args[0][:2], ("old-refresh", ["user:inference", "user:profile"]))
        saved = self.read_json(self.cred)
        o = saved["claudeAiOauth"]
        self.assertEqual((o["accessToken"], o["refreshToken"], o["subscriptionType"]),
                         ("new-access", "new-refresh", "pro"))
        self.assertAlmostEqual(o["expiresAt"] / 1000, time.time() + 28800, delta=5)
        self.assertEqual(saved["mcpOAuth"], {"srv": {"token": "keep"}})
        self.assertEqual(oct(self.cred.stat().st_mode & 0o777), "0o600")
        self.assertEqual(new["accessToken"], "new-access")
        self.assertIn("renewed", (self.home / ".claude-accounts" / "logs" / "renew.log").read_text())
        self.assertNotIn("new-access", (self.home / ".claude-accounts" / "logs" / "renew.log").read_text())

    def test_saves_to_the_keychain_when_the_login_is_there(self):
        store = {"v": json.dumps(login(time.time() - 3600))}

        def write(service, text):
            store["v"] = text
            return True

        with mock.patch("cas.renew.keychain_read", side_effect=lambda s: store["v"]), \
                mock.patch("cas.renew.keychain_write", side_effect=write), self.post():
            _, err = renew.renew(self.p)
        self.assertIsNone(err)
        self.assertEqual(json.loads(store["v"])["claudeAiOauth"]["accessToken"], "new-access")
        self.assertFalse(self.cred.exists())

    def test_keychain_refuses_then_the_file_takes_it_and_the_old_copy_goes(self):
        with mock.patch("cas.renew.keychain_read", return_value=json.dumps(login(time.time() - 3600))), \
                mock.patch("cas.renew.keychain_write", return_value=False), \
                mock.patch("cas.keychain.delete", return_value=True) as delete, self.post():
            _, err = renew.renew(self.p)
        self.assertIsNone(err)
        self.assertEqual(self.read_json(self.cred)["claudeAiOauth"]["refreshToken"], "new-refresh")
        delete.assert_called_once_with(self.p.keychain_service)

    def test_never_while_claude_code_runs_on_the_account(self):
        self.write_json(self.cred, login(time.time() - 3600))
        self.write_json(self.p.dir / "sessions" / f"{os.getpid()}.json", {"pid": os.getpid(), "sessionId": "s"})
        with self.post() as post:
            new, err = renew.renew(self.p)
        self.assertIsNone(new)
        self.assertIn("open on it", err)
        post.assert_not_called()
        # one left behind by a Claude Code that is gone doesn't count
        self.write_json(self.p.dir / "sessions" / f"{os.getpid()}.json", {"pid": 2 ** 22 + 7, "sessionId": "s"})
        with self.post():
            self.assertIsNone(renew.renew(self.p)[1])

    def test_a_pid_taken_by_another_program_is_not_claude_code(self):
        """After a crash or a restart, macOS gives the number in a leftover entry to something else."""
        entry = {"pid": os.getpid(), "sessionId": "s"}
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True, text=True,
                                 env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout.strip()
        reg = self.p.dir / "sessions" / "1.json"
        for start, running in ((started, True), ("Fri Dec  5 09:00:00 2025", False), ("another format", True),
                               (None, True)):
            self.write_json(reg, dict(entry, **({"procStart": start} if start else {})))
            self.assertIs(renew.claude_running(self.p.dir), running, start)

    def test_never_when_it_cant_tell_or_claude_code_is_saving(self):
        self.write_json(self.cred, login(time.time() - 3600))
        os.rmdir(self.p.dir / "sessions")
        with self.post() as post:
            self.assertIn("can't tell", renew.renew(self.p)[1])
        (self.p.dir / "sessions").mkdir()
        (self.p.dir / ".storage-write.lock").mkdir()
        with self.post() as post:
            self.assertIn("saving", renew.renew(self.p)[1])
        post.assert_not_called()

    def test_a_lock_left_by_a_crash_is_taken_over_as_claude_code_does(self):
        for name, stale in ((".storage-write.lock", 15), (".oauth_refresh.lock", 60)):
            with self.subTest(name):
                self.write_json(self.cred, login(time.time() - 3600))
                lock = self.p.dir / name
                lock.mkdir()
                os.utime(lock, (time.time() - stale + 5,) * 2)
                with self.post() as post:
                    self.assertIn("right now", renew.renew(self.p)[1])
                post.assert_not_called()
                self.assertTrue(lock.exists(), "someone else's: left alone")
                os.utime(lock, (time.time() - stale - 5,) * 2)
                with self.post():
                    self.assertIsNone(renew.renew(self.p)[1])
                self.assertFalse(lock.exists())

    def test_holds_the_locks_claude_code_takes_to_renew(self):
        """Holding only the one for saving let a Claude Code starting right then send the same refresh token."""
        self.write_json(self.cred, login(time.time() - 3600))
        locks = [self.p.dir / ".oauth_refresh.lock", self.p.dir / ".storage-write.lock",
                 self.p.dir.resolve().with_name(".claude.lock")]  # the last one: older versions

        def post(*_):
            self.assertEqual([x.is_dir() for x in locks], [True] * 3)
            return GOT, None
        with mock.patch("cas.renew._post", side_effect=post):
            self.assertIsNone(renew.renew(self.p)[1])
        self.assertEqual([x.exists() for x in locks], [False] * 3)
        for lock in locks:
            self.write_json(self.cred, login(time.time() - 3600))
            lock.mkdir()
            with self.post() as sent:
                self.assertIn("right now", renew.renew(self.p)[1], lock.name)
            sent.assert_not_called()
            self.assertEqual([x for x in locks if x.exists()], [lock])
            lock.rmdir()

    def test_a_slow_renewal_keeps_its_lock_and_leaves_one_it_lost(self):
        self.write_json(self.cred, login(time.time() - 3600))
        lock = self.p.dir / ".storage-write.lock"

        def slow(*_):
            os.utime(lock, (time.time() - 60,) * 2)
            for _i in range(200):
                if time.time() - lock.stat().st_mtime < 30:
                    break
                time.sleep(0.01)
            self.assertLess(time.time() - lock.stat().st_mtime, 30, "kept fresh while it works")
            lock.rmdir()  # the Mac slept: Claude Code took it over
            lock.mkdir()
            return GOT, None
        with mock.patch("cas.renew._post", side_effect=slow), \
                mock.patch("cas.keychain.LOCK_UPDATE_S", 0.02, create=True):
            self.assertIsNone(renew.renew(self.p)[1])
        self.assertTrue(lock.exists(), "not ours any more")
        self.assertEqual(self.read_json(self.cred)["claudeAiOauth"]["refreshToken"], "new-refresh")

    def test_a_refused_renewal_changes_nothing(self):
        self.write_json(self.cred, login(time.time() - 3600))
        before = self.cred.read_text()
        with self.post(None, "the login can't be renewed any more: log in again on this account"):
            new, err = renew.renew(self.p)
        self.assertIsNone(new)
        self.assertIn("log in again", err)
        self.assertEqual(self.cred.read_text(), before)

    def test_a_login_still_valid_is_left_alone(self):
        self.write_json(self.cred, login(time.time() + 3600))
        with self.post() as post:
            new, err = renew.renew(self.p)
        self.assertEqual(new["accessToken"], "old-access")
        post.assert_not_called()

    def test_the_request_is_claude_codes(self):
        seen = {}

        def urlopen(req, timeout):
            seen["url"], seen["body"] = req.full_url, json.loads(req.data)
            return io.BytesIO(json.dumps(GOT).encode())

        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            got, err = REAL_POST("rt", ["a", "b"], 5)
        self.assertIsNone(err)
        self.assertEqual(seen["url"], "https://platform.claude.com/v1/oauth/token")
        self.assertEqual(seen["body"], {"grant_type": "refresh_token", "refresh_token": "rt",
                                        "client_id": renew.CLIENT_ID, "scope": "a b"})
        bad = urllib.error.HTTPError(renew.TOKEN_URL, 400, "invalid_grant", {}, io.BytesIO(b"{}"))
        with mock.patch("urllib.request.urlopen", side_effect=bad):
            self.assertIn("log in again", REAL_POST("rt", [], 5)[1])

    def test_live_usage_renews_first_or_says_why_not(self):
        self.write_json(self.cred, login(time.time() - 3600))
        snap, err = usage.fetch_live(self.p, renew_login=False)
        self.assertIn("renew_logins", err)
        with mock.patch("cas.renew.renew", return_value=(None, "Claude Code is open on it and renews it itself")):
            snap, err = usage.fetch_live(self.p)
        self.assertIsNone(snap)
        self.assertIn("not renewed: Claude Code is open on it", err)


REAL_POST = renew._post  # before IsolatedHome replaces it

if __name__ == "__main__":
    unittest.main()
