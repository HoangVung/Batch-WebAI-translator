from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from desktop.runtime import apply_form_settings, build_process_launch, make_default_settings


class FixedCanvasSettingsTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.settings = make_default_settings(self.root)

    def launch(self, settings, mode="main"):
        return build_process_launch(
            settings, mode, app_dir=self.root, data_dir=self.root, frozen=False,
            environ={"BATCH_FIXED_CANVAS": "1", "BATCH_FIXED_CANVAS_REFERENCE": "inherited.png"},
        ).env

    def test_default_and_login_do_not_inherit_flags(self):
        self.assertFalse(self.settings["fixed_canvas_enabled"])
        self.assertNotIn("BATCH_FIXED_CANVAS", self.launch(self.settings))
        self.assertNotIn("BATCH_FIXED_CANVAS_REFERENCE", self.launch(self.settings))
        self.settings["fixed_canvas_enabled"] = True
        self.assertNotIn("BATCH_FIXED_CANVAS", self.launch(self.settings, "login"))

    def test_fixed_canvas_enables_both_providers_for_translation(self):
        for service in ("chatgpt", "gemini"):
            for mode in ("main", "retry", "force"):
                with self.subTest(service=service, mode=mode):
                    updated = apply_form_settings(self.settings, {
                        "service": service, "fixed_canvas_enabled": True,
                        "fixed_canvas_reference": " 0003.png ",
                    }, self.root)
                    env = self.launch(updated, mode)
                    self.assertEqual(env["BATCH_FIXED_CANVAS"], "1")
                    self.assertEqual(env["BATCH_FIXED_CANVAS_REFERENCE"], "0003.png")

    def test_reference_clears_on_source_change_not_regular_save(self):
        updated = apply_form_settings(self.settings, {"fixed_canvas_reference": "0003.png"}, self.root)
        same = apply_form_settings(updated, {"batch_size": "2"}, self.root)
        self.assertEqual(same["fixed_canvas_reference"], "0003.png")
        new = apply_form_settings(updated, {
            "image_folder": str(self.root / "another"), "fixed_canvas_reference": "0003.png",
        }, self.root)
        self.assertEqual(new["fixed_canvas_reference"], "")

    def test_desktop_rejects_paths_and_conflicting_layout(self):
        for path in ("../sample.png", "folder\\sample.png", "C:sample.png", ".."):
            with self.subTest(path=path), self.assertRaises(ValueError):
                apply_form_settings(self.settings, {"fixed_canvas_reference": path}, self.root)
        self.settings.update(fixed_canvas_enabled=True, layout_consistency_enabled=True)
        with self.assertRaisesRegex(ValueError, "Nhất quán trang sách"):
            self.launch(self.settings)
        self.settings["service"] = "gemini"
        self.assertEqual(self.launch(self.settings)["BATCH_FIXED_CANVAS"], "1")
