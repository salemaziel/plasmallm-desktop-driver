# SPDX-FileCopyrightText: 2026 Joshua Roman
# SPDX-License-Identifier: GPL-2.0-or-later

import unittest

from plasmallm_driver_helpers import CooldownTracker, parse_interpreter_script


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class CooldownTrackerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.tracker = CooldownTracker(clock=self.clock)
        self.identity = ("/usr/bin/python3", "/tmp/client.py")

    def test_denial_timeout_and_supersession_can_apply_cooldown(self):
        for outcome in ("denied", "timeout", "superseded"):
            with self.subTest(outcome=outcome):
                tracker = CooldownTracker(clock=self.clock)
                tracker.record(self.identity)
                self.assertEqual(tracker.retry_after(self.identity), 5.0)
                self.assertEqual(tracker.retry_after(("/usr/bin/other", "")), 0.0)

    def test_cooldown_expires_and_is_pruned(self):
        self.tracker.record(self.identity)
        self.clock.now += 5.0
        self.assertEqual(self.tracker.retry_after(self.identity), 0.0)
        self.assertNotIn(self.identity, self.tracker._deadlines)

    def test_no_record_means_whitelist_and_clean_stop_remain_available(self):
        self.assertEqual(self.tracker.retry_after(self.identity), 0.0)


class ParseInterpreterScriptTests(unittest.TestCase):
    def test_plain_script_and_interpreter_flag(self):
        self.assertEqual(
            parse_interpreter_script("/usr/bin/python3", ["python3", "-u", "foo.py"], "/work"),
            "/work/foo.py",
        )

    def test_module_and_command_markers(self):
        self.assertEqual(
            parse_interpreter_script("/usr/bin/python3", ["python3", "-m", "pkg.mod"], "/work"),
            "module:pkg.mod",
        )
        self.assertEqual(
            parse_interpreter_script("/usr/bin/python3", ["python3", "-c", "print(1)"], "/work"),
            "command:-c",
        )

    def test_options_with_values_are_skipped(self):
        self.assertEqual(
            parse_interpreter_script(
                "/usr/bin/python3",
                ["python3", "-X", "dev", "-W", "ignore", "bar.py"],
                "/work",
            ),
            "/work/bar.py",
        )
        self.assertEqual(
            parse_interpreter_script(
                "/usr/bin/python3.13",
                ["python3", "-Qold", "--check-hash-based-pycs", "always", "tool.py"],
                "/work",
            ),
            "/work/tool.py",
        )

    def test_custom_argv_zero_and_end_of_options(self):
        self.assertEqual(
            parse_interpreter_script("/usr/bin/python3", ["client", "--", "-tool.py"], "/work"),
            "/work/-tool.py",
        )
        self.assertEqual(
            parse_interpreter_script("/usr/bin/python3", ["python3", "-", "argument"], "/work"),
            "",
        )

    def test_absolute_script_and_native_binary(self):
        self.assertEqual(
            parse_interpreter_script("/usr/bin/python3", ["python3", "/tmp/tool.py"], "/work"),
            "/tmp/tool.py",
        )
        self.assertEqual(parse_interpreter_script("/usr/bin/bash", ["bash", "tool.sh"], "/work"), "")


if __name__ == "__main__":
    unittest.main()
