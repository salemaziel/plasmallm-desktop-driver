# SPDX-FileCopyrightText: 2026 Joshua Roman
# SPDX-License-Identifier: GPL-2.0-or-later

import base64
import importlib.util
import io
import os
import tempfile
import types
import unittest

from PIL import Image

from plasmallm_driver_helpers import (
    CooldownTracker,
    normalize_region_param,
    parse_capture_options,
    parse_interpreter_script,
    resolve_safe_save_path,
)

_spec = importlib.util.spec_from_file_location(
    "plasmallm_desktop_driver",
    os.path.join(os.path.dirname(__file__), "..", "plasmallm-desktop-driver.py"),
)
driver = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(driver)
Service = driver.PlasmallmDriverService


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

    _total_scale = Service._total_scale
    _resize_for_opts = Service._resize_for_opts
    _logical_crop_rect = Service._logical_crop_rect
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
        self.assertEqual(fake._logical_crop_rect(opts.crop), (500, 0, 500, 500))
        self.assertEqual(fake._capture_meta(opts)["crop_bounds"], opts.crop)
        self.assertEqual(fake._capture_meta(parse_capture_options({})), {"image_format": "jpeg"})
        img = Image.new("RGB", (400, 200))
        self.assertEqual(fake._crop_to_context_fraction(img, opts.crop).size, (200, 200))
        self.assertEqual(fake._crop_to_context_fraction(img, opts.crop, from_context=True).size, (200, 200))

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


if __name__ == "__main__":
    unittest.main()
