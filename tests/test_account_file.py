"""Each account's .claude.json is parsed once, and again as soon as it changes."""
import json
import os
from unittest import mock

from cas import resets, usage
from cas.config import Profile
from tests.helpers import IsolatedHome


class AccountFile(IsolatedHome):
    def setUp(self):
        super().setUp()
        self.p = Profile("work", self.home / "work")
        self.save("a@example.com")

    def save(self, email, **more):
        self.write_json(self.p.global_json, {"oauthAccount": {"emailAddress": email, "accountUuid": "u1"}, **more})

    def test_parsed_once(self):
        with mock.patch("json.load", side_effect=json.load) as load:
            self.assertEqual((self.p.email, self.p.account_uuid), ("a@example.com", "u1"))
            Profile("work", self.p.config_dir).logged_in()
            usage.snapshot_from_claude_cache(self.p)
            resets.from_claude_cache(self.p)
            resets.feature_enabled(self.p)
        self.assertEqual(load.call_count, 1)

    def test_a_change_is_seen(self):
        self.assertEqual(self.p.email, "a@example.com")
        self.save("longer@example.com")  # written in place
        self.assertEqual(self.p.email, "longer@example.com")
        # replaced by a file of the same size and time, as an atomic write can leave it
        st = self.p.global_json.stat()
        new = self.p.global_json.with_name("new")
        new.write_text(self.p.global_json.read_text().replace("longer", "LONGER"))
        os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(new, self.p.global_json)
        self.assertEqual(self.p.email, "LONGER@example.com")

    def test_missing_or_damaged_is_not_the_old_content(self):
        self.assertTrue(self.p.logged_in())
        self.p.global_json.write_text('{"oauthAccount": {')
        self.assertFalse(self.p.logged_in())
        self.save("b@example.com")
        self.assertEqual(self.p.email, "b@example.com")
        self.p.global_json.unlink()
        self.assertFalse(self.p.logged_in())

    def test_callers_cannot_change_what_is_kept(self):
        self.p.oauth_account()["emailAddress"] = "changed"
        self.assertEqual(self.p.email, "a@example.com")
