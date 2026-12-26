"""At the limit: which account to go on with, for how long to avoid one, and how a reset gets used."""

import time
import unittest
from unittest import mock

from cas import picker
from cas.config import DEFAULT_SETTINGS, Profile
from cas.usage import Effective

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
