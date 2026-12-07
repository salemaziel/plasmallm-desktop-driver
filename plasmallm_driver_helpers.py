# SPDX-FileCopyrightText: 2026 Joshua Roman
# SPDX-License-Identifier: GPL-2.0-or-later

"""Pure-Python helpers shared by the PlasmaLLM desktop driver."""

import os
import time


class CooldownTracker:
    """Track short, identity-specific cooldowns using a monotonic clock."""

    def __init__(self, duration=5.0, clock=time.monotonic):
        self.duration = float(duration)
        self._clock = clock
        self._deadlines = {}

    def record(self, identity):
        """Begin or refresh the cooldown for *identity*."""
        self._prune()
        self._deadlines[identity] = self._clock() + self.duration

    def retry_after(self, identity):
        """Return remaining cooldown seconds, or zero when it has expired."""
        now = self._clock()
        self._prune(now)
        return max(0.0, self._deadlines.get(identity, 0.0) - now)

    def _prune(self, now=None):
        if now is None:
            now = self._clock()
        expired = [identity for identity, deadline in self._deadlines.items() if deadline <= now]
        for identity in expired:
            del self._deadlines[identity]


def parse_interpreter_script(exe_path, cmdline_parts, cwd):
    """Return a Python script path or module marker from a process command line."""
    executable = os.path.basename(exe_path or "")
    if not executable.startswith("python"):
        return ""

    # /proc/<pid>/cmdline includes argv[0], which need not name the interpreter.
    parts = (cmdline_parts or ())[1:]

    index = 0
    while index < len(parts):
        argument = parts[index]
        if argument == "-m":
            return f"module:{parts[index + 1]}" if index + 1 < len(parts) else ""
        if argument == "-c":
            return "command:-c"
        if argument in ("-X", "-W", "-Q", "--check-hash-based-pycs"):
            index += 2
            continue
        if argument.startswith(("-X", "-W", "-Q", "--check-hash-based-pycs=")):
            index += 1
            continue
        if argument == "-":
            return ""
        if argument == "--":
            index += 1
            if index == len(parts) or parts[index] == "-":
                return ""
            argument = parts[index]
        elif argument.startswith("-"):
            index += 1
            continue
        if os.path.isabs(argument):
            return os.path.normpath(argument)
        return os.path.normpath(os.path.join(cwd, argument)) if cwd else ""
    return ""
