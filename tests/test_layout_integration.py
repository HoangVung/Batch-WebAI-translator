"""Exercise both download workflows without importing browser workers or using quota.

Only process_one and its real image validator are compiled from each worker.
Browser actions are recording doubles; generated files are real PNG fixtures.
"""
import ast
from io import BytesIO
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from PIL import Image
import png_attachments
import fixed_canvas
import books34_composer


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class WorkerDownloadMixin:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.downloads = self.root / "downloaded"
        self.downloads.mkdir()
        fixture = BytesIO()
        Image.new("RGB", (160, 240), "white").save(fixture, format="PNG")
        self.original_bytes = fixture.getvalue()
        self.source = self.root / "page001.png"
        self.source.write_bytes(self.original_bytes)
        self.events = []
        self.progress = []
        self.download_error = None
        self.download_bytes = self.original_bytes
        self.environ = {}
        self.messages = Mock()
        self.page = object()

        source = (PROJECT_ROOT / self.WORKER).read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=self.WORKER)
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"process_one", "is_valid_image_file"}]
        self.assertEqual(len(functions), 2)
        self.namespace = {
            "Image": Image,
            "fixed_canvas": fixed_canvas,
            "png_attachments": png_attachments,
            "composer": books34_composer,
            "PROMPT_CHEP_LAI": "Chép lại nguyên văn",
            # Exercise only the nonblank path; real detection has separate tests.
            "save_blank_source_as_png": lambda *_: False,
            "os": SimpleNamespace(path=os.path, environ=self.environ),
            "SERVICE": "chatgpt",
            "DOWNLOAD_FOLDER": str(self.downloads),
            "get_output_name": lambda img: img.stem + "VN.png",
            "print": self.messages,
            "reset_chat": self._record("reset"),
            "upload_image": self._record("upload"),
            "wait_upload_attached": self._record("attached"),
            "run_dich_step": self._record("translate", True),
            "sleep": self._record("sleep"),
            "CFG": {"after_translation_seconds": 1},
            "pause_between_steps": lambda cfg, key, sleep: sleep(cfg[key]),
            "get_all_image_srcs": self._record("images", ["old-image"]),
            "try_create_image": self._record("create", "generated-image"),
            "download_image": self._download,
            "download_gemini_image": self._download_gemini,
            "gemini_web": SimpleNamespace(prepare_image=self._record("prepare_gemini")),
            "write_progress": self._write_progress,
        }
        isolated = ast.Module(body=functions, type_ignores=[])
        exec(compile(isolated, self.WORKER, "exec"), self.namespace)
        validator = self.namespace["is_valid_image_file"]

        def validate(path):
            self.events.append("validate")
            return validator(path)

        self.namespace["is_valid_image_file"] = validate
        self.process = self.namespace["process_one"]

    def _record(self, name, result=None):
        def callback(*args, **kwargs):
            self.events.append(name)
            return result
        return callback

    def _download(self, page, url, destination):
        self.assertIs(page, self.page)
        self.events.append("download")
        if self.download_error is not None:
            raise self.download_error
        Path(destination).write_bytes(self.download_bytes)

    def _download_gemini(self, page, destination, url):
        self.events.append("gemini")
        self._download(page, url, destination)

    def _write_progress(self, *row):
        self.events.append("done")
        self.progress.append(row)

    def run_page(self, source=None, index=1):
        source = source or self.source
        self.process(self.page, {source: index}, source)
        return self.downloads / (source.stem + "VN.png")

    def assert_two_pages_complete(self):
        second = self.root / "page002.png"
        second.write_bytes(self.original_bytes)
        paths = [self.run_page(), self.run_page(second, 2)]
        self.assertEqual(self.progress, [
            (1, "page001.png", "page001VN.png", "done", "OK"),
            (2, "page002.png", "page002VN.png", "done", "OK"),
        ])
        for path in paths + [self.source, second]:
            self.assertEqual(path.read_bytes(), self.original_bytes)
        self.assertEqual(self.events.count("create"), 2)
        self.assertEqual(self.events.count("download"), 2)

    def test_download_keeps_workflow_order_and_writes_only_final_image(self):
        output = self.run_page()
        self.assertEqual(self.events, [
            "reset", "upload", "attached", "translate", "sleep", "images",
            "create", "download", "validate", "done",
        ])
        self.assertEqual(list(self.downloads.iterdir()), [output])
        self.assertEqual({p.relative_to(self.root).as_posix()
                          for p in self.root.rglob("*") if p.is_file()},
                         {"page001.png", "downloaded/page001VN.png"})
        self.assertEqual(self.source.read_bytes(), self.original_bytes)
        self.assertEqual(output.read_bytes(), self.original_bytes)

    def test_invalid_download_never_marks_done(self):
        self.download_bytes = b"<html>download failed</html>"
        with self.assertRaises(Exception):
            self.run_page()
        self.assertEqual(self.progress, [])
        self.assertEqual(self.source.read_bytes(), self.original_bytes)

    def test_download_exception_never_marks_done(self):
        self.download_error = OSError("disk unavailable")
        with self.assertRaisesRegex(OSError, "disk unavailable"):
            self.run_page()
        self.assertEqual(self.progress, [])
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_gemini_marks_download_done(self):
        self.namespace["SERVICE"] = "gemini"
        self.run_page()
        self.assertIn("gemini", self.events)
        self.assertEqual(self.progress[0][3:], ("done", "OK"))

class PrimaryWorkerDownloadTests(WorkerDownloadMixin, unittest.TestCase):
    WORKER = "run_chatgpt_batch.py"


class Books34WorkerDownloadTests(WorkerDownloadMixin, unittest.TestCase):
    WORKER = "run_chatgpt_batch_books34.py"


if __name__ == "__main__":
    unittest.main()
