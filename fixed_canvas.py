"""Lock the PNG dimensions once per book, independently of the desktop UI."""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import json
from io import BytesIO
import os
from pathlib import Path
import tempfile

from PIL import Image, ImageOps

from blank_source import read_blank_source
from progress_utils import get_output_name, read_latest_progress
from worker_control import check_stop_requested


MANIFEST = "fixed_canvas.json"
RAW_DIR = "_fixed_canvas_raw"
RAW_RECOVERED = "raw_canvas_recovered"
DPI = 300
MIN_EDGE = 80
MAX_PIXELS = 40_000_000
MIN_CONSENSUS = 0.80  # Within 2% per axis, with one exact mode.
PADDING_WARNING = 0.08
UPSCALE_WARNING = 1.25
_ACTIVE_PLAN = ContextVar("fixed_canvas", default=None)


class CanvasError(ValueError):
    """Incompatible source or output; fail before entering the browser."""


class CanvasSaveError(OSError):
    """Publication failed; do not auto-submit the page again."""
    stage = "fixed_canvas_save_error"


def active_plan():
    return _ACTIVE_PLAN.get()


def _checked_size(size):
    if (
        len(size) != 2
        or any(type(v) is not int or v < MIN_EDGE for v in size)
        or size[0] * size[1] > MAX_PIXELS
    ):
        raise CanvasError(f"Kích thước ảnh ngoài phạm vi xử lý: {size}.")
    return tuple(size)


def _oriented_size(image):
    if getattr(image, "n_frames", 1) != 1:
        raise CanvasError("Chỉ hỗ trợ một khung hình cho mỗi trang.")
    w, h = _checked_size(image.size)
    return (h, w) if image.getexif().get(274) in (5, 6, 7, 8) else (w, h)


def _source_size(path):
    try:
        with Image.open(path) as image:
            size = _oriented_size(image)
        with Image.open(path) as image:
            image.verify()
        return size
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise CanvasError(f"Không đọc được khổ của ảnh gốc {path.name}: {exc}") from exc


def _choose_size(sources, reference):
    if not sources:
        raise CanvasError("Chưa có ảnh gốc để khóa khổ.")
    if reference:
        matches = [path for path in sources if path.name == reference]
        if len(matches) != 1:
            raise CanvasError("Ảnh tham chiếu phải là đúng tên một ảnh trong thư mục nguồn.")
        return _source_size(matches[0]), {"method": "source_reference", "reference": reference}

    sizes = Counter()
    for source in sources:
        check_stop_requested()
        sizes[_source_size(source)] += 1
    ranked = sizes.most_common(2)
    (w, h), count = ranked[0]
    nearby = sum(n for (a, b), n in sizes.items()
                 if abs(a - w) * 100 <= w * 2 and abs(b - h) * 100 <= h * 2)
    if (len(ranked) > 1 and ranked[1][1] == count) or nearby / len(sources) < MIN_CONSENSUS:
        raise CanvasError(
            "Ảnh gốc không có một khổ phổ biến rõ ràng. Kiểm tra thư mục nguồn "
            "hoặc đặt fixed_canvas_reference trong app_settings.json."
        )
    return (w, h), {"method": "source_mode", "reference": "", "mode_count": count,
                    "nearby_count": nearby, "source_count": len(sources)}


def _atomic_write(path, write, verify=lambda _: None, *, replace=True):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=path.name + ".", suffix=".part", delete=False
        ) as stream:
            temporary = Path(stream.name)
            write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        verify(temporary)
        check_stop_requested()
        if replace:
            os.replace(temporary, path)
        elif os.name == "nt":
            temporary.rename(path)  # Windows refuses an existing target.
        else:
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def preserve_download_bytes(data):
    """Check genuine image data but don't re-encode/download metadata or pixels."""
    with Image.open(BytesIO(data)) as image:
        _oriented_size(image)
        image.load()
    return data


class FixedCanvas:
    def __init__(self, directory, size, log=print):
        self.directory = Path(directory)
        self.size = _checked_size(size)
        self.log = log
        self.prior_copies = {}

    def require_final(self, path, *, decode=False):
        with Image.open(path) as image:
            dpi = image.info.get("dpi", ())
            if (image.format != "PNG" or image.size != self.size
                    or len(dpi) != 2 or any(abs(value - DPI) > 0.05 for value in dpi)
                    or getattr(image, "n_frames", 1) != 1
                    or "exif" in image.info):
                raise CanvasError(f"{path.name}: PNG chưa đúng khổ {self.size[0]} × {self.size[1]} px "
                                  f"và {DPI} DPI.")
            if decode:
                image.load()
            else:
                image.verify()

    def final_exists(self, path):
        try:
            self.require_final(Path(path))
            return True
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            return False

    def completed(self, path):
        path = Path(path)
        return self.final_exists(path) or (
            path in self.prior_copies and path.is_file() and self.final_exists(self.prior_copies[path])
        )

    def prepare_existing(self, path, source):
        """Keep a completed pre-upgrade download intact, including during resume."""
        if self.final_exists(path):
            return path
        w, h = self.size
        sibling = self.directory.with_name(f"{self.directory.name}-{w}x{h}")
        target = sibling / path.name
        try:
            sibling.mkdir(exist_ok=True)
            if sibling.resolve().parent != self.directory.resolve().parent or sibling.is_symlink():
                raise CanvasError(f"Thư mục bản sao không hợp lệ: {sibling}")
            if target.is_symlink() or path.is_symlink():
                raise CanvasError("Không dùng liên kết tới ảnh khác.")
            if target.exists():
                if target.stat().st_mtime_ns < path.stat().st_mtime_ns:
                    raise CanvasError(f"Bản sao cũ hơn ảnh tải: {target}")
                self.require_final(target)
                _source_size(path)
            else:
                self.publish(path, target, source, replace=False)
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise CanvasError(f"Không thể giữ khổ trang cũ {path.name}: {exc}") from exc
        self.prior_copies[path] = target
        return target

    def raw_path(self, destination):
        raw = self.directory / RAW_DIR
        raw.mkdir(exist_ok=True)
        if raw.is_symlink() or raw.resolve().parent != self.directory.resolve():
            raise CanvasError("Thư mục lưu ảnh tải gốc không nằm trực tiếp trong thư mục đích.")
        return raw / (Path(destination).name + ".raw")

    def _publish(self, image, destination, source, *, blank=False, replace=True):
        destination = Path(destination)
        original_w, original_h = _checked_size(image.size)
        canvas_w, canvas_h = self.size
        source_w, source_h = _source_size(source)
        # A common RGB white canvas, preserving aspect ratio to pixel rounding.
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = image if image.mode == "RGB" else image.convert("RGB")
        if canvas_w * original_h <= canvas_h * original_w:
            inner_w = canvas_w
            inner_h = max(1, round(original_h * canvas_w / original_w))
        else:
            inner_h = canvas_h
            inner_w = max(1, round(original_w * canvas_h / original_h))
        offset = ((canvas_w - inner_w) // 2, (canvas_h - inner_h) // 2)
        # Create a new metadata-free image even at exact pixel dimensions.
        canvas = Image.new("RGB", self.size, "white")
        if (inner_w, inner_h) != rgb.size:
            rgb = rgb.resize((inner_w, inner_h), Image.Resampling.LANCZOS)
        canvas.paste(rgb, offset)
        _atomic_write(destination, lambda stream: canvas.save(stream, format="PNG", dpi=(DPI, DPI)),
                      lambda path: self.require_final(path, decode=True), replace=replace)
        pad = 1 - inner_w * inner_h / (canvas_w * canvas_h)
        scale = max(inner_w / original_w, inner_h / original_h)
        w, h = self.size
        kind = "trắng gốc" if blank else "ảnh tải gốc"
        messages = [f"Khổ cố định {w}×{h} px, {DPI} DPI; {kind} {original_w}×{original_h} "
                    f"→ vùng ảnh {inner_w}×{inner_h}; viền trắng {pad:.1%}"]
        if pad > PADDING_WARNING:
            messages.append("viền trắng lớn (>8%), nên xem lại")
        if not blank and (scale > UPSCALE_WARNING or source_w < 0.8 * canvas_w or source_h < 0.8 * canvas_h):
            messages.append(f"độ phân giải thấp so với khổ đích (ảnh tải phóng {scale:.2f}×); nội suy không thêm chi tiết")
        report = "; ".join(messages)
        self.log(f"[Khổ ảnh] {source.name}: {report}")
        return report

    def publish(self, raw, destination, source, *, replace=True):
        try:
            with Image.open(raw) as original:
                _oriented_size(original)
                original.load()
                return self._publish(ImageOps.exif_transpose(original), destination, source, replace=replace)
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise CanvasSaveError(f"Chưa lưu PNG đúng khổ cho {source.name}; giữ ảnh tải gốc, "
                                  f"không gửi lại prompt tự động. {exc}") from exc

    def save_blank(self, source, destination):
        try:
            image = read_blank_source(source, orient=True)
            if image is None:
                return False
            self._publish(image, destination, source, blank=True)
            return True
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise CanvasSaveError(f"Chưa lưu được trang trắng {source.name}: {exc}") from exc


def configure(cfg, source_dir, destination_dir, sources, log=print):
    output = Path(destination_dir)
    manifest = output / MANIFEST
    encoded = None
    origin = os.path.normcase(str(Path(source_dir).resolve()))
    if manifest.exists():
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            if (payload["version"] != 1 or payload["source_folder"] != origin
                    or payload["dpi"] != DPI):
                raise CanvasError("Nguồn hoặc DPI không khớp khổ đã khóa.")
            reference = payload["reference"]
            plan = FixedCanvas(output, payload["size"], log)
        except (OSError, KeyError, ValueError, TypeError) as exc:
            raise CanvasError(f"Không đọc được cấu hình khóa khổ: {exc}") from exc
    else:
        reference = str(cfg.get("fixed_canvas_reference") or "").strip()
        size, evidence = _choose_size(sources, reference)
        plan = FixedCanvas(output, size, log)
        payload = dict(evidence, version=1, source_folder=origin, size=list(size), dpi=DPI)
        output.mkdir(parents=True, exist_ok=True)
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    by_name = {get_output_name(source): source for source in sources}
    progress = read_latest_progress(output / "progress.csv")
    for existing in output.iterdir():
        check_stop_requested()
        if existing.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".avif", ".bmp", ".tif", ".tiff", ".gif"}:
            continue
        source = by_name.get(existing.name)
        if source and existing.is_file() and not existing.is_symlink():
            row = progress.get(source.name, {})
            if row.get("status") == "done" and row.get("output") == existing.name:
                plan.prepare_existing(existing, source)
                continue
            if plan.final_exists(existing):
                continue
        raise CanvasError(f"Ảnh {existing.name} không khớp bộ PNG đã khóa; dừng trước khi dịch.")
    if encoded is not None:
        _atomic_write(manifest, lambda stream: stream.write(encoded), replace=False)
    log(f"[Khổ ảnh] Khóa cả sách: {plan.size[0]}×{plan.size[1]} px, {DPI} DPI danh nghĩa. "
        + (f"Ảnh gốc tham chiếu: {reference}." if reference else "Chọn theo kích thước phổ biến của ảnh gốc.")
        + " Không suy ra khổ in vật lý.")
    return plan


@contextmanager
def scope(plan):
    token = _ACTIVE_PLAN.set(plan)
    try:
        yield
    finally:
        _ACTIVE_PLAN.reset(token)
