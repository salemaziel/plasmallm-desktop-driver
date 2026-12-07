#!/usr/bin/env python3
"""
plasmallm-a11y-helper.py
SPDX-FileCopyrightText: 2026 Joshua Roman
SPDX-License-Identifier: GPL-2.0-or-later

Short-lived AT-SPI query helper for plasmallm-desktop-driver.

libatspi keeps its accessible cache and object registry in unsynchronised
global state, and binds its accessibility-bus connection to the GMainContext
that is current when it initialises.  The daemon runs a GLib main loop on its
main thread but serves JSON-RPC commands from a worker thread, so querying
AT-SPI from the daemon lets the worker's blocking calls run concurrently with
the main loop dispatching accessibility-bus traffic on the same connection.
When that traffic drops an application from the cache while the worker is
walking it, the worker dereferences freed memory and the process dies with
SIGSEGV -- which is not a Python exception and cannot be caught by the
try/except blocks that wrap every AT-SPI call.

Running each query in its own single-threaded process makes that failure
survivable: a crash or a hang costs one query instead of the daemon, and with
the daemon goes the user's screen-cast consent, which cannot be restored
without prompting them again.

Protocol
--------
  argv[1]  mode: "focus", "tree", or "probe"
  stdin    JSON request object (may be empty)
  stdout   exactly one JSON response object
  stderr   free-form warnings, prefixed "[A11y]"

Responses always carry a "status" field:
  "ok"           query completed; payload in "focused_item" or "elements"
  "unavailable"  AT-SPI is not usable on this system (not an error)
  "error"        the query failed

"tree" reports raw screen-pixel extents.  Normalisation to the driver's
0-1000 coordinate space stays in the daemon, which owns the screen geometry
and the operating context.
"""

import json
import os
import sys

# Roles worth reporting to the model when no explicit list is requested.
DEFAULT_ROLES = [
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

DEFAULT_MAX_DEPTH = 6
DEFAULT_MAX_CHILDREN = 50

# Applications whose accessible subtree must never be walked.
#
# Descending into plasmashell over AT-SPI *crashes plasmashell*, taking the
# panel, the desktop and the PlasmaLLM widget's own conversation with it.  This
# was reproduced in isolation: walking every app kills it, walking only
# 'random_color_clicker.py' does not, and walking only 'plasmashell' does --
# with this helper as the sole client, no daemon, portal or D-Bus session
# involved.  The fault is in the target process's Qt accessibility bridge, so it
# is not survivable from here: the helper is already a separate process and
# still exits 0 with a valid payload while its victim dies.  Skipping the app is
# the only remedy available on this side.
#
# kwin is listed as a precaution rather than a reproduction.  It is the
# compositor; a crash there ends the whole session instead of one process, and
# neither it nor plasmashell is ever a thing the model is asked to drive.
# Screenshots still show both, so nothing the model needs is lost.
#
# Enumerating app names is safe -- only recursion is fatal -- so skipped apps
# are still listed, just never descended into.
SKIP_APP_NAMES = frozenset({"plasmashell", "kwin"})


def _skipped_apps():
    """Names never recursed into: the built-in list plus any env additions.

    PLASMALLM_A11Y_SKIP_APPS is a comma-separated list, so a user whose own
    toolkit has the same defect can exclude it without editing this file.
    """
    extra = os.environ.get("PLASMALLM_A11Y_SKIP_APPS", "")
    names = set(SKIP_APP_NAMES)
    for item in extra.split(","):
        item = item.strip().lower()
        if item:
            names.add(item)
    return names


def _is_skipped(app, skipped):
    try:
        name = app.get_name() or ""
    except Exception:
        return False
    return name.strip().lower() in skipped

# Bound each individual AT-SPI D-Bus round trip.  These are blocking calls into
# other applications, so an unresponsive client would otherwise stall the whole
# walk until libdbus' 25 s default expires.
ATSPI_CALL_TIMEOUT_MS = 1500
ATSPI_STARTUP_TIMEOUT_MS = 2000


def _warn(message):
    sys.stderr.write("[A11y] %s\n" % message)
    sys.stderr.flush()


def _emit(payload):
    """Write the response and leave immediately.

    os._exit skips interpreter teardown on purpose: unwinding libatspi at exit
    can block on the accessibility bus, and this process holds nothing that
    needs flushing beyond the stdout write below.
    """
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()
    os._exit(0)


def _query_focus(Atspi):
    def find_focused(accessible):
        if not accessible:
            return None
        try:
            state_set = accessible.get_state_set()
            if state_set and state_set.contains(Atspi.StateType.FOCUSED):
                return accessible
        except Exception:
            return None

        try:
            count = accessible.get_child_count()
            for i in range(count):
                child = accessible.get_child_at_index(i)
                res = find_focused(child)
                if res:
                    return res
        except Exception:
            pass
        return None

    skipped = _skipped_apps()

    desktop_count = Atspi.get_desktop_count()
    for d_idx in range(desktop_count):
        desktop = Atspi.get_desktop(d_idx)
        if not desktop:
            continue
        app_count = desktop.get_child_count()
        for a_idx in range(app_count):
            app = desktop.get_child_at_index(a_idx)
            if not app:
                continue
            if _is_skipped(app, skipped):
                continue
            focused = find_focused(app)
            if focused:
                try:
                    app_name = app.get_name()
                except Exception:
                    app_name = "Unknown"
                try:
                    name = focused.get_name()
                except Exception:
                    name = "Unknown"
                try:
                    role = focused.get_role_name()
                except Exception:
                    role = "Unknown"
                return {
                    "app_name": app_name,
                    "name": name,
                    "role": role,
                }
    return None


def _query_tree(Atspi, request):
    target_app_name = request.get("target_app_name") or None
    roles = request.get("roles") or DEFAULT_ROLES
    try:
        max_depth = int(request.get("max_depth", DEFAULT_MAX_DEPTH))
    except (TypeError, ValueError):
        max_depth = DEFAULT_MAX_DEPTH
    try:
        max_children = int(request.get("max_children", DEFAULT_MAX_CHILDREN))
    except (TypeError, ValueError):
        max_children = DEFAULT_MAX_CHILDREN

    role_set = set(roles)
    elements = []
    skipped = _skipped_apps()

    def recurse_elements(accessible, depth=0):
        if not accessible or depth > max_depth:
            return
        try:
            state_set = accessible.get_state_set()
            if state_set and state_set.contains(Atspi.StateType.SHOWING):
                role = accessible.get_role_name()
                name = accessible.get_name()

                if role in role_set:
                    try:
                        bbox = accessible.get_extents(Atspi.CoordType.SCREEN)
                        elements.append({
                            "role": role,
                            "name": name if name else "",
                            "x": bbox.x,
                            "y": bbox.y,
                            "width": bbox.width,
                            "height": bbox.height,
                        })
                    except Exception:
                        pass
        except Exception:
            pass

        try:
            count = accessible.get_child_count()
            for i in range(min(count, max_children)):
                child = accessible.get_child_at_index(i)
                recurse_elements(child, depth + 1)
        except Exception:
            pass

    desktop_count = Atspi.get_desktop_count()
    for d_idx in range(desktop_count):
        desktop = Atspi.get_desktop(d_idx)
        if not desktop:
            continue
        app_count = desktop.get_child_count()
        for a_idx in range(app_count):
            app = desktop.get_child_at_index(a_idx)
            if not app:
                continue
            try:
                app_name = app.get_name() or ""
            except Exception:
                app_name = "Unknown"

            # Unconditional: the crash does not care why the app was selected,
            # so an explicit target must not be able to opt back into it.
            if app_name.strip().lower() in skipped:
                continue

            if (
                target_app_name
                and (
                    not app_name.strip()
                    or (target_app_name.lower() not in app_name.lower()
                        and app_name.lower() not in target_app_name.lower())
                )
            ):
                continue

            recurse_elements(app)

    return elements


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("focus", "tree", "probe"):
        _emit({"status": "error", "message": "unknown mode: %r" % mode})

    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    if raw.strip():
        try:
            request = json.loads(raw)
        except ValueError as e:
            _emit({"status": "error", "message": "malformed request: %s" % e})
        if not isinstance(request, dict):
            _emit({"status": "error", "message": "request must be a JSON object"})
    else:
        request = {}

    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except Exception as e:
        if mode == "probe":
            _emit({"status": "ok", "available": False, "message": "AT-SPI bindings missing: %s" % e})
        _emit({"status": "unavailable", "message": "AT-SPI bindings missing: %s" % e})

    try:
        Atspi.set_timeout(ATSPI_CALL_TIMEOUT_MS, ATSPI_STARTUP_TIMEOUT_MS)
    except Exception as e:
        _warn("could not set AT-SPI call timeout: %s" % e)

    # Initialise explicitly.  Doing it implicitly through the first accessible
    # lookup lets libatspi abort the process when the accessibility bus is
    # absent; the return code lets us report that as a plain status instead.
    try:
        rc = Atspi.init()
    except Exception as e:
        if mode == "probe":
            _emit({"status": "ok", "available": False, "message": "Atspi.init() failed: %s" % e})
        _emit({"status": "unavailable", "message": "Atspi.init() failed: %s" % e})
    if mode == "probe":
        _emit({
            "status": "ok",
            "available": rc < 2,
            "message": "AT-SPI is available" if rc < 2 else "accessibility bus unavailable (Atspi.init() returned %d)" % rc,
        })
    if rc >= 2:
        _emit({
            "status": "unavailable",
            "message": "accessibility bus unavailable (Atspi.init() returned %d)" % rc,
        })

    try:
        if mode == "focus":
            _emit({"status": "ok", "focused_item": _query_focus(Atspi)})
        else:
            _emit({"status": "ok", "elements": _query_tree(Atspi, request)})
    except Exception as e:
        _emit({"status": "error", "message": "%s: %s" % (type(e).__name__, e)})


if __name__ == "__main__":
    main()
