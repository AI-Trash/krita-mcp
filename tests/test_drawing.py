from __future__ import annotations

import importlib
from pathlib import Path
import sys
from types import ModuleType
import unittest

# Import the real geometry modules without executing Krita's registration hook.
package = ModuleType("drawing_under_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "krita-plugin" / "kritamcp")]
sys.modules[package.__name__] = package
compile_drawing = importlib.import_module(package.__name__ + ".drawing").compile_drawing
sample_stroke = importlib.import_module(package.__name__ + ".rendering").sample_stroke


class DrawingTests(unittest.TestCase):
    def test_exact_quadratic_and_linear_degree_elevation_in_mixed_path(self):
        stroke, = compile_drawing("M-3,.5 L0,2 Q3,5 6,2 C7,1 8,1 9,2 12,2", {})
        self.assertEqual(stroke["action"], "stroke")
        self.assertEqual(stroke["params"]["curve"], "bezier")
        self.assertEqual(stroke["params"]["points"], [(-3, .5), (-2, 1), (-1, 1.5), (0, 2),
                                                     (2, 4), (4, 4), (6, 2), (7, 1), (8, 1), (9, 2),
                                                     (10, 2), (11, 2), (12, 2)])

    def test_sticky_settings_do_not_leak_backward_or_mutate_defaults(self):
        defaults = {"profile": "lash", "preset": "Original", "flow": .3}
        first, second, third = compile_drawing(
            "M 1 2 3 4; ink #aabbcc 3 .4; brush b) Basic-5 Size\n"
            "profile flat; M 1 2 L 2 4 3 6; ink #334455 1; M2,2 4,4", defaults)
        self.assertEqual(first["params"]["preset"], "Original")
        self.assertEqual(first["params"]["taper_end"], 1)
        self.assertNotIn("color", first["params"])
        self.assertEqual(second["params"], {"curve": "linear", "points": [(1, 2), (2, 4), (3, 6)],
                                             "color": "#aabbcc", "preset": "b) Basic-5 Size", "flow": .3,
                                             "opacity": .4, "size": 3})
        self.assertEqual(third["params"]["opacity"], .4)
        self.assertEqual(third["params"]["color"], "#334455")
        self.assertEqual(defaults, {"profile": "lash", "preset": "Original", "flow": .3})

    def test_short_pressure_profiles_keep_paint_and_endpoints(self):
        for profile in ("hair", "ink", "ribbon", "lash"):
            with self.subTest(profile=profile):
                child, = compile_drawing(f"profile {profile}; M 5 3 5.5 3", {})
                samples = sample_stroke(**child["params"])
                self.assertEqual(samples[0], (5, 3, 1 if profile == "lash" else 0))
                self.assertEqual(samples[-1], (5.5, 3, 0))
                self.assertGreater(max(force for _, _, force in samples), .5)

    def test_fill_flattens_only_curves_and_has_no_stroke_options(self):
        fill, = compile_drawing("fill M0,0 Q3,6 6,0 L6,10000", {
            "preset": "Ink", "color": "#aabbcc", "size": 2, "opacity": 1,
            "flow": 1, "eraser": False, "profile": "ink", "layer_id": "layer"})
        self.assertEqual(fill["action"], "fill_polygon")
        points = fill["params"].pop("points")
        self.assertEqual(fill["params"], {"layer_id": "layer", "color": "#aabbcc", "smooth": False})
        self.assertEqual(points[0], (0, 0))
        self.assertIn((3, 3), points)
        self.assertEqual(points[-2:], [(6, 0), (6, 10000)])

    def test_short_geometric_taper_reaches_width_without_native_pressure(self):
        stroke, = compile_drawing("taper M0,0 1,0", {"size": 2})
        self.assertEqual(stroke["action"], "fill_polygon")
        points = stroke["params"]["points"]
        self.assertEqual(set(points), {(0, 0), (.35, 1), (1, 0), (.35, -1)})
        lash, = compile_drawing("profile lash; taper M0 0 0 5", {"size": 4})
        self.assertEqual(set(lash["params"]["points"]), {(-2, 0), (2, 0), (0, 5)})

    def test_affine_precedes_repeat_and_does_not_overwrite_named_geometry(self):
        children = compile_drawing("path tuft M1 2 4 5; repeat 3 -.5 2 use tuft 0 1 -1 0 10 3; use tuft", {})
        self.assertEqual([child["params"]["points"] for child in children], [
            [(8, 4), (5, 7)], [(7.5, 6), (4.5, 9)], [(7, 8), (4, 11)], [(1, 2), (4, 5)]])

    def test_malformed_statement_reports_physical_line_not_command_index(self):
        for bad in ("fill M0 0 1 1", "M0,0Q1,1", "M1 1 1 1", "M 1 1 C 1 2 3 4 5", "M 0 0 M1 2",
                    "M0 0 1e999 2", "M0 0 nan 2", "profile noisy", "brush", "ink #zzzzzz 2",
                    "ink #abcdef -1", "ink #abcdef 1 1.2", "repeat 2.5 1 2 M1 1 2 2", "repeat 0 0 0 M0,0 4,4",
                    "use missing", "taper M0 0 1 1", "path a M1 1 2 2; path a M2 2 3 3", "print(123)"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "line 3:"):
                compile_drawing("M 1 2 3 4; M2 3 4 5\n\nprofile flat; " + bad, {})

    def test_does_not_silently_drop_unsupported_options(self):
        for bad in ({"unknown": 1}, {"eraser": True}, {"flow": .5}, {"opacity": .8}):
            for mode in ("fill", "taper"):
                with self.subTest(bad=bad, mode=mode), self.assertRaises(ValueError):
                    compile_drawing(f"{mode} M0,0 1,0 1,1", dict(bad, size=1))
        for bad in ({"size": float("nan")}, {"color": []}, {"flow": True}, {"preset": ""}, {"profile": []}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                compile_drawing("M0 0 1 1", bad)

    def test_rejects_excessive_expansion_and_generated_coordinates(self):
        for code in ("", "profile hair", "path foo M1 1 2 2", "M1 1 2 2" + " " * 131072,
                     "repeat 1024 1 0 M0 0 1 1; M0 0 1 1", "repeat 1024 1 0 M0 0" + " 1 1" * 64,
                     "M0 0" + " 1 1" * 4096, "profile hair; M0 0" + " 1 1" * 1025,
                     "repeat 2 1e9 0 M0 0 1 1", "path a M0 0 2 2; use a 1e9 0 0 1 0 0",
                     "fill M0 0 Q1e9 1e9 10 0", "M0 0 " + "1" * 100000 + "x 2"):
            with self.subTest(code=code[:60]), self.assertRaises(ValueError):
                compile_drawing(code, {})


if __name__ == "__main__":
    unittest.main()
