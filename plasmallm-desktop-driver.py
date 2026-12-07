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
import tempfile
from typing import Callable, List, Optional, Tuple, Union

from plasmallm_driver_helpers import (
    CooldownTracker,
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
_a11y_retry_after = 0.0


def _a11y_backoff(reason: str) -> None:
    global _a11y_retry_after
    with _a11y_lock:
        _a11y_retry_after = time.monotonic() + A11Y_BACKOFF_SECONDS
    print(
        f"[A11y] {reason}; suspending accessibility queries for "
        f"{int(A11Y_BACKOFF_SECONDS)}s"
    )


def run_a11y_helper(mode: str, request: dict, timeout: float) -> Optional[dict]:
    """Run one AT-SPI query in a throwaway subprocess.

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
    def record_failure(reason: str) -> None:
        if mode != "probe":
            _a11y_backoff(reason)

    with _a11y_lock:
        if time.monotonic() < _a11y_retry_after:
            return None

    if not os.path.isfile(A11Y_HELPER_SCRIPT):
        record_failure(f"helper not found at {A11Y_HELPER_SCRIPT}")
        return None

    try:
        proc = subprocess.run(  # nosec B603
            [sys.executable, A11Y_HELPER_SCRIPT, mode],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        record_failure(f"{mode} query exceeded {timeout:g}s and was killed")
        return None
    except FileNotFoundError:
        record_failure(f"helper not found at {A11Y_HELPER_SCRIPT}")
        return None
    except Exception as e:
        record_failure(f"could not spawn {mode} query helper: {e}")
        return None

    stderr = (proc.stderr or "").strip()

    if proc.returncode < 0:
        # Negative return code means the child died on a signal.  This is the
        # failure the isolation exists for: report it and keep serving.
        record_failure(
            f"{mode} query helper terminated by signal {-proc.returncode} "
            "(the daemon is unaffected)"
        )
        if stderr:
            print(f"[A11y] helper stderr: {stderr}")
        return None

    if proc.returncode != 0:
        print(f"[A11y] Warning: {mode} query helper exited {proc.returncode}")
        if stderr:
            print(f"[A11y] helper stderr: {stderr}")
        return None

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        print(f"[A11y] Warning: unparsable {mode} query response")
        if stderr:
            print(f"[A11y] helper stderr: {stderr}")
        return None

    status = data.get("status")
    if status == "ok":
        return data
    if status == "unavailable":
        record_failure(f"AT-SPI unavailable: {data.get('message', 'unknown reason')}")
        return None

    print(f"[A11y] Warning: {mode} query failed: {data.get('message', 'unknown error')}")
    return None


def get_focused_accessibility_element() -> Optional[dict]:
    data = run_a11y_helper("focus", {}, A11Y_FOCUS_TIMEOUT)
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
        self.current_x = None
        self.current_y = None

    def start(self, on_ready_callback):
        self.negotiating = True
        self.pending_callback = on_ready_callback
        # Leave time for the consent dialog within the client's 90-second deadline.
        self._negotiation_timeout = GLib.timeout_add_seconds(25, self._on_negotiation_timeout)
        self.create_session()

    def _on_negotiation_timeout(self):
        self._negotiation_timeout = None
        print("[Portal] Negotiation timed out.")
        self.close()
        return False

    def _finish_negotiation(self, ok):
        self.negotiating = False
        if self._negotiation_timeout is not None:
            GLib.source_remove(self._negotiation_timeout)
            self._negotiation_timeout = None
        callback = self.pending_callback
        self.pending_callback = None
        if callback:
            callback(ok)

    def _request(self, method, args, path_attr, receiver):
        negotiation = self._negotiation_timeout

        def on_request_path(path):
            if self._negotiation_timeout != negotiation:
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
            if self._negotiation_timeout == negotiation:
                print(f"[Portal] Request {path_attr} failed: {exc}")
                self.close()

        try:
            method(*args, reply_handler=on_request_path, error_handler=on_error)
        except Exception as exc:
            on_error(exc)

    def create_session(self):
        token = str(uuid.uuid4()).replace("-", "")
        options = {
            "session_handle_token": dbus.String(f"plm_sess_{token}", variant_level=1),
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
                self.close()
                return

            self.session_handle = results.get("session_handle")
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
                self.close()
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
                self.close()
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
                self.close()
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

    def close(self, wait=False):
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

        if self.session_handle:
            print(f"[Portal] Closing portal session: {self.session_handle}")
            try:
                session_obj = self.bus.get_object(
                    "org.freedesktop.portal.Desktop", self.session_handle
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
            self.session_handle = None
        self.stream_id = None
        self._finish_negotiation(False)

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
    auth_proc: Optional[subprocess.Popen] = None


class PlasmallmDriverService(dbus.service.Object):
    def __init__(self, portal_controller):
        self.portal = portal_controller
        self.session_active = False
        self.session_pending = False
        self.token = ""
        self.owner_pid = ""
        self._temp_windows_data = None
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
        self.whitelist = set()
        self.operating_context_uuid = None
        self.window_id_map = {}
        self.window_uuid_map = {}

        self.command_queue = queue.Queue()
        self.command_lock = threading.Lock()
        self.session_lock = threading.RLock()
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
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="s", out_signature=""
    )
    def ReceiveWindowsInfo(self, data):
        self._temp_windows_data = str(data)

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

    def get_caller_info(self, sender):
        if sender in self._caller_cache:
            return self._caller_cache[sender]
        try:
            bus_obj = self.session_bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus")
            iface = dbus.Interface(bus_obj, "org.freedesktop.DBus")
            pid = str(int(iface.GetConnectionCredentials(sender)["ProcessID"]))
        except Exception as exc:
            print(f"[Daemon] Could not resolve caller credentials: {exc}")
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
        info = (pid, exe_path, script_path, app_name or f"PID {pid}", exe_deleted)
        self._caller_cache[sender] = info
        return info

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
            if self._start_reply_source is None:
                self._start_reply_source = GLib.idle_add(self._send_start_replies)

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
        callbacks = [callback]
        pid, exe_path, script_path, app_name, _ = self.get_caller_info(sender)
        if not pid:
            self._resolve_start_callbacks(callbacks, False, "", "denied")
            return
        identity = (exe_path, script_path) if exe_path else f"pid:{pid}"

        with self.session_lock:
            if self.owner_pid == pid:
                if self.session_pending:
                    self._pending_start_callbacks.append(callback)
                else:
                    self._resolve_start_callbacks(callbacks, True, self.token, "granted")
                return
            if self._challenger and self._challenger.pid == pid:
                self._challenger.callbacks.append(callback)
                return
            retry_after = self._cooldowns.retry_after(identity)
            if retry_after > 0:
                self._resolve_start_callbacks(
                    callbacks, False, "", "rate_limited", {"retry_after_s": retry_after}
                )
                return
            if self.token and (not force or self._challenger is not None):
                self._resolve_start_callbacks(callbacks, False, "", "busy", self._busy_detail())
                return
            request = SessionRequest(
                token=str(uuid.uuid4()), pid=pid, sender=sender, app_name=app_name,
                identity=identity, client_token=client_token, callbacks=callbacks,
                expected_owner_token=self.token, replaces_app=self.owner_app_name,
                replaces_pid=self.owner_pid,
            )
            if self.token:
                self._challenger = request
            else:
                self._set_session_owner(request)

        if client_token and client_token in self.whitelist:
            self._on_auth_result(request, None)
        else:
            try:
                self._auth_threads = [t for t in self._auth_threads if t.is_alive()]
                thread = threading.Thread(target=self.run_auth_and_negotiate, args=(request,), daemon=True)
                thread.start()
                self._auth_threads.append(thread)
            except RuntimeError as exc:
                print(f"[Daemon] Could not start consent thread: {exc}")
                self._on_auth_result(request, "denied")

    def _set_session_owner(self, request):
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
        with self.session_lock:
            if request is self._challenger:
                if reason:
                    self._cancel_challenger(reason)
                    return
                self._challenger = None
                if self.token not in ("", request.expected_owner_token):
                    self._resolve_start_callbacks(
                        request.callbacks, False, "", "busy", self._busy_detail()
                    )
                    return
                if self.token:
                    took_over = True
                    old_procs = self._clear_session_owner("superseded")
                self._set_session_owner(request)
            elif request is not self._owner_request:
                return

        if reason:
            self.stop_session_impl(reason=reason)
            return
        for proc in old_procs:
            self._terminate_process(proc)
        if took_over:
            self._emit_session_status(False, "superseded")
        if request.client_token:
            self.whitelist.add(request.client_token)
        self.start_portal_on_main(request)

    def start_portal_on_main(self, request):
        sess_token = request.token

        def on_portal_ready(ok):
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
                self.stop_session_impl(reason="portal_failed")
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
            self._emit_session_status(True, "started")

        if self.portal.negotiating:
            self.portal.pending_callback = on_portal_ready
        elif self.portal.session_handle and self.portal.stream_id is not None:
            on_portal_ready(True)
        else:
            self.portal.start(on_portal_ready)

    @dbus.service.method(
        "com.joshuaroman.plasmallm.DesktopDriver", in_signature="", out_signature="b",
        sender_keyword="sender",
    )
    def StopSession(self, sender=None):
        pid, *_ = self.get_caller_info(sender)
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
        if close_portal:
            self.portal.close(wait=True)
            for thread in self._auth_threads + self._reap_threads:
                thread.join()
            if self._start_reply_source is not None:
                GLib.source_remove(self._start_reply_source)
                self._send_start_replies()
        if had_owner:
            self._emit_session_status(False, reason)
        if close_portal:
            self.session_bus.flush()

    def _get_active_window_geometry(self) -> Optional[Tuple[float, float, float, float]]:
        import os
        import time

        self._temp_windows_data = None
        js_code = """
        var w = workspace.activeWindow;
        if (w && w.normalWindow) {
            var uuid_str = "";
            try {
                uuid_str = w.internalId.toString();
            } catch(e) {
                uuid_str = String(w.internalId);
            }
            callDBus("com.joshuaroman.plasmallm.DesktopDriver", "/com/joshuaroman/plasmallm/DesktopDriver", "com.joshuaroman.plasmallm.DesktopDriver", "ReceiveWindowsInfo", w.x + "|" + w.y + "|" + w.width + "|" + w.height + "|" + uuid_str);
        } else {
            callDBus("com.joshuaroman.plasmallm.DesktopDriver", "/com/joshuaroman/plasmallm/DesktopDriver", "com.joshuaroman.plasmallm.DesktopDriver", "ReceiveWindowsInfo", "none");
        }
        """

        script_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".js", mode="w", delete=False) as f:
                f.write(js_code)
                script_path = f.name

            scripting_obj = self.session_bus.get_object('org.kde.KWin', '/Scripting')
            scripting_iface = dbus.Interface(scripting_obj, 'org.kde.kwin.Scripting')

            script_id = scripting_iface.loadScript(script_path, "kwin_get_active_window_temp", signature='ss')

            script_obj_path = f"/Scripting/Script{script_id}"
            script_obj = self.session_bus.get_object('org.kde.KWin', script_obj_path)
            script_iface = dbus.Interface(script_obj, 'org.kde.kwin.Script')

            script_iface.run()

            # Wait up to 1.5 seconds for D-Bus call to ReceiveWindowsInfo
            for _ in range(30):
                if self._temp_windows_data is not None:
                    break
                time.sleep(0.05)
        except Exception as e:
            print(f"[Screenshot] KWin active window query failed: {e}")
            return None
        finally:
            if script_path:
                try:
                    scripting_iface.unloadScript("kwin_get_active_window_temp")
                except Exception:
                    pass
                if os.path.exists(script_path):
                    try:
                        os.remove(script_path)
                    except OSError:
                        pass

        data = self._temp_windows_data
        self._temp_windows_data = None  # Reset

        if not data or data.strip() == "none":
            return None

        parts = data.strip().split("|")
        if len(parts) >= 4:
            try:
                wx = float(parts[0])
                wy = float(parts[1])
                ww = float(parts[2])
                wh = float(parts[3])
                return (wx, wy, ww, wh)
            except ValueError:
                pass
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

            if opts.crop:
                img = self._crop_to_context_fraction(img, opts.crop, from_context=True)

            # Display scale factor reduction plus the requested scale (default 50% for token savings)
            img = self._resize_for_opts(img, opts)

            result = {"status": "success", "image_format": opts.fmt}
            if opts.crop:
                result["crop_bounds"] = dict(opts.crop)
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

        if self.operating_context_uuid:
            geom = self._get_operating_context_geometry()
            if not geom:
                raise ValueError(
                    f"Active operating context window (UUID: {self.operating_context_uuid}) was not found."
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

    def _query_kwin_windows(self) -> List[dict]:
        
        # Clear previous data
        self._temp_windows_data = None
        
        # Write JS code to temporary file
        js_code = """
        var windows = workspace.windowList();
        var res = [];
        var activeWin = null;
        try {
            activeWin = workspace.activeWindow;
        } catch(e) {
            try {
                activeWin = workspace.activeClient;
            } catch(e2) {}
        }
        for (var i = 0; i < windows.length; ++i) {
            var w = windows[i];
            if (w.normalWindow) {
                var uuid_str = "";
                try {
                    uuid_str = w.internalId.toString();
                } catch(e) {
                    uuid_str = String(w.internalId);
                }
                var isMinimized = w.minimized ? "1" : "0";
                var isActive = (activeWin && w.internalId === activeWin.internalId) ? "1" : "0";
                var onCurrentDesktop = "1";
                try {
                    if (!w.onAllDesktops) {
                        if (workspace.currentDesktop && w.desktops) {
                            onCurrentDesktop = "0";
                            for (var j = 0; j < w.desktops.length; j++) {
                                if (w.desktops[j] === workspace.currentDesktop) {
                                    onCurrentDesktop = "1";
                                    break;
                                }
                            }
                        } else if (w.desktop !== undefined) {
                            onCurrentDesktop = (w.desktop === workspace.currentDesktop || w.desktop === -1) ? "1" : "0";
                        }
                    }
                } catch(e) {}
                res.push({
                    title: w.caption,
                    x: w.x,
                    y: w.y,
                    width: w.width,
                    height: w.height,
                    uuid: uuid_str,
                    minimized: isMinimized === "1",
                    active: isActive === "1",
                    onCurrentDesktop: onCurrentDesktop === "1"
                });
            }
        }
        callDBus("com.joshuaroman.plasmallm.DesktopDriver", "/com/joshuaroman/plasmallm/DesktopDriver", "com.joshuaroman.plasmallm.DesktopDriver", "ReceiveWindowsInfo", JSON.stringify(res));
        """
        
        script_path = None
        script_id = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".js", mode="w", delete=False) as f:
                f.write(js_code)
                script_path = f.name
                
            # Load and run script using our session bus
            scripting_obj = self.session_bus.get_object('org.kde.KWin', '/Scripting')
            scripting_iface = dbus.Interface(scripting_obj, 'org.kde.kwin.Scripting')
            
            script_id = scripting_iface.loadScript(script_path, "kwin_get_windows_temp", signature='ss')
            
            script_obj_path = f"/Scripting/Script{script_id}"
            script_obj = self.session_bus.get_object('org.kde.KWin', script_obj_path)
            script_iface = dbus.Interface(script_obj, 'org.kde.kwin.Script')
            
            # Run script
            script_iface.run()
            
            # Wait up to 1.5 seconds for D-Bus call to ReceiveWindowsInfo
            for _ in range(30):
                if self._temp_windows_data is not None:
                    break
                time.sleep(0.05)
        except Exception as e:
            print(f"[Daemon] KWin query failed: {e}")
            return []
        finally:
            if script_id is not None:
                try:
                    scripting_iface.unloadScript("kwin_get_windows_temp")
                except Exception:
                    pass
            if script_path and os.path.exists(script_path):
                try:
                    os.remove(script_path)
                except OSError:
                    pass

        if self._temp_windows_data is None:
            return []
        
        windows_list = []
        screen_w = float(self.portal.width)
        screen_h = float(self.portal.height)
        
        raw_payload = self._temp_windows_data
        self._temp_windows_data = None  # Clear it
        try:
            raw_windows = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError) as parse_e:
            print(f"[Daemon] Warning: failed to parse window payload '{raw_payload[:500]}': {parse_e}")
            return []

        for window_data in raw_windows:
            try:
                title = window_data["title"]
                wx = float(window_data["x"])
                wy = float(window_data["y"])
                ww = float(window_data["width"])
                wh = float(window_data["height"])
                uuid_val = window_data["uuid"]

                is_minimized = window_data.get("minimized", False)
                is_active = window_data.get("active", False)
                on_current_desktop = window_data.get("onCurrentDesktop", True)

                # Calculate normalized bounds
                left_nx = max(0, min(1000, int((wx / screen_w) * 1000.0)))
                right_nx = max(0, min(1000, int(((wx + ww) / screen_w) * 1000.0)))
                top_ny = max(0, min(1000, int((wy / screen_h) * 1000.0)))
                bottom_ny = max(0, min(1000, int(((wy + wh) / screen_h) * 1000.0)))
                center_nx = max(0, min(1000, int(((wx + ww / 2.0) / screen_w) * 1000.0)))
                center_ny = max(0, min(1000, int(((wy + wh / 2.0) / screen_h) * 1000.0)))

                if uuid_val not in self.window_uuid_map:
                    w_id = f"w{len(self.window_uuid_map) + 1}"
                    self.window_uuid_map[uuid_val] = w_id
                    self.window_id_map[w_id] = uuid_val
                simple_uuid = self.window_uuid_map[uuid_val]

                windows_list.append({
                    "title": title,
                    "uuid": simple_uuid,
                    "minimized": is_minimized,
                    "active": is_active,
                    "on_current_desktop": on_current_desktop,
                    "geometry": {
                        "x": wx,
                        "y": wy,
                        "width": ww,
                        "height": wh
                    },
                    "normalized_bounds": {
                        "left_nx": left_nx,
                        "right_nx": right_nx,
                        "top_ny": top_ny,
                        "bottom_ny": bottom_ny,
                        "center_nx": center_nx,
                        "center_ny": center_ny
                    }
                })
            except Exception as parse_e:
                print(f"[Daemon] Warning: failed to parse window record {window_data!r}: {parse_e}")
                    
        return windows_list

    def _get_operating_context_geometry(self) -> Optional[dict]:
        if not self.operating_context_uuid:
            return None
        wins = self._query_kwin_windows()
        for w in wins:
            real_uuid = self.window_id_map.get(w["uuid"])
            if real_uuid == self.operating_context_uuid:
                return w["geometry"]
        return None

    ACCESSIBILITY_TREE_ROLES = [
        "push button",
        "text",
        "check box",
        "combo box",
        "toggle button",
        "radio button",
        "menu item",
        "link",
        "page tab",
    ]

    def _get_pruned_accessibility_tree(self) -> List[dict]:
        target_app_name = None
        if self.operating_context_uuid:
            wins = self._query_kwin_windows()
            for w in wins:
                real_uuid = self.window_id_map.get(w["uuid"])
                if real_uuid == self.operating_context_uuid:
                    target_app_name = w["title"]
                    break

        screen_w = self.portal.width
        screen_h = self.portal.height
        if not screen_w or not screen_h:
            print("[A11y] Warning: screen geometry unknown, skipping tree query")
            return []

        data = run_a11y_helper(
            "tree",
            {
                "target_app_name": target_app_name,
                "roles": self.ACCESSIBILITY_TREE_ROLES,
                "max_depth": 6,
                "max_children": 50,
            },
            A11Y_TREE_TIMEOUT,
        )
        if not data:
            return []

        # The helper reports raw screen pixels; normalisation to the 0-1000
        # space stays here because it depends on the operating context.  The
        # context geometry is resolved once instead of once per element - it
        # costs a KWin script round trip.
        geom = None
        if self.operating_context_uuid:
            geom = self._get_operating_context_geometry()
        if geom and (not geom.get("width") or not geom.get("height")):
            geom = None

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
        return res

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

            if rx2 <= rx1 or ry2 <= ry1:
                return {"status": "error", "message": "Invalid crop bounds"}

            cropped_img = img.crop((rx1, ry1, rx2, ry2))
            crop_w = rx2 - rx1
            crop_h = ry2 - ry1

            # Rescale with nearest neighbor to minimum 400px if below
            scale_x = 1.0
            scale_y = 1.0
            min_dim = min(crop_w, crop_h)
            if min_dim > 0 and min_dim < 400:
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

                geom = self._get_operating_context_geometry() if self.operating_context_uuid else None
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
                geom = self._get_operating_context_geometry() if self.operating_context_uuid else None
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

            # Region crops keep their physical-pixel size unless the caller asked for a scale.
            if opts.scale_given:
                cropped_img = self._resize_for_opts(cropped_img, opts)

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
            cx, cy, cw, ch = self._logical_crop_rect(opts.crop)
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
            geom = self._get_operating_context_geometry() if self.operating_context_uuid else None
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

            geom = self._get_operating_context_geometry() if self.operating_context_uuid else None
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
            img_data = res.get("image")
            if return_pil and img_data:
                return Image.open(io.BytesIO(base64.b64decode(img_data)))
            return img_data

        return None

    def _capture_meta(self, opts) -> dict:
        """Response fields describing how an image was encoded and cropped."""
        meta = {"image_format": opts.fmt}
        if opts.crop:
            meta["crop_bounds"] = dict(opts.crop)
        return meta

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

    def _logical_crop_rect(self, crop: dict) -> Tuple[int, int, int, int]:
        """Convert a context-normalized crop to a logical-pixel (x, y, w, h) rect."""
        geom = self._get_operating_context_geometry() if self.operating_context_uuid else None
        if geom:
            bx, by = float(geom["x"]), float(geom["y"])
            bw, bh = float(geom["width"]), float(geom["height"])
        else:
            bx, by = 0.0, 0.0
            bw, bh = float(self.portal.width), float(self.portal.height)
        x = bx + crop["nx"] / 1000.0 * bw
        y = by + crop["ny"] / 1000.0 * bh
        return (
            int(x),
            int(y),
            int(crop["nw"] / 1000.0 * bw),
            int(crop["nh"] / 1000.0 * bh),
        )

    def _crop_to_context_fraction(self, img: Image.Image, crop: dict, from_context: bool = False) -> Image.Image:
        """Crop *img* to a context-normalized sub-rectangle.

        With from_context=False, *img* already covers exactly the operating context
        (or the whole screen), so the crop is a plain fraction of it. With
        from_context=True, *img* is a full-screen frame and the context rect is
        applied first.
        """
        img_w, img_h = img.size
        if from_context:
            x, y, w, h = self._logical_crop_rect(crop)
            sx = img_w / max(1.0, float(self.portal.width))
            sy = img_h / max(1.0, float(self.portal.height))
            box = (int(x * sx), int(y * sy), int((x + w) * sx), int((y + h) * sy))
        else:
            box = (
                int(crop["nx"] / 1000.0 * img_w),
                int(crop["ny"] / 1000.0 * img_h),
                int((crop["nx"] + crop["nw"]) / 1000.0 * img_w),
                int((crop["ny"] + crop["nh"]) / 1000.0 * img_h),
            )
        box = (
            max(0, min(img_w, box[0])),
            max(0, min(img_h, box[1])),
            max(0, min(img_w, box[2])),
            max(0, min(img_h, box[3])),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError("crop is empty at this image size")
        return img.crop(box)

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

    def execute_command_impl(self, method, params):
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
                    "images": self._encode_confirmation_pair(
                        img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
                    ),
                    **self._capture_meta(opts),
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
                    "images": self._encode_confirmation_pair(
                        img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
                    ),
                    **self._capture_meta(opts),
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
                    "images": self._encode_confirmation_pair(
                        img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
                    ),
                    **self._capture_meta(opts),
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
                    "images": self._encode_confirmation_pair(
                        img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
                    ),
                    **self._capture_meta(opts),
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
                    "images": self._encode_confirmation_pair(
                        img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
                    ),
                    **self._capture_meta(opts),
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
                    "images": self._encode_confirmation_pair(
                        img_after, img_full, save_paths=params.get("save_paths") if params else None, opts=opts
                    ),
                    **self._capture_meta(opts),
                }

            elif method == "get_desktop_state":
                opts = parse_capture_options(params, default_settle_ms=0)
                if opts.settle_ms > 0:
                    time.sleep(opts.settle_ms / 1000.0)
                geom = None
                if self.operating_context_uuid:
                    geom = self._get_operating_context_geometry()
                    if not geom:
                        self.operating_context_uuid = None
                        print("[Daemon] Active operating context lost. Reverted to global mode.")

                windows_list = self._query_kwin_windows()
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
                        if self.operating_context_uuid and win["uuid"] != self.window_uuid_map.get(self.operating_context_uuid, ""):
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

                if self.operating_context_uuid and geom:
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
                if opts.crop:
                    # img now covers the operating context (or the whole screen).
                    img = self._crop_to_context_fraction(img, opts.crop)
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
                if include_tree:
                    accessibility_tree = self._get_pruned_accessibility_tree()

                simple_context_uuid = ""
                if self.operating_context_uuid:
                    simple_context_uuid = self.window_uuid_map.get(self.operating_context_uuid, "")
                return {
                    "status": "success",
                    "image": img_response,
                    "windows": windows_list,
                    "accessibility_tree": accessibility_tree,
                    "operating_context_uuid": simple_context_uuid,
                    **self._capture_meta(opts),
                }

            elif method == "set_operating_context":
                uuid_val = params.get("uuid")
                if not uuid_val:
                    return {"status": "error", "message": "Missing 'uuid' parameter"}
                geom = None
                wins = self._query_kwin_windows()
                for w in wins:
                    if w["uuid"] == uuid_val:
                        geom = w["geometry"]
                        break
                if not geom:
                    return {"status": "error", "message": f"Window with UUID {uuid_val} not found"}
                real_uuid = self.window_id_map.get(uuid_val)
                if not real_uuid:
                    return {"status": "error", "message": f"Window mapping not found for {uuid_val}"}
                self.operating_context_uuid = real_uuid
                return {"status": "success", "message": f"Operating context set to window UUID {uuid_val}"}

            elif method == "reset_context":
                self.operating_context_uuid = None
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
                if action not in ("minimize", "maximize", "restore", "close", "move_resize"):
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

                js_code = f"""
                var windows = workspace.windowList();
                var targetUuid = "{target_uuid}";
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
                            if ("{action}" === "minimize") {{
                                w.minimized = true;
                                appliedAction = "minimize";
                            }} else if ("{action}" === "maximize") {{
                                w.setMaximize(true, true);
                                appliedAction = "maximize";
                            }} else if ("{action}" === "restore") {{
                                w.minimized = false;
                                w.setMaximize(false, false);
                                appliedAction = "restore";
                            }} else if ("{action}" === "close") {{
                                w.closeWindow();
                                appliedAction = "close";
                            }} else if ("{action}" === "move_resize") {{
                                {js_geom_assignment}
                                appliedAction = "move_resize";
                            }}
                        }} catch(e) {{
                            errMsg = String(e);
                        }}
                        break;
                    }}
                }}
                callDBus("com.joshuaroman.plasmallm.DesktopDriver", "/com/joshuaroman/plasmallm/DesktopDriver", "com.joshuaroman.plasmallm.DesktopDriver", "ReceiveWindowsInfo", JSON.stringify({{ found: success, applied: appliedAction, error: errMsg }}));
                """
                
                self._temp_windows_data = None
                script_path = None
                script_id = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".js", mode="w", delete=False) as f:
                        f.write(js_code)
                        script_path = f.name
                        
                    scripting_obj = self.session_bus.get_object('org.kde.KWin', '/Scripting')
                    scripting_iface = dbus.Interface(scripting_obj, 'org.kde.kwin.Scripting')
                    
                    script_id = scripting_iface.loadScript(script_path, "kwin_window_action_temp", signature='ss')
                    
                    script_obj_path = f"/Scripting/Script{script_id}"
                    script_obj = self.session_bus.get_object('org.kde.KWin', script_obj_path)
                    script_iface = dbus.Interface(script_obj, 'org.kde.kwin.Script')
                    
                    script_iface.run()
                    
                    for _ in range(30):
                        if self._temp_windows_data is not None:
                            break
                        time.sleep(0.05)
                except Exception as e:
                    return {"status": "error", "message": f"KWin scripting failed: {e}"}
                finally:
                    if script_id is not None:
                        try:
                            scripting_iface.unloadScript("kwin_window_action_temp")
                        except Exception:
                            pass
                    if script_path and os.path.exists(script_path):
                        try:
                            os.remove(script_path)
                        except OSError:
                            pass

                if self._temp_windows_data is None:
                    return {"status": "error", "message": "Failed to apply window action (timeout)"}
                
                res_payload = self._temp_windows_data.strip()
                self._temp_windows_data = None

                try:
                    res_status = json.loads(res_payload)
                except (TypeError, json.JSONDecodeError) as parse_e:
                    return {"status": "error", "message": f"Invalid KWin action response: {parse_e}"}

                if not res_status.get("found", False):
                    return {"status": "error", "message": f"Window not found: {target_uuid}"}
                if res_status.get("error"):
                    return {"status": "error", "message": res_status["error"]}

                geometry = None
                if action == "move_resize" and res_status.get("applied") == "move_resize":
                    for window in self._query_kwin_windows():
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
                    res = self.execute_command_impl(method, params)

                if isinstance(res, dict) and res.get("status") == "success":
                    res["focused_item"] = get_focused_accessibility_element()
                    simple_context_uuid = ""
                    if self.operating_context_uuid:
                        simple_context_uuid = self.window_uuid_map.get(self.operating_context_uuid, "")
                    res["operating_context_uuid"] = simple_context_uuid
                    res["windows_summary"] = self._query_kwin_windows()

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
        pid, *_ = self.get_caller_info(sender)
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

    a11y_probe = run_a11y_helper("probe", {}, A11Y_FOCUS_TIMEOUT)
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
