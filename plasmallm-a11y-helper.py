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

Wayland clients do not know their screen position, so toolkits report
top-level frame extents that are window-relative (observed: GTK3 and Electron
frames at (0, 0)) or shifted (observed: a Qt frame 32 px off).  The daemon
passes the KWin window rectangles in "windows"; _frame_offset shifts a frame's
elements onto the KWin rectangle so every reported rectangle is in screen
pixels.

Descendants are unreliable too (observed: a Qt6 frame whose own SCREEN extents
are global-ish while its children's SCREEN extents are window-relative).
CoordType.WINDOW is relative to the top-level client area in every toolkit
seen, so when a frame matches exactly one KWin window the helper reports
client_origin + WINDOW extents.  The client origin is the window's KWin
clientGeometry ("client_x"/"client_y"), or, if absent, frame x and frame y +
(frame height - AT-SPI frame WINDOW height).  The SCREEN-plus-offset
heuristics remain the fallback when there is no unique match or WINDOW
extents fail.
"""

import json
import os
import sys
import time

# Roles worth reporting to the model when no explicit list is requested.
DEFAULT_ROLES = [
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

DEFAULT_MAX_DEPTH = 6
DEFAULT_MAX_CHILDREN = 50
DEFAULT_MAX_NODES = 2000
DEFAULT_MAX_ELEMENTS = 500
FOCUS_MAX_DEPTH = 12
FOCUS_MAX_CHILDREN = 50
FOCUS_MAX_NODES = 2000

# Hard ceilings.  A request may ask for less than the defaults but never more
# than these, whatever the caller sends.
HARD_MAX_DEPTH = 20
HARD_MAX_CHILDREN = 100
HARD_MAX_NODES = 5000
HARD_MAX_ELEMENTS = 1000

# Wall-clock budgets, kept under the daemon's own subprocess timeouts (5 s for
# focus, 15 s for tree) so a slow application yields partial output instead of
# a killed helper and nothing.
TREE_TIME_BUDGET_S = 10.0
FOCUS_TIME_BUDGET_S = 3.0

# Process names (/proc/<pid>/comm) of the shell and compositor.  Matching the
# process, not just the AT-SPI display name, covers a shell that registers with
# a blank or different name.
SHELL_PROCESS_NAMES = frozenset({"plasmashell", "kwin_wayland", "kwin_x11", "kwin_wayland_wr", "kwin"})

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


def _shell_pids():
    """PIDs of the running shell and compositor, read from /proc/*/comm."""
    pids = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/comm" % entry) as f:
                comm = f.read().strip().lower()
        except OSError:
            continue
        if comm in SHELL_PROCESS_NAMES:
            pids.add(int(entry))
    return pids


def _blocked(name, pid, skipped, shell_pids):
    """True if an application must never be walked: its name or process is the
    shell/compositor, or it has neither a name nor a pid to prove otherwise."""
    name = (name or "").strip().lower()
    if name in skipped:
        return True
    if pid and pid in shell_pids:
        return True
    return not name and not pid


def _label(name, pid):
    return name or ("pid %d" % pid if pid else "unidentified application")


def _is_skipped(app, skipped, shell_pids=frozenset()):
    name, pid = _app_identity(app)
    return _blocked(name, pid, skipped, shell_pids)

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


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _app_identity(app):
    """(name, pid) of an application accessible; "" and 0 when unknown.

    AT-SPI may hand back None for a name, and get_process_id() can raise or
    return a non-positive value; neither may take the whole query down.
    """
    try:
        name = (app.get_name() or "").strip()
    except Exception:
        name = ""
    try:
        pid = int(app.get_process_id())
    except Exception:
        pid = 0
    return name, (pid if pid > 0 else 0)


def _iter_apps(Atspi):
    desktop_count = Atspi.get_desktop_count()
    for d_idx in range(desktop_count):
        desktop = Atspi.get_desktop(d_idx)
        if not desktop:
            continue
        for a_idx in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(a_idx)
            if app:
                yield app


def _query_focus(Atspi):
    budget = {"nodes": 0, "lookups": 0}
    deadline = time.monotonic() + FOCUS_TIME_BUDGET_S

    def exhausted():
        return (
            budget["nodes"] >= FOCUS_MAX_NODES
            or budget["lookups"] >= FOCUS_MAX_NODES
            or time.monotonic() >= deadline
        )

    def find_focused(accessible, depth):
        if not accessible or depth > FOCUS_MAX_DEPTH or exhausted():
            return None
        budget["nodes"] += 1
        try:
            state_set = accessible.get_state_set()
            if state_set and state_set.contains(Atspi.StateType.FOCUSED):
                return accessible
        except Exception:
            return None

        if depth >= FOCUS_MAX_DEPTH or exhausted():
            return None
        try:
            count = min(accessible.get_child_count(), FOCUS_MAX_CHILDREN)
            for i in range(count):
                if exhausted():
                    return None
                budget["lookups"] += 1
                child = accessible.get_child_at_index(i)
                res = find_focused(child, depth + 1)
                if res:
                    return res
        except Exception:
            pass
        return None

    skipped = _skipped_apps()
    shell_pids = _shell_pids()

    for app in _iter_apps(Atspi):
        if _is_skipped(app, skipped, shell_pids):
            continue
        focused = find_focused(app, 0)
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
        if exhausted():
            break
    return None


def _norm_names(value):
    """Case-folded forms of a program name: as given, basename, and the stem
    without a trailing .desktop."""
    value = (value or "").strip().lower()
    if not value:
        return set()
    forms = {value}
    base = os.path.basename(value)
    forms.add(base)
    if base.endswith(".desktop"):
        forms.add(base[: -len(".desktop")])
    return {f for f in forms if f}


def _rect(value):
    try:
        return (float(value["x"]), float(value["y"]), float(value["width"]), float(value["height"]))
    except (KeyError, TypeError, ValueError):
        return None


def _intersects(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


def _select_apps(apps, request, skipped, shell_pids=frozenset()):
    """Pick which applications to walk, in order of confidence.

    apps: list of (accessible, name, pid).
    Returns (selected, matched_by, skipped_targets); selected is a list of
    (accessible, name, pid).  Stages, first hit wins:
      1. process id equals target_pid
      2. resourceClass / resourceName equals the application name
      3. target title and application name contain one another
      4. bounded fallback: applications whose pid is in candidate_pids
    A stage whose only match is a skipped application stops the search and
    reports it in skipped_targets: plasmashell must never be walked, and
    falling through to some other application would answer the wrong question.
    """
    target_pid = _int(request.get("target_pid"), 0)
    classes = _norm_names(request.get("target_resource_class")) | _norm_names(request.get("target_resource_name"))
    title = (request.get("target_app_name") or "").strip().lower()
    candidate_pids = request.get("candidate_pids")
    has_target = bool(target_pid > 0 or classes or title)

    def is_skipped(app):
        return _blocked(app[1], app[2], skipped, shell_pids)

    def stage(predicate, label):
        hits = [a for a in apps if predicate(a)]
        if not hits:
            return None
        safe = [a for a in hits if not is_skipped(a)]
        blocked = sorted({_label(a[1], a[2]) for a in hits if is_skipped(a)})
        if safe:
            return safe, label, blocked
        return [], label, blocked

    if target_pid > 0:
        found = stage(lambda a: a[2] == target_pid, "pid")
        if found:
            return found
    if classes:
        found = stage(lambda a: bool(a[1]) and bool(_norm_names(a[1]) & classes), "resource")
        if found:
            return found
    if title:
        found = stage(
            lambda a: bool(a[1]) and (title in a[1].lower() or a[1].lower() in title),
            "title",
        )
        if found:
            return found

    blocked = []
    selected = []
    for app in apps:
        if candidate_pids is not None and app[2] not in candidate_pids:
            continue
        if is_skipped(app):
            blocked.append(_label(app[1], app[2]))
            continue
        selected.append(app)
    label = "fallback" if has_target or candidate_pids is not None else "all"
    return selected, label, sorted(set(blocked))


def _frame_offset(frame, app_pid, windows, Atspi):
    """((dx, dy), ambiguous, origin): the SCREEN-extents shift for this frame,
    whether it could not be tied to one window, and the client origin.

    origin is (x, y) when the frame matched exactly one KWin window and its
    WINDOW extents are readable: elements are then placed at
    origin + get_extents(WINDOW).  It is None otherwise, and the caller falls
    back to SCREEN extents plus (dx, dy).

    A Wayland client does not know where its window sits on screen, so
    toolkits guess.  Observed on KDE Plasma 6 (see the Phase 3 report):
      * GTK3 and Electron frames often report their origin as (0, 0), i.e.
        window-relative;
      * Qt frames can report a global origin that is off by a fixed amount
        (a panel strut), with the right width, while their descendants are
        window-relative;
      * some Electron windows are exactly right.
    KWin's window rectangle is the reference, but only a UNIQUE match may move
    a frame: the process has one window, or exactly one of its windows matches
    the frame by title (or, failing that, by width).  For the SCREEN fallback,
    shift the frame when
      - it sits at (0, 0) and the KWin window does not, or
      - it has the same width as the matched window but a different origin.
    With several candidate windows and no unique match nothing is shifted and
    the caller reports the ambiguity.
    """
    if not windows:
        return (0.0, 0.0), False, None
    try:
        box = frame.get_extents(Atspi.CoordType.SCREEN)
        fx, fy, fw = float(box.x), float(box.y), float(box.width)
    except Exception:
        return (0.0, 0.0), False, None
    try:
        frame_name = (frame.get_name() or "").strip().lower()
    except Exception:
        frame_name = ""
    mine = [w for w in windows if _int(w.get("pid"), 0) == app_pid and _rect(w) is not None]
    if not mine:
        return (0.0, 0.0), False, None

    def title_matches(w):
        wt = str(w.get("title") or "").strip().lower()
        return bool(frame_name and wt and (wt == frame_name or wt.startswith(frame_name) or frame_name.startswith(wt)))

    candidates = [w for w in mine if title_matches(w)] or mine
    if len(candidates) > 1:
        same_width = [w for w in candidates if abs(_rect(w)[2] - fw) <= 2.0]
        if len(same_width) == 1:
            candidates = same_width
    if len(candidates) != 1:
        return (0.0, 0.0), True, None
    win = candidates[0]
    wx, wy, ww, wh = _rect(win)

    origin = _client_origin(frame, win, fx, fy, wx, wy, wh, Atspi)

    at_origin = abs(fx) <= 1.0 and abs(fy) <= 1.0
    moved = abs(wx - fx) > 1.0 or abs(wy - fy) > 1.0
    if at_origin and moved:
        return (wx, wy), False, origin
    if moved and abs(ww - fw) <= 2.0:
        return (wx - fx, wy - fy), False, origin
    return (0.0, 0.0), False, origin


def _client_origin(frame, win, fx, fy, wx, wy, wh, Atspi):
    """(client_x, client_y, client_w, client_h, frame_screen_x, frame_screen_y)
    for the window's client area, or None when the frame's WINDOW extents are
    unavailable.  The last two are the frame's own SCREEN origin, which
    _window_relative needs to undo one Qt reading."""
    try:
        wbox = frame.get_extents(Atspi.CoordType.WINDOW)
        frame_w = float(wbox.width)
        frame_h = float(wbox.height)
    except Exception:
        return None
    if frame_w <= 0 or frame_h <= 0:
        return None
    try:
        return (float(win["client_x"]), float(win["client_y"]), frame_w, frame_h, fx, fy)
    except (KeyError, TypeError, ValueError):
        pass
    # No clientGeometry from KWin: the client area is the bottom of the frame
    # rectangle, so the decoration height is KWin height - AT-SPI frame height.
    return (wx, wy + max(0.0, wh - frame_h), frame_w, frame_h, fx, fy)


def _window_relative(accessible, origin, Atspi):
    """An element's (bbox, x, y) relative to the client area, or None.

    Toolkits disagree on which coordinate type is window-relative, and Qt 6
    on Wayland disagrees with itself within one window (observed in System
    Settings: QML items report SCREEN extents relative to the window and
    WINDOW extents shifted by the frame's SCREEN origin, while other items
    report SCREEN in global terms and WINDOW correctly).  Try WINDOW, then
    SCREEN as-is, then SCREEN minus the frame's SCREEN origin, and take the
    first reading whose top-left falls inside the client area."""
    _ox, _oy, cw, ch, fsx, fsy = origin
    readings = []
    try:
        b = accessible.get_extents(Atspi.CoordType.WINDOW)
        readings.append((b, float(b.x), float(b.y)))
    except Exception:
        pass
    try:
        b = accessible.get_extents(Atspi.CoordType.SCREEN)
        readings.append((b, float(b.x), float(b.y)))
        readings.append((b, float(b.x) - fsx, float(b.y) - fsy))
    except Exception:
        pass
    for b, rx, ry in readings:
        if -2.0 <= rx <= cw + 2.0 and -2.0 <= ry <= ch + 2.0:
            return b, rx, ry
    return None


def _query_tree(Atspi, request):
    """Walk the selected applications and return the response payload."""
    roles = request.get("roles") or DEFAULT_ROLES
    max_depth = max(0, min(HARD_MAX_DEPTH, _int(request.get("max_depth"), DEFAULT_MAX_DEPTH)))
    max_children = max(1, min(HARD_MAX_CHILDREN, _int(request.get("max_children"), DEFAULT_MAX_CHILDREN)))
    max_nodes = max(1, min(HARD_MAX_NODES, _int(request.get("max_nodes"), DEFAULT_MAX_NODES)))
    max_elements = max(1, min(HARD_MAX_ELEMENTS, _int(request.get("max_elements"), DEFAULT_MAX_ELEMENTS)))
    deadline = time.monotonic() + TREE_TIME_BUDGET_S
    clip = _rect(request.get("clip_rect") or {})
    windows = request.get("windows") or []
    candidate = request.get("candidate_pids")
    if candidate is not None:
        request = dict(request)
        request["candidate_pids"] = {_int(p, 0) for p in candidate}

    role_set = set(roles)
    skipped = _skipped_apps()
    shell_pids = _shell_pids()

    apps = []
    for app in _iter_apps(Atspi):
        name, pid = _app_identity(app)
        apps.append((app, name, pid))

    selected, matched_by, skipped_targets = _select_apps(apps, request, skipped, shell_pids)

    elements = []
    state = {"nodes": 0, "lookups": 0, "dropped": 0, "truncated": False}
    ambiguous_pids = set()

    def budget_left():
        # Child lookups are AT-SPI round trips too, so they spend the same
        # budget as visited nodes; the clock bounds a slow application.
        if (
            state["nodes"] >= max_nodes
            or state["lookups"] >= max_nodes
            or len(elements) >= max_elements
            or time.monotonic() >= deadline
        ):
            state["truncated"] = True
            return False
        return True

    def recurse_elements(accessible, depth, offset, origin, app_pid):
        if not accessible or depth > max_depth or not budget_left():
            return
        state["nodes"] += 1
        try:
            state_set = accessible.get_state_set()
            if state_set and state_set.contains(Atspi.StateType.SHOWING):
                role = accessible.get_role_name()
                name = accessible.get_name()

                if role in role_set:
                    try:
                        bbox = None
                        if origin is not None:
                            rel = _window_relative(accessible, origin, Atspi)
                            if rel is not None:
                                bbox, rx, ry = rel
                                x = rx + origin[0]
                                y = ry + origin[1]
                        if bbox is None:
                            bbox = accessible.get_extents(Atspi.CoordType.SCREEN)
                            x = bbox.x + offset[0]
                            y = bbox.y + offset[1]
                        w, h = bbox.width, bbox.height
                        if w <= 0 or h <= 0:
                            pass
                        elif clip is not None and not _intersects((x, y, w, h), clip):
                            state["dropped"] += 1
                        else:
                            elements.append({
                                "role": role,
                                "name": name if name else "",
                                "x": x,
                                "y": y,
                                "width": w,
                                "height": h,
                                "pid": app_pid,
                            })
                    except Exception:
                        pass
        except Exception:
            pass

        # Nothing below the depth limit is ever used, so do not ask for it.
        if depth >= max_depth or not budget_left():
            return
        try:
            count = accessible.get_child_count()
            for i in range(min(count, max_children)):
                if not budget_left():
                    return
                state["lookups"] += 1
                child = accessible.get_child_at_index(i)
                recurse_elements(child, depth + 1, offset, origin, app_pid)
        except Exception:
            pass

    for app, _name, app_pid in selected:
        if not budget_left():
            break
        state["nodes"] += 1
        try:
            frame_count = min(app.get_child_count(), max_children)
        except Exception:
            continue
        for i in range(frame_count):
            if not budget_left():
                break
            state["lookups"] += 1
            try:
                frame = app.get_child_at_index(i)
            except Exception:
                continue
            if not frame:
                continue
            offset, ambiguous, origin = _frame_offset(frame, app_pid, windows, Atspi)
            if ambiguous:
                ambiguous_pids.add(app_pid)
            recurse_elements(frame, 1, offset, origin, app_pid)

    response = {
        "elements": elements,
        "matched_by": matched_by,
        "skipped_targets": skipped_targets,
        "dropped_outside_clip": state["dropped"],
        "truncated": state["truncated"],
    }
    warnings = []
    if not selected and not skipped_targets:
        warnings.append("no accessible application matched the target")
    if state["truncated"]:
        warnings.append("accessibility tree truncated at the node/element/time budget")
    if ambiguous_pids:
        warnings.append(
            "could not tie an accessible frame to one window for pid %s; "
            "its element positions were not shifted and may be window-relative"
            % ", ".join(str(p) for p in sorted(ambiguous_pids))
        )
    if warnings:
        response["warning"] = "; ".join(warnings)
    return response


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
            payload = _query_tree(Atspi, request)
            payload["status"] = "ok"
            _emit(payload)
    except Exception as e:
        _emit({"status": "error", "message": "%s: %s" % (type(e).__name__, e)})


if __name__ == "__main__":
    main()
