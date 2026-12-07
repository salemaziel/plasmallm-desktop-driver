# SPDX-FileCopyrightText: 2026 Joshua Roman
# SPDX-License-Identifier: GPL-2.0-or-later

import base64
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import tempfile
import threading
import types
import unittest
from unittest import mock

from PIL import Image

from plasmallm_driver_helpers import (
    CooldownTracker,
    normalize_region_param,
    parse_capture_options,
    caller_has_program_file,
    parse_interpreter_script,
    resolve_safe_save_path,
)


def load(name, filename):
    path = pathlib.Path(__file__).resolve().parent.parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


driver = load("plasmallm_desktop_driver", "plasmallm-desktop-driver.py")
Service = driver.PlasmallmDriverService
a11y = load("plasmallm_a11y_helper", "plasmallm-a11y-helper.py")
cli = load("plasmallm_cli", "plasmallm-cli.py")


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

    def test_inline_or_unknown_program_cannot_be_remembered(self):
        for args in (
            ["-c", "print(1)"],
            ["-m", "pkg.mod"],
            ["-ucprint(1)", "argument"],
            ["-Im", "pkg.mod"],
            ["-"],
            [],
        ):
            with self.subTest(args=args):
                exe = "/usr/bin/python3"
                script = parse_interpreter_script(exe, ["python3", *args], "/work")
                self.assertFalse(caller_has_program_file(exe, script))
        self.assertFalse(caller_has_program_file("/usr/bin/bash", ""))
        self.assertFalse(caller_has_program_file("", "/work/client.py"))
        self.assertTrue(caller_has_program_file("/usr/bin/python3", "/work/client.py"))
        self.assertTrue(caller_has_program_file("/usr/bin/plasmashell", ""))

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


class CaptureOptionsTests(unittest.TestCase):
    def test_defaults_reproduce_existing_behavior(self):
        opts = parse_capture_options({})
        self.assertEqual((opts.scale, opts.native_dpi, opts.fmt), (0.5, False, "jpeg"))
        self.assertIsNone(opts.crop)
        self.assertEqual(opts.settle_ms, 0)
        self.assertEqual(opts.quality_or(85), 85)
        self.assertEqual(opts.quality_or(95), 95)
        self.assertFalse(opts.scale_given)

    def test_per_command_settle_defaults(self):
        for default in (500, 150, 0):
            self.assertEqual(parse_capture_options({}, default_settle_ms=default).settle_ms, default)
        self.assertEqual(parse_capture_options({"settle_ms": 0}, default_settle_ms=500).settle_ms, 0)
        self.assertIsNone(parse_capture_options(None).crop)

    def test_clamping(self):
        opts = parse_capture_options(
            {"scale": 9, "quality": 1000, "settle_ms": 99999, "format": "JPG"}
        )
        self.assertEqual((opts.scale, opts.quality, opts.settle_ms, opts.fmt), (1.0, 100, 10000, "jpeg"))
        low = parse_capture_options({"scale": 0.01, "quality": -5, "settle_ms": -1})
        self.assertEqual((low.scale, low.quality, low.settle_ms), (0.25, 1, 0))
        self.assertTrue(low.scale_given)

    def test_png_native_dpi_and_badges(self):
        opts = parse_capture_options({"format": "png", "native_dpi": "true", "draw_badges": False})
        self.assertEqual(opts.fmt, "png")
        self.assertTrue(opts.native_dpi)
        self.assertFalse(opts.draw_badges)

    def test_rejects_bad_values(self):
        for bad in ({"format": "gif"}, {"scale": "big"}, {"quality": float("nan")}, {"crop": 5}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_capture_options(bad)

    def test_region_alias_is_accepted(self):
        opts = parse_capture_options({"region": {"nx": 0, "ny": 0, "nw": 500, "nh": 500}})
        self.assertEqual(opts.crop, {"nx": 0.0, "ny": 0.0, "nw": 500.0, "nh": 500.0})


class NormalizeRegionTests(unittest.TestCase):
    def test_both_shapes_give_same_box(self):
        a = normalize_region_param({"nx": 100, "ny": 200, "nw": 300, "nh": 400})
        b = normalize_region_param({"left_nx": 100, "top_ny": 200, "right_nx": 400, "bottom_ny": 600})
        self.assertEqual(a, b)
        self.assertEqual(a, {"nx": 100.0, "ny": 200.0, "nw": 300.0, "nh": 400.0})

    def test_clamps_to_bounds(self):
        box = normalize_region_param({"nx": -50, "ny": 900, "nw": 5000, "nh": 500})
        self.assertEqual(box, {"nx": 0.0, "ny": 900.0, "nw": 1000.0, "nh": 100.0})

    def test_none_and_invalid(self):
        self.assertIsNone(normalize_region_param(None))
        for bad in (
            {"nx": 1, "ny": 1},
            {"nx": 1000, "ny": 0, "nw": 10, "nh": 10},
            {"left_nx": 500, "top_ny": 0, "right_nx": 400, "bottom_ny": 100},
            {"nx": "a", "ny": 0, "nw": 1, "nh": 1},
            {"nx": float("inf"), "ny": 0, "nw": 1, "nh": 1},
            "full",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_region_param(bad)


class SafeSavePathTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_extension_follows_format(self):
        path = os.path.join(self.dir.name, "shot.jpg")
        self.assertEqual(resolve_safe_save_path(path, "png"), os.path.join(self.dir.name, "shot.png"))
        self.assertEqual(resolve_safe_save_path(path, "jpeg"), path)
        other = os.path.join(self.dir.name, "shot.bin")
        self.assertEqual(resolve_safe_save_path(other, "png"), other)

    def test_bare_filename_resolves_against_cwd(self):
        self.assertEqual(
            resolve_safe_save_path("a.jpg", "jpeg", cwd=self.dir.name),
            os.path.join(self.dir.name, "a.jpg"),
        )

    def test_rejects_outside_roots_and_existing_non_images(self):
        for outside in ("/etc/plasmallm-test.jpg", "/proc/self/x.jpg"):
            with self.subTest(path=outside), self.assertRaises(ValueError):
                resolve_safe_save_path(outside, "jpeg")
        victim = os.path.join(self.dir.name, ".bashrc")
        with open(victim, "w") as handle:
            handle.write("alias x=y\n")
        with self.assertRaises(ValueError):
            resolve_safe_save_path(victim, "jpeg")
        with self.assertRaises(ValueError):
            resolve_safe_save_path(self.dir.name, "jpeg")

    def test_overwrites_existing_image_and_rejects_symlink_escape(self):
        existing = os.path.join(self.dir.name, "old.png")
        Image.new("RGB", (2, 2)).save(existing, format="PNG")
        self.assertEqual(resolve_safe_save_path(existing, "png"), existing)
        link = os.path.join(self.dir.name, "link.jpg")
        os.symlink("/etc/hostname", link)
        with self.assertRaises(ValueError):
            resolve_safe_save_path(link, "jpeg")


class FakeSelf:
    """Stand-in for the daemon: only the pieces the pure image helpers touch."""

    def __init__(self, scale_factor=1.0, width=1000, height=500):
        self.portal = types.SimpleNamespace(scale_factor=scale_factor, width=width, height=height)
        self.operating_context_uuid = None
        self.geom = None

    def _get_operating_context_geometry(self):
        return self.geom

    _total_scale = Service._total_scale
    _resize_for_opts = Service._resize_for_opts
    _map_context_crop = Service._map_context_crop
    _validate_capture_crop = Service._validate_capture_crop
    _crop_to_context_fraction = Service._crop_to_context_fraction
    _capture_meta = Service._capture_meta
    _save_pil_to_file = Service._save_pil_to_file
    _pil_to_b64 = Service._pil_to_b64
    _encode_confirmation_pair = Service._encode_confirmation_pair


class ImageHelperTests(unittest.TestCase):
    def test_default_scale_matches_old_dimensions(self):
        fake = FakeSelf(scale_factor=2.0)
        img = Image.new("RGB", (2000, 1000))
        self.assertEqual(fake._resize_for_opts(img, parse_capture_options({})).size, (500, 250))
        # scale 1.0 gives logical pixels; native_dpi 1.0 gives the raw frame and skips the resize
        self.assertEqual(fake._resize_for_opts(img, parse_capture_options({"scale": 1.0})).size, (1000, 500))
        raw = fake._resize_for_opts(img, parse_capture_options({"scale": 1.0, "native_dpi": True}))
        self.assertIs(raw, img)

    def test_crop_rect_and_bounds_metadata(self):
        fake = FakeSelf()
        opts = parse_capture_options({"crop": {"nx": 500, "ny": 0, "nw": 500, "nh": 1000}})
        rect, bounds = fake._map_context_crop(opts.crop)
        self.assertEqual(rect, (500, 0, 500, 500))
        self.assertEqual(fake._capture_meta(opts, bounds=bounds)["crop_bounds"], opts.crop)
        self.assertEqual(fake._capture_meta(parse_capture_options({})), {"image_format": "jpeg"})
        self.assertEqual(fake._capture_meta(opts, produced=False), {})
        img = Image.new("RGB", (400, 200))
        cropped, got = fake._crop_to_context_fraction(img, opts.crop)
        self.assertEqual(cropped.size, (200, 200))
        self.assertEqual(got, opts.crop)

    def test_crop_on_partly_offscreen_context(self):
        fake = FakeSelf()  # 1000 x 500 screen
        fake.geom = {"x": -200.0, "y": 0.0, "width": 1000.0, "height": 500.0}
        opts = parse_capture_options({"crop": {"nx": 0, "ny": 0, "nw": 500, "nh": 1000}})
        rect, bounds = fake._map_context_crop(opts.crop)
        # Left half of the 1000 px context is x -200..300; 0..300 is on screen.
        self.assertEqual(rect, (0.0, 0.0, 300.0, 500.0))
        self.assertEqual(bounds, {"nx": 200.0, "ny": 0.0, "nw": 300.0, "nh": 1000.0})
        self.assertIsNone(fake._validate_capture_crop(opts))
        off = parse_capture_options({"crop": {"nx": 0, "ny": 0, "nw": 100, "nh": 1000}})
        with self.assertRaises(ValueError):
            fake._map_context_crop(off.crop)
        self.assertIn("outside", fake._validate_capture_crop(off))

    def test_encoding_formats_and_saved_path(self):
        fake = FakeSelf()
        img = Image.new("RGB", (8, 8), (10, 20, 30))
        png = base64.b64decode(fake._pil_to_b64(img, "png"))
        jpg = base64.b64decode(fake._pil_to_b64(img))
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertTrue(jpg.startswith(b"\xff\xd8"))
        with tempfile.TemporaryDirectory() as tmp:
            opts = parse_capture_options({"format": "png"})
            out = fake._encode_confirmation_pair(img, None, [os.path.join(tmp, "a.jpg")], opts)
            self.assertEqual(out, [os.path.join(tmp, "a.png")])
            with open(out[0], "rb") as handle:
                self.assertTrue(handle.read(4) == b"\x89PNG")
            self.assertIsNone(fake._save_pil_to_file(img, "/etc/nope.jpg"))
            default = fake._encode_confirmation_pair(img, None, [os.path.join(tmp, "b.jpg")])
            self.assertEqual(default, [os.path.join(tmp, "b.jpg")])

class FakeStateSet:
    def __init__(self, showing=True):
        self.showing = showing

    def contains(self, state):
        return state == "SHOWING" and self.showing


class FakeAccessible:
    def __init__(self, name="", role="frame", pid=0, rect=(0, 0, 10, 10), children=(),
                 showing=True, pid_raises=False, walkable=True, window_rect=None):
        self.name, self.role, self.pid, self.rect = name, role, pid, rect
        self.children = list(children)
        self.showing, self.pid_raises, self.walkable = showing, pid_raises, walkable
        self.window_rect = window_rect  # None: WINDOW extents unavailable
        self.visited = 0

    def get_name(self):
        return self.name

    def get_process_id(self):
        if self.pid_raises:
            raise RuntimeError("no pid")
        return self.pid

    def get_role_name(self):
        return self.role

    def get_state_set(self):
        self.visited += 1
        return FakeStateSet(self.showing)

    def get_extents(self, coord):
        if coord == "WINDOW":
            if self.window_rect is None:
                raise RuntimeError("no WINDOW extents")
            x, y, w, h = self.window_rect
            return types.SimpleNamespace(x=x, y=y, width=w, height=h)
        x, y, w, h = self.rect
        return types.SimpleNamespace(x=x, y=y, width=w, height=h)

    def get_child_count(self):
        if not self.walkable:
            raise AssertionError("walked into a skipped application")
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]


def fake_atspi(*apps):
    desktop = FakeAccessible("main", role="desktop", children=apps)
    return types.SimpleNamespace(
        StateType=types.SimpleNamespace(SHOWING="SHOWING", FOCUSED="FOCUSED"),
        CoordType=types.SimpleNamespace(SCREEN="SCREEN", WINDOW="WINDOW"),
        get_desktop_count=lambda: 1,
        get_desktop=lambda i: desktop,
    )


def button(name, rect):
    return FakeAccessible(name, role="push button", rect=rect)


def app_with(name, pid, *buttons, **kw):
    frame = FakeAccessible((name or "") + " window", children=buttons)
    return FakeAccessible(name, role="application", pid=pid, children=[frame], **kw)


class A11yHelperTreeTests(unittest.TestCase):
    def names(self, result):
        return sorted(e["name"] for e in result["elements"])

    def test_pid_beats_resource_class_and_title(self):
        a = app_with("Other", 11, button("a", (0, 0, 5, 5)))
        b = app_with("Kate", 22, button("b", (0, 0, 5, 5)))
        res = a11y._query_tree(fake_atspi(a, b), {
            "target_pid": 11, "target_resource_class": "kate", "target_app_name": "Kate"})
        self.assertEqual(res["matched_by"], "pid")
        self.assertEqual(self.names(res), ["a"])
        self.assertEqual(res["elements"][0]["pid"], 11)

    def test_resource_class_then_title_when_pid_unknown(self):
        kate = app_with("Kate", 22, button("k", (0, 0, 5, 5)))
        other = app_with("Dolphin", 33, button("d", (0, 0, 5, 5)))
        res = a11y._query_tree(fake_atspi(kate, other), {
            "target_pid": -1, "target_resource_class": "org.kde.dolphin.desktop",
            "target_resource_name": "dolphin"})
        self.assertEqual((res["matched_by"], self.names(res)), ("resource", ["d"]))
        res = a11y._query_tree(fake_atspi(kate, other), {"target_app_name": "Kate - notes.txt"})
        self.assertEqual((res["matched_by"], self.names(res)), ("title", ["k"]))

    def test_empty_and_none_app_names_never_match_and_never_crash(self):
        none_named = app_with(None, 0, button("n", (0, 0, 5, 5)), pid_raises=True)
        empty = app_with("", 44, button("e", (0, 0, 5, 5)))
        res = a11y._query_tree(fake_atspi(none_named, empty), {
            "target_pid": 99, "target_resource_class": "kate", "target_app_name": "Kate"})
        # nothing matched by identity, so only the bounded fallback applies
        self.assertEqual(res["matched_by"], "fallback")
        res = a11y._query_tree(fake_atspi(none_named, empty), {
            "target_pid": 99, "target_app_name": "Kate", "candidate_pids": [123]})
        self.assertEqual(res["elements"], [])
        self.assertIn("warning", res)

    def test_skipped_app_is_reported_and_never_walked(self):
        shell = app_with("plasmashell", 7, button("panel", (0, 0, 5, 5)), walkable=False)
        other = app_with("Kate", 22, button("k", (0, 0, 5, 5)))
        res = a11y._query_tree(fake_atspi(shell, other), {"target_pid": 7, "target_app_name": "Kate"})
        self.assertEqual(res["elements"], [])
        self.assertEqual(res["skipped_targets"], ["plasmashell"])
        # an unfocused global walk skips it too, without walking
        res = a11y._query_tree(fake_atspi(shell, other), {})
        self.assertEqual(self.names(res), ["k"])

    def test_shell_process_is_skipped_even_with_a_blank_name(self):
        shell = app_with("", 4242, button("panel", (0, 0, 5, 5)), walkable=False)
        other = app_with("Kate", 22, button("k", (0, 0, 5, 5)))
        real = a11y._shell_pids
        a11y._shell_pids = lambda: {4242}
        try:
            res = a11y._query_tree(fake_atspi(shell, other), {})
            self.assertEqual(self.names(res), ["k"])
            res = a11y._query_tree(fake_atspi(shell, other), {"target_pid": 4242})
            self.assertEqual(res["elements"], [])
            self.assertEqual(res["skipped_targets"], ["pid 4242"])
            # focus mode never walks it either
            self.assertTrue(a11y._is_skipped(shell, a11y._skipped_apps(), {4242}))
        finally:
            a11y._shell_pids = real

    def test_ambiguous_frame_is_not_shifted_and_is_reported(self):
        gtk = app_with("GTK", 5, button("r", (10, 20, 30, 30)))
        gtk.children[0].rect = (0, 0, 500, 500)
        res = a11y._query_tree(fake_atspi(gtk), {"windows": [
            {"pid": 5, "title": "A", "x": 100, "y": 200, "width": 500, "height": 500},
            {"pid": 5, "title": "B", "x": 900, "y": 300, "width": 500, "height": 500}]})
        self.assertEqual((res["elements"][0]["x"], res["elements"][0]["y"]), (10, 20))
        self.assertIn("pid 5", res["warning"])

    def test_requested_limits_are_clamped_and_depth_limit_stops_lookups(self):
        deep = button("deep", (0, 0, 5, 5))
        mid = FakeAccessible("mid", children=[deep])
        frame = FakeAccessible("f", children=[mid])
        app = FakeAccessible("A", role="application", pid=1, children=[frame])
        res = a11y._query_tree(fake_atspi(app), {"max_depth": 2, "max_nodes": 10 ** 9, "max_elements": 10 ** 9})
        self.assertEqual(res["elements"], [])
        self.assertEqual(deep.visited, 0)
        res = a11y._query_tree(fake_atspi(app), {"max_depth": 10 ** 6})
        self.assertEqual(self.names(res), ["deep"])

    def test_candidate_pids_and_clip_rect_bound_the_fallback(self):
        inside = app_with("A", 1, button("in", (10, 10, 20, 20)), button("out", (900, 900, 20, 20)),
                          button("flat", (10, 10, 0, 0)))
        elsewhere = app_with("B", 2, button("b", (10, 10, 20, 20)))
        res = a11y._query_tree(fake_atspi(inside, elsewhere), {
            "candidate_pids": [1], "clip_rect": {"x": 0, "y": 0, "width": 100, "height": 100}})
        self.assertEqual((res["matched_by"], self.names(res)), ("fallback", ["in"]))
        self.assertEqual(res["dropped_outside_clip"], 1)
        self.assertEqual(elsewhere.children[0].visited, 0)

    def test_budgets_cap_nodes_and_elements(self):
        many = [button("b%d" % i, (0, 0, 5, 5)) for i in range(20)]
        res = a11y._query_tree(fake_atspi(app_with("A", 1, *many)), {"max_elements": 5})
        self.assertEqual(len(res["elements"]), 5)
        self.assertTrue(res["truncated"])
        res = a11y._query_tree(fake_atspi(app_with("A", 1, *many)), {"max_nodes": 4})
        self.assertLessEqual(len(res["elements"]), 3)
        self.assertTrue(res["truncated"])

    def test_window_relative_frames_are_offset_by_kwin_origin(self):
        rel = app_with("GTK", 5, button("r", (10, 20, 30, 30)))
        glob = app_with("Qt", 6, button("g", (110, 220, 30, 30)))
        glob.children[0].rect = (100, 200, 500, 500)
        rel.children[0].rect = (0, 0, 500, 500)
        res = a11y._query_tree(fake_atspi(rel, glob), {"windows": [
            {"pid": 5, "title": "GTK window", "x": 100, "y": 200, "width": 500, "height": 500},
            {"pid": 6, "title": "Qt window", "x": 100, "y": 200, "width": 500, "height": 500}]})
        by_name = {e["name"]: (e["x"], e["y"]) for e in res["elements"]}
        self.assertEqual(by_name, {"r": (110, 220), "g": (110, 220)})

    def test_qt6_window_relative_children_use_window_extents_and_client_origin(self):
        # Observed live: frame SCREEN (0,1080), child SCREEN window-relative.
        child = button("Keyboard", (0, 149, 249, 34))
        child.window_rect = (0, 149, 249, 34)
        qt = app_with("Qt", 6, child)
        qt.children[0].rect = (0, 1080, 1920, 1019)
        qt.children[0].window_rect = (0, 0, 1920, 1019)
        qt.children[0].name = "Quick Settings"
        win = {"pid": 6, "title": "Quick Settings - System Settings", "x": 0, "y": 1112,
               "width": 1920, "height": 1048, "client_x": 0, "client_y": 1141}
        clip = {"x": 0, "y": 1112, "width": 1920, "height": 1048}
        res = a11y._query_tree(fake_atspi(qt), {"windows": [win], "clip_rect": clip})
        self.assertEqual(self.names(res), ["Keyboard"])
        self.assertEqual((res["elements"][0]["x"], res["elements"][0]["y"]), (0, 1141 + 149))
        self.assertEqual(res["dropped_outside_clip"], 0)
        # Without clientGeometry the origin is derived: frame y + (frame h - WINDOW h).
        no_client = {k: v for k, v in win.items() if not k.startswith("client_")}
        res = a11y._query_tree(fake_atspi(qt), {"windows": [no_client], "clip_rect": clip})
        self.assertEqual(res["elements"][0]["y"], 1141 + 149)

    def test_window_extents_failure_uses_screen_relative_to_frame(self):
        # WINDOW raises and SCREEN is global (frame origin 0,1080): the element
        # sits at the frame's top-left, so it lands at the client origin.
        child = button("g", (0, 1080, 40, 20))  # no window_rect: WINDOW raises
        qt = app_with("Qt", 6, child)
        qt.children[0].rect = (0, 1080, 1920, 1000)
        qt.children[0].window_rect = (0, 0, 1920, 1000)
        win = {"pid": 6, "title": "Qt window", "x": 0, "y": 1112, "width": 1920, "height": 1048,
               "client_x": 0, "client_y": 1141}
        res = a11y._query_tree(fake_atspi(qt), {"windows": [win]})
        self.assertEqual(res["elements"][0]["y"], 1141)

    def test_qt_mixed_readings_in_one_window(self):
        # Observed live in System Settings: a QML item whose SCREEN extents are
        # window-relative and whose WINDOW extents are shifted by the frame's
        # SCREEN origin, next to an item with correct WINDOW extents.
        qml = button("Quick Settings", (271, 42, 1649, 929))
        qml.window_rect = (271, -1038, 1649, 929)
        widget = button("Apply", (1830, 2057, 80, 30))
        widget.window_rect = (1830, 977, 80, 30)
        qt = app_with("Qt", 6, qml, widget)
        qt.children[0].rect = (0, 1080, 1920, 1019)
        qt.children[0].window_rect = (0, 0, 1920, 1019)
        win = {"pid": 6, "title": "Qt window", "x": 0, "y": 1112, "width": 1920, "height": 1048,
               "client_x": 0, "client_y": 1141}
        clip = {"x": 0, "y": 1112, "width": 1920, "height": 1048}
        res = a11y._query_tree(fake_atspi(qt), {"windows": [win], "clip_rect": clip})
        got = {e["name"]: (e["x"], e["y"]) for e in res["elements"]}
        self.assertEqual(got, {"Quick Settings": (271, 1141 + 42), "Apply": (1830, 1141 + 977)})

    def test_shifted_qt_frame_is_snapped_to_kwin_but_ambiguous_one_is_not(self):
        qt = app_with("Qt", 6, button("g", (0, 1080, 40, 20)))
        qt.children[0].rect = (0, 1080, 1920, 1000)
        win = {"pid": 6, "title": "Qt window", "x": 0, "y": 1112, "width": 1920, "height": 1048}
        res = a11y._query_tree(fake_atspi(qt), {"windows": [win]})
        self.assertEqual(res["elements"][0]["y"], 1112)
        twin = dict(win, title="Other", y=500)
        res = a11y._query_tree(fake_atspi(qt), {"windows": [dict(win, title="x"), twin]})
        self.assertEqual(res["elements"][0]["y"], 1080)


class ContextTests(unittest.TestCase):
    def make(self, ctx="window"):
        fake = types.SimpleNamespace()
        fake.context_lock = threading.RLock()
        fake.operating_context_type = ctx
        fake.operating_context_uuid = "real-1"
        fake.operating_context_geometry = {"x": 0, "y": 0, "width": 100, "height": 100}
        fake.operating_context_generation = 3
        fake.operating_context_fingerprint = None
        fake.operating_context_target = None
        fake.operating_context_region = None
        fake.window_uuid_map = {"real-1": "w1"}
        fake._cmd_context_changed = False
        for name in ("_apply_snapshot", "_region_fingerprint", "_geometry_key", "_pointer_guard",
                     "_context_response_fields", "_context_active", "_reset_context_state"):
            setattr(fake, name, types.MethodType(Service.__dict__[name].__func__
                                                 if isinstance(Service.__dict__[name], staticmethod)
                                                 else Service.__dict__[name], fake))
        fake._geometry_key = Service._geometry_key
        return fake

    @staticmethod
    def win(uuid, x=0, y=0, w=100, h=100, kind="normal", active=False):
        return {"uuid": uuid, "windowType": kind, "active": active, "minimized": False,
                "on_current_desktop": True, "pid": 1, "resource_class": "c", "resource_name": "n",
                "title": "t", "geometry": {"x": x, "y": y, "width": w, "height": h}}

    def test_window_lost_only_after_successful_query_and_is_sticky(self):
        fake = self.make()
        self.assertTrue(fake._apply_snapshot(([], [self.win("other")])))
        self.assertEqual(fake.operating_context_type, "lost")
        self.assertEqual(fake.operating_context_generation, 4)
        # the window reappearing does not revive the context
        fake._apply_snapshot(([], [self.win("real-1")]))
        self.assertEqual(fake.operating_context_type, "lost")
        refused = fake._pointer_guard({})
        self.assertEqual(refused["error_code"], "context_lost")

    def test_window_move_bumps_generation(self):
        fake = self.make()
        self.assertFalse(fake._apply_snapshot(([], [self.win("real-1")])))
        self.assertTrue(fake._apply_snapshot(([], [self.win("real-1", x=50)])))
        self.assertEqual(fake.operating_context_geometry["x"], 50)
        self.assertEqual(fake.operating_context_generation, 4)

    def test_region_fingerprint_sees_popups_in_all_windows(self):
        fake = self.make("region")
        fake.operating_context_geometry = {"x": 0, "y": 0, "width": 100, "height": 100}
        base = [self.win("desk", kind="other", w=1000, h=1000)]
        fake._apply_snapshot(([], base))
        gen = fake.operating_context_generation
        fake._apply_snapshot(([], base))
        self.assertEqual(fake.operating_context_generation, gen)
        fake._apply_snapshot(([], base + [self.win("popup", kind="popup", w=40, h=40)]))
        self.assertEqual(fake.operating_context_generation, gen + 1)

    def test_expected_generation_mismatch_is_stale(self):
        fake = self.make()
        self.assertIsNone(fake._pointer_guard({"expected_generation": 3}))
        self.assertEqual(fake._pointer_guard({"expected_generation": 2})["error_code"], "stale_context")
        fake._cmd_context_changed = True
        self.assertEqual(fake._pointer_guard({"strict_context": True})["error_code"], "stale_context")
        self.assertIsNone(fake._pointer_guard({}))

    def test_reply_with_wrong_request_id_is_ignored(self):
        bus = types.SimpleNamespace(get_name_owner=lambda name: ":1.5")
        fake = types.SimpleNamespace(_kwin_pending=driver._KWinRequest(), session_bus=bus)
        pending = fake._kwin_pending
        Service.ReceiveWindowsInfo(fake, json.dumps({"req_id": "stale", "payload": [1]}), sender=":1.5")
        self.assertFalse(pending.event.is_set())
        Service.ReceiveWindowsInfo(fake, "not json", sender=":1.5")
        Service.ReceiveWindowsInfo(fake, json.dumps({"req_id": pending.req_id, "payload": [1]}), sender=":1.5")
        self.assertTrue(pending.event.is_set())
        self.assertEqual(pending.payload, [1])

    def test_reply_from_a_non_kwin_sender_is_ignored(self):
        bus = types.SimpleNamespace(get_name_owner=lambda name: ":1.5")
        fake = types.SimpleNamespace(_kwin_pending=driver._KWinRequest(), session_bus=bus)
        pending = fake._kwin_pending
        msg = json.dumps({"req_id": pending.req_id, "payload": [1]})
        Service.ReceiveWindowsInfo(fake, msg, sender=":1.99")
        Service.ReceiveWindowsInfo(fake, msg)
        self.assertFalse(pending.event.is_set())

    def test_uuid_pattern_rejects_script_breaking_values(self):
        ok = "{1b4e28ba-2fa1-11d2-883f-0016d3cca427}"
        self.assertTrue(driver.KWIN_UUID_RE.fullmatch(ok))
        self.assertTrue(driver.KWIN_UUID_RE.fullmatch(ok.strip("{}")))
        for bad in (ok + "\n", '"; evil(); "', "", ok[:-2]):
            self.assertFalse(driver.KWIN_UUID_RE.fullmatch(bad))

    def test_a11y_backoff_is_per_mode(self):
        driver._a11y_retry_after["focus"] = 0.0
        driver._a11y_retry_after["tree"] = 0.0
        driver._a11y_backoff("focus hung", ("focus",))
        data, reason = driver.run_a11y_helper("focus", {}, 1.0)
        self.assertIsNone(data)
        self.assertIn("suspended", reason)
        self.assertEqual(driver._a11y_retry_after["tree"], 0.0)
        driver._a11y_retry_after["focus"] = 0.0


class WhitelistTests(unittest.TestCase):
    def make_service(self):
        fake = types.SimpleNamespace()
        fake.session_lock = threading.RLock()
        fake.whitelist = {}
        fake._token_id = Service._token_id
        fake._token_hash = Service._token_hash
        fake._check_whitelist = types.MethodType(Service._check_whitelist, fake)
        fake._record_whitelist = types.MethodType(Service._record_whitelist, fake)
        return fake

    def test_whitelist_binds_to_token_sha256_and_exe_script(self):
        svc = self.make_service()
        secret = "super-secret-client-token"
        self.assertTrue(svc._record_whitelist(secret, "/usr/bin/python3", "/opt/cli.py", False, pid="101"))
        digest = hashlib.sha256(secret.encode()).hexdigest()
        self.assertIn(digest, svc.whitelist)
        self.assertNotIn(secret, svc.whitelist)
        self.assertTrue(svc._check_whitelist(secret, "/usr/bin/python3", "/opt/cli.py", False, pid="102"))

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertFalse(
                svc._check_whitelist(secret, "/usr/bin/python3", "/tmp/other.py", False, pid="103")
            )
        log = buf.getvalue()
        self.assertIn("[Daemon][Auth] WARNING", log)
        self.assertNotIn(secret, log)

    def test_deleted_executable_refused_whitelist(self):
        svc = self.make_service()
        secret = "deleted-exe-token"
        self.assertFalse(svc._record_whitelist(secret, "/usr/bin/python3", "/opt/cli.py", True, pid="201"))
        self.assertEqual(svc.whitelist, {})
        svc._record_whitelist(secret, "/usr/bin/python3", "/opt/cli.py", False, pid="202")
        self.assertFalse(svc._check_whitelist(secret, "/usr/bin/python3", "/opt/cli.py", True, pid="203"))


class FakeDbusIface:
    def __init__(self, start_reply=(True, "sess-1", "granted", "{}"), exec_replies=None, info=(False, "", 0, 0, "")):
        self.start_reply = start_reply
        self.exec_replies = list(exec_replies or ['{"status": "success"}'])
        self.info = info
        self.start_calls = []
        self.exec_calls = []
        self.stop_calls = 0
        self.info_calls = 0

    def StartSessionEx(self, client_token, force, timeout=90):
        self.start_calls.append((client_token, force, timeout))
        return self.start_reply

    def ExecuteCommand(self, token, payload_json, timeout=90):
        self.exec_calls.append((token, json.loads(payload_json), timeout))
        if len(self.exec_replies) > 1:
            return self.exec_replies.pop(0)
        return self.exec_replies[0]

    def GetSessionInfo(self):
        self.info_calls += 1
        return self.info

    def StopSession(self, timeout=10):
        self.stop_calls += 1
        return True


class CliHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": os.path.join(self.tmp.name, "cfg"),
                "XDG_RUNTIME_DIR": os.path.join(self.tmp.name, "run"),
                "PLASMALLM_CLIENT_TOKEN": "",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_false_result_is_failure(self):
        self.assertFalse(cli._command_succeeded({"status": "success", "result": False}))
        self.assertFalse(cli._command_succeeded({"status": "error", "result": True}))
        self.assertTrue(cli._command_succeeded({"status": "success", "result": True}))
        self.assertTrue(cli._command_succeeded({"status": "success"}))

    def test_token_created_with_0600_and_reused(self):
        tok1 = cli.load_or_create_client_token()
        path = cli.default_token_path()
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(cli.load_or_create_client_token(), tok1)
        self.assertEqual(cli.load_or_create_client_token("explicit-tok"), "explicit-tok")

    def test_scratch_dir_default_and_save_path_wiring(self):
        scratch = cli.resolve_scratch_dir()
        self.assertEqual(scratch, os.path.join(os.environ["XDG_RUNTIME_DIR"], "plasmallm-driver"))
        self.assertEqual(stat.S_IMODE(os.stat(scratch).st_mode), 0o700)
        wired_png = cli.inject_save_paths("get_desktop_state", {"format": "png"}, scratch, seq=1)
        self.assertTrue(wired_png["save_path"].startswith(scratch) and wired_png["save_path"].endswith(".png"))
        wired_click = cli.inject_save_paths("click", {"nx": 500, "ny": 500}, scratch, seq=2)
        self.assertEqual(len(wired_click["save_paths"]), 1)
        self.assertTrue(wired_click["save_paths"][0].endswith(".jpg"))
        inline = cli.inject_save_paths("get_desktop_state", {}, scratch, inline_base64=True)
        self.assertNotIn("save_path", inline)

    def test_busy_prevents_stop_session_and_exits_3(self):
        iface = FakeDbusIface(start_reply=(False, "", "busy", '{"owner_name": "PlasmaLLM", "owner_pid": 99}'))
        args = cli.build_parser().parse_args(["state"])
        out, err = io.StringIO(), io.StringIO()
        code = cli.run_cli_session(iface, args, out=out, err=err)
        self.assertEqual(code, 3)
        self.assertEqual(iface.stop_calls, 0)
        payload = json.loads(out.getvalue().strip())
        self.assertEqual(payload["error_code"], "busy")
        self.assertEqual(err.getvalue(), "")

    def test_session_lost_queries_info_and_exits_5(self):
        iface = FakeDbusIface(
            exec_replies=[json.dumps({"status": "error", "message": "Not authenticated or session inactive"})],
            info=(True, "OtherClient", 4321, 1000, "abc123def456"),
        )
        args = cli.build_parser().parse_args(["click", "500", "500"])
        out, err = io.StringIO(), io.StringIO()
        code = cli.run_cli_session(iface, args, out=out, err=err)
        self.assertEqual(code, 5)
        self.assertEqual(iface.info_calls, 1)
        self.assertEqual(iface.stop_calls, 0)
        payload = json.loads(out.getvalue().strip())
        self.assertIn("OtherClient", payload["message"])
        self.assertIn("4321", payload["message"])

    def test_batch_outputs_strict_jsonl_and_stops_session(self):
        iface = FakeDbusIface(
            exec_replies=[
                json.dumps({"status": "success", "image": "/tmp/a.jpg"}),
                json.dumps({"status": "success", "result": True}),
            ]
        )
        args = cli.build_parser().parse_args(["--batch", "-"])
        stdin = io.StringIO(
            '{"method": "get_desktop_state", "params": {"include_tree": false}}\n'
            "\n"
            "{not valid json\n"
            '{"method": "click", "params": {"nx": 100, "ny": 200}}\n'
        )
        out, err = io.StringIO(), io.StringIO()
        code = cli.run_cli_session(iface, args, out=out, err=err, stdin=stdin)
        self.assertEqual(code, 1)
        self.assertEqual(iface.stop_calls, 1)
        lines = [json.loads(line) for line in out.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["status"], "success")
        self.assertEqual(lines[1]["status"], "error")
        self.assertEqual(lines[2]["status"], "success")

    def test_stop_subcommand_and_keep_session_rejected(self):
        parser = cli.build_parser()
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as stop_ctx:
                parser.parse_args(["stop"])
            self.assertEqual(stop_ctx.exception.code, 2)
            with self.assertRaises(SystemExit) as keep_ctx:
                parser.parse_args(["--keep-session", "state"])
            self.assertEqual(keep_ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
