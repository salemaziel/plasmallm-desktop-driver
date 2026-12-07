#!/usr/bin/env python3
"""
plasmallm-desktop-driver.py
SPDX-FileCopyrightText: 2026 Joshua Roman
SPDX-License-Identifier: GPL-2.0-or-later

Companion daemon for plasmallm KDE widget.
Handles Wayland input injection and screenshot capabilities over D-Bus.
"""

from collections import deque
from dataclasses import dataclass
import hashlib
import sys
import os
import uuid
import subprocess
import json
import time
import threading
import base64
import io
import math
import random
import signal
import argparse
import queue
import re
import tempfile
from typing import Callable, Dict, List, Optional, Set, Tuple, Union

from plasmallm_driver_helpers import (
    CooldownTracker,
    caller_has_program_file,
    parse_capture_options,
    parse_interpreter_script,
    resolve_safe_save_path,
)

try:
    import dbus
    import dbus.service
    import dbus.mainloop.glib
    from gi.repository import GLib
    from PIL import Image, ImageDraw, ImageFont
except ImportError as e:
    print(f"Error: Missing dependency: {e}", file=sys.stderr)
    print("Please run './check_deps.sh' or install the required packages.", file=sys.stderr)
    sys.exit(1)


def _get_mono_font_path() -> Optional[str]:
    try:
        result = subprocess.run(  # nosec B603
            ["fc-match", "-f", "%{file}", "monospace"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        path = result.stdout.strip()
        if path and os.path.isfile(path):
            return path
    except Exception:
        pass
    # Fallback to common Linux system monospace font paths
    fallbacks = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/dejavu-sans-mono-fonts/DejaVuSansMono.ttf",
        "/usr/share/fonts/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/liberation-mono/LiberationMono-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ]
    for path in fallbacks:
        if os.path.isfile(path):
            return path
    return None


A11Y_HELPER_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "plasmallm-a11y-helper.py"
)

# Wall-clock ceilings for a helper run.  AT-SPI calls are blocking D-Bus round
# trips into other applications, so a wedged client must not stall the command
# worker indefinitely.  The focus query runs after every successful command and
# is kept tighter than the full tree walk.
A11Y_FOCUS_TIMEOUT = 5.0
A11Y_TREE_TIMEOUT = 15.0

# After a crash, a timeout, or a system without AT-SPI, stop paying for a
# process spawn on every single command for a while.
A11Y_BACKOFF_SECONDS = 60.0

_a11y_lock = threading.Lock()
# Per-mode deadlines: a hung "focus" query must not suppress "tree" queries.
_a11y_retry_after = {"focus": 0.0, "tree": 0.0}
_a11y_last_reason = {"focus": "", "tree": ""}


def _a11y_backoff(reason: str, modes: Tuple[str, ...]) -> None:
    deadline = time.monotonic() + A11Y_BACKOFF_SECONDS
    with _a11y_lock:
        for m in modes:
            _a11y_retry_after[m] = deadline
            _a11y_last_reason[m] = reason
    print(
        f"[A11y] {reason}; suspending {'/'.join(modes)} accessibility queries for "
        f"{int(A11Y_BACKOFF_SECONDS)}s"
    )


def run_a11y_helper(mode: str, request: dict, timeout: float) -> Tuple[Optional[dict], str]:
    """Run one AT-SPI query in a throwaway subprocess.

    Returns (data, error_reason).  data is the helper's response dict when the
    query succeeded, otherwise None with a short human-readable reason.

    libatspi holds unsynchronised global state and ties its accessibility-bus
    connection to the GMainContext live at initialisation.  The daemon runs a
    GLib main loop on the main thread and executes commands on a worker thread,
    so calling libatspi in-process raced the main loop's dispatch of that same
    connection and killed the daemon with SIGSEGV.  A segfault is not a Python
    exception, so the try/except around each AT-SPI call could never contain it.

    Isolating the query means a fault or a hang costs one query.  Losing the
    daemon would also lose the portal screen-cast session, which cannot be
    restored without prompting the user for consent again.
    """
    def fail(reason: str, backoff: Tuple[str, ...] = ()) -> Tuple[None, str]:
        if mode != "probe" and backoff:
            _a11y_backoff(reason, backoff)
        return None, reason

    if mode in _a11y_retry_after:
        with _a11y_lock:
            remaining = _a11y_retry_after[mode] - time.monotonic()
            last = _a11y_last_reason[mode]
        if remaining > 0:
            return None, f"accessibility {mode} queries suspended for {int(remaining)}s after: {last}"

    # A crash or timeout only suspends the mode that failed; a missing
    # AT-SPI suspends both because no query can succeed.
    own = (mode,) if mode in _a11y_retry_after else ()
    both = tuple(_a11y_retry_after)

    if not os.path.isfile(A11Y_HELPER_SCRIPT):
        return fail(f"helper not found at {A11Y_HELPER_SCRIPT}", both)

    try:
        proc = subprocess.run(  # nosec B603
            [sys.executable, A11Y_HELPER_SCRIPT, mode],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return fail(f"{mode} query exceeded {timeout:g}s and was killed", own)
    except FileNotFoundError:
        return fail(f"helper not found at {A11Y_HELPER_SCRIPT}", both)
    except Exception as e:
        return fail(f"could not spawn {mode} query helper: {e}", own)

    stderr = (proc.stderr or "").strip()

    if proc.returncode < 0:
        # Negative return code means the child died on a signal.  This is the
        # failure the isolation exists for: report it and keep serving.
        if stderr:
            print(f"[A11y] helper stderr: {stderr}")
        return fail(
            f"{mode} query helper terminated by signal {-proc.returncode} "
            "(the daemon is unaffected)",
            own,
        )

    if proc.returncode != 0:
        print(f"[A11y] Warning: {mode} query helper exited {proc.returncode}")
        if stderr:
            print(f"[A11y] helper stderr: {stderr}")
        return None, f"{mode} query helper exited {proc.returncode}"

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        print(f"[A11y] Warning: unparsable {mode} query response")
        if stderr:
            print(f"[A11y] helper stderr: {stderr}")
        return None, f"unparsable {mode} query response"

    status = data.get("status")
    if status == "ok":
        return data, ""
    if status == "unavailable":
        return fail(f"AT-SPI unavailable: {data.get('message', 'unknown reason')}", both)

    message = data.get("message", "unknown error")
    print(f"[A11y] Warning: {mode} query failed: {message}")
    return None, f"{mode} query failed: {message}"


def get_focused_accessibility_element() -> Optional[dict]:
    data, _reason = run_a11y_helper("focus", {}, A11Y_FOCUS_TIMEOUT)
    if not data:
        return None
    return data.get("focused_item")


# X11 keysym mappings for common keys
KEYSYM_MAP = {
    "ctrl": 0xFFE3,
    "control": 0xFFE3,
    "alt": 0xFFE9,
    "shift": 0xFFE1,
    "super": 0xFFEB,
    "win": 0xFFEB,
    "meta": 0xFFEB,
    "enter": 0xFF0D,
    "return": 0xFF0D,
    "escape": 0xFF1B,
    "esc": 0xFF1B,
    "backspace": 0xFF08,
    "tab": 0xFF09,
    "space": 0x0020,
    "delete": 0xFFFF,
    "del": 0xFFFF,
    "insert": 0xFF63,
    "ins": 0xFF63,
    "home": 0xFF50,
    "end": 0xFF57,
    "pageup": 0xFF55,
    "pagedown": 0xFF56,
    "left": 0xFF51,
    "up": 0xFF52,
    "right": 0xFF53,
    "down": 0xFF54,
    "f1": 0xFFBE,
    "f2": 0xFFBF,
    "f3": 0xFFC0,
    "f4": 0xFFC1,
    "f5": 0xFFC2,
    "f6": 0xFFC3,
    "f7": 0xFFC4,
    "f8": 0xFFC5,
    "f9": 0xFFC6,
    "f10": 0xFFC7,
    "f11": 0xFFC8,
    "f12": 0xFFC9,
}

SHIFT_MAP = {
    "~": "`",
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
    "_": "-",
    "+": "=",
    "{": "[",
    "}": "]",
    "|": "\\",
    ":": ";",
    '"': "'",
    "<": ",",
    ">": ".",
    "?": "/",
}


class PortalRemoteDesktop:
    def __init__(self, bus):
        self.bus = bus
        self.portal = self.bus.get_object(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
        )
        self.remote_desktop = dbus.Interface(
            self.portal, "org.freedesktop.portal.RemoteDesktop"
        )
        self.screencast = dbus.Interface(
            self.portal, "org.freedesktop.portal.ScreenCast"
        )

        # Register host application identity to customize portal dialog name/icon
        try:
            registry = dbus.Interface(
                self.portal, "org.freedesktop.host.portal.Registry"
            )
            registry.Register("com.joshuaroman.plasmallm.DesktopDriver", {})
        except Exception as e:
            print("[Portal] Error registering host application:", e)

        self.session_handle = None
        self.stream_id = None
        self.width = 1920
        self.height = 1080
        self.scale_factor = 1.0
        self.pending_callback = None
        self.negotiating = False
        self._negotiation_timeout = None
        self._portal_request = None
        self._owner_received_at = None
        self._waiting_for_share = False
        self._expected_session_handle = None
        self.current_x = None
        self.current_y = None

    def start(self, on_ready_callback, received_at):
        self.negotiating = True
        self.pending_callback = on_ready_callback
        self._owner_received_at = received_at
        self.create_session()

    def attach(self, on_ready_callback, received_at):
        self.pending_callback = on_ready_callback
        self._owner_received_at = received_at
        self._arm_step_deadline()

    def detach(self):
        if self._owner_received_at is not None:
            self.pending_callback = None
            self._owner_received_at = None
            self._arm_deadline(10)

    def _arm_step_deadline(self):
        if self._owner_received_at is not None:
            seconds = 10
            if self._waiting_for_share:
                seconds = max(30, 85 - (time.monotonic() - self._owner_received_at))
            self._arm_deadline(seconds)

    def _arm_deadline(self, seconds):
        if self._negotiation_timeout is not None:
            GLib.source_remove(self._negotiation_timeout)
        self._negotiation_timeout = GLib.timeout_add(
            int(seconds * 1000), self._on_negotiation_timeout
        )

    def _on_negotiation_timeout(self):
        self._negotiation_timeout = None
        print("[Portal] Negotiation timed out.")
        self.close()
        return False

    def _finish_negotiation(self, ok, reason=""):
        self.negotiating = False
        self._portal_request = None
        self._owner_received_at = None
        self._waiting_for_share = False
        if self._negotiation_timeout is not None:
            GLib.source_remove(self._negotiation_timeout)
            self._negotiation_timeout = None
        callback = self.pending_callback
        self.pending_callback = None
        if callback:
            callback(ok, reason)

    def _request(self, method, args, path_attr, receiver, waits_for_share=False):
        request = self._portal_request = object()
        self._waiting_for_share = waits_for_share
        self._arm_step_deadline()

        def on_request_path(path):
            if self._portal_request is not request:
                return
            try:
                setattr(self, path_attr, path)
                self.bus.add_signal_receiver(
                    receiver, signal_name="Response",
                    dbus_interface="org.freedesktop.portal.Request", path=path,
                )
            except Exception as exc:
                on_error(exc)

        def on_error(exc):
            if self._portal_request is request:
                print(f"[Portal] Request {path_attr} failed: {exc}")
                self.close()

        try:
            method(*args, reply_handler=on_request_path, error_handler=on_error)
        except Exception as exc:
            on_error(exc)

    def create_session(self):
        token = uuid.uuid4().hex
        session_token = f"plm_sess_{token}"
        sender = self.bus.get_unique_name().lstrip(":").replace(".", "_")
        self._expected_session_handle = (
            f"/org/freedesktop/portal/desktop/session/{sender}/{session_token}"
        )
        options = {
            "session_handle_token": dbus.String(session_token, variant_level=1),
            "handle_token": dbus.String(f"plm_req_{token}", variant_level=1),
        }

        self._request(
            self.remote_desktop.CreateSession, (options,),
            "_req_path_create", self.on_create_session_response,
        )

    def on_create_session_response(self, response_code, results):
        if hasattr(self, "_req_path_create") and self._req_path_create:
            self.bus.remove_signal_receiver(
                self.on_create_session_response,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=self._req_path_create,
            )
            self._req_path_create = None
        try:
            if response_code != 0:
                print(
                    f"[Portal] Failed to create session. Response code: {response_code}"
                )
                self.close(reason="denied" if response_code == 1 else "portal_failed")
                return

            self.session_handle = results.get("session_handle")
            if not self.session_handle:
                self.close()
                return
            self._expected_session_handle = None
            print(f"[Portal] Created session handle: {self.session_handle}")
            self.select_sources()
        except Exception as e:
            print("[Portal] Error in create session response:", e)
            self.close()

    def select_sources(self):
        token = str(uuid.uuid4()).replace("-", "")
        options = {
            "handle_token": dbus.String(f"plm_req_{token}", variant_level=1),
            "types": dbus.UInt32(1, variant_level=1),  # 1 = Monitor
            "multiple": dbus.Boolean(False, variant_level=1),
        }

        self._request(
            self.screencast.SelectSources, (self.session_handle, options),
            "_req_path_select_sources", self.on_select_sources_response,
        )

    def on_select_sources_response(self, response_code, results):
        if hasattr(self, "_req_path_select_sources") and self._req_path_select_sources:
            self.bus.remove_signal_receiver(
                self.on_select_sources_response,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=self._req_path_select_sources,
            )
            self._req_path_select_sources = None
        try:
            if response_code != 0:
                print(
                    f"[Portal] Failed to select sources. Response code: {response_code}"
                )
                self.close(reason="denied" if response_code == 1 else "portal_failed")
                return

            self.select_devices()
        except Exception as e:
            print("[Portal] Error in select sources response:", e)
            self.close()

    def select_devices(self):
        token = str(uuid.uuid4()).replace("-", "")
        options = {
            "handle_token": dbus.String(f"plm_req_{token}", variant_level=1),
            "types": dbus.UInt32(3, variant_level=1),  # 1 = Keyboard, 2 = Pointer -> 3
        }

        self._request(
            self.remote_desktop.SelectDevices, (self.session_handle, options),
            "_req_path_select_devices", self.on_select_devices_response,
        )

    def on_select_devices_response(self, response_code, results):
        if hasattr(self, "_req_path_select_devices") and self._req_path_select_devices:
            self.bus.remove_signal_receiver(
                self.on_select_devices_response,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=self._req_path_select_devices,
            )
            self._req_path_select_devices = None
        try:
            if response_code != 0:
                print(
                    f"[Portal] Failed to select devices. Response code: {response_code}"
                )
                self.close(reason="denied" if response_code == 1 else "portal_failed")
                return

            self.start_session()
        except Exception as e:
            print("[Portal] Error in select devices response:", e)
            self.close()

    def start_session(self):
        token = str(uuid.uuid4()).replace("-", "")
        options = {"handle_token": dbus.String(f"plm_req_{token}", variant_level=1)}

        self._request(
            self.remote_desktop.Start, (self.session_handle, "", options),
            "_req_path_start", self.on_start_response,
            waits_for_share=True,
        )

    def on_start_response(self, response_code, results):
        if hasattr(self, "_req_path_start") and self._req_path_start:
            self.bus.remove_signal_receiver(
                self.on_start_response,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=self._req_path_start,
            )
            self._req_path_start = None
        try:
            if response_code != 0:
                print(
                    f"[Portal] Failed to start session. Response code: {response_code}"
                )
                self.close(reason="denied" if response_code == 1 else "portal_failed")
                return

            streams = results.get("streams", [])
            if not streams:
                print(
                    "[Portal] No streams returned. Input coordinates may not map correctly."
                )
                self.close()  # Release the portal session handle before signalling failure
                return

            first_stream = streams[0]
            self.stream_id = int(first_stream[0])
            properties = first_stream[1]
            print(f"[Portal] Start response stream properties: {properties!r}")

            physical_w, physical_h = self.width, self.height
            if "size" in properties:
                sz = properties["size"]
                physical_w = int(sz[0])
                physical_h = int(sz[1])

            if "logical_size" in properties:
                ls = properties["logical_size"]
                self.width = int(ls[0])
                self.height = int(ls[1])
            elif "size" in properties:
                self.width = physical_w
                self.height = physical_h

            self.scale_factor = (
                float(physical_w) / float(self.width) if self.width > 0 else 1.0
            )
        except Exception as e:
            print("[Portal] Error in start response:", e)
            self.close()
        else:
            print(
                f"[Portal] Session started successfully! Stream ID: {self.stream_id}, Resolution: {self.width}x{self.height}, Scale Factor: {self.scale_factor}"
            )
            self._finish_negotiation(True)

    def close(self, wait=False, reason="portal_failed"):
        # Clean up any pending request signal receivers to avoid leaks
        for attr, receiver, sig_name, interface in [
            ("_req_path_create", self.on_create_session_response, "Response", "org.freedesktop.portal.Request"),
            ("_req_path_select_sources", self.on_select_sources_response, "Response", "org.freedesktop.portal.Request"),
            ("_req_path_select_devices", self.on_select_devices_response, "Response", "org.freedesktop.portal.Request"),
            ("_req_path_start", self.on_start_response, "Response", "org.freedesktop.portal.Request"),
        ]:
            path = getattr(self, attr, None)
            if path:
                try:
                    self.bus.remove_signal_receiver(
                        receiver,
                        signal_name=sig_name,
                        dbus_interface=interface,
                        path=path,
                    )
                except Exception:
                    pass
                setattr(self, attr, None)

        handle = self.session_handle or self._expected_session_handle
        self.session_handle = self._expected_session_handle = None
        if handle:
            print(f"[Portal] Closing portal session: {handle}")
            try:
                session_obj = self.bus.get_object(
                    "org.freedesktop.portal.Desktop", handle, introspect=False
                )
                session_iface = dbus.Interface(
                    session_obj, "org.freedesktop.portal.Session"
                )
                if wait:
                    session_iface.Close(timeout=1.0)
                else:
                    session_iface.Close(
                        reply_handler=lambda: None,
                        error_handler=lambda exc: print(f"[Portal] Error closing portal session: {exc}"),
                    )
            except Exception as e:
                print("[Portal] Error closing portal session:", e)
        self.stream_id = None
        self._finish_negotiation(False, reason)

    def _evaluate_bezier_interpolated_path(
        self, start_x, start_y, end_x, end_y, steps=30
    ):
        """
        Generates a cubic Bezier trajectory from (start_x, start_y) to (end_x, end_y)
        with perpendicular deflection (english) proportional to the distance.
        """
        dx = end_x - start_x
        dy = end_y - start_y
        dist = math.hypot(dx, dy)

        if dist < 5.0:
            return [(start_x, start_y), (end_x, end_y)]

        # Normal vector to the path (perpendicular direction)
        nx_dir = -dy / dist
        ny_dir = dx / dist

        # "English" deflection scale: 10% to 20% of distance, clamped between 20 and 150 pixels
        deflection_scale = dist * random.uniform(0.1, 0.2)
        deflection_scale = max(20.0, min(150.0, deflection_scale))

        # Decide direction randomly
        side = random.choice([-1.0, 1.0])
        deflection = side * deflection_scale

        # Generate control points for cubic Bezier
        # Control point 1 at 25% of path, full deflection
        cp1_x = start_x + dx * 0.25 + deflection * nx_dir
        cp1_y = start_y + dy * 0.25 + deflection * ny_dir

        # Control point 2 at 75% of path, 60% deflection
        cp2_x = start_x + dx * 0.75 + deflection * 0.6 * nx_dir
        cp2_y = start_y + dy * 0.75 + deflection * 0.6 * ny_dir

        control_points = [
            (start_x, start_y),
            (cp1_x, cp1_y),
            (cp2_x, cp2_y),
            (end_x, end_y),
        ]

        # Evaluate the cubic Bezier curve using De Casteljau's algorithm
        path_points = []
        n = len(control_points)
        for step in range(steps + 1):
            t = step / steps
            temp = list(control_points)
            for r in range(1, n):
                for i in range(n - r):
                    x_val = (1.0 - t) * temp[i][0] + t * temp[i + 1][0]
                    y_val = (1.0 - t) * temp[i][1] + t * temp[i + 1][1]
                    temp[i] = (x_val, y_val)
            path_points.append(temp[0])

        # Clamp points to screen resolution
        clamped_points = []
        for px, py in path_points:
            cx = max(0.0, min(float(self.width), float(px)))
            cy = max(0.0, min(float(self.height), float(py)))
            clamped_points.append((cx, cy))

        return clamped_points

    def _execute_interpolated_motion(self, path, duration_ms=500):
        """
        Moves the pointer along the specified path points so that the total movement
        takes approximately duration_ms.
        """
        if not path:
            return

        steps = len(path) - 1
        if steps <= 0:
            self.remote_desktop.NotifyPointerMotionAbsolute(
                self.session_handle,
                {},
                dbus.UInt32(self.stream_id),
                dbus.Double(path[0][0]),
                dbus.Double(path[0][1]),
            )
            self.current_x = path[0][0]
            self.current_y = path[0][1]
            return

        duration_us = duration_ms * 1000
        sleep_us = duration_us // steps

        start_x, start_y = path[0]
        self.remote_desktop.NotifyPointerMotionAbsolute(
            self.session_handle,
            {},
            dbus.UInt32(self.stream_id),
            dbus.Double(start_x),
            dbus.Double(start_y),
        )
        self.current_x = start_x
        self.current_y = start_y
        time.sleep(0.05)

        for x_val, y_val in path[1:]:
            self.remote_desktop.NotifyPointerMotionAbsolute(
                self.session_handle,
                {},
                dbus.UInt32(self.stream_id),
                dbus.Double(x_val),
                dbus.Double(y_val),
            )
            self.current_x = x_val
            self.current_y = y_val
            time.sleep(sleep_us / 1000000.0)

    def _move_mouse_to(self, x_val, y_val):
        start_x = self.current_x if self.current_x is not None else (self.width / 2.0)
        start_y = self.current_y if self.current_y is not None else (self.height / 2.0)

        dx = x_val - start_x
        dy = y_val - start_y
        dist = math.hypot(dx, dy)
        max_dist = math.hypot(self.width, self.height)

        if dist < 2.0:
            self.remote_desktop.NotifyPointerMotionAbsolute(
                self.session_handle,
                {},
                dbus.UInt32(self.stream_id),
                dbus.Double(x_val),
                dbus.Double(y_val),
            )
            self.current_x = x_val
            self.current_y = y_val
        else:
            fraction = dist / max_dist if max_dist > 0 else 0.0
            duration_ms = int(150 + fraction * (500 - 150))
            steps = int(10 + fraction * (30 - 10))

            path = self._evaluate_bezier_interpolated_path(
                start_x, start_y, x_val, y_val, steps=steps
            )
            self._execute_interpolated_motion(path, duration_ms=duration_ms)

    def click(self, x=None, y=None, button=1, clicks=1, modifiers=None):
        if self.session_handle is None or self.stream_id is None:
            return False

        # BTN Codes: Left=0x110 (272), Right=0x111 (273), Middle=0x112 (274)
        btn_code = 0x110
        if button == 2:
            btn_code = 0x112
        elif button == 3:
            btn_code = 0x111

        keysyms_to_press = []
        if modifiers:
            if isinstance(modifiers, str):
                mods = [m.strip().lower() for m in modifiers.split(",") if m.strip()]
            elif isinstance(modifiers, list):
                mods = [str(m).strip().lower() for m in modifiers if m]
            else:
                mods = []
            for mod in mods:
                if mod in KEYSYM_MAP:
                    val = KEYSYM_MAP[mod]
                    keysyms_to_press.append(val)
                    if mod in ("meta", "super", "win"):
                        other = 0xFFE7 if val == 0xFFEB else 0xFFEB
                        if other not in keysyms_to_press:
                            keysyms_to_press.append(other)
                else:
                    print(f"[Input] Warning: Unknown modifier key: {mod}")

        try:
            # Press modifier keys
            for keysym in keysyms_to_press:
                self.remote_desktop.NotifyKeyboardKeysym(
                    self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(1)
                )
                time.sleep(0.05)
            if keysyms_to_press:
                time.sleep(0.1)

            if x is not None and y is not None:
                nx = max(0.0, min(1.0, float(x) / self.width))
                ny = max(0.0, min(1.0, float(y) / self.height))
                print(
                    f"[Input] Click at ({x}, {y}) -> norm ({nx:.4f}, {ny:.4f}) with button {button} (code {hex(btn_code)}) clicks {clicks} modifiers {modifiers}"
                )
                x_val = max(0.0, min(float(self.width), float(x)))
                y_val = max(0.0, min(float(self.height), float(y)))
                self._move_mouse_to(x_val, y_val)
                time.sleep(0.05)
            else:
                curr_x_str = f"{self.current_x:.1f}" if self.current_x is not None else "None"
                curr_y_str = f"{self.current_y:.1f}" if self.current_y is not None else "None"
                print(
                    f"[Input] Click at current position ({curr_x_str}, {curr_y_str}) with button {button} (code {hex(btn_code)}) clicks {clicks} modifiers {modifiers}"
                )

            for _ in range(clicks):
                self.remote_desktop.NotifyPointerButton(
                    self.session_handle, {}, dbus.Int32(btn_code), dbus.UInt32(1)
                )
                time.sleep(0.05)
                self.remote_desktop.NotifyPointerButton(
                    self.session_handle, {}, dbus.Int32(btn_code), dbus.UInt32(0)
                )
                time.sleep(0.05)
            return True
        except Exception as e:
            print("[Input] Click failed:", e)
            return False
        finally:
            # Release modifier keys in reverse order
            for keysym in reversed(keysyms_to_press):
                try:
                    self.remote_desktop.NotifyKeyboardKeysym(
                        self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(0)
                    )
                    time.sleep(0.05)
                except Exception as ex:
                    print(f"[Input] Error releasing modifier keysym {keysym}:", ex)

    def move_mouse(self, x, y):
        if self.session_handle is None or self.stream_id is None:
            return False

        nx = max(0.0, min(1.0, float(x) / self.width))
        ny = max(0.0, min(1.0, float(y) / self.height))

        print(
            f"[Input] Move mouse to ({x}, {y}) -> norm ({nx:.4f}, {ny:.4f})"
        )

        x_val = max(0.0, min(float(self.width), float(x)))
        y_val = max(0.0, min(float(self.height), float(y)))

        try:
            self._move_mouse_to(x_val, y_val)
            return True
        except Exception as e:
            print("[Input] Move mouse failed:", e)
            return False

    def scroll(self, direction="down", amount=1):
        if self.session_handle is None or self.stream_id is None:
            return False
        try:
            dx, dy = 0.0, 0.0
            val = 15.0 * amount
            if direction == "up":
                dy = -val
            elif direction == "down":
                dy = val
            elif direction == "left":
                dx = -val
            elif direction == "right":
                dx = val

            self.remote_desktop.NotifyPointerAxis(
                self.session_handle, {}, dbus.Double(dx), dbus.Double(dy)
            )
            return True
        except Exception as e:
            print("[Input] Scroll failed:", e)
            return False

    def drag(self, path, button=1, interpolation="linear", modifiers=None):
        if self.session_handle is None or self.stream_id is None:
            return False

        if not path or len(path) < 2:
            print("[Input] Drag failed: path must have at least 2 points")
            return False

        btn_code = 0x110
        if button == 2:
            btn_code = 0x112
        elif button == 3:
            btn_code = 0x111

        # Clamp path coordinates to screen dimensions
        clamped_path = []
        for x, y in path:
            cx = max(0.0, min(float(self.width), float(x)))
            cy = max(0.0, min(float(self.height), float(y)))
            clamped_path.append((cx, cy))

        print(
            f"[Input] Drag path of {len(clamped_path)} points with button {button}, interpolation={interpolation}, modifiers={modifiers}"
        )

        # Helper to evaluate Bezier curve using De Casteljau's algorithm
        def evaluate_bezier(control_points, steps=60):
            path_points = []
            n = len(control_points)
            for step in range(steps + 1):
                t = step / steps
                temp = list(control_points)
                for r in range(1, n):
                    for i in range(n - r):
                        x_val = (1.0 - t) * temp[i][0] + t * temp[i + 1][0]
                        y_val = (1.0 - t) * temp[i][1] + t * temp[i + 1][1]
                        temp[i] = (x_val, y_val)
                path_points.append(temp[0])
            return path_points

        # Helper to evaluate linear path at constant speed
        def evaluate_linear_path(points, steps=60):
            segments = []
            total_length = 0.0
            for i in range(len(points) - 1):
                x1, y1 = points[i]
                x2, y2 = points[i + 1]
                dist = math.hypot(x2 - x1, y2 - y1)
                segments.append(dist)
                total_length += dist

            if total_length == 0:
                return [points[0]] * (steps + 1)

            path_points = [points[0]]
            for step in range(1, steps + 1):
                target_dist = (step / steps) * total_length
                accum_dist = 0.0
                for i, dist in enumerate(segments):
                    if accum_dist + dist >= target_dist or i == len(segments) - 1:
                        segment_t = (
                            (target_dist - accum_dist) / dist if dist > 0 else 0.0
                        )
                        x1, y1 = points[i]
                        x2, y2 = points[i + 1]
                        x_val = x1 + (x2 - x1) * segment_t
                        y_val = y1 + (y2 - y1) * segment_t
                        path_points.append((x_val, y_val))
                        break
                    accum_dist += dist
            return path_points

        # Generate trajectory points
        STEPS = 60
        if interpolation.lower() == "bezier":
            trajectory = evaluate_bezier(clamped_path, steps=STEPS)
        else:
            trajectory = evaluate_linear_path(clamped_path, steps=STEPS)

        keysyms_to_press = []
        if modifiers:
            if isinstance(modifiers, str):
                mods = [m.strip().lower() for m in modifiers.split(",") if m.strip()]
            elif isinstance(modifiers, list):
                mods = [str(m).strip().lower() for m in modifiers if m]
            else:
                mods = []
            for mod in mods:
                if mod in KEYSYM_MAP:
                    val = KEYSYM_MAP[mod]
                    keysyms_to_press.append(val)
                    if mod in ("meta", "super", "win"):
                        other = 0xFFE7 if val == 0xFFEB else 0xFFEB
                        if other not in keysyms_to_press:
                            keysyms_to_press.append(other)
                else:
                    print(f"[Input] Warning: Unknown modifier key: {mod}")

        try:
            # Move to start using Bezier-interpolated movement
            curr_x = (
                self.current_x if self.current_x is not None else (self.width / 2.0)
            )
            curr_y = (
                self.current_y
                if self.current_y is not None
                else (self.height / 2.0)
            )
            dest_x, dest_y = trajectory[0]

            to_start_path = self._evaluate_bezier_interpolated_path(
                curr_x, curr_y, dest_x, dest_y, steps=30
            )
            self._execute_interpolated_motion(to_start_path, duration_ms=500)

            time.sleep(0.05)

            # Press modifier keys right before pressing pointer button
            for keysym in keysyms_to_press:
                self.remote_desktop.NotifyKeyboardKeysym(
                    self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(1)
                )
                time.sleep(0.05)
            if keysyms_to_press:
                time.sleep(0.1)

            try:
                # Press button
                self.remote_desktop.NotifyPointerButton(
                    self.session_handle, {}, dbus.Int32(btn_code), dbus.UInt32(1)
                )
                time.sleep(0.1)  # Wait 100ms after button press

                # Perform interpolated motions
                DURATION_US = 1000000
                SLEEP_US = DURATION_US // STEPS
                for x_val, y_val in trajectory[1:]:
                    self.remote_desktop.NotifyPointerMotionAbsolute(
                        self.session_handle,
                        {},
                        dbus.UInt32(self.stream_id),
                        dbus.Double(x_val),
                        dbus.Double(y_val),
                    )
                    self.current_x = x_val
                    self.current_y = y_val
                    time.sleep(SLEEP_US / 1000000.0)

                time.sleep(0.1)  # Wait 100ms before releasing
            finally:
                self.remote_desktop.NotifyPointerButton(
                    self.session_handle, {}, dbus.Int32(btn_code), dbus.UInt32(0)
                )
                time.sleep(0.05)
            return True
        except Exception as e:
            print("[Input] Drag failed:", e)
            return False
        finally:
            # Release modifier keys in reverse order
            for keysym in reversed(keysyms_to_press):
                try:
                    self.remote_desktop.NotifyKeyboardKeysym(
                        self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(0)
                    )
                    time.sleep(0.05)
                except Exception as ex:
                    print(f"[Input] Error releasing modifier keysym {keysym}:", ex)

    def type_char(self, char):
        needs_shift = False
        base_char = char

        if char == "\n":
            keysym = 0xFF0D
        elif char == "\t":
            keysym = 0xFF09
        else:
            if char.isupper():
                needs_shift = True
                base_char = char.lower()
            elif char in SHIFT_MAP:
                needs_shift = True
                base_char = SHIFT_MAP[char]

            base_ord = ord(base_char)
            if base_ord > 0xFF:
                keysym = 0x01000000 | base_ord
            else:
                keysym = base_ord

        try:
            try:
                if needs_shift:
                    self.remote_desktop.NotifyKeyboardKeysym(
                        self.session_handle, {}, dbus.UInt32(0xFFE1), dbus.UInt32(1)
                    )
                    time.sleep(0.025)

                self.remote_desktop.NotifyKeyboardKeysym(
                    self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(1)
                )
                time.sleep(0.025)
            finally:
                self.remote_desktop.NotifyKeyboardKeysym(
                    self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(0)
                )
                time.sleep(0.025)

                if needs_shift:
                    self.remote_desktop.NotifyKeyboardKeysym(
                        self.session_handle, {}, dbus.UInt32(0xFFE1), dbus.UInt32(0)
                    )
                    time.sleep(0.025)
            return True
        except Exception as e:
            print(f"[Input] Type character '{char}' failed:", e)
            return False

    def input_text(self, text):
        if self.session_handle is None:
            return False

        print(f'[Input] Typing text: "{text}"')
        for char in text:
            if not self.type_char(char):
                return False
        return True

    def press_key(self, key):
        if self.session_handle is None:
            return False

        # Parse key combinations, handling '+' as a key safely
        if key == "+":
            parts = ["+"]
        else:
            raw_parts = key.split("+")
            parts = []
            i = 0
            while i < len(raw_parts):
                part = raw_parts[i]
                if part == "" and i > 0 and raw_parts[i - 1] != "":
                    parts.append("+")
                elif part != "":
                    parts.append(part.strip().lower())
                i += 1

        keysyms = []
        for part in parts:
            if part in KEYSYM_MAP:
                val = KEYSYM_MAP[part]
                keysyms.append(val)
                if part in ("meta", "super", "win"):
                    other = 0xFFE7 if val == 0xFFEB else 0xFFEB
                    if other not in keysyms:
                        keysyms.append(other)
            elif len(part) == 1:
                keysyms.append(ord(part))
            else:
                print(f"[Input] Unknown key keysym mapping for: {part}")
                return False

        print(
            f"[Input] Pressing key combo: {key} (keysyms: {[hex(k) for k in keysyms]})"
        )
        try:
            try:
                for keysym in keysyms:
                    self.remote_desktop.NotifyKeyboardKeysym(
                        self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(1)
                    )
                    time.sleep(0.05)
                if any(part in ("meta", "super", "win") for part in parts):
                    time.sleep(0.1)
            finally:
                for keysym in reversed(keysyms):
                    self.remote_desktop.NotifyKeyboardKeysym(
                        self.session_handle, {}, dbus.UInt32(keysym), dbus.UInt32(0)
                    )
                    time.sleep(0.05)
            return True
        except Exception as e:
            print(f"[Input] Press combo {key} failed:", e)
            return False


@dataclass
class SessionRequest:
    token: str
    pid: str
    sender: str
    app_name: str
    identity: Union[str, Tuple[str, str]]
    client_token: str
    callbacks: List[Callable]
    expected_owner_token: str
    replaces_app: str
    replaces_pid: str
    received_at: float
    exe_path: str = ""
    script_path: str = ""
    exe_deleted: bool = False
    auth_proc: Optional[subprocess.Popen] = None


class _KWinRequest:
    """One in-flight KWin script call, matched to its reply by req_id."""

    def __init__(self):
        self.req_id = uuid.uuid4().hex
        self.event = threading.Event()
        self.payload = None


_UNSET = object()

# Commands that move the pointer or inject input relative to the operating
# context.  They are rejected while the context is lost or stale.
POINTER_METHODS = ("click", "move", "move_mouse", "drag", "fill_text", "scroll")
# Commands that inject no input, so a window list fetched before running them
# is still accurate for windows_summary afterwards.
CONFIRMATION_CROP_METHODS = (
    "click", "move", "move_mouse", "drag", "fill_text", "input_text", "press_key",
)
NO_INPUT_METHODS = ("get_desktop_state", "set_operating_context", "reset_context")

# KWin's internalId.toString(): a braced or bare UUID.  Anything else never
# enters the id maps or a KWin script.
KWIN_UUID_RE = re.compile(
    r"^\{?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}?$"
)

KWIN_DBUS_PREAMBLE = (
    'function __plasmallm_reply(payload) {\n'
    '    callDBus("com.joshuaroman.plasmallm.DesktopDriver", '
    '"/com/joshuaroman/plasmallm/DesktopDriver", '
    '"com.joshuaroman.plasmallm.DesktopDriver", "ReceiveWindowsInfo", '
    'JSON.stringify({req_id: __plasmallm_req_id, payload: payload}));\n'
    '}\n'
)


class PlasmallmDriverService(dbus.service.Object):
    def __init__(self, portal_controller):
        self.portal = portal_controller
        self.session_active = False
        self.session_pending = False
        self.token = ""
        self.owner_pid = ""
        self._kwin_lock = threading.Lock()
        self._kwin_pending = None
        self.owner_name = ""
        self.owner_app_name = ""
        self.session_started_at = 0
        self.indicator_proc = None
        self._owner_request = None
        self._challenger = None
        self._pending_start_callbacks: List[Callable] = []
        self._start_replies = deque()
        self._start_reply_source = None
        self._caller_cache = {}
        self._cooldowns = CooldownTracker()
        self._auth_threads = []
        self._reap_threads = []
        self.loop = None
        self.whitelist: Dict[str, Set[Tuple[str, str]]] = {}
        # Operating context.  All fields are guarded by context_lock.  Window
        # queries run only on the worker thread; the GLib main loop (session
        # stop) resets this state without ever calling KWin.
        self.context_lock = threading.RLock()
        self.operating_context_type = "global"  # global | window | region | lost
        self.operating_context_uuid = None  # real KWin uuid, window contexts only
        self.operating_context_region = None
        self.operating_context_geometry = None  # logical px {x, y, width, height}
        self.operating_context_generation = 0
        self.operating_context_fingerprint = None
        self.operating_context_target = None  # pid / class / name / title of the window
        self.window_id_map = {}
        self.window_uuid_map = {}
        self._cmd_snapshot = _UNSET
        self._cmd_snapshot_is_post = False
        self._cmd_query_failed = False
        self._cmd_context_changed = False

        self.command_queue = queue.Queue()
        self.command_lock = threading.Lock()
        self.session_lock = threading.RLock()
        # Bumped whenever the session owner changes (guarded by session_lock).
        # A command remembers the epoch it was authorized under and is dropped
        # if the epoch has moved on.
        self.session_epoch = 0
        self._cmd_epoch = None
        self._cmd_snapshot_malformed = False
        self._query_malformed = False
        self._last_crop_bounds = None
        self.worker_thread = threading.Thread(target=self._command_worker, daemon=True)
        self.worker_thread.start()

        try:
            self.session_bus = dbus.SessionBus()
            self.bus_name = dbus.service.BusName(
                "com.joshuaroman.plasmallm.DesktopDriver",
                bus=self.session_bus,
                do_not_queue=True,
            )
            dbus.service.Object.__init__(
                self, self.bus_name, "/com/joshuaroman/plasmallm/DesktopDriver"
            )
            print(
                "[D-Bus] Service registered: com.joshuaroman.plasmallm.DesktopDriver at /com/joshuaroman/plasmallm/DesktopDriver"
            )

            # Watch for client disconnects
            self.session_bus.add_signal_receiver(
                self.on_name_owner_changed,
                signal_name="NameOwnerChanged",
                dbus_interface="org.freedesktop.DBus",
                bus_name="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
            )
        except Exception as e:
            print(
                "[D-Bus] Error registering service: PlasmallmDriverService name registration failed.",
                e,
            )
            print("[D-Bus] Make sure no other instance is running.")
            sys.exit(1)

    def on_name_owner_changed(self, name, old_owner, new_owner):
        if new_owner:
            return
        self._caller_cache.pop(name, None)
        with self.session_lock:
            owner_left = name == self.owner_name
            challenger_left = self._challenger and name == self._challenger.sender
        if challenger_left:
            self._terminate_process(self._cancel_challenger("stopped"))
        if owner_left:
            self.stop_session_impl(reason="client_disconnected")

    def set_loop(self, loop):
        self.loop = loop

    @dbus.service.signal("com.joshuaroman.plasmallm.DesktopDriver", signature="b")
    def SessionStatusChanged(self, active):
        print(f"[D-Bus Signal] SessionStatusChanged emitted: {active}")

    @dbus.service.signal("com.joshuaroman.plasmallm.DesktopDriver", signature="bs")
    def SessionStatusChangedEx(self, active, reason):
        print(f"[D-Bus Signal] SessionStatusChangedEx emitted: {active}, {reason}")

    def _emit_session_status(self, active, reason):
        self.SessionStatusChanged(active)
        self.SessionStatusChangedEx(active, reason)

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="s", out_signature="",
        sender_keyword="sender",
    )
    def ReceiveWindowsInfo(self, data, sender=None):
        # Runs on the GLib main loop: no KWin calls, no waiting.  A reply is
        # accepted only from KWin's own connection and only if it carries the
        # req_id of the request in flight.
        try:
            kwin_owner = str(self.session_bus.get_name_owner("org.kde.KWin"))
        except dbus.DBusException as exc:
            print(f"[Daemon] Ignoring ReceiveWindowsInfo: cannot resolve the KWin owner: {exc}")
            return
        if not sender or sender != kwin_owner:
            print("[Daemon] Ignoring ReceiveWindowsInfo from a sender that is not KWin")
            return
        try:
            msg = json.loads(str(data))
        except ValueError:
            print("[Daemon] Ignoring unparsable ReceiveWindowsInfo payload")
            return
        pending = self._kwin_pending
        if not isinstance(msg, dict) or pending is None or msg.get("req_id") != pending.req_id:
            print("[Daemon] Ignoring ReceiveWindowsInfo reply with no matching request id")
            return
        pending.payload = msg.get("payload")
        pending.event.set()

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="", out_signature="b"
    )
    def Terminate(self):
        print("[D-Bus Method] Terminate called")
        if self.loop:
            GLib.idle_add(self.loop.quit)
        else:
            sys.exit(0)
        return True

    def _get_caller_pid(self, sender):
        if sender in self._caller_cache:
            return self._caller_cache[sender]
        try:
            bus_obj = self.session_bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus")
            iface = dbus.Interface(bus_obj, "org.freedesktop.DBus")
            pid = str(int(iface.GetConnectionCredentials(sender)["ProcessID"]))
        except Exception as exc:
            print(f"[Daemon] Could not resolve caller credentials: {exc}")
            return ""
        self._caller_cache[sender] = pid
        return pid

    def get_caller_info(self, sender):
        pid = self._get_caller_pid(sender)
        if not pid:
            return "", "", "", "Unknown App", False
        proc_dir = f"/proc/{pid}"
        exe_path = ""
        exe_deleted = False
        parts = []
        cwd = ""
        try:
            exe_path = os.readlink(f"{proc_dir}/exe")
            exe_deleted = exe_path.endswith(" (deleted)")
            if exe_deleted:
                exe_path = exe_path[:-len(" (deleted)")]
        except OSError:
            pass
        try:
            with open(f"{proc_dir}/cmdline", "rb") as cmdline:
                parts = [os.fsdecode(arg) for arg in cmdline.read().rstrip(b"\0").split(b"\0")]
            cwd = os.readlink(f"{proc_dir}/cwd")
        except OSError:
            pass
        script_path = parse_interpreter_script(exe_path, parts, cwd)
        app_name = os.path.basename(script_path or exe_path or (parts[0] if parts else ""))
        return pid, exe_path, script_path, app_name or f"PID {pid}", exe_deleted

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="", out_signature="b"
    )
    def IsSessionActive(self):
        with self.session_lock:
            active = self.session_active and self.portal.session_handle is not None
        return active

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="", out_signature="bsits"
    )
    def GetSessionInfo(self):
        with self.session_lock:
            return (
                self.session_active, self.owner_app_name, int(self.owner_pid or 0),
                self.session_started_at, self._token_id(self.token),
            )

    @staticmethod
    def _token_id(token):
        return hashlib.sha256(token.encode()).hexdigest()[:12] if token else ""

    @staticmethod
    def _token_hash(token):
        return hashlib.sha256(token.encode()).hexdigest() if token else ""

    def _check_whitelist(self, client_token, exe_path, script_path, exe_deleted, pid=""):
        if not client_token:
            return False
        token_hash = self._token_hash(client_token)
        token_id = self._token_id(client_token)
        with self.session_lock:
            allowed = self.whitelist.get(token_hash)
            if not allowed:
                return False
            if exe_deleted:
                print(
                    f"[Daemon][Auth] WARNING: Deleted executable presented warm token "
                    f"(pid={pid}, exe={exe_path!r}, script={script_path!r}, token_id={token_id})"
                )
                return False
            if (
                not caller_has_program_file(exe_path, script_path)
                or (exe_path, script_path) not in allowed
            ):
                print(
                    f"[Daemon][Auth] WARNING: Warm token presented by different caller "
                    f"(pid={pid}, exe={exe_path!r}, script={script_path!r}, token_id={token_id}, "
                    f"known_count={len(allowed)})"
                )
                return False
            return True

    def _record_whitelist(self, client_token, exe_path, script_path, exe_deleted, pid=""):
        if not client_token:
            return False
        token_id = self._token_id(client_token)
        if exe_deleted or not caller_has_program_file(exe_path, script_path):
            print(
                f"[Daemon][Auth] Refusing to whitelist caller "
                f"(exe_deleted={exe_deleted}, pid={pid}, exe={exe_path!r}, "
                f"script={script_path!r}, token_id={token_id})"
            )
            return False
        token_hash = self._token_hash(client_token)
        with self.session_lock:
            bucket = self.whitelist.setdefault(token_hash, set())
            added = (exe_path, script_path) not in bucket
            bucket.add((exe_path, script_path))
        if added:
            print(
                f"[Daemon][Auth] Whitelisted caller "
                f"(pid={pid}, exe={exe_path!r}, script={script_path!r}, token_id={token_id})"
            )
        return True

    def _busy_detail(self):
        return {
            "owner_name": self.owner_app_name,
            "owner_pid": int(self.owner_pid or 0),
            "started": self.session_started_at,
            "pending": self.session_pending,
        }

    def _resolve_start_callbacks(self, callbacks, ok, token, reason, detail=None):
        with self.session_lock:
            if not callbacks:
                return
            if ok:
                detail = {"token_id": self._token_id(token)}
            args = (ok, token, reason, json.dumps(detail or {}))
            self._start_replies.extend((callback, args) for callback in callbacks)
            callbacks.clear()
            self._schedule_start_replies()

    def _schedule_start_replies(self):
        if self._start_reply_source is None:
            self._start_reply_source = GLib.idle_add(self._send_start_replies)

    def _queue_session_status(self, active, reason):
        self._start_replies.append((self._emit_session_status, (active, reason)))
        self._schedule_start_replies()

    def _send_start_replies(self):
        self._start_reply_source = None
        while self._start_replies:
            callback, args = self._start_replies.popleft()
            try:
                callback(*args)
            except Exception as exc:
                print(f"[Daemon] Could not reply to session request: {exc}")
        return False

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver",
        in_signature="s", out_signature="bs", sender_keyword="sender",
        async_callbacks=("callback", "errback"),
    )
    def StartSession(self, client_token, sender=None, callback=None, errback=None):
        def legacy_cb(ok, token, reason, detail):
            callback(ok, token)

        self._start_session_impl(client_token, False, sender, legacy_cb)

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver",
        in_signature="sb", out_signature="bsss", sender_keyword="sender",
        async_callbacks=("callback", "errback"),
    )
    def StartSessionEx(self, client_token, force, sender=None, callback=None, errback=None):
        self._start_session_impl(client_token, force, sender, callback)

    def _start_session_impl(self, client_token, force, sender, callback):
        received_at = time.monotonic()
        callbacks = [callback]
        pid, exe_path, script_path, app_name, exe_deleted = self.get_caller_info(sender)
        token_id = self._token_id(client_token) or "none"
        if not pid:
            print(f"[Daemon][Auth] Denied session start: missing caller PID (token_id={token_id})")
            self._resolve_start_callbacks(callbacks, False, "", "denied")
            return
        identity = (exe_path, script_path) if exe_path else f"pid:{pid}"

        with self.session_lock:
            if self.owner_pid == pid:
                print(
                    f"[Daemon][Auth] Same-PID reuse (pid={pid}, exe={exe_path!r}, "
                    f"script={script_path!r}, token_id={token_id}, pending={self.session_pending})"
                )
                if self.session_pending:
                    self._pending_start_callbacks.append(callback)
                else:
                    self._resolve_start_callbacks(callbacks, True, self.token, "granted")
                return
            if self._challenger and self._challenger.pid == pid:
                print(
                    f"[Daemon][Auth] Same-PID challenger join (pid={pid}, exe={exe_path!r}, "
                    f"script={script_path!r}, token_id={token_id})"
                )
                self._challenger.callbacks.append(callback)
                return
            retry_after = self._cooldowns.retry_after(identity)
            if retry_after > 0:
                print(
                    f"[Daemon][Auth] Rate-limited (pid={pid}, exe={exe_path!r}, "
                    f"script={script_path!r}, token_id={token_id}, retry_after_s={retry_after:.2f})"
                )
                self._resolve_start_callbacks(
                    callbacks, False, "", "rate_limited", {"retry_after_s": retry_after}
                )
                return
            if self.token and (not force or self._challenger is not None):
                print(
                    f"[Daemon][Auth] Busy (pid={pid}, exe={exe_path!r}, "
                    f"script={script_path!r}, token_id={token_id}, owner_pid={self.owner_pid})"
                )
                self._resolve_start_callbacks(callbacks, False, "", "busy", self._busy_detail())
                return
            request = SessionRequest(
                token=str(uuid.uuid4()), pid=pid, sender=sender, app_name=app_name,
                identity=identity, client_token=client_token, callbacks=callbacks,
                expected_owner_token=self.token, replaces_app=self.owner_app_name,
                replaces_pid=self.owner_pid, exe_path=exe_path,
                script_path=script_path, exe_deleted=exe_deleted, received_at=received_at,
            )
            if self.token:
                self._challenger = request
            else:
                self._set_session_owner(request)
            whitelisted = not request.expected_owner_token and self._check_whitelist(
                client_token, exe_path, script_path, exe_deleted, pid=pid
            )

        if whitelisted:
            print(
                f"[Daemon][Auth] Whitelist hit (pid={pid}, exe={exe_path!r}, "
                f"script={script_path!r}, token_id={token_id}, force={bool(force)})"
            )
            self._on_auth_result(request, None)
        else:
            print(
                f"[Daemon][Auth] Consent required (pid={pid}, exe={exe_path!r}, "
                f"script={script_path!r}, token_id={token_id}, force={bool(force)})"
            )
            try:
                self._auth_threads = [t for t in self._auth_threads if t.is_alive()]
                thread = threading.Thread(target=self.run_auth_and_negotiate, args=(request,), daemon=True)
                thread.start()
                self._auth_threads.append(thread)
            except RuntimeError as exc:
                print(f"[Daemon] Could not start consent thread: {exc}")
                self._on_auth_result(request, "denied")

    def _set_session_owner(self, request):
        self.session_epoch += 1
        self.token = request.token
        self.owner_pid = request.pid
        self.owner_name = request.sender
        self.owner_app_name = request.app_name
        self.session_started_at = 0
        self.session_active = False
        self.session_pending = True
        self._owner_request = request
        self._pending_start_callbacks = request.callbacks

    def run_auth_and_negotiate(self, request):
        env = os.environ.copy()
        env["PLASMALLM_APP_NAME"] = request.app_name
        env["PLASMALLM_PID"] = request.pid
        env["PLASMALLM_EXE"] = request.exe_path
        env["PLASMALLM_SCRIPT"] = request.script_path
        if request.expected_owner_token:
            env["PLASMALLM_REPLACES_APP"] = request.replaces_app
            env["PLASMALLM_REPLACES_PID"] = request.replaces_pid
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plasmallm-auth-dialog.py")

        proc = None
        reason = None
        try:
            proc = subprocess.Popen([sys.executable, script], env=env)
            with self.session_lock:
                current = request is self._owner_request or request is self._challenger
                if current:
                    request.auth_proc = proc
            if not current:
                self._terminate_process(proc, wait=True)
                return
            if proc.wait(timeout=60.0) != 0:
                reason = "denied"
        except subprocess.TimeoutExpired:
            reason = "timeout"
            self._terminate_process(proc, wait=True)
        except Exception as exc:
            print(f"[Daemon] Consent dialog failed: {exc}")
            reason = "denied"
            self._terminate_process(proc, wait=True)
        finally:
            with self.session_lock:
                if request.auth_proc is proc:
                    request.auth_proc = None
        GLib.idle_add(self._on_auth_result, request, reason)

    def _on_auth_result(self, request, reason):
        old_procs = ()
        took_over = False
        token_id = self._token_id(request.client_token) or "none"
        with self.session_lock:
            if request is self._challenger:
                if reason:
                    print(
                        f"[Daemon][Auth] Challenger {reason} (pid={request.pid}, "
                        f"exe={request.exe_path!r}, script={request.script_path!r}, token_id={token_id})"
                    )
                    self._cancel_challenger(reason)
                    return
                self._challenger = None
                if self.token not in ("", request.expected_owner_token):
                    print(
                        f"[Daemon][Auth] Challenger lost race (busy) (pid={request.pid}, "
                        f"exe={request.exe_path!r}, script={request.script_path!r}, token_id={token_id})"
                    )
                    self._resolve_start_callbacks(
                        request.callbacks, False, "", "busy", self._busy_detail()
                    )
                    return
                if self.token:
                    took_over = True
                    print(
                        f"[Daemon][Auth] Takeover approved (pid={request.pid}, "
                        f"exe={request.exe_path!r}, script={request.script_path!r}, "
                        f"token_id={token_id}, replaced_pid={self.owner_pid})"
                    )
                    old_procs = self._clear_session_owner("superseded")
                self._set_session_owner(request)
            elif request is not self._owner_request:
                return

        if reason:
            print(
                f"[Daemon][Auth] Auth {reason} (pid={request.pid}, "
                f"exe={request.exe_path!r}, script={request.script_path!r}, token_id={token_id})"
            )
            self.stop_session_impl(reason=reason)
            return
        for proc in old_procs:
            self._terminate_process(proc)
        if took_over:
            self._queue_session_status(False, "superseded")
        if request.client_token:
            pid, exe_path, script_path, _, exe_deleted = self.get_caller_info(request.sender)
            if (pid, exe_path, script_path, exe_deleted) == (
                request.pid, request.exe_path, request.script_path, request.exe_deleted,
            ):
                self._record_whitelist(
                    request.client_token, exe_path, script_path, exe_deleted, pid=pid
                )
            else:
                print(f"[Daemon][Auth] Caller identity changed during consent (pid={request.pid})")
        else:
            print(
                f"[Daemon][Auth] Authorized without client_token (pid={request.pid}, "
                f"exe={request.exe_path!r}, script={request.script_path!r})"
            )
        self.start_portal_on_main(request)

    def start_portal_on_main(self, request):
        sess_token = request.token

        def on_portal_ready(ok, reason=""):
            with self.session_lock:
                if self.token != sess_token:
                    return
                if ok:
                    self.session_active = True
                    self.session_pending = False
                    self.session_started_at = int(time.time())
                    self._resolve_start_callbacks(
                        self._pending_start_callbacks, True, sess_token, "granted"
                    )
            if not ok:
                self.stop_session_impl(reason=reason)
                return

            indicator_script = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "plasmallm-indicator.py"
            )
            env = os.environ.copy()
            env["PLASMALLM_APP_NAME"] = request.app_name
            try:
                self.indicator_proc = subprocess.Popen([sys.executable, indicator_script], env=env)
            except OSError as exc:
                print(f"[Daemon] Failed to spawn indicator: {exc}")
            self._queue_session_status(True, "started")

        if self.portal.negotiating:
            self.portal.attach(on_portal_ready, request.received_at)
        elif self.portal.session_handle and self.portal.stream_id is not None:
            on_portal_ready(True)
        else:
            self.portal.start(on_portal_ready, request.received_at)

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="", out_signature="b",
        sender_keyword="sender",
    )
    def StopSession(self, sender=None):
        pid = self._get_caller_pid(sender)
        with self.session_lock:
            challenger = self._challenger
            owns_session = pid and (
                pid == self.owner_pid
                or (self.indicator_proc and pid == str(self.indicator_proc.pid))
            )
            session_exists = bool(self.token)

        if challenger and pid == challenger.pid:
            proc = self._cancel_challenger("stopped")
            self._terminate_process(proc)
            return True
        if not session_exists:
            return True
        if not owns_session:
            # Prevent accidental cross-client stops. Terminate still exits the daemon.
            print(f"[Daemon] Refusing StopSession from non-owner PID {pid}")
            return False
        self.stop_session_impl()
        return True

    def _clear_session_owner(self, reason):
        request = self._owner_request
        if request and reason in ("denied", "timeout", "superseded"):
            self._cooldowns.record(request.identity)
        self.session_epoch += 1
        reply_reason = reason if reason in ("denied", "timeout", "superseded", "portal_failed") else "stopped"
        self._resolve_start_callbacks(self._pending_start_callbacks, False, "", reply_reason)
        procs = (request.auth_proc if request else None, self.indicator_proc)
        self._owner_request = None
        self.indicator_proc = None
        self.session_active = False
        self.session_pending = False
        self.session_started_at = 0
        self.token = ""
        self.owner_pid = ""
        self.owner_name = ""
        self.owner_app_name = ""
        self._reset_context_state()
        return procs

    def _cancel_challenger(self, reason):
        with self.session_lock:
            request = self._challenger
            if request is None:
                return None
            self._challenger = None
            if reason in ("denied", "timeout"):
                self._cooldowns.record(request.identity)
            self._resolve_start_callbacks(request.callbacks, False, "", reason)
            return request.auth_proc

    def _terminate_process(self, proc, wait=False):
        if proc is None:
            return

        def reap():
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass

        try:
            proc.terminate()
        except OSError:
            pass
        if wait:
            reap()
        else:
            self._reap_threads = [t for t in self._reap_threads if t.is_alive()]
            thread = threading.Thread(target=reap, daemon=True)
            thread.start()
            self._reap_threads.append(thread)

    def stop_session_impl(self, close_portal=False, reason="stopped"):
        with self.session_lock:
            had_owner = bool(self.token)
            procs = self._clear_session_owner(reason)
            if close_portal:
                procs += (self._cancel_challenger("stopped"),)

        for proc in procs:
            self._terminate_process(proc, wait=close_portal)
        if had_owner:
            self._queue_session_status(False, reason)
        if self.portal.negotiating and not close_portal:
            self.portal.detach()
        if close_portal:
            self.portal.close(wait=True)
            for thread in self._auth_threads + self._reap_threads:
                thread.join()
            if self._start_reply_source is not None:
                GLib.source_remove(self._start_reply_source)
                self._send_start_replies()
        if close_portal:
            self.session_bus.flush()

    def _reset_context_state(self):
        """Back to the global context.  Never touches KWin, so the GLib main
        loop (stop_session_impl) can call it."""
        with self.context_lock:
            self.operating_context_type = "global"
            self.operating_context_uuid = None
            self.operating_context_region = None
            self.operating_context_geometry = None
            self.operating_context_fingerprint = None
            self.operating_context_target = None
            self.operating_context_generation += 1

    def _session_changed(self) -> bool:
        """True if the session this command was authorized under is gone."""
        with self.session_lock:
            return self._cmd_epoch is None or self._cmd_epoch != self.session_epoch

    def _session_changed_error(self) -> dict:
        return {
            "status": "error",
            "error_code": "session_changed",
            "message": "The session that sent this command ended before it could act.",
        }

    def _run_kwin_script(self, script_name, js_body, timeout=1.5):
        """Run a throwaway KWin script and return its payload, or None.

        js_body calls __plasmallm_reply(value) exactly once.  The reply comes
        back through ReceiveWindowsInfo wrapped with this call's req_id, so a
        late reply from an earlier, timed-out script is ignored instead of
        being taken for this one.  Must never run on the GLib main loop: the
        reply is delivered by that loop and waiting for it there would
        deadlock.
        """
        if threading.current_thread() is threading.main_thread():
            print("[Daemon] Refusing to run a KWin script on the main thread")
            return None

        with self._kwin_lock:
            request = _KWinRequest()
            self._kwin_pending = request
            plugin_name = f"{script_name}_{request.req_id[:12]}"
            source = (
                f'var __plasmallm_req_id = {json.dumps(request.req_id)};\n'
                + KWIN_DBUS_PREAMBLE
                + js_body
            )
            script_path = None
            scripting_iface = None
            loaded = False
            try:
                with tempfile.NamedTemporaryFile(suffix=".js", mode="w", delete=False) as f:
                    f.write(source)
                    script_path = f.name

                scripting_obj = self.session_bus.get_object('org.kde.KWin', '/Scripting')
                scripting_iface = dbus.Interface(scripting_obj, 'org.kde.kwin.Scripting')
                script_id = scripting_iface.loadScript(script_path, plugin_name, signature='ss')
                loaded = True

                script_obj = self.session_bus.get_object('org.kde.KWin', f"/Scripting/Script{script_id}")
                dbus.Interface(script_obj, 'org.kde.kwin.Script').run()

                if not request.event.wait(timeout):
                    print(f"[Daemon] KWin script {script_name} gave no reply within {timeout:g}s")
                    return None
                return request.payload
            except Exception as e:
                print(f"[Daemon] KWin script {script_name} failed: {e}")
                return None
            finally:
                self._kwin_pending = None
                if loaded and scripting_iface is not None:
                    try:
                        scripting_iface.unloadScript(plugin_name)
                    except Exception:
                        pass
                if script_path and os.path.exists(script_path):
                    try:
                        os.remove(script_path)
                    except OSError:
                        pass

    def _get_active_window_geometry(self) -> Optional[Tuple[float, float, float, float]]:
        js_body = """
        var w = workspace.activeWindow;
        if (w && w.normalWindow) {
            __plasmallm_reply({found: true, x: w.x, y: w.y, width: w.width, height: w.height});
        } else {
            __plasmallm_reply({found: false});
        }
        """
        data = self._run_kwin_script("kwin_get_active_window", js_body)
        if not isinstance(data, dict) or not data.get("found"):
            return None
        try:
            return (
                float(data["x"]),
                float(data["y"]),
                float(data["width"]),
                float(data["height"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _crop_cursor_region(self, img: Image.Image) -> Image.Image:
        curr_x = self.portal.current_x
        curr_y = self.portal.current_y

        if curr_x is None or curr_y is None:
            curr_x = self.portal.width / 2.0
            curr_y = self.portal.height / 2.0

        orig_w, orig_h = img.size
        scale_x = float(orig_w) / self.portal.width if self.portal.width > 0 else 1.0
        scale_y = float(orig_h) / self.portal.height if self.portal.height > 0 else 1.0

        phys_x = int(curr_x * scale_x)
        phys_y = int(curr_y * scale_y)

        crop_w = 400
        crop_h = 400

        x1 = max(0, phys_x - crop_w // 2)
        y1 = max(0, phys_y - crop_h // 2)
        x2 = min(orig_w, phys_x + crop_w // 2)
        y2 = min(orig_h, phys_y + crop_h // 2)

        if x2 > x1 and y2 > y1:
            return img.crop((x1, y1, x2, y2))
        return img

    def _crop_active_window_region(self, img: Image.Image) -> Image.Image:
        geom = self._get_active_window_geometry()
        if not geom:
            print("[Screenshot] No active window found or query failed. Returning full-screen image.")
            return img

        wx, wy, ww, wh = geom

        orig_w, orig_h = img.size
        scale_x = float(orig_w) / self.portal.width if self.portal.width > 0 else 1.0
        scale_y = float(orig_h) / self.portal.height if self.portal.height > 0 else 1.0

        x1 = max(0, int(wx * scale_x))
        y1 = max(0, int(wy * scale_y))
        x2 = min(orig_w, int((wx + ww) * scale_x))
        y2 = min(orig_h, int((wy + wh) * scale_y))

        if x2 > x1 and y2 > y1:
            return img.crop((x1, y1, x2, y2))
        return img

    def _get_screenshot_image(self, window="full") -> Image.Image:
        img = None
        if (
            hasattr(self, "portal")
            and self.portal
            and self.portal.stream_id is not None
        ):
            try:
                cmd = [
                    "gst-launch-1.0", "-q",
                    "pipewiresrc", f"path={self.portal.stream_id}", "num-buffers=1",
                    "!", "videoconvert",
                    "!", "pngenc",
                    "!", "fdsink", "fd=1"
                ]
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
                if res.returncode == 0 and len(res.stdout) > 0:
                    img = Image.open(io.BytesIO(res.stdout))
                    img.load()
                else:
                    print(f"[Screenshot] PipeWire capture failed with code {res.returncode}. Stderr: {res.stderr.decode('utf-8', errors='ignore')}")
            except Exception as e:
                print(f"[Screenshot] PipeWire capture failed with exception: {e}")

        if img is None:
            raise Exception("Screenshot capture failed: Active portal session and GStreamer are required.")

        if window == "full":
            return img
        elif window == "cursor":
            return self._crop_cursor_region(img)
        elif window == "active":
            return self._crop_active_window_region(img)
        
        return img

    def _capture_raw_screenshot(self) -> Optional[Image.Image]:
        try:
            return self._get_screenshot_image(window="full")
        except Exception as e:
            print("[Screenshot] Raw capture failed:", e)
        return None


    def _execute_screenshot(
        self, window="full", draw_target=None, draw_drag=None, preloaded_img=None, save_path=None, opts=None
    ) -> dict:
        opts = opts or parse_capture_options({})
        try:
            if window == "full" and preloaded_img is not None:
                img = preloaded_img.copy()
            else:
                img = self._get_screenshot_image(window=window)

            orig_w, orig_h = img.size

            if draw_target or draw_drag:
                img = img.convert("RGBA")
                overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
                draw = ImageDraw.Draw(overlay)

                scale_x = float(orig_w) / self.portal.width if self.portal.width > 0 else 1.0
                scale_y = float(orig_h) / self.portal.height if self.portal.height > 0 else 1.0

                if draw_target:
                    tx_log, ty_log = draw_target
                    cx_rel = int(tx_log * scale_x)
                    cy_rel = int(ty_log * scale_y)
                    color = (243, 139, 168, 255)
                    # Left arrow pointing right
                    draw.line(
                        [(cx_rel - 30, cy_rel), (cx_rel - 10, cy_rel)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel - 15, cy_rel - 5), (cx_rel - 10, cy_rel)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel - 15, cy_rel + 5), (cx_rel - 10, cy_rel)],
                        fill=color,
                        width=2,
                    )

                    # Right arrow pointing left
                    draw.line(
                        [(cx_rel + 30, cy_rel), (cx_rel + 10, cy_rel)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel + 15, cy_rel - 5), (cx_rel + 10, cy_rel)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel + 15, cy_rel + 5), (cx_rel + 10, cy_rel)],
                        fill=color,
                        width=2,
                    )

                    # Top arrow pointing down
                    draw.line(
                        [(cx_rel, cy_rel - 30), (cx_rel, cy_rel - 10)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel - 5, cy_rel - 15), (cx_rel, cy_rel - 10)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel + 5, cy_rel - 15), (cx_rel, cy_rel - 10)],
                        fill=color,
                        width=2,
                    )

                    # Bottom arrow pointing up
                    draw.line(
                        [(cx_rel, cy_rel + 30), (cx_rel, cy_rel + 10)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel - 5, cy_rel + 15), (cx_rel, cy_rel + 10)],
                        fill=color,
                        width=2,
                    )
                    draw.line(
                        [(cx_rel + 5, cy_rel + 15), (cx_rel, cy_rel + 10)],
                        fill=color,
                        width=2,
                    )

                if draw_drag:
                    pts = [(int(p[0] * scale_x), int(p[1] * scale_y)) for p in draw_drag]
                    if len(pts) > 0:
                        x1_rel, y1_rel = pts[0]
                        draw.ellipse(
                            [x1_rel - 8, y1_rel - 8, x1_rel + 8, y1_rel + 8],
                            outline=(166, 227, 161, 255),
                            width=2,
                        )
                        draw.ellipse(
                            [x1_rel - 3, y1_rel - 3, x1_rel + 3, y1_rel + 3],
                            fill=(166, 227, 161, 255),
                        )
                        if len(pts) > 1:
                            draw.line(pts, fill=(137, 180, 250, 255), width=3)
                            x2_rel, y2_rel = pts[-1]
                            draw.polygon(
                                [
                                    (x2_rel, y2_rel - 8),
                                    (x2_rel + 8, y2_rel),
                                    (x2_rel, y2_rel + 8),
                                    (x2_rel - 8, y2_rel),
                                ],
                                fill=(137, 180, 250, 255),
                            )

                img = Image.alpha_composite(img, overlay).convert("RGB")

            crop_bounds = None
            if opts.crop:
                img, crop_bounds = self._crop_to_context_fraction(img, opts.crop)

            # Display scale factor reduction plus the requested scale (default 50% for token savings)
            img = self._resize_for_opts(img, opts)

            result = {"status": "success", "image_format": opts.fmt}
            if crop_bounds:
                result["crop_bounds"] = crop_bounds
            if save_path:
                saved = self._save_pil_to_file(img, save_path, opts.fmt, opts.quality_or(95))
                if saved:
                    result["image"] = saved
                    return result

            result["image"] = self._pil_to_b64(img, opts.fmt, opts.quality_or(95))
            return result
        except FileNotFoundError:
            msg = "Screenshot capture failed: 'gst-launch-1.0' binary not found. Please install GStreamer."
            print(f"[Screenshot] Error: {msg}")
            return {"status": "error", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"Screenshot failed: {str(e)}"}

    def _context_active(self) -> bool:
        return self.operating_context_type in ("window", "region")

    def resolve_normalized_point(self, params: dict, nx_key: str, ny_key: str) -> Tuple[int, int]:
        if nx_key not in params or ny_key not in params:
            raise ValueError(
                f"Missing required normalized coordinates: {nx_key}, {ny_key}"
            )

        try:
            nx = float(params[nx_key])
            ny = float(params[ny_key])
        except ValueError:
            raise ValueError(
                f"Normalized coordinates {nx_key} and {ny_key} must be numbers"
            )

        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            raise ValueError(
                f"Normalized coordinates {nx_key} and {ny_key} must be between 0 and 1000"
            )

        if self.operating_context_type == "lost":
            raise ValueError(
                "The operating context was lost; call set_operating_context or reset_context."
            )
        geom = self._get_operating_context_geometry()
        if self._context_active():
            if not geom:
                raise ValueError(
                    f"Operating context ({self.operating_context_type}) has no known geometry."
                )
            wx, wy, ww, wh = geom["x"], geom["y"], geom["width"], geom["height"]
            x = int(wx + (nx / 1000.0) * ww)
            y = int(wy + (ny / 1000.0) * wh)
        else:
            screen_w = self.portal.width
            screen_h = self.portal.height
            x = int((nx / 1000.0) * screen_w)
            y = int((ny / 1000.0) * screen_h)
        return x, y

    # KWin Window properties, in classification order.  popupWindow comes
    # first: KWin 6 sets it on Wayland xdg_popup surfaces, whose popupMenu
    # flag is often false.
    KWIN_WINDOW_TYPES = [
        ("popupWindow", "popup"),
        ("normalWindow", "normal"),
        ("dialog", "dialog"),
        ("popupMenu", "popupMenu"),
        ("dropdownMenu", "dropdownMenu"),
        ("menu", "menu"),
        ("tooltip", "tooltip"),
        ("notification", "notification"),
        ("onScreenDisplay", "onScreenDisplay"),
        ("dock", "dock"),
        ("splash", "splash"),
    ]

    def _kwin_windows_js(self) -> str:
        type_checks = "\n".join(
            f'            if (flag(w, {json.dumps(prop)})) return {json.dumps(label)};'
            for prop, label in self.KWIN_WINDOW_TYPES
        )
        return """
        function flag(w, n) { try { return !!w[n]; } catch (e) { return false; } }
        function text(w, n) {
            try {
                var v = w[n];
                return (v === undefined || v === null) ? "" : String(v);
            } catch (e) { return ""; }
        }
        function windowType(w) {
""" + type_checks + """
            return "other";
        }
        var windows = workspace.windowList();
        var res = [];
        var activeWin = null;
        try {
            activeWin = workspace.activeWindow;
        } catch (e) {
            try { activeWin = workspace.activeClient; } catch (e2) {}
        }
        for (var i = 0; i < windows.length; ++i) {
            var w = windows[i];
            var uuid_str = "";
            try { uuid_str = w.internalId.toString(); } catch (e) { uuid_str = String(w.internalId); }
            var isActive = false;
            try { isActive = !!(activeWin && w.internalId === activeWin.internalId); } catch (e) {}
            var onCurrentDesktop = true;
            try {
                if (!w.onAllDesktops) {
                    if (workspace.currentDesktop && w.desktops) {
                        onCurrentDesktop = false;
                        for (var j = 0; j < w.desktops.length; j++) {
                            if (w.desktops[j] === workspace.currentDesktop) {
                                onCurrentDesktop = true;
                                break;
                            }
                        }
                    } else if (w.desktop !== undefined) {
                        onCurrentDesktop = (w.desktop === workspace.currentDesktop || w.desktop === -1);
                    }
                }
            } catch (e) {}
            var pid = -1;
            try { pid = Number(w.pid); } catch (e) {}
            var client = null;
            try {
                var cg = w.clientGeometry;
                if (cg && isFinite(cg.x) && isFinite(cg.y) && isFinite(cg.width) && isFinite(cg.height)) {
                    client = {x: cg.x, y: cg.y, width: cg.width, height: cg.height};
                }
            } catch (e) {}
            res.push({
                title: text(w, "caption"),
                client: client,
                x: w.x,
                y: w.y,
                width: w.width,
                height: w.height,
                uuid: uuid_str,
                normal: flag(w, "normalWindow"),
                windowType: windowType(w),
                minimized: flag(w, "minimized"),
                active: isActive,
                onCurrentDesktop: onCurrentDesktop,
                pid: pid,
                resourceClass: text(w, "resourceClass"),
                resourceName: text(w, "resourceName")
            });
        }
        __plasmallm_reply(res);
        """

    def _query_kwin_windows(self) -> Optional[Tuple[List[dict], List[dict]]]:
        """One KWin round trip.  Returns (normal_windows, all_windows), or None
        when the query failed (no reply, D-Bus error, unparseable payload).

        None means "unknown", never "no windows".  normal_windows is what the
        model sees and the only list that gets short ids; all_windows also has
        popups, menus, docks and so on, for region fingerprints and pid lookup.
        """
        raw_windows = self._run_kwin_script("kwin_get_windows", self._kwin_windows_js())
        if not isinstance(raw_windows, list):
            return None

        normal_list = []
        all_list = []
        screen_w = float(self.portal.width) or 1.0
        screen_h = float(self.portal.height) or 1.0

        for window_data in raw_windows:
            try:
                wx = float(window_data["x"])
                wy = float(window_data["y"])
                ww = float(window_data["width"])
                wh = float(window_data["height"])
                uuid_val = window_data["uuid"]
                if not isinstance(uuid_val, str) or not KWIN_UUID_RE.fullmatch(uuid_val):
                    raise ValueError("invalid window uuid")
                if not all(math.isfinite(v) for v in (wx, wy, ww, wh)):
                    raise ValueError("non-finite geometry")
                is_normal = bool(window_data.get("normal", False))
                try:
                    pid = int(window_data.get("pid", -1))
                except (TypeError, ValueError):
                    pid = -1

                entry = {
                    "title": window_data.get("title", ""),
                    "uuid": uuid_val,
                    "windowType": window_data.get("windowType", "other"),
                    "minimized": window_data.get("minimized", False),
                    "active": window_data.get("active", False),
                    "on_current_desktop": window_data.get("onCurrentDesktop", True),
                    "pid": pid,
                    "resource_class": window_data.get("resourceClass", ""),
                    "resource_name": window_data.get("resourceName", ""),
                    "geometry": {"x": wx, "y": wy, "width": ww, "height": wh},
                }
                # Client-area rectangle (frame minus decorations); internal only,
                # used to place window-relative AT-SPI extents.  Optional.
                client = window_data.get("client")
                if isinstance(client, dict):
                    try:
                        cvals = {k: float(client[k]) for k in ("x", "y", "width", "height")}
                        if all(math.isfinite(v) for v in cvals.values()):
                            entry["client_geometry"] = cvals
                    except (KeyError, TypeError, ValueError):
                        pass
                all_list.append(entry)
                if not is_normal:
                    continue

                if uuid_val not in self.window_uuid_map:
                    w_id = f"w{len(self.window_uuid_map) + 1}"
                    self.window_uuid_map[uuid_val] = w_id
                    self.window_id_map[w_id] = uuid_val

                left_nx = max(0, min(1000, int((wx / screen_w) * 1000.0)))
                right_nx = max(0, min(1000, int(((wx + ww) / screen_w) * 1000.0)))
                top_ny = max(0, min(1000, int((wy / screen_h) * 1000.0)))
                bottom_ny = max(0, min(1000, int(((wy + wh) / screen_h) * 1000.0)))
                center_nx = max(0, min(1000, int(((wx + ww / 2.0) / screen_w) * 1000.0)))
                center_ny = max(0, min(1000, int(((wy + wh / 2.0) / screen_h) * 1000.0)))

                normal_entry = dict(entry)
                normal_entry.pop("client_geometry", None)  # internal, not model-facing
                normal_entry["uuid"] = self.window_uuid_map[uuid_val]
                normal_entry["normalized_bounds"] = {
                    "left_nx": left_nx,
                    "right_nx": right_nx,
                    "top_ny": top_ny,
                    "bottom_ny": bottom_ny,
                    "center_nx": center_nx,
                    "center_ny": center_ny,
                }
                normal_list.append(normal_entry)
            except Exception as parse_e:
                self._query_malformed = True
                print(f"[Daemon] Warning: failed to parse window record {window_data!r}: {parse_e}")

        return normal_list, all_list

    @staticmethod
    def _geometry_key(geom):
        return tuple(int(round(float(geom[k]))) for k in ("x", "y", "width", "height"))

    def _region_fingerprint(self, region_geom, all_windows):
        """Which visible windows overlap the region, and which one has focus.

        Taken from all_windows: a popup or modal dialog is not a normal window,
        so the normal-only list could never see the thing that went stale.
        """
        rx, ry = region_geom["x"], region_geom["y"]
        rx2, ry2 = rx + region_geom["width"], ry + region_geom["height"]
        active = ""
        overlapping = []
        for w in all_windows:
            if w.get("active"):
                active = w["uuid"]
            if w.get("minimized") or not w.get("on_current_desktop", True):
                continue
            g = w["geometry"]
            if g["x"] < rx2 and g["x"] + g["width"] > rx and g["y"] < ry2 and g["y"] + g["height"] > ry:
                overlapping.append((w["uuid"], w.get("windowType", ""), *self._geometry_key(g)))
        return (active, tuple(sorted(overlapping)))

    def _apply_snapshot(self, snapshot) -> bool:
        """Fold a successful window list into the operating context.

        Returns True if the context's geometry or fingerprint changed (or the
        window vanished).  A failed query (None) never reaches here.
        """
        normal_list, all_list = snapshot
        with self.context_lock:
            ctx = self.operating_context_type
            changed = False
            if ctx == "window":
                match = None
                for w in all_list:
                    if w["uuid"] == self.operating_context_uuid:
                        match = w
                        break
                if match is None:
                    self.operating_context_type = "lost"
                    self.operating_context_geometry = None
                    self.operating_context_generation += 1
                    print("[Daemon] Operating context window is gone; context is now lost.")
                    return True
                new_geom = dict(match["geometry"])
                old_geom = self.operating_context_geometry
                if old_geom is None or self._geometry_key(old_geom) != self._geometry_key(new_geom):
                    self.operating_context_geometry = new_geom
                    self.operating_context_generation += 1
                    changed = True
                self.operating_context_target = {
                    "pid": match["pid"],
                    "resource_class": match["resource_class"],
                    "resource_name": match["resource_name"],
                    "title": match["title"],
                }
            elif ctx == "region" and self.operating_context_geometry:
                fp = self._region_fingerprint(self.operating_context_geometry, all_list)
                if self.operating_context_fingerprint is None:
                    # First clean query for this region: it is the baseline,
                    # not a change.
                    self.operating_context_fingerprint = fp
                elif self.operating_context_fingerprint != fp:
                    self.operating_context_fingerprint = fp
                    self.operating_context_generation += 1
                    changed = True
            return changed

    def _snapshot(self, force: bool = False, post: bool = False):
        """The window list for this command: (normal, all) or None on failure.

        Cached for the duration of one command so a command never queries KWin
        twice before it acts.  A failure is remembered in _cmd_query_failed and
        leaves the context untouched.
        """
        if not force and self._cmd_snapshot is not _UNSET:
            return self._cmd_snapshot
        self._query_malformed = False
        result = self._query_kwin_windows()
        self._cmd_snapshot = result
        self._cmd_snapshot_is_post = post
        self._cmd_snapshot_malformed = self._query_malformed
        if result is None:
            self._cmd_query_failed = True
        elif self._query_malformed:
            # A record we could not read may be the tracked window, so the
            # list cannot prove anything about the context: unknown, not lost.
            self._cmd_query_failed = True
        else:
            changed = self._apply_snapshot(result)
            if changed and not post:
                self._cmd_context_changed = True
        return result

    def _get_operating_context_geometry(self) -> Optional[dict]:
        """Geometry of the window/region context, as of the last refresh."""
        with self.context_lock:
            if not self._context_active() or not self.operating_context_geometry:
                return None
            return dict(self.operating_context_geometry)

    def _context_response_fields(self) -> dict:
        with self.context_lock:
            simple_id = ""
            if self.operating_context_type == "window" and self.operating_context_uuid:
                simple_id = self.window_uuid_map.get(self.operating_context_uuid, "")
            return {
                "operating_context_uuid": simple_id,
                "operating_context_type": self.operating_context_type,
                "operating_context_geometry": (
                    dict(self.operating_context_geometry) if self.operating_context_geometry else None
                ),
                "operating_context_generation": self.operating_context_generation,
            }

    def _pointer_guard(self, params: dict) -> Optional[dict]:
        """Error response if a pointer command must not run, else None."""
        fields = self._context_response_fields()
        if self.operating_context_type == "lost":
            return {
                "status": "error",
                "error_code": "context_lost",
                "message": (
                    "The operating context window is gone. Call set_operating_context "
                    "or reset_context before sending pointer commands."
                ),
                **fields,
            }
        expected = params.get("expected_generation") if params else None
        if expected is not None:
            try:
                mismatch = int(expected) != self.operating_context_generation
            except (TypeError, ValueError):
                mismatch = True
            if mismatch:
                return {
                    "status": "error",
                    "error_code": "stale_context",
                    "message": (
                        "The operating context changed since you last looked "
                        f"(generation is now {self.operating_context_generation}). "
                        "Get the desktop state again before acting."
                    ),
                    **fields,
                }
        elif self._cmd_context_changed and params and params.get("strict_context"):
            return {
                "status": "error",
                "error_code": "stale_context",
                "message": "The operating context geometry changed since the previous command.",
                **fields,
            }
        return None

    ACCESSIBILITY_TREE_ROLES = [
        "push button",
        "button",  # at-spi2-core 2.x names PUSH_BUTTON "button"
        "list item",
        "text",
        "check box",
        "combo box",
        "toggle button",
        "radio button",
        "menu item",
        "link",
        "page tab",
    ]

    def _get_pruned_accessibility_tree(self, snapshot=None) -> Tuple[List[dict], str]:
        """Accessibility elements for the current context, as (elements, reason).

        snapshot is the (normal, all) window list the command already fetched,
        or None when that query failed.  reason is "" when the tree is complete
        and otherwise says why it is empty or partial.
        """
        screen_w = self.portal.width
        screen_h = self.portal.height
        if not screen_w or not screen_h:
            print("[A11y] Warning: screen geometry unknown, skipping tree query")
            return [], "screen geometry unknown"

        geom = self._get_operating_context_geometry()
        if geom and (not geom.get("width") or not geom.get("height")):
            geom = None
        clip = geom or {"x": 0, "y": 0, "width": screen_w, "height": screen_h}

        target = {}
        with self.context_lock:
            if self.operating_context_type == "window" and self.operating_context_target:
                target = dict(self.operating_context_target)

        candidate_pids = None
        window_hints = []
        if snapshot is not None:
            candidates = set()
            for w in snapshot[1]:
                if w["pid"] <= 0:
                    continue
                g = w["geometry"]
                hint = {
                    "pid": w["pid"],
                    "title": w["title"],
                    "x": g["x"], "y": g["y"], "width": g["width"], "height": g["height"],
                }
                cg = w.get("client_geometry")
                if cg:
                    hint.update(client_x=cg["x"], client_y=cg["y"],
                                client_width=cg["width"], client_height=cg["height"])
                window_hints.append(hint)
                if w["minimized"] or not w["on_current_desktop"]:
                    continue
                if (g["x"] < clip["x"] + clip["width"] and g["x"] + g["width"] > clip["x"]
                        and g["y"] < clip["y"] + clip["height"] and g["y"] + g["height"] > clip["y"]):
                    candidates.add(w["pid"])
            candidate_pids = sorted(candidates)

        data, reason = run_a11y_helper(
            "tree",
            {
                "target_pid": target.get("pid"),
                "target_resource_class": target.get("resource_class"),
                "target_resource_name": target.get("resource_name"),
                "target_app_name": target.get("title"),
                "clip_rect": clip,
                "candidate_pids": candidate_pids,
                "windows": window_hints,
                "roles": self.ACCESSIBILITY_TREE_ROLES,
                "max_depth": 16,
                "max_children": 50,
            },
            A11Y_TREE_TIMEOUT,
        )
        if not data:
            return [], reason

        # The helper reports raw screen pixels; normalisation to the 0-1000
        # space stays here because it depends on the operating context.
        res = []
        for el in data.get("elements", []):
            try:
                x = el["x"]
                y = el["y"]
                width = el["width"]
                height = el["height"]

                if geom:
                    wx, wy, ww, wh = geom["x"], geom["y"], geom["width"], geom["height"]
                    left_nx = max(0, min(1000, int(((x - wx) / ww) * 1000.0)))
                    right_nx = max(0, min(1000, int(((x + width - wx) / ww) * 1000.0)))
                    top_ny = max(0, min(1000, int(((y - wy) / wh) * 1000.0)))
                    bottom_ny = max(0, min(1000, int(((y + height - wy) / wh) * 1000.0)))
                else:
                    left_nx = max(0, min(1000, int((x / screen_w) * 1000.0)))
                    right_nx = max(0, min(1000, int(((x + width) / screen_w) * 1000.0)))
                    top_ny = max(0, min(1000, int((y / screen_h) * 1000.0)))
                    bottom_ny = max(0, min(1000, int(((y + height) / screen_h) * 1000.0)))

                res.append({
                    "role": el.get("role", ""),
                    "name": el.get("name", ""),
                    "pid": el.get("pid"),
                    "bounds": {
                        "left_nx": left_nx,
                        "right_nx": right_nx,
                        "top_ny": top_ny,
                        "bottom_ny": bottom_ny,
                        "center_nx": (left_nx + right_nx) // 2,
                        "center_ny": (top_ny + bottom_ny) // 2,
                    }
                })
            except (KeyError, TypeError, ZeroDivisionError):
                continue

        notes = []
        skipped = data.get("skipped_targets") or []
        if skipped:
            notes.append("skipped unsafe AT-SPI target: " + ", ".join(str(n) for n in skipped))
        if data.get("warning"):
            notes.append(str(data["warning"]))
        if not res and data.get("dropped_outside_clip"):
            notes.append(
                f"{data['dropped_outside_clip']} accessibility elements were found "
                "outside the target bounds"
            )
        return res, "; ".join(notes)

    def _execute_screenshot_grid(self, max_width: int, rows: int, cols: int, preloaded_img: Optional[Image.Image] = None, save_path: Optional[str] = None, opts=None) -> dict:
        """
        Capture a full-screen screenshot overlaid with a coordinate ruler grid.

        NOTE: The `rows`, `cols`, and `max_width` parameters are accepted for API
        compatibility but are not used. The grid is drawn at fixed intervals aligned
        to the 0–1000 normalized coordinate system (major ticks at 250/500/750).
        """
        opts = opts or parse_capture_options({})
        try:
            if preloaded_img is not None:
                img = preloaded_img.copy()
            else:
                img = self._get_screenshot_image(window="full")
            orig_w, orig_h = img.size

            if hasattr(self, "portal") and self.portal:
                portal_w = self.portal.width if self.portal.width > 0 else orig_w
                portal_h = self.portal.height if self.portal.height > 0 else orig_h
                self.portal.move_mouse(portal_w / 2.0, portal_h / 2.0)

            # Display scale factor reduction plus the requested scale (default 50% for token savings)
            img = self._resize_for_opts(img, opts)
            new_w, new_h = img.size

            img = img.convert("RGB")

            mono_path = _get_mono_font_path()
            try:
                font = (
                    ImageFont.truetype(mono_path, size=12)
                    if mono_path
                    else ImageFont.load_default()
                )
            except Exception:
                font = ImageFont.load_default()

            margin = 35
            final_w = new_w + margin
            final_h = new_h + margin

            final_img = Image.new("RGB", (final_w, final_h), (30, 30, 46))
            final_img.paste(img, (margin, margin))
            draw = ImageDraw.Draw(final_img)

            draw.text(
                (margin + new_w // 2, margin - 22),
                "X Axis",
                fill=(243, 139, 168),
                font=font,
                anchor="mm",
            )
            draw.text(
                (margin - 22, margin + new_h // 2),
                "Y",
                fill=(243, 139, 168),
                font=font,
                anchor="mm",
            )

            # Draw X-axis ruler (Top)
            for nx in range(0, 1001, 10):
                px = margin + int((nx / 1000.0) * new_w)
                if nx % 50 == 0:
                    draw.line(
                        [(px, margin - 8), (px, margin)], fill=(205, 214, 244), width=2
                    )
                    if nx % 100 == 0 or nx in (250, 500, 750):
                        label = str(nx)
                        draw.text(
                            (px, margin - 10),
                            label,
                            fill=(205, 214, 244),
                            font=font,
                            anchor="mb",
                        )
                else:
                    draw.line(
                        [(px, margin - 4), (px, margin)], fill=(166, 173, 200), width=1
                    )

                if nx in (250, 500, 750):
                    draw.line(
                        [(px, margin), (px, margin + new_h)],
                        fill=(166, 173, 200),
                        width=1,
                    )

            # Draw Y-axis ruler (Left)
            for ny in range(0, 1001, 10):
                py = margin + int((ny / 1000.0) * new_h)
                if ny % 50 == 0:
                    draw.line(
                        [(margin - 8, py), (margin, py)], fill=(205, 214, 244), width=2
                    )
                    if ny % 100 == 0 or ny in (250, 500, 750):
                        label = str(ny)
                        draw.text(
                            (margin - 10, py),
                            label,
                            fill=(205, 214, 244),
                            font=font,
                            anchor="rm",
                        )
                else:
                    draw.line(
                        [(margin - 4, py), (margin, py)], fill=(166, 173, 200), width=1
                    )

                if ny in (250, 500, 750):
                    draw.line(
                        [(margin, py), (margin + new_w, py)],
                        fill=(166, 173, 200),
                        width=1,
                    )

            if save_path:
                saved = self._save_pil_to_file(final_img, save_path, opts.fmt, opts.quality_or(95))
                if saved:
                    return {"status": "success", "image": saved, "image_format": opts.fmt}

            img_data = self._pil_to_b64(final_img, opts.fmt, opts.quality_or(95))
            return {"status": "success", "image": img_data, "image_format": opts.fmt}
        except FileNotFoundError:
            msg = "Screenshot capture failed: 'gst-launch-1.0' binary not found. Please install GStreamer."
            print(f"[Screenshot] Error: {msg}")
            return {"status": "error", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"Grid creation failed: {e}"}

    def _execute_screenshot_region(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        draw_target: Optional[Tuple[int, int]] = None,
        draw_target_label: str = "you just clicked here",
        draw_drag: Optional[List[Tuple[int, int]]] = None,
        return_pil: bool = False,
        draw_cartesian: bool = True,
        draw_cartesian_overlay: bool = False,
        preloaded_img: Optional[Image.Image] = None,
        zoom: str = "broad",
        save_path: Optional[str] = None,
        opts=None,
    ) -> dict:
        opts = opts or parse_capture_options({})
        try:
            if preloaded_img is not None:
                img = preloaded_img.copy()
            else:
                img = self._get_screenshot_image(window="full")
            orig_w, orig_h = img.size

            portal_w = self.portal.width if self.portal.width > 0 else orig_w
            portal_h = self.portal.height if self.portal.height > 0 else orig_h
            screen_w = max(1.0, float(portal_w))
            screen_h = max(1.0, float(portal_h))
            scale_x_img = float(orig_w) / portal_w
            scale_y_img = float(orig_h) / portal_h
            rx1 = max(0, min(orig_w, int(x * scale_x_img)))
            ry1 = max(0, min(orig_h, int(y * scale_y_img)))
            rx2 = max(0, min(orig_w, int((x + w) * scale_x_img)))
            ry2 = max(0, min(orig_h, int((y + h) * scale_y_img)))
            # A crop narrower than one physical pixel still captures that pixel.
            if w > 0 and rx2 <= rx1 < orig_w:
                rx2 = rx1 + 1
            if h > 0 and ry2 <= ry1 < orig_h:
                ry2 = ry1 + 1

            if rx2 <= rx1 or ry2 <= ry1:
                return {"status": "error", "message": "Invalid crop bounds"}

            cropped_img = img.crop((rx1, ry1, rx2, ry2))
            crop_w = rx2 - rx1
            crop_h = ry2 - ry1

            # Rescale with nearest neighbor to minimum 400px if below
            scale_x = 1.0
            scale_y = 1.0
            min_dim = min(crop_w, crop_h)
            if opts.scale_given or opts.native_dpi:
                # Size from the original physical crop; the legacy 400 px
                # minimum canvas would inflate it before the scale applied.
                resized = self._resize_for_opts(cropped_img, opts)
                scale_x = float(resized.width) / crop_w
                scale_y = float(resized.height) / crop_h
                crop_w, crop_h = resized.size
                cropped_img = resized
            elif min_dim > 0 and min_dim < 400:
                scale = 400.0 / min_dim
                crop_w_new = int(round(crop_w * scale))
                crop_h_new = int(round(crop_h * scale))
                cropped_img = cropped_img.resize(
                    (crop_w_new, crop_h_new), Image.Resampling.NEAREST
                )
                scale_x = float(crop_w_new) / crop_w
                scale_y = float(crop_h_new) / crop_h
                crop_w = crop_w_new
                crop_h = crop_h_new

            cropped_img = cropped_img.convert("RGBA")
            overlay = Image.new("RGBA", cropped_img.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)

            margin = 35 if draw_cartesian else 0

            if draw_cartesian or draw_cartesian_overlay:
                mono_path = _get_mono_font_path()
                try:
                    crop_font = (
                        ImageFont.truetype(mono_path, size=10)
                        if mono_path
                        else ImageFont.load_default()
                    )
                except Exception:
                    crop_font = ImageFont.load_default()

                geom = self._get_operating_context_geometry()
                if geom:
                    wx, wy, ww, wh = float(geom["x"]), float(geom["y"]), max(1.0, float(geom["width"])), max(1.0, float(geom["height"]))
                    abs_nx_start = ((x - wx) / ww) * 1000.0
                    abs_ny_start = ((y - wy) / wh) * 1000.0
                    abs_nx_end = (((x + w) - wx) / ww) * 1000.0
                    abs_ny_end = (((y + h) - wy) / wh) * 1000.0
                else:
                    screen_w = max(1.0, float(self.portal.width))
                    screen_h = max(1.0, float(self.portal.height))
                    abs_nx_start = (x / screen_w) * 1000.0
                    abs_ny_start = (y / screen_h) * 1000.0
                    abs_nx_end = ((x + w) / screen_w) * 1000.0
                    abs_ny_end = ((y + h) / screen_h) * 1000.0

                span_x = (abs_nx_end - abs_nx_start) if abs_nx_end != abs_nx_start else 1.0
                span_y = (abs_ny_end - abs_ny_start) if abs_ny_end != abs_ny_start else 1.0

                self.last_zoom_bbox = (abs_nx_start, abs_ny_start, abs_nx_end, abs_ny_end)

                final_w = crop_w + margin
                final_h = crop_h + margin
                if draw_cartesian:
                    final_img = Image.new("RGBA", (final_w, final_h), (30, 30, 46, 255))
                    final_img.paste(cropped_img, (margin, margin))
                    overlay = Image.new("RGBA", (final_w, final_h), (0, 0, 0, 0))
                    draw = ImageDraw.Draw(overlay)
                    cropped_img = final_img
                else:
                    final_img = cropped_img
                    overlay = Image.new("RGBA", (final_w, final_h), (0, 0, 0, 0))
                    draw = ImageDraw.Draw(overlay)

                if draw_cartesian:
                    draw.text(
                        (margin + crop_w // 2, margin - 22),
                        "X Axis",
                        fill=(243, 139, 168, 255),
                        font=crop_font,
                        anchor="mm",
                    )
                    draw.text(
                        (margin - 22, margin + crop_h // 2),
                        "Y",
                        fill=(243, 139, 168, 255),
                        font=crop_font,
                        anchor="mm",
                    )

                    # Draw standard minor ticks every 10 coordinate units
                    start_x_tick = int(abs_nx_start / 10.0) * 10
                    start_y_tick = int(abs_ny_start / 10.0) * 10

                    nx = start_x_tick
                    while nx <= abs_nx_end:
                        if nx >= abs_nx_start:
                            px = margin + int(
                                ((nx - abs_nx_start) / span_x) * crop_w
                            )
                            if nx % 10 == 0:
                                draw.line(
                                    [(px, margin - 4), (px, margin)],
                                    fill=(166, 173, 200, 255),
                                    width=1,
                                )
                        nx += 10

                    ny = start_y_tick
                    while ny <= abs_ny_end:
                        if ny >= abs_ny_start:
                            py = margin + int(
                                ((ny - abs_ny_start) / span_y) * crop_h
                            )
                            if ny % 10 == 0:
                                draw.line(
                                    [(margin - 4, py), (margin, py)],
                                    fill=(166, 173, 200, 255),
                                    width=1,
                                )
                        ny += 10

                if draw_cartesian_overlay:
                    # Choose grid step size dynamically based on span
                    if span_x <= 50:
                        step = 5
                    elif span_x <= 150:
                        step = 10
                    elif span_x <= 350:
                        step = 20
                    elif span_x <= 700:
                        step = 50
                    else:
                        step = 100

                    grid_color = (137, 180, 250, 40)   # Soft lavender/blue, low opacity
                    badge_fill = (30, 30, 46, 180)      # Translucent dark badge
                    text_color = (205, 214, 244, 255)  # High-contrast light text

                    # Vertical grid lines & X coordinate labels
                    start_x_tick = int(math.ceil(abs_nx_start / step)) * step
                    nx = start_x_tick
                    while nx <= abs_nx_end:
                        if nx >= abs_nx_start:
                            px = margin + int(((nx - abs_nx_start) / span_x) * crop_w)
                            draw.line([(px, margin), (px, margin + crop_h)], fill=grid_color, width=1)
                            
                            # Label near top edge
                            label = f"{int(nx)}"
                            try:
                                text_bbox = draw.textbbox((px, margin + 8), label, font=crop_font, anchor="mm")
                                bg_bbox = (text_bbox[0] - 2, text_bbox[1] - 1, text_bbox[2] + 2, text_bbox[3] + 1)
                                draw.rectangle(bg_bbox, fill=badge_fill)
                                draw.text((px, margin + 8), label, fill=text_color, font=crop_font, anchor="mm")
                            except Exception:
                                pass
                        nx += step

                    # Horizontal grid lines & Y coordinate labels
                    start_y_tick = int(math.ceil(abs_ny_start / step)) * step
                    ny = start_y_tick
                    while ny <= abs_ny_end:
                        if ny >= abs_ny_start:
                            py = margin + int(((ny - abs_ny_start) / span_y) * crop_h)
                            draw.line([(margin, py), (margin + crop_w, py)], fill=grid_color, width=1)
                            
                            # Label near left edge
                            label = f"{int(ny)}"
                            try:
                                text_bbox = draw.textbbox((margin + 16, py), label, font=crop_font, anchor="mm")
                                bg_bbox = (text_bbox[0] - 2, text_bbox[1] - 1, text_bbox[2] + 2, text_bbox[3] + 1)
                                draw.rectangle(bg_bbox, fill=badge_fill)
                                draw.text((margin + 16, py), label, fill=text_color, font=crop_font, anchor="mm")
                            except Exception:
                                pass
                        ny += step

            if draw_target:
                tx_log, ty_log = draw_target
                cx_rel = int((tx_log * scale_x_img - rx1) * scale_x) + margin
                cy_rel = int((ty_log * scale_y_img - ry1) * scale_y) + margin
                # Determine normalized coordinate labels
                geom = self._get_operating_context_geometry()
                if geom:
                    wx, wy, ww, wh = float(geom["x"]), float(geom["y"]), max(1.0, float(geom["width"])), max(1.0, float(geom["height"]))
                    nx_clicked = int(round(((tx_log - wx) / ww) * 1000.0))
                    ny_clicked = int(round(((ty_log - wy) / wh) * 1000.0))
                else:
                    nx_clicked = int(round((tx_log / screen_w) * 1000.0))
                    ny_clicked = int(round((ty_log / screen_h) * 1000.0))
                
                color = (243, 139, 168, 255)  # Pink/Red indicator color
                
                # 1. Draw the Point: small solid circle
                draw.ellipse(
                    [cx_rel - 4, cy_rel - 4, cx_rel + 4, cy_rel + 4],
                    fill=color
                )
                
                # 2. Draw a concentric outer ring to make the point extremely noticeable
                draw.ellipse(
                    [cx_rel - 10, cy_rel - 10, cx_rel + 10, cy_rel + 10],
                    outline=color,
                    width=2
                )
                
                # 3. Draw a tiny crosshair lines passing through the ring (leaving center clear)
                draw.line([(cx_rel - 16, cy_rel), (cx_rel - 10, cy_rel)], fill=color, width=2)
                draw.line([(cx_rel + 10, cy_rel), (cx_rel + 16, cy_rel)], fill=color, width=2)
                draw.line([(cx_rel, cy_rel - 16), (cx_rel, cy_rel - 10)], fill=color, width=2)
                draw.line([(cx_rel, cy_rel + 10), (cx_rel, cy_rel + 16)], fill=color, width=2)

                # 4. Prepare label text
                # We show the coordinate and the action description, e.g. "clicked (nx, ny)"
                if "click" in draw_target_label or "here" in draw_target_label:
                    action_text = "clicked"
                elif "moved" in draw_target_label:
                    action_text = "moved"
                else:
                    action_text = draw_target_label
                
                text_str = f"{action_text}: ({nx_clicked}, {ny_clicked})"

                try:
                    text_font = (
                        ImageFont.truetype(mono_path, size=10)
                        if mono_path
                        else ImageFont.load_default()
                    )
                except Exception:
                    text_font = ImageFont.load_default()

                try:
                    text_bbox = text_font.getbbox(text_str)
                    text_w = text_bbox[2] - text_bbox[0]
                    text_h = text_bbox[3] - text_bbox[1]
                except Exception:
                    text_w = len(text_str) * 6
                    text_h = 10

                badge_w = text_w + 10
                badge_h = text_h + 6

                # Position the badge above the point, or below it if close to the top boundary
                tx = cx_rel
                ty = cy_rel - 22
                if ty - badge_h // 2 < margin:
                    # Draw below instead
                    ty = cy_rel + 22

                # Clamp badge position safely within the crop boundaries
                tx = max(
                    badge_w // 2 + 5 + margin,
                    min(crop_w + margin - badge_w // 2 - 5, tx),
                )
                ty = max(
                    badge_h // 2 + 5 + margin,
                    min(crop_h + margin - badge_h // 2 - 5, ty),
                )

                bx1 = tx - badge_w // 2
                by1 = ty - badge_h // 2
                bx2 = tx + badge_w // 2
                by2 = ty + badge_h // 2

                # Draw background badge and coordinate label text
                draw.rounded_rectangle(
                    [bx1, by1, bx2, by2],
                    radius=3,
                    fill=(30, 30, 46, 220),
                    outline=color,
                    width=1,
                )
                draw.text(
                    (tx, ty),
                    text_str,
                    fill=color,
                    font=text_font,
                    anchor="mm",
                )

            if draw_drag:
                pts = list(draw_drag)
                if len(pts) > 0:
                    rel_pts = [
                        (
                            int((p[0] * scale_x_img - rx1) * scale_x) + margin,
                            int((p[1] * scale_y_img - ry1) * scale_y) + margin,
                        )
                        for p in pts
                    ]
                    x1_rel, y1_rel = rel_pts[0]
                    # Start point marker
                    draw.ellipse(
                        [x1_rel - 8, y1_rel - 8, x1_rel + 8, y1_rel + 8],
                        outline=(166, 227, 161, 255),
                        width=2,
                    )
                    draw.ellipse(
                        [x1_rel - 3, y1_rel - 3, x1_rel + 3, y1_rel + 3],
                        fill=(166, 227, 161, 255),
                    )

                    if len(rel_pts) > 1:
                        # Draw connecting lines
                        draw.line(rel_pts, fill=(137, 180, 250, 255), width=3)
                        # End point marker (diamond)
                        x2_rel, y2_rel = rel_pts[-1]
                        draw.polygon(
                            [
                                (x2_rel, y2_rel - 8),
                                (x2_rel + 8, y2_rel),
                                (x2_rel, y2_rel + 8),
                                (x2_rel - 8, y2_rel),
                            ],
                            fill=(137, 180, 250, 255),
                        )

            if cropped_img.mode != "RGBA":
                cropped_img = cropped_img.convert("RGBA")
            cropped_img = Image.alpha_composite(cropped_img, overlay).convert("RGB")

            if return_pil:
                return {"status": "success", "pil_image": cropped_img}

            if save_path:
                saved = self._save_pil_to_file(cropped_img, save_path, opts.fmt, opts.quality_or(95))
                if saved:
                    return {"status": "success", "image": saved, "image_format": opts.fmt}

            img_data = self._pil_to_b64(cropped_img, opts.fmt, opts.quality_or(95))
            return {"status": "success", "image": img_data, "image_format": opts.fmt}
        except FileNotFoundError:
            msg = "Screenshot capture failed: 'gst-launch-1.0' binary not found. Please install GStreamer."
            print(f"[Screenshot] Error: {msg}")
            return {"status": "error", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"Region capture failed: {e}"}

    def _get_confirmation_crop(
        self,
        params,
        x=None,
        y=None,
        path=None,
        wait_time=0.15,
        return_pil=False,
        draw_target_override=True,
        draw_target_label="you just clicked here",
        draw_grid=True,
        preloaded_img=None,
        zoom="broad",
        opts=None,
    ):
        opts = opts or parse_capture_options({})
        self._last_crop_bounds = None
        if wait_time > 0:
            time.sleep(wait_time)  # Wait for UI rendering/state update

        draw_target = None
        draw_drag = None

        if draw_target_override:
            if path is not None and len(path) > 0:
                draw_drag = path
            elif x is not None and y is not None:
                draw_target = (x, y)

        screen_w = self.portal.width
        screen_h = self.portal.height

        if opts.crop:
            # A caller-supplied crop replaces the automatic click/drag zone.
            try:
                (cx, cy, cw, ch), crop_bounds = self._map_context_crop(opts.crop)
            except ValueError:
                cw = ch = 0
            if cw > 0 and ch > 0:
                res = self._execute_screenshot_region(
                    cx,
                    cy,
                    cw,
                    ch,
                    draw_target=draw_target,
                    draw_target_label=draw_target_label,
                    draw_drag=draw_drag,
                    return_pil=return_pil,
                    draw_cartesian=False,
                    draw_cartesian_overlay=True,
                    preloaded_img=preloaded_img,
                    zoom=zoom,
                    opts=opts,
                )
                if res.get("status") == "success":
                    self._last_crop_bounds = crop_bounds
                    return res.get("pil_image") if return_pil else res.get("image")
        elif path is not None and len(path) > 0:
            # Drag bounding box with padding enclosing all points in the path
            padding = 50
            min_crop = 400  # Minimum crop size so grid labels are never too dense
            xs = [p[0] for p in path]
            ys = [p[1] for p in path]
            x_min = min(xs) - padding
            y_min = min(ys) - padding
            x_max = max(xs) + padding
            y_max = max(ys) + padding
            # Expand to minimum size, centered on the bounding box
            cx_center = (x_min + x_max) / 2
            cy_center = (y_min + y_max) / 2
            cw_raw = max(min_crop, x_max - x_min)
            ch_raw = max(min_crop, y_max - y_min)
            x_min = cx_center - cw_raw / 2
            y_min = cy_center - ch_raw / 2
            x_max = cx_center + cw_raw / 2
            y_max = cy_center + ch_raw / 2
            geom = self._get_operating_context_geometry()
            if geom:
                wx, wy, ww, wh = float(geom["x"]), float(geom["y"]), float(geom["width"]), float(geom["height"])
                x_min = max(wx, min(wx + ww, x_min))
                x_max = max(wx, min(wx + ww, x_max))
                y_min = max(wy, min(wy + wh, y_min))
                y_max = max(wy, min(wy + wh, y_max))
            else:
                x_min = max(0.0, min(float(screen_w), x_min))
                x_max = max(0.0, min(float(screen_w), x_max))
                y_min = max(0.0, min(float(screen_h), y_min))
                y_max = max(0.0, min(float(screen_h), y_max))
            cx, cy, cw, ch = (
                int(x_min),
                int(y_min),
                int(x_max - x_min),
                int(y_max - y_min),
            )

            res = self._execute_screenshot_region(
                cx,
                cy,
                cw,
                ch,
                draw_target=draw_target,
                draw_target_label=draw_target_label,
                draw_drag=draw_drag,
                return_pil=return_pil,
                draw_cartesian=False,
                draw_cartesian_overlay=True,
                preloaded_img=preloaded_img,
                zoom=zoom,
                opts=opts,
            )
            if res.get("status") == "success":
                return res.get("pil_image") if return_pil else res.get("image")
        elif x is not None and y is not None:
            # Click region based on zoom level
            if zoom == "precise":
                box_size = int(0.10 * screen_w)
            elif zoom == "tight":
                box_size = int(0.20 * screen_w)
            else:
                box_size = int(0.33 * screen_w)

            geom = self._get_operating_context_geometry()
            if geom:
                wx, wy, ww, wh = int(geom["x"]), int(geom["y"]), int(geom["width"]), int(geom["height"])
                cx = max(wx, min(wx + ww, int(x - box_size // 2)))
                cy = max(wy, min(wy + wh, int(y - box_size // 2)))
                cw = max(0, min(wx + ww - cx, box_size))
                ch = max(0, min(wy + wh - cy, box_size))
            else:
                cx = max(0, min(screen_w, int(x - box_size // 2)))
                cy = max(0, min(screen_h, int(y - box_size // 2)))
                cw = max(0, min(screen_w - cx, box_size))
                ch = max(0, min(screen_h - cy, box_size))

            if cw <= 0 or ch <= 0:
                cx = max(0, min(screen_w, int(x - box_size // 2)))
                cy = max(0, min(screen_h, int(y - box_size // 2)))
                cw = max(0, min(screen_w - cx, box_size))
                ch = max(0, min(screen_h - cy, box_size))

            res = self._execute_screenshot_region(
                cx,
                cy,
                cw,
                ch,
                draw_target=draw_target,
                draw_target_label=draw_target_label,
                draw_drag=draw_drag,
                return_pil=return_pil,
                draw_cartesian=False,
                draw_cartesian_overlay=True,
                preloaded_img=preloaded_img,
                zoom=zoom,
                opts=opts,
            )
            if res.get("status") == "success":
                return res.get("pil_image") if return_pil else res.get("image")

        # Fallback to full screenshot
        res = self._execute_screenshot(
            "full",
            draw_target=draw_target,
            draw_drag=draw_drag,
            preloaded_img=preloaded_img,
            opts=opts,
        )
        if res.get("status") == "success":
            self._last_crop_bounds = res.get("crop_bounds")
            img_data = res.get("image")
            if return_pil and img_data:
                return Image.open(io.BytesIO(base64.b64decode(img_data)))
            return img_data

        return None

    def _capture_meta(self, opts, produced=True, bounds=None) -> dict:
        """Response fields describing how an image was encoded and cropped.
        Empty unless an image was produced; crop_bounds is the crop that was
        really taken (None when the image was not cropped)."""
        if not produced:
            return {}
        meta = {"image_format": opts.fmt}
        if bounds:
            meta["crop_bounds"] = dict(bounds)
        return meta

    def _confirmation_payload(self, img_after, img_full, params, opts) -> dict:
        """The images list plus capture metadata, which is only attached when
        an image was actually produced."""
        images = self._encode_confirmation_pair(
            img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
        )
        return {
            "images": images,
            **self._capture_meta(opts, produced=bool(images), bounds=self._last_crop_bounds),
        }

    def _total_scale(self, opts) -> float:
        """Resize factor for a physical-pixel capture: logical pixels times opts.scale, or raw physical when native_dpi."""
        if opts.native_dpi:
            return opts.scale
        scale_factor = getattr(self.portal, "scale_factor", 1.0)
        dpi_scale_multiplier = 1.0 / scale_factor if scale_factor > 0 else 1.0
        return dpi_scale_multiplier * opts.scale

    def _resize_for_opts(self, img: Image.Image, opts) -> Image.Image:
        total_scale = self._total_scale(opts)
        if abs(total_scale - 1.0) < 1e-6:
            return img
        w, h = img.size
        return img.resize(
            (max(1, int(w * total_scale)), max(1, int(h * total_scale))),
            Image.Resampling.LANCZOS,
        )

    def _map_context_crop(self, crop: dict) -> Tuple[Tuple[float, float, float, float], dict]:
        """Map a context-normalized crop to the visible screen.

        The crop is placed against the ORIGINAL context rectangle (which may
        hang off the screen), then intersected with the screen.  Returns the
        visible rectangle in logical screen pixels and the bounds of that
        rectangle in the same 0-1000 context units the caller used.  Raises
        ValueError when nothing of the crop is on screen.
        """
        geom = self._get_operating_context_geometry()
        screen_w = float(self.portal.width)
        screen_h = float(self.portal.height)
        if geom:
            bx, by = float(geom["x"]), float(geom["y"])
            bw, bh = max(1.0, float(geom["width"])), max(1.0, float(geom["height"]))
        else:
            bx, by, bw, bh = 0.0, 0.0, max(1.0, screen_w), max(1.0, screen_h)
        x1 = bx + crop["nx"] / 1000.0 * bw
        y1 = by + crop["ny"] / 1000.0 * bh
        x2 = x1 + crop["nw"] / 1000.0 * bw
        y2 = y1 + crop["nh"] / 1000.0 * bh
        vx1, vy1 = max(x1, 0.0), max(y1, 0.0)
        vx2, vy2 = min(x2, screen_w), min(y2, screen_h)
        if vx2 <= vx1 or vy2 <= vy1:
            raise ValueError("the crop lies outside the visible screen")
        bounds = {
            "nx": round((vx1 - bx) / bw * 1000.0, 3),
            "ny": round((vy1 - by) / bh * 1000.0, 3),
            "nw": round((vx2 - vx1) / bw * 1000.0, 3),
            "nh": round((vy2 - vy1) / bh * 1000.0, 3),
        }
        return (vx1, vy1, vx2 - vx1, vy2 - vy1), bounds

    def _validate_capture_crop(self, opts) -> Optional[str]:
        """Error text if opts.crop cannot produce an image, else None.  Run
        before an action so a bad crop never follows a real click."""
        if not opts.crop:
            return None
        try:
            (_, _, w, h), _bounds = self._map_context_crop(opts.crop)
        except ValueError as exc:
            return f"Invalid crop: {exc}"
        scale_factor = getattr(self.portal, "scale_factor", 1.0) or 1.0
        if w * scale_factor < 1.0 or h * scale_factor < 1.0:
            return "Invalid crop: it is smaller than one physical pixel"
        return None

    def _crop_to_context_fraction(self, img: Image.Image, crop: dict) -> Tuple[Image.Image, dict]:
        """Crop a full-screen frame to a context-normalized sub-rectangle.

        Returns the cropped image and the crop_bounds actually produced.
        """
        (x, y, w, h), bounds = self._map_context_crop(crop)
        img_w, img_h = img.size
        sx = img_w / max(1.0, float(self.portal.width))
        sy = img_h / max(1.0, float(self.portal.height))
        box = (
            max(0, min(img_w, int(round(x * sx)))),
            max(0, min(img_h, int(round(y * sy)))),
            max(0, min(img_w, int(round((x + w) * sx)))),
            max(0, min(img_h, int(round((y + h) * sy)))),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError("crop is empty at this image size")
        return img.crop(box), bounds

    def _save_pil_to_file(
        self, img: Image.Image, filepath: str, fmt: str = "jpeg", quality: int = 85
    ) -> Optional[str]:
        """Save a PIL image under a safe path; return the path actually written, or None."""
        try:
            extra_roots = []
            if os.environ.get("XDG_DATA_HOME"):
                extra_roots.append(os.environ["XDG_DATA_HOME"])
            target = resolve_safe_save_path(filepath, fmt, extra_roots=extra_roots)
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if fmt == "png":
                img.save(target, format="PNG")
            else:
                img.convert("RGB").save(target, format="JPEG", quality=quality)
            return target
        except Exception as e:
            print(f"[DesktopDriver] Error saving image directly to {filepath}: {e}")
            return None

    def _pil_to_b64(
        self, img: Optional[Image.Image], fmt: str = "jpeg", quality: int = 85
    ) -> Optional[str]:
        """Encode a PIL image to a base64 JPEG (or PNG) string."""
        if img is None:
            return None
        buffered = io.BytesIO()
        if fmt == "png":
            img.save(buffered, format="PNG")
        else:
            img.convert("RGB").save(buffered, format="JPEG", quality=quality)
        return base64.b64encode(buffered.getvalue()).decode("utf-8")

    def _encode_confirmation_pair(
        self, img_before: Optional[Image.Image], img_after: Optional[Image.Image], save_paths: Optional[List[str]] = None, opts=None
    ) -> List[str]:
        """Return a list of confirmation paths or base64 strings [before, after]."""
        opts = opts or parse_capture_options({})
        quality = opts.quality_or(85)
        result = []
        imgs = [img_before, img_after]
        for i, img in enumerate(imgs):
            if img is None:
                continue
            if save_paths and i < len(save_paths) and save_paths[i]:
                saved = self._save_pil_to_file(img, save_paths[i], opts.fmt, quality)
                if saved:
                    result.append(saved)
                    continue
            b = self._pil_to_b64(img, opts.fmt, quality)
            if b:
                result.append(b)
        return result

    def _get_full_grid_screenshot(self, preloaded_img: Optional[Image.Image] = None) -> Optional[Image.Image]:
        """Capture and return a PIL Image of a full desktop screenshot with a 10x10 grid."""
        res = self._execute_screenshot_grid(
            max_width=1024, rows=10, cols=10, preloaded_img=preloaded_img
        )
        if res.get("status") == "success":
            img = Image.open(io.BytesIO(base64.b64decode(res.get("image"))))
            if hasattr(self, 'last_zoom_bbox') and self.last_zoom_bbox is not None:
                abs_nx_start, abs_ny_start, abs_nx_end, abs_ny_end = self.last_zoom_bbox
                draw = ImageDraw.Draw(img)
                img_w, img_h = img.size
                x1 = (abs_nx_start / 1000.0) * img_w
                y1 = (abs_ny_start / 1000.0) * img_h
                x2 = (abs_nx_end / 1000.0) * img_w
                y2 = (abs_ny_end / 1000.0) * img_h
                draw.rectangle([x1, y1, x2, y2], outline=(243, 139, 168, 255), width=3)
                
                # Draw label
                try:
                    mono_path = _get_mono_font_path()
                    font = ImageFont.truetype(mono_path, size=12) if mono_path else ImageFont.load_default()
                except Exception:
                    font = ImageFont.load_default()
                
                label = "ZOOM AREA"
                bbox = draw.textbbox((x1, max(0, y1 - 15)), label, font=font)
                draw.rectangle(bbox, fill=(30, 30, 46, 255))
                draw.text((x1, max(0, y1 - 15)), label, fill=(243, 139, 168, 255), font=font)
                
            return img
        return None

    def _encode_confirmation_triple(
        self, img_before: Optional[Image.Image], img_after: Optional[Image.Image], img_full: Optional[Image.Image], save_paths: Optional[List[str]] = None, opts=None
    ) -> List[str]:
        """Return a list of confirmation paths or base64 strings [before, after, full]."""
        opts = opts or parse_capture_options({})
        quality = opts.quality_or(85)
        result = []
        imgs = [img_before, img_after, img_full]
        for i, img in enumerate(imgs):
            if img is None:
                result.append("")
                continue
            if save_paths and i < len(save_paths) and save_paths[i]:
                saved = self._save_pil_to_file(img, save_paths[i], opts.fmt, quality)
                if saved:
                    result.append(saved)
                    continue
            result.append(self._pil_to_b64(img, opts.fmt, quality) or "")
        return result

    def _set_operating_context(self, params: dict) -> dict:
        """Pin the context to a window (uuid) or to a screen region.

        Regions are for things KWin does not list as normal windows: applet
        popups, menus, panels.  Never auto-reverts: only this method and
        reset_context leave the "lost" state.
        """
        uuid_val = params.get("uuid")
        region = params.get("region")
        if not uuid_val and not region:
            return {"status": "error", "message": "Provide either 'uuid' or 'region' {nx, ny, nw, nh}"}
        if uuid_val and region:
            return {"status": "error", "message": "Provide 'uuid' or 'region', not both"}

        snapshot = self._snapshot()

        if uuid_val:
            if snapshot is None:
                return {
                    "status": "error",
                    "message": "KWin window query failed; operating context left unchanged",
                    "window_query_failed": True,
                }
            match = None
            for w in snapshot[0]:
                if w["uuid"] == uuid_val:
                    match = w
                    break
            real_uuid = self.window_id_map.get(uuid_val)
            if not match or not real_uuid:
                return {"status": "error", "message": f"Window with UUID {uuid_val} not found"}
            with self.session_lock, self.context_lock:
                if self._session_changed():
                    return self._session_changed_error()
                self.operating_context_type = "window"
                self.operating_context_uuid = real_uuid
                self.operating_context_region = None
                self.operating_context_geometry = dict(match["geometry"])
                self.operating_context_fingerprint = None
                self.operating_context_target = {
                    "pid": match["pid"],
                    "resource_class": match["resource_class"],
                    "resource_name": match["resource_name"],
                    "title": match["title"],
                }
                self.operating_context_generation += 1
            return {
                "status": "success",
                "message": f"Operating context set to window UUID {uuid_val}",
                **self._context_response_fields(),
            }

        if not isinstance(region, dict):
            return {"status": "error", "message": "'region' must be an object {nx, ny, nw, nh}"}
        try:
            nx = float(region["nx"])
            ny = float(region["ny"])
            nw = float(region["nw"])
            nh = float(region["nh"])
        except (KeyError, TypeError, ValueError):
            return {"status": "error", "message": "'region' needs numeric nx, ny, nw, nh (0-1000)"}
        nx = max(0.0, min(1000.0, nx))
        ny = max(0.0, min(1000.0, ny))
        nw = max(0.0, min(1000.0 - nx, nw))
        nh = max(0.0, min(1000.0 - ny, nh))
        screen_w = float(self.portal.width)
        screen_h = float(self.portal.height)
        if nw <= 0 or nh <= 0:
            return {"status": "error", "message": "'region' has no area after clamping to the screen"}
        if screen_w <= 0 or screen_h <= 0:
            return {"status": "error", "message": "Screen geometry unknown; cannot set a region context"}
        geometry = {
            "x": nx / 1000.0 * screen_w,
            "y": ny / 1000.0 * screen_h,
            "width": nw / 1000.0 * screen_w,
            "height": nh / 1000.0 * screen_h,
        }
        with self.session_lock, self.context_lock:
            if self._session_changed():
                return self._session_changed_error()
            self.operating_context_type = "region"
            self.operating_context_uuid = None
            self.operating_context_target = None
            self.operating_context_region = {"nx": nx, "ny": ny, "nw": nw, "nh": nh}
            self.operating_context_geometry = geometry
            # Without a clean baseline the fingerprint stays None and the first
            # good query initializes it (see _apply_snapshot).
            self.operating_context_fingerprint = (
                self._region_fingerprint(geometry, snapshot[1])
                if snapshot is not None and not self._cmd_snapshot_malformed
                else None
            )
            self.operating_context_generation += 1
        return {
            "status": "success",
            "message": "Operating context set to screen region",
            **self._context_response_fields(),
        }

    def execute_command_impl(self, method, params):
        """Context-aware entry point: refresh the context, guard pointer
        commands, then dispatch.  Runs on the worker thread (it may query KWin)."""
        params = params if isinstance(params, dict) else {}
        try:
            if (
                self._context_active()
                and method not in ("set_operating_context", "reset_context", "apply_window_action", "read_selection")
            ):
                # One KWin query per command, before acting: refreshes the
                # window/region geometry and detects a lost window.
                self._snapshot()
            if method in POINTER_METHODS:
                refused = self._pointer_guard(params)
                if refused:
                    return refused
            if method in CONFIRMATION_CROP_METHODS:
                # A crop that cannot produce an image must fail before the
                # click or keystroke happens, not after.
                crop_error = self._validate_capture_crop(parse_capture_options(params))
                if crop_error:
                    return {"status": "error", "message": crop_error}
        except Exception as e:
            return {"status": "error", "message": str(e)}

        res = self._execute_command_dispatch(method, params)
        if (
            method in POINTER_METHODS
            and isinstance(res, dict)
            and res.get("status") == "success"
            and self._cmd_context_changed
        ):
            res["context_geometry_changed"] = True
        return res

    def _execute_command_dispatch(self, method, params):
        # The KWin refresh in execute_command_impl can take a while; a takeover
        # may have happened meanwhile.  Check again right before acting.
        if self._session_changed():
            return self._session_changed_error()
        try:
            if method == "click":
                if "nx" in params and "ny" in params:
                    x, y = self.resolve_normalized_point(params, "nx", "ny")
                else:
                    x, y = None, None
                button = int(params.get("button", 1))
                clicks = int(params.get("clicks", 1))
                zoom = str(params.get("zoom", "broad")).lower()
                opts = parse_capture_options(params, default_settle_ms=500)
                modifiers = params.get("modifiers")
                res = self.portal.click(x, y, button, clicks, modifiers=modifiers)
                time.sleep(opts.settle_ms / 1000.0)
                img_raw_after = self._capture_raw_screenshot() if res else None
                crop_x = x if x is not None else (self.portal.current_x if self.portal.current_x is not None else self.portal.width / 2.0)
                crop_y = y if y is not None else (self.portal.current_y if self.portal.current_y is not None else self.portal.height / 2.0)
                img_after = (
                    self._get_confirmation_crop(
                        params,
                        crop_x,
                        crop_y,
                        wait_time=0.0,
                        return_pil=True,
                        draw_target_override=True,
                        draw_target_label="you just clicked here",
                        draw_grid=True,
                        preloaded_img=img_raw_after,
                        zoom=zoom,
                        opts=opts,
                    )
                    if res
                    else None
                )
                img_full = None
                return {
                    "status": "success",
                    "result": res,
                    **self._confirmation_payload(img_after, img_full, params, opts),
                }

            elif method in ("move", "move_mouse"):
                x, y = self.resolve_normalized_point(params, "nx", "ny")
                zoom = str(params.get("zoom", "broad")).lower()
                opts = parse_capture_options(params, default_settle_ms=150)
                res = self.portal.move_mouse(x, y)
                time.sleep(opts.settle_ms / 1000.0)
                img_raw_after = self._capture_raw_screenshot() if res else None
                img_after = (
                    self._get_confirmation_crop(
                        params,
                        x,
                        y,
                        wait_time=0.0,
                        return_pil=True,
                        draw_target_override=True,
                        draw_target_label="mouse moved here",
                        draw_grid=True,
                        preloaded_img=img_raw_after,
                        zoom=zoom,
                        opts=opts,
                    )
                    if res
                    else None
                )
                img_full = None
                return {
                    "status": "success",
                    "result": res,
                    **self._confirmation_payload(img_after, img_full, params, opts),
                }

            elif method == "drag":
                raw_path = params.get("path", [])
                screen_w = self.portal.width
                screen_h = self.portal.height
                resolved_path = []

                if not raw_path and "dx" in params and "dy" in params:
                    if "nx" in params and "ny" in params:
                        start_x, start_y = self.resolve_normalized_point(params, "nx", "ny")
                    else:
                        start_x = self.portal.current_x if self.portal.current_x is not None else (screen_w / 2.0)
                        start_y = self.portal.current_y if self.portal.current_y is not None else (screen_h / 2.0)

                    dest_x, dest_y = self.resolve_normalized_point(params, "dx", "dy")
                    resolved_path = [(start_x, start_y), (dest_x, dest_y)]
                else:
                    if not isinstance(raw_path, list) or len(raw_path) < 2:
                        return {
                            "status": "error",
                            "message": "Parameter 'path' must be a list of at least 2 points, or 'dx'/'dy' must be provided",
                        }

                    # Resolve each point in the path to screen coordinates
                    for pt in raw_path:
                        if not isinstance(pt, dict) or "nx" not in pt or "ny" not in pt:
                            return {
                                "status": "error",
                                "message": "Each point in 'path' must be a dict containing 'nx' and 'ny'",
                            }
                        x_val, y_val = self.resolve_normalized_point(pt, "nx", "ny")
                        resolved_path.append((x_val, y_val))

                button = int(params.get("button", 1))
                interpolation = str(params.get("interpolation", "linear"))
                zoom = str(params.get("zoom", "broad")).lower()
                opts = parse_capture_options(params, default_settle_ms=500)
                modifiers = params.get("modifiers")

                res = self.portal.drag(resolved_path, button, interpolation, modifiers=modifiers)
                time.sleep(opts.settle_ms / 1000.0)
                img_raw_after = self._capture_raw_screenshot() if res else None
                img_after = (
                    self._get_confirmation_crop(
                        params,
                        path=resolved_path,
                        wait_time=0.0,
                        return_pil=True,
                        draw_target_override=False,
                        draw_grid=True,
                        preloaded_img=img_raw_after,
                        zoom=zoom,
                        opts=opts,
                    )
                    if res
                    else None
                )
                img_full = None
                return {
                    "status": "success",
                    "result": res,
                    **self._confirmation_payload(img_after, img_full, params, opts),
                }

            elif method == "fill_text":
                if "nx" in params and "ny" in params:
                    x, y = self.resolve_normalized_point(params, "nx", "ny")
                else:
                    x, y = None, None
                zoom = str(params.get("zoom", "broad")).lower()
                opts = parse_capture_options(params, default_settle_ms=500)

                # Emulate Left Click at (x, y) or current pointer position
                click_res = self.portal.click(x, y, 1)
                if not click_res:
                    return {
                        "status": "error",
                        "message": "Failed to click at coordinate",
                    }

                time.sleep(0.100)

                clear_first = bool(params.get("clear_first", True))
                if clear_first:
                    # Emulate ctrl+a
                    if not self.portal.press_key("ctrl+a"):
                        return {"status": "error", "message": "Failed to press ctrl+a"}
                    # Emulate delete key
                    if not self.portal.press_key("delete"):
                        return {"status": "error", "message": "Failed to press delete"}
                    time.sleep(0.050)

                text = str(params.get("text", ""))
                type_res = self.portal.input_text(text)
                if not type_res:
                    return {"status": "error", "message": "Failed to input text"}

                time.sleep(opts.settle_ms / 1000.0)
                img_raw_after = self._capture_raw_screenshot()
                crop_x = x if x is not None else (self.portal.current_x if self.portal.current_x is not None else self.portal.width / 2.0)
                crop_y = y if y is not None else (self.portal.current_y if self.portal.current_y is not None else self.portal.height / 2.0)
                img_after = self._get_confirmation_crop(
                    params,
                    crop_x,
                    crop_y,
                    wait_time=0.0,
                    return_pil=True,
                    draw_target_override=False,
                    draw_grid=True,
                    preloaded_img=img_raw_after,
                    zoom=zoom,
                    opts=opts,
                )
                img_full = None
                return {
                    "status": "success",
                    "result": True,
                    **self._confirmation_payload(img_after, img_full, params, opts),
                }

            elif method == "input_text":
                text = str(params.get("text", ""))
                zoom = str(params.get("zoom", "broad")).lower()
                opts = parse_capture_options(params, default_settle_ms=500)
                res = self.portal.input_text(text)
                time.sleep(opts.settle_ms / 1000.0)
                img_raw_after = self._capture_raw_screenshot() if res else None
                img_after = (
                    self._get_confirmation_crop(
                        params,
                        wait_time=0.0,
                        return_pil=True,
                        draw_target_override=False,
                        draw_grid=True,
                        preloaded_img=img_raw_after,
                        zoom=zoom,
                        opts=opts,
                    )
                    if res
                    else None
                )
                img_full = None
                return {
                    "status": "success",
                    "result": res,
                    **self._confirmation_payload(img_after, img_full, params, opts),
                }

            elif method == "press_key":
                key = str(params.get("key", ""))
                zoom = str(params.get("zoom", "broad")).lower()
                opts = parse_capture_options(params, default_settle_ms=500)
                res = self.portal.press_key(key)
                time.sleep(opts.settle_ms / 1000.0)
                img_raw_after = self._capture_raw_screenshot() if res else None
                img_after = (
                    self._get_confirmation_crop(
                        params,
                        wait_time=0.0,
                        return_pil=True,
                        draw_target_override=False,
                        draw_grid=True,
                        preloaded_img=img_raw_after,
                        zoom=zoom,
                        opts=opts,
                    )
                    if res
                    else None
                )
                img_full = None
                return {
                    "status": "success",
                    "result": res,
                    **self._confirmation_payload(img_after, img_full, params, opts),
                }

            elif method == "get_desktop_state":
                opts = parse_capture_options(params, default_settle_ms=0)
                if opts.settle_ms > 0:
                    time.sleep(opts.settle_ms / 1000.0)
                snapshot = self._snapshot()
                windows_list = snapshot[0] if snapshot is not None else []
                geom = self._get_operating_context_geometry()
                img = self._get_screenshot_image(window="full")

                try:
                    draw = ImageDraw.Draw(img)
                    screen_w_tmp = max(1.0, float(self.portal.width if self.portal.width > 0 else img.width))
                    screen_h_tmp = max(1.0, float(self.portal.height if self.portal.height > 0 else img.height))
                    scale_x = img.width / screen_w_tmp
                    scale_y = img.height / screen_h_tmp

                    mono_path = _get_mono_font_path()
                    try:
                        font = ImageFont.truetype(mono_path, size=24) if mono_path else ImageFont.load_default()
                    except Exception:
                        font = ImageFont.load_default()

                    # Badges are positioned for the full frame, so a crop or draw_badges=false skips them.
                    for win in (windows_list if opts.draw_badges and not opts.crop else []):
                        if win.get("minimized") or not win.get("on_current_desktop"):
                            continue
                        if self.operating_context_type == "window" and win["uuid"] != self.window_uuid_map.get(self.operating_context_uuid, ""):
                            continue

                        geom_win = win.get("geometry")
                        if not geom_win:
                            continue

                        wx = geom_win["x"]
                        wy = geom_win["y"]
                        px = int(wx * scale_x) + 12
                        py = int(wy * scale_y) + 12
                        label_text = f"ID: {win['uuid']}"
                        
                        try:
                            bbox = draw.textbbox((px, py), label_text, font=font)
                            bg_bbox = (bbox[0] - 6, bbox[1] - 4, bbox[2] + 6, bbox[3] + 4)
                            draw.rectangle(bg_bbox, fill=(30, 30, 46))
                            draw.text((px, py), label_text, fill=(166, 227, 161), font=font)
                        except Exception:
                            draw.text((px, py), label_text, fill=(166, 227, 161))
                except Exception as e:
                    print(f"[Daemon] Failed to draw window badges: {e}")

                crop_bounds = None
                if opts.crop:
                    # A crop is placed against the original context rectangle,
                    # so it is mapped from the full frame, not from a clipped
                    # context image.
                    img, crop_bounds = self._crop_to_context_fraction(img, opts.crop)
                elif geom:
                    screen_w = self.portal.width
                    screen_h = self.portal.height
                    img_w, img_h = img.size

                    wx = geom["x"]
                    wy = geom["y"]
                    ww = geom["width"]
                    wh = geom["height"]

                    x1 = int((wx / screen_w) * img_w)
                    y1 = int((wy / screen_h) * img_h)
                    x2 = int(((wx + ww) / screen_w) * img_w)
                    y2 = int(((wy + wh) / screen_h) * img_h)

                    x1 = max(0, min(img_w, x1))
                    y1 = max(0, min(img_h, y1))
                    x2 = max(0, min(img_w, x2))
                    y2 = max(0, min(img_h, y2))

                    if x2 > x1 and y2 > y1:
                        img = img.crop((x1, y1, x2, y2))
                img = self._resize_for_opts(img, opts)

                save_path = params.get("save_path") if params else None
                img_response = ""
                if save_path:
                    saved = self._save_pil_to_file(img, save_path, opts.fmt, opts.quality_or(85))
                    if saved:
                        img_response = saved
                if not img_response:
                    img_response = self._pil_to_b64(img, opts.fmt, opts.quality_or(85))

                include_tree = bool(params.get("include_tree", True))
                accessibility_tree = []
                tree_error = ""
                if include_tree:
                    accessibility_tree, tree_error = self._get_pruned_accessibility_tree(snapshot)

                result = {
                    "status": "success",
                    "image": img_response,
                    "windows": windows_list,
                    "accessibility_tree": accessibility_tree,
                    **self._context_response_fields(),
                    **self._capture_meta(opts, bounds=crop_bounds),
                }
                if tree_error:
                    result["accessibility_tree_error"] = tree_error
                return result

            elif method == "set_operating_context":
                return self._set_operating_context(params)

            elif method == "reset_context":
                with self.session_lock:
                    if self._session_changed():
                        return self._session_changed_error()
                    self._reset_context_state()
                return self.execute_command_impl("get_desktop_state", params)

            elif method == "scroll":
                direction = str(params.get("direction", "down")).lower()
                amount = int(params.get("amount", 1))
                opts = parse_capture_options(params, default_settle_ms=0)
                if "nx" in params and "ny" in params:
                    x, y = self.resolve_normalized_point(params, "nx", "ny")
                    self.portal.move_mouse(x, y)
                    time.sleep(0.1)
                res = self.portal.scroll(direction, amount)
                if opts.settle_ms > 0:
                    time.sleep(opts.settle_ms / 1000.0)
                return {"status": "success", "result": res}

            elif method == "apply_window_action":
                target_uuid = params.get("uuid")
                action = params.get("action")
                if not target_uuid:
                    return {"status": "error", "message": "Missing 'uuid' parameter"}
                if not action:
                    return {"status": "error", "message": "Missing 'action' parameter"}
                
                # Sanitize input parameters to prevent JavaScript code injection into KWin script
                if action not in ("minimize", "maximize", "restore", "activate", "close", "move_resize"):
                    return {"status": "error", "message": f"Invalid action: {action}"}
                if target_uuid not in self.window_id_map:
                    return {"status": "error", "message": f"Window not found or invalid: {target_uuid}"}
                target_window_id = target_uuid
                target_uuid = self.window_id_map[target_uuid]
                
                js_geom_assignment = ""
                if action == "move_resize":
                    screen_w = self.portal.width
                    screen_h = self.portal.height
                    try:
                        nx = float(params.get("nx", 0))
                        ny = float(params.get("ny", 0))
                        nw = float(params.get("nw", 100))
                        nh = float(params.get("nh", 100))
                        
                        rx = int((nx / 1000.0) * screen_w)
                        ry = int((ny / 1000.0) * screen_h)
                        rw = int((nw / 1000.0) * screen_w)
                        rh = int((nh / 1000.0) * screen_h)
                        
                        js_geom_assignment = (
                            f"w.frameGeometry = {{ x: {rx}, y: {ry}, width: {rw}, height: {rh} }};"
                        )
                    except Exception as e:
                        return {"status": "error", "message": f"Invalid move_resize coordinates: {e}"}

                js_body = f"""
                var windows = workspace.windowList();
                var targetUuid = {json.dumps(target_uuid)};
                var success = false;
                var appliedAction = "";
                var errMsg = "";
                for (var i = 0; i < windows.length; ++i) {{
                    var w = windows[i];
                    var uuid_str = "";
                    try {{
                        uuid_str = w.internalId.toString();
                    }} catch(e) {{
                        uuid_str = String(w.internalId);
                    }}
                    if (uuid_str === targetUuid) {{
                        success = true;
                        try {{
                            if ({json.dumps(action)} === "minimize") {{
                                w.minimized = true;
                                appliedAction = "minimize";
                            }} else if ({json.dumps(action)} === "maximize") {{
                                w.setMaximize(true, true);
                                appliedAction = "maximize";
                            }} else if ({json.dumps(action)} === "restore") {{
                                w.minimized = false;
                                w.setMaximize(false, false);
                                appliedAction = "restore";
                            }} else if ({json.dumps(action)} === "activate") {{
                                w.minimized = false;
                                if (typeof workspace.activeWindow !== "undefined") {{
                                    workspace.activeWindow = w;
                                }} else {{
                                    workspace.activeClient = w;
                                }}
                                appliedAction = "activate";
                            }} else if ({json.dumps(action)} === "close") {{
                                w.closeWindow();
                                appliedAction = "close";
                            }} else if ({json.dumps(action)} === "move_resize") {{
                                {js_geom_assignment}
                                appliedAction = "move_resize";
                            }}
                        }} catch(e) {{
                            errMsg = String(e);
                        }}
                        break;
                    }}
                }}
                __plasmallm_reply({{ found: success, applied: appliedAction, error: errMsg }});
                """
                
                res_status = self._run_kwin_script("kwin_window_action", js_body)
                if not isinstance(res_status, dict):
                    return {"status": "error", "message": "Failed to apply window action (no reply from KWin)"}

                if not res_status.get("found", False):
                    return {"status": "error", "message": f"Window not found: {target_uuid}"}
                if res_status.get("error"):
                    return {"status": "error", "message": res_status["error"]}

                # The window list after the action doubles as windows_summary
                # and refreshes the operating context (the window may be gone).
                snapshot = self._snapshot(force=True, post=True)
                geometry = None
                if snapshot is not None and action == "move_resize" and res_status.get("applied") == "move_resize":
                    for window in snapshot[0]:
                        if window["uuid"] == target_window_id:
                            geometry = window["geometry"]
                            break

                return {
                    "status": "success",
                    "applied": res_status.get("applied", ""),
                    "geometry": geometry
                }

            elif method == "read_selection":
                self.portal.press_key("ctrl+c")
                time.sleep(0.150)
                errors = []
                for cmd in (["wl-paste", "-n"], ["xclip", "-o", "-selection", "clipboard"]):
                    try:
                        res = subprocess.run(cmd, capture_output=True, text=True, timeout=1.0)
                        if res.returncode == 0:
                            return {"status": "success", "text": res.stdout}
                        errors.append(f"{cmd[0]} exited with status {res.returncode}")
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        errors.append(f"{cmd[0]}: {exc}")
                return {"status": "success", "text": "", "clipboard_error": "; ".join(errors)}

            else:
                return {"status": "error", "message": f"Unknown method: {method}"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def _command_worker(self):
        while True:
            try:
                task = self.command_queue.get()
                if task is None:
                    break
                token, payload_json, callback, pid = task
                # A pending token is private until all start callbacks are granted.
                with self.session_lock:
                    authorized = self.session_active and token == self.token and pid and pid == self.owner_pid
                    epoch = self.session_epoch
                if not authorized:
                    print(
                        "[D-Bus Method] ExecuteCommand failed: Not authenticated or session inactive"
                    )
                    GLib.idle_add(
                        callback,
                        json.dumps(
                            {
                                "status": "error",
                                "message": "Not authenticated or session inactive",
                            }
                        ),
                    )
                    continue

                req = json.loads(payload_json)
                method = req.get("method")
                params = req.get("params", {})

                with self.command_lock:
                    self._cmd_epoch = epoch
                    self._cmd_snapshot_malformed = False
                    self._cmd_snapshot = _UNSET
                    self._cmd_snapshot_is_post = False
                    self._cmd_query_failed = False
                    self._cmd_context_changed = False
                    res = self.execute_command_impl(method, params)

                    if isinstance(res, dict) and res.get("status") == "success":
                        res["focused_item"] = get_focused_accessibility_element()
                        # The pre-action window list is still right for commands
                        # that inject no input; after any other command a window
                        # may have opened, closed or taken focus, so ask again.
                        # A failed query leaves the context as it was.
                        reuse = (
                            self._cmd_snapshot is not _UNSET
                            and (method in NO_INPUT_METHODS or self._cmd_snapshot_is_post)
                        )
                        snapshot = self._cmd_snapshot if reuse else self._snapshot(force=True, post=True)
                        res.update(self._context_response_fields())
                        res["windows_summary"] = snapshot[0] if snapshot is not None else []
                        if self._cmd_query_failed:
                            res["window_query_failed"] = True
                    elif isinstance(res, dict) and res.get("status") == "error" and "operating_context_type" not in res:
                        res.update(self._context_response_fields())

                GLib.idle_add(callback, json.dumps(res))
            except json.JSONDecodeError:
                GLib.idle_add(
                    callback, json.dumps({"status": "error", "message": "Invalid JSON"})
                )
            except Exception as e:
                GLib.idle_add(
                    callback, json.dumps({"status": "error", "message": str(e)})
                )
            finally:
                if task is not None:
                    self.command_queue.task_done()

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver",
        in_signature="ss",
        out_signature="s",
        async_callbacks=("callback", "errback"),
        sender_keyword="sender",
    )
    def ExecuteCommand(self, token, payload_json, callback, errback, sender=None):
        print(f"[D-Bus Method] ExecuteCommand called (sender: {sender})")
        pid = self._get_caller_pid(sender)
        self.command_queue.put((token, payload_json, callback, pid))


def terminate_existing_instance(session_bus):
    if not session_bus.name_has_owner("com.joshuaroman.plasmallm.DesktopDriver"):
        print("[Daemon] No running instance of plasmallm-driver detected.")
        return True

    print("[Daemon] Disconnecting sessions and terminating the existing instance...")

    # Get the PID of the owner
    pid = None
    try:
        dbus_obj = session_bus.get_object(
            "org.freedesktop.DBus", "/org/freedesktop/DBus"
        )
        dbus_iface = dbus.Interface(dbus_obj, "org.freedesktop.DBus")
        owner_name = session_bus.get_name_owner(
            "com.joshuaroman.plasmallm.DesktopDriver"
        )
        pid = int(dbus_iface.GetConnectionUnixProcessID(owner_name))
        print(f"[Daemon] Existing instance PID: {pid}")
    except Exception as e:
        print(f"[Daemon] Warning: Could not retrieve PID of the existing instance: {e}")

    # Request termination over D-Bus
    try:
        driver_obj = session_bus.get_object(
            "com.joshuaroman.plasmallm.DesktopDriver",
            "/com/joshuaroman/plasmallm/DesktopDriver",
        )
        driver_iface = dbus.Interface(
            driver_obj, "com.joshuaroman.plasmallm.DesktopDriver"
        )

        print("[Daemon] Disconnecting active sessions via StopSession()...")
        driver_iface.StopSession(timeout=2.0)

        print("[Daemon] Requesting existing instance to Terminate()...")
        driver_iface.Terminate(timeout=2.0)
    except Exception as e:
        print(f"[Daemon] Warning: D-Bus termination request failed: {e}")
        if pid:
            print(f"[Daemon] Falling back to sending SIGTERM to PID {pid}...")
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception as sig_err:
                print(f"[Daemon] Error sending SIGTERM: {sig_err}")

    # Wait for the name to be released
    name_released = False
    for _ in range(30):  # Wait up to 3 seconds
        if not session_bus.name_has_owner("com.joshuaroman.plasmallm.DesktopDriver"):
            name_released = True
            print("[Daemon] Existing instance released D-Bus name successfully.")
            break
        time.sleep(0.1)

    # If it didn't release the name, try forcing it
    if not name_released:
        if pid:
            print(
                f"[Daemon] Existing instance did not exit, sending SIGKILL to PID {pid}..."
            )
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception as sig_err:
                print(f"[Daemon] Error sending SIGKILL: {sig_err}")

            # Wait a bit more for OS cleanup
            for _ in range(10):
                if not session_bus.name_has_owner(
                    "com.joshuaroman.plasmallm.DesktopDriver"
                ):
                    name_released = True
                    break
                time.sleep(0.1)

        if not name_released:
            print("[Daemon] Error: Failed to terminate the existing instance.")
            return False

    return True


def main():
    parser = argparse.ArgumentParser(
        description="Companion daemon for plasmallm KDE widget"
    )
    parser.add_argument(
        "--terminate",
        action="store_true",
        help="Terminate any running instance and exit",
    )
    args = parser.parse_args()

    # Foreground runs without `python3 -u` would otherwise hold log lines in a block buffer.
    sys.stdout.reconfigure(line_buffering=True)

    dbus.mainloop.glib.threads_init()
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    session_bus = dbus.SessionBus()

    if args.terminate:
        success = terminate_existing_instance(session_bus)
        sys.exit(0 if success else 1)

    if session_bus.name_has_owner("com.joshuaroman.plasmallm.DesktopDriver"):
        print(
            "[Daemon] Error: another instance of plasmallm-driver is already "
            "running; refusing to terminate it. Run with --terminate to stop "
            "the existing instance."
        )
        sys.exit(77)

    portal_controller = PortalRemoteDesktop(session_bus)
    service = PlasmallmDriverService(portal_controller)

    a11y_probe, _probe_reason = run_a11y_helper("probe", {}, A11Y_FOCUS_TIMEOUT)
    if a11y_probe and a11y_probe.get("available"):
        print("[Daemon] AT-SPI: available")
    else:
        print(
            "[Daemon] AT-SPI: unavailable (toolkit-accessibility=false) — "
            "accessibility trees will be empty"
        )

    # Do not auto-start portal session on boot anymore since session management is transactional now.
    # However, let's keep portal reference initialized.

    print("[Daemon] Running event loop. Press Ctrl+C to exit.")
    loop = GLib.MainLoop()
    service.set_loop(loop)

    # Ensure the portal session is cleanly closed when systemd sends SIGTERM
    def handle_sigterm(signum, frame):
        print("[Daemon] Received SIGTERM. Shutting down cleanly...")
        GLib.idle_add(loop.quit)

    signal.signal(signal.SIGTERM, handle_sigterm)

    try:
        loop.run()
    except KeyboardInterrupt:
        print("[Daemon] Exiting...")
    finally:
        service.stop_session_impl(close_portal=True, reason="daemon_shutdown")


if __name__ == "__main__":
    main()
