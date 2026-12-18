import json
import os
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw
from blank_source import BLANK_SOURCE_SAVED
from desktop.webview_app import run_packaged_worker
import fixed_canvas as fc
from progress_utils import get_output_name, read_latest_progress
from resource_guard import claim_output
import run_chatgpt_batch as stable
import run_chatgpt_batch_books34 as books34


def png(path, dimensions, *, dpi=(96, 96), color="navy"):
    Image.new("RGB", dimensions, color).save(path, format="PNG", dpi=dpi)


class CanvasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.result = self.root / "results"
        self.messages = []
        self.cfg = {}
        env = {key: "" for key in ("BATCH_LAYOUT_PROFILE", "BATCH_TRANSLATION_EVIDENCE_DIR")}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        for key in ("BATCH_FIXED_CANVAS", "BATCH_FIXED_CANVAS_REFERENCE"):
            os.environ.pop(key, None)

    def make_sources(self, sizes):
        sources = []
        for i, size in enumerate(sizes, 1):
            source = self.source / f"{i}_{i:03}.png"
            png(source, size, color="white" if i == 1 else "navy")
            sources.append(source)
        return sources

    def configure(self, sources, cfg=None):
        return fc.configure(self.cfg if cfg is None else cfg, self.source, self.result,
                            sources, self.messages.append)

    def test_select_mode_from_entire_source_lock_across_batches_without_ui_settings(self):
        sources = self.make_sources([(180, 300)] * 5 + [(180, 301)] * 3 + [(180, 296)] * 2)
        first = self.configure(sources)
        self.assertEqual(first.size, (180, 300))
        evidence = json.loads((self.result / fc.MANIFEST).read_text(encoding="utf-8"))
        self.assertEqual((evidence["mode_count"], evidence["nearby_count"]), (5, 10))
        for path in sources[:5]:
            png(path, (180, 301))
        self.assertEqual(self.configure(sources).size, (180, 300))
        self.assertEqual(self.configure(sources, {"fixed_canvas_enabled": False}).size, first.size)

    def test_tie_and_mixed_pages_require_explicit_source_reference(self):
        sources = self.make_sources([(180, 300), (181, 300)])
        with self.assertRaisesRegex(fc.CanvasError, "khổ phổ biến"):
            self.configure(sources)
        sources = self.make_sources([(180, 300)] * 2 + [(300, 180), (200, 200)])
        with self.assertRaisesRegex(fc.CanvasError, "khổ phổ biến"):
            self.configure(sources)
        with self.assertRaisesRegex(fc.CanvasError, "đúng tên"):
            self.configure(sources, dict(self.cfg, fixed_canvas_reference="../source/4_004.png"))
        self.assertEqual(
            self.configure(sources, dict(self.cfg, fixed_canvas_reference="4_004.png")).size,
            (200, 200),
        )

    def test_preflight_preserves_legacy_and_rejects_mixed_or_unreadable_files(self):
        sources = self.make_sources([(180, 300)])
        self.result.mkdir()
        legacy = self.result / "00001VN.png"
        png(legacy, (181, 300))
        contents = legacy.read_bytes()
        with self.assertRaisesRegex(fc.CanvasError, "không khớp"):
            self.configure(sources)
        self.assertEqual(legacy.read_bytes(), contents)
        self.assertFalse((self.result / fc.MANIFEST).exists())
        self.result = self.root / "new-output"
        self.configure(sources)
        canonical = self.result / get_output_name(sources[0])
        png(canonical, (180, 300), dpi=(72, 72))
        with self.assertRaisesRegex(fc.CanvasError, "không khớp"):
            self.configure(sources)
        png(canonical, (180, 300), dpi=(300, 300))
        self.assertTrue(self.configure(sources).final_exists(canonical))
        canonical.write_bytes(b"broken")
        with self.assertRaisesRegex(fc.CanvasError, "không khớp"):
            self.configure(sources)

    def test_resume_keeps_reference_even_without_saved_ui_options(self):
        sources = self.make_sources([(180, 300), (200, 330)])
        self.configure(sources, {"fixed_canvas_reference": sources[1].name})
        self.assertEqual(self.configure(sources, {}).size, (200, 330))

    def test_completed_old_page_is_kept_and_not_resubmitted(self):
        sources = self.make_sources([(180, 300)])
        source = sources[0]
        self.configure(sources)
        original = self.result / get_output_name(source)
        png(original, (150, 210))
        old = original.read_bytes()
        (self.result / "progress.csv").write_text(
            f"file,output,status\n{source.name},{original.name},done\n", encoding="utf-8")
        plan = self.configure(sources)
        copy = self.root / "results-180x300" / original.name
        plan.require_final(copy, decode=True)
        self.assertTrue(plan.completed(original))
        with patch.object(fc.FixedCanvas, "publish", side_effect=AssertionError):
            self.assertTrue(self.configure(sources).completed(original))
        copy.write_bytes(b"broken")
        with self.assertRaises(fc.CanvasError):
            self.configure(sources)
        self.assertEqual(copy.read_bytes(), b"broken")
        self.assertEqual(original.read_bytes(), old)

    def test_exact_geometry_centering_alpha_no_crop_raw_bytes_same(self):
        sources = self.make_sources([(180, 300)])
        plan = self.configure(sources)
        destination = self.result / get_output_name(sources[0])
        raw = plan.raw_path(destination)
        rgba = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        draw = ImageDraw.Draw(rgba)
        draw.rectangle((0, 0, 99, 99), fill="maroon")
        draw.rectangle((25, 25, 74, 74), fill=(0, 0, 0, 0))
        rgba.save(raw, format="PNG", dpi=(72, 150))
        payload = raw.read_bytes()
        self.assertEqual(fc.preserve_download_bytes(payload), payload)
        note = plan.publish(raw, destination, sources[0])
        self.assertIn("viền trắng lớn", note)
        self.assertIn("độ phân giải thấp", note)
        self.assertEqual(raw.read_bytes(), payload)
        self.assertNotEqual(raw.suffix, ".png")
        plan.require_final(destination, decode=True)
        with Image.open(destination) as image:
            self.assertEqual(image.size, (180, 300))
            self.assertEqual(image.getpixel((0, 59)), (255, 255, 255))
            self.assertEqual(image.getpixel((179, 240)), (255, 255, 255))
            for pixel in ((0, 60), (179, 60), (0, 239), (179, 239)):
                self.assertEqual(image.getpixel(pixel), (128, 0, 0))
            self.assertEqual(image.getpixel((90, 150)), (255, 255, 255))

    def test_publish_failure_keeps_old_png_and_raw_and_cleans_temporary(self):
        sources = self.make_sources([(180, 300)])
        plan = self.configure(sources)
        destination = self.result / get_output_name(sources[0])
        png(destination, (180, 300), dpi=(300, 300), color="red")
        old = destination.read_bytes()
        raw = plan.raw_path(destination)
        png(raw, (100, 180))
        with patch.object(fc.os, "replace", side_effect=PermissionError("file open")):
            with self.assertRaisesRegex(fc.CanvasSaveError, "giữ ảnh tải gốc"):
                plan.publish(raw, destination, sources[0])
        self.assertEqual(destination.read_bytes(), old)
        self.assertTrue(raw.is_file())
        self.assertEqual(list(self.result.glob("*.part")), [])

    def test_exif_orientation_preserved_as_rendered_and_dpi_not_copied(self):
        sources = self.make_sources([(180, 300)])
        plan = self.configure(sources)
        destination = self.result / get_output_name(sources[0])
        raw = plan.raw_path(destination)
        image = Image.new("RGB", (300, 180), "teal")
        exif = image.getexif()
        exif[274] = 6
        image.save(raw, format="PNG", exif=exif, dpi=(72, 150))
        note = plan.publish(raw, destination, sources[0])
        self.assertIn("viền trắng 0.0%", note)
        plan.require_final(destination, decode=True)

    def test_offline_worker_entrypoint_ten_items_blank_cache_and_download_in_both_workers(self):
        targets = ((stable, "stable", "chatgpt"), (stable, "stable", "gemini"),
                   (books34, "books34", "chatgpt"))
        for run_number, (worker, variant, provider) in enumerate(targets, 1):
            with self.subTest(worker=variant, provider=provider):
                self.result = self.root / f"result-{run_number}"
                sources = self.make_sources([(180, 300)] * 4 + [(180, 298)] * 2
                                            + [(180, 302)] * 2 + [(180, 299)] * 2)
                claim_output({"image_folder": self.source, "download_folder": self.result})
                prepared = self.configure(sources)
                existing = self.result / get_output_name(sources[-1])
                raw = prepared.raw_path(existing)
                png(raw, (120, 202), dpi=(350, 380))
                cached_bytes = raw.read_bytes()
                downloads = []

                def mock_download(page, url, path):
                    self.assertEqual(Path(path).suffix, ".raw")
                    self.assertEqual(Path(path).parent.name, fc.RAW_DIR)
                    number = len(downloads)
                    artifact = Path(path)
                    shape = [(120, 180), (180, 300), (275, 190), (191, 309)][number % 4]
                    png(artifact, shape, dpi=(75 + number, 120 + number))
                    downloads.append((artifact, artifact.read_bytes()))

                page = object()
                context = SimpleNamespace(pages=[page])
                overrides = dict(CFG=dict(self.cfg), SERVICE=provider, START_FROM="", BATCH_SIZE=10,
                                 RUN_MODE="main", PROFILE_DIR=str(self.root / f"profile-{run_number}"),
                                 IMAGE_FOLDER=str(self.source), DOWNLOAD_FOLDER=str(self.result),
                                 PROGRESS_FILE=str(self.result / "progress.csv"),
                                 sync_playwright=lambda: nullcontext(None),
                                 launch_persistent_context=lambda *args: context,
                                 login_if_needed=lambda _: page, minimize_own_browser=lambda _: None,
                                 close_browser_context=lambda _: None, pause_between_steps=lambda *args: None,
                                 reset_chat=lambda _: None, upload_image=lambda *args: None,
                                 wait_upload_attached=lambda *args, **kwargs: None,
                                 run_dich_step=lambda _: True, get_all_image_srcs=lambda _: [],
                                 try_create_image=lambda *args, **kwargs: "synthetic image",
                                 download_image=mock_download,
                                 download_gemini_image=lambda page, path, url: mock_download(page, url, path))
                with patch.multiple(worker, **overrides), \
                        patch.object(stable.gemini_web, "prepare_image"), \
                        patch("resource_guard.browser_profiles_in_use", return_value=[]), \
                        patch.object(stable.gemini_web, "check_usage"), \
                        patch.dict(os.environ, {"BATCH_TRANSLATOR_WORKER_VARIANT": variant,
                                               "LOCALAPPDATA": str(self.root / "lease")}), \
                        patch.object(worker, "emit_batch_result", wraps=worker.emit_batch_result) as emitted:
                    self.assertEqual(run_packaged_worker(), 0)
                    self.assertEqual(emitted.call_args.args[0]["job"]["done"], 10)
                    self.assertEqual(emitted.call_args.args[0]["job"]["state"], "complete")
                self.assertEqual(len(downloads), 8)
                self.assertEqual(raw.read_bytes(), cached_bytes)
                for artifact, payload in downloads:
                    self.assertEqual(artifact.read_bytes(), payload)
                for source in sources:
                    prepared.require_final(self.result / get_output_name(source), decode=True)
                rows = read_latest_progress(self.result / "progress.csv")
                self.assertEqual(len(rows), 10)
                self.assertEqual(rows[sources[0].name]["note"], BLANK_SOURCE_SAVED)
                self.assertFalse((self.result / fc.RAW_DIR / (get_output_name(sources[0]) + ".raw")).exists())
                self.assertIn("Khổ cố định", rows[sources[-1].name]["note"])
