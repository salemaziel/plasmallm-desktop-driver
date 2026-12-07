# SPDX-FileCopyrightText: 2026 Joshua Roman
# SPDX-License-Identifier: GPL-2.0-or-later

"""Pure-Python helpers shared by the PlasmaLLM desktop driver."""

import math
import os
import tempfile
import time
from dataclasses import dataclass
from typing import Optional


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


def caller_has_program_file(exe_path, script_path):
    """Require a reported program path for recognised interpreter executables."""
    executable = os.path.basename(exe_path)
    if executable.startswith(("python", "pypy", "ruby", "perl", "php", "lua", "tclsh")) or executable in (
        "sh", "bash", "dash", "zsh", "fish", "ksh", "csh", "tcsh", "node", "nodejs",
        "deno", "bun", "java", "gjs", "qjs", "R", "Rscript",
    ):
        return os.path.isabs(script_path)
    return bool(exe_path)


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
            # Unknown switches may select a command or module or consume an argument.
            if not all(flag in "bBdEhiIOPqsSuvVx?" for flag in argument[1:]):
                return ""
            index += 1
            continue
        if not argument:
            return ""
        if os.path.isabs(argument):
            return os.path.normpath(argument)
        return os.path.normpath(os.path.join(cwd, argument)) if cwd else ""
    return ""


SCALE_RANGE = (0.25, 1.0)
QUALITY_RANGE = (1, 100)
SETTLE_MS_RANGE = (0, 10000)
IMAGE_MAGICS = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")


def _finite_number(params, key, caster):
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"'{key}' must be a number")
    try:
        number = caster(value)
        if not math.isfinite(float(value)):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"'{key}' must be a finite number")
    return number


def _parse_bool(params, key, default):
    value = params.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def normalize_region_param(value):
    """Normalize a crop/region dict to {nx, ny, nw, nh} in 0-1000 units, or None.

    Accepts {nx, ny, nw, nh} or {left_nx, top_ny, right_nx, bottom_ny}. Origin is
    clamped to 0-1000 and the size is clamped so the box stays inside 0-1000.
    Raises ValueError for anything that cannot form a non-empty box.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("crop/region must be an object")

    def num(key):
        raw = value[key]
        if isinstance(raw, bool):
            raise ValueError(f"crop/region '{key}' must be a number")
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"crop/region '{key}' must be a number")
        if not math.isfinite(number):
            raise ValueError(f"crop/region '{key}' must be finite")
        return number

    if all(k in value for k in ("nx", "ny", "nw", "nh")):
        nx, ny, nw, nh = num("nx"), num("ny"), num("nw"), num("nh")
    elif all(k in value for k in ("left_nx", "top_ny", "right_nx", "bottom_ny")):
        nx, ny = num("left_nx"), num("top_ny")
        nw, nh = num("right_nx") - nx, num("bottom_ny") - ny
    else:
        raise ValueError(
            "crop/region needs {nx, ny, nw, nh} or {left_nx, top_ny, right_nx, bottom_ny}"
        )

    nx = max(0.0, min(1000.0, nx))
    ny = max(0.0, min(1000.0, ny))
    nw = min(nw, 1000.0 - nx)
    nh = min(nh, 1000.0 - ny)
    if nw <= 0 or nh <= 0:
        raise ValueError("crop/region is empty after clamping to 0-1000")
    return {"nx": nx, "ny": ny, "nw": nw, "nh": nh}


@dataclass(frozen=True)
class CaptureOptions:
    scale: float = 0.5
    scale_given: bool = False
    native_dpi: bool = False
    fmt: str = "jpeg"
    quality: Optional[int] = None
    settle_ms: int = 0
    crop: Optional[dict] = None
    draw_badges: bool = True

    def quality_or(self, default):
        """Explicit quality if the caller gave one, else the per-path default."""
        return self.quality if self.quality is not None else default


def parse_capture_options(params, default_scale=0.5, default_settle_ms=0):
    """Parse the optional capture parameters of a JSON-RPC command.

    Omitting every parameter reproduces the pre-options behavior. Raises
    ValueError for malformed values (unknown format, non-numeric, bad crop).
    """
    params = params or {}

    scale = _finite_number(params, "scale", float)
    scale_given = scale is not None
    if scale is None:
        scale = float(default_scale)
    scale = max(SCALE_RANGE[0], min(SCALE_RANGE[1], scale))

    fmt = str(params.get("format", "jpeg")).strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("jpeg", "png"):
        raise ValueError("'format' must be 'jpeg' or 'png'")

    quality = _finite_number(params, "quality", int)
    if quality is not None:
        quality = max(QUALITY_RANGE[0], min(QUALITY_RANGE[1], quality))

    settle = _finite_number(params, "settle_ms", int)
    if settle is None:
        settle = int(default_settle_ms)
    settle = max(SETTLE_MS_RANGE[0], min(SETTLE_MS_RANGE[1], settle))

    raw_crop = params.get("crop")
    if raw_crop is None:
        raw_crop = params.get("region")

    return CaptureOptions(
        scale=scale,
        scale_given=scale_given,
        native_dpi=_parse_bool(params, "native_dpi", False),
        fmt=fmt,
        quality=quality,
        settle_ms=settle,
        crop=normalize_region_param(raw_crop),
        draw_badges=_parse_bool(params, "draw_badges", True),
    )


def resolve_safe_save_path(filepath, fmt="jpeg", cwd=None, extra_roots=()):
    """Validate an image save path and return the path to write.

    The path must resolve under the home directory, $XDG_RUNTIME_DIR, the temp
    directory (or *extra_roots*). An existing target must be a regular file that
    already holds a JPEG or PNG. A .jpg/.jpeg or .png extension that disagrees
    with *fmt* is swapped so the extension always matches the bytes written.
    Raises ValueError when the path is not acceptable.
    """
    if not isinstance(filepath, str) or not filepath.strip():
        raise ValueError("save path must be a non-empty string")

    path = os.path.expanduser(filepath)
    if not os.path.isabs(path):
        path = os.path.join(cwd or os.getcwd(), path)
    path = os.path.abspath(path)

    stem, ext = os.path.splitext(path)
    if fmt == "png" and ext.lower() in (".jpg", ".jpeg"):
        path = stem + ".png"
    elif fmt == "jpeg" and ext.lower() == ".png":
        path = stem + ".jpg"

    roots = [os.path.expanduser("~"), tempfile.gettempdir()]
    if os.environ.get("XDG_RUNTIME_DIR"):
        roots.append(os.environ["XDG_RUNTIME_DIR"])
    roots.extend(extra_roots)
    real = os.path.realpath(path)
    for root in roots:
        root_real = os.path.realpath(root)
        if real == root_real:
            continue
        if os.path.commonpath([real, root_real]) == root_real:
            break
    else:
        raise ValueError(f"save path outside allowed directories: {filepath}")

    if os.path.lexists(real):
        if not os.path.isfile(real):
            raise ValueError(f"save path is not a regular file: {filepath}")
        with open(real, "rb") as handle:
            head = handle.read(8)
        if not any(head.startswith(magic) for magic in IMAGE_MAGICS):
            raise ValueError(f"refusing to overwrite a non-image file: {filepath}")
    return path
