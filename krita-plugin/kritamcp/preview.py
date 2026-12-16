"""Non-destructive PNG previews; grid/diff operate only on the exported image.

Limits: 16M pixels, 32768px per side, 128MiB encoded images, 2048 grid lines.
Diffs compare 8-bit sRGB RGBA: black is identical, red is maximum channel
error (minimum visible intensity 48). Untagged references are assumed sRGB.
The public keyword signature is fixed by the command integration contract.
"""

from __future__ import annotations

from base64 import b64encode
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final, Protocol

from PyQt5.QtCore import QBuffer, QIODevice, QRect, Qt
from PyQt5.QtGui import QColor, QColorSpace, QFont, QImage, QImageReader, QPainter

if TYPE_CHECKING:
    from krita import InfoObject, Node

MAX_PIXELS: Final = 16_000_000
MAX_SIDE: Final = 32_768
MAX_FILE_BYTES: Final = 128 * 1024 * 1024
MAX_GRID_LINES: Final = 2048


class PreviewError(ValueError):
    """Invalid preview request or failed image operation."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class PreviewDocument(Protocol):
    def width(self) -> int: ...
    def height(self) -> int: ...
    def fileName(self) -> str: ...
    def waitForDone(self) -> None: ...
    def batchmode(self) -> bool: ...
    def setBatchmode(self, value: bool) -> None: ...
    def exportImage(self, filename: str, exportConfiguration: InfoObject) -> bool: ...


def validate_dimensions(width: int, height: int) -> None:
    if (not 1 <= width <= MAX_SIDE or not 1 <= height <= MAX_SIDE
            or width * height > MAX_PIXELS):
        raise PreviewError("Image exceeds preview limits: 16M pixels, 32768px per side")


def ink_bounds(params, brush_size, previous):
    """Conservative framing hint in canvas pixels, not a promise about dirty pixels."""
    points = params.get("points")
    if not points:
        return previous
    pen = (params.get("size") or brush_size) if "pressure" in params else params.get("feather", 0)
    pad = max(16, pen * 1.5)
    xs, ys = zip(*(point[:2] for point in points))
    box = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    if not previous:
        return box
    return (min(box[0], previous[0]), min(box[1], previous[1]),
            max(box[2], previous[2]), max(box[3], previous[3]))


def _frame(bounds, width, height):
    if bounds:
        left, top, right, bottom = bounds
        x, y = max(0, math.floor(left)), max(0, math.floor(top))
        w, h = min(width, math.ceil(right)) - x, min(height, math.ceil(bottom)) - y
        if 0 < w <= width and 0 < h <= height and w * h < width * height * .6:
            return x, y, w, h
    return 0, 0, width, height


def attach_mapping(result, viewport):
    result["mapping"] = {"viewport": list(viewport),
                         "coordinate_space": result.get("preview_size") or [result["width"], result["height"]]}


def feedback(document, node, options, bounds):
    width, height = document.width(), document.height()
    detail = options.get("source") == "detail"
    auto = detail or options.get("source") == "auto"
    rect = options.get("region") or _frame(bounds if auto else None, width, height)
    mirror = options.get("mirror", False)
    scale = min(3, (512 if detail else 768) / max(rect[2:])) if auto else options.get("scale", 1)
    if auto and rect[2:] == (width, height):
        scale = min(1, scale)
    image = inline_image(document=document, node=node, region=rect, scale=scale, mirror=mirror)
    if not mirror:
        attach_mapping(image, rect)
    if options.get("overview", auto and not detail) and tuple(rect[2:]) != (width, height):
        overview = document.thumbnail(256, 256)
        if not overview.isNull():
            small = _encode(overview.mirrored(True, False) if mirror else overview)
            image.update(_overview_png=small["_png"], overview_size=small["preview_size"])
    return image


def inline_image(*, filename=None, document=None, node=None, region=None, scale=1, mirror=False):
    """Encode one bounded PNG. Do not let the Go client read arbitrary paths."""
    if filename is not None:
        image = QImage(filename)
        if image.isNull():
            raise PreviewError("Unable to read exported preview")
    else:
        x, y, w, h = region or (0, 0, document.width(), document.height())
        validate_dimensions(w, h)
        if x + w > document.width() or y + h > document.height():
            raise PreviewError("Preview region is outside canvas")
        pixels = bytes(node.projectionPixelData(x, y, w, h))
        if len(pixels) != 4 * w * h:
            raise PreviewError("Incomplete region pixels")
        image = QImage(pixels, w, h, 4 * w, QImage.Format_ARGB32)
    factor = min(scale, 1536 / max(image.width(), image.height()))
    if factor != 1:
        image = image.scaled(max(1, round(image.width() * factor)), max(1, round(image.height() * factor)),
                             Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return _encode(image.mirrored(True, False) if mirror else image)


def _encode(image):
    buffer = QBuffer()
    if not buffer.open(QIODevice.WriteOnly) or not image.save(buffer, "PNG"):
        raise PreviewError("Cannot encode inline PNG")
    return {"_png": b64encode(buffer.data()).decode("ascii"), "preview_size": [image.width(), image.height()]}


def _read_image(path: Path, dimensions: tuple[int, int] | None) -> QImage:
    if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise PreviewError(f"Image must be a readable file no larger than 128MiB: {path}")
    reader = QImageReader(str(path))
    size = reader.size()
    if not reader.canRead() or not size.isValid():
        raise PreviewError(f"Invalid or unreadable image: {path}: {reader.errorString()}")
    validate_dimensions(size.width(), size.height())
    if dimensions is None:
        dimensions = size.width(), size.height()
    if (size.width(), size.height()) != dimensions:
        raise PreviewError(f"Image dimensions must be exactly {dimensions[0]}x{dimensions[1]}: {path}")
    image = reader.read()
    if image.isNull() or (image.width(), image.height()) != dimensions:
        raise PreviewError(f"Image decoding failed: {path}: {reader.errorString()}")
    image.convertToColorSpace(QColorSpace(QColorSpace.SRgb))
    converted = image.convertToFormat(QImage.Format_RGBA8888)
    if converted.isNull():
        raise PreviewError("Could not allocate preview image")
    return converted


def _preview_path(output_dir: str | Path, filename: str) -> Path:
    if (not isinstance(filename, str) or not filename or len(filename) > 200
            or any(character in filename for character in ("/", "\\", ":"))
            or any(ord(character) < 32 for character in filename)
            or filename.startswith(".")):
        raise PreviewError("filename must be a PNG basename, not an absolute path or traversal")
    name = Path(filename)
    if name.suffix and name.suffix.lower() != ".png":
        raise PreviewError("filename must have a .png extension")
    return Path(output_dir).expanduser().resolve() / (filename if name.suffix else filename + ".png")


def _heatmap(image: QImage, reference: QImage, origin=(0, 0)):
    heatmap = QImage(image.width(), image.height(), QImage.Format_RGBA8888)
    if heatmap.isNull():
        raise PreviewError("Could not allocate difference heatmap")
    heatmap.fill(Qt.black)
    source_bits, reference_bits, heatmap_bits = image.constBits(), reference.constBits(), heatmap.bits()
    source_bits.setsize(image.sizeInBytes())
    reference_bits.setsize(reference.sizeInBytes())
    heatmap_bits.setsize(heatmap.sizeInBytes())
    source, baseline, target = memoryview(source_bits), memoryview(reference_bits), memoryview(heatmap_bits)
    width, height = image.width(), image.height()
    left, top, right, bottom = width, height, -1, -1
    changed = 0
    for y in range(height):
        start = y * width * 4
        end = start + width * 4
        if source[start:end] == baseline[start:end]:
            continue
        for offset in range(start, end, 4):
            delta = max(abs(source[offset] - baseline[offset]), abs(source[offset+1] - baseline[offset+1]),
                        abs(source[offset+2] - baseline[offset+2]), abs(source[offset+3] - baseline[offset+3]))
            if delta:
                target[offset] = max(48, delta)
                changed += 1
                x = (offset - start) // 4
                left, right = min(left, x), max(right, x)
                top, bottom = min(top, y), y
    bounds = [origin[0] + left, origin[1] + top, right - left + 1, bottom - top + 1] if changed else None
    return heatmap, changed, bounds


def _grid(image: QImage, spacing: int) -> None:
    painter = QPainter(image)
    if not painter.isActive():
        raise PreviewError("Could not paint preview grid")
    try:
        font = QFont()
        font.setPixelSize(11)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        origin_width, label_height = metrics.horizontalAdvance("(0,0)") + 6, metrics.height() + 4
        if image.width() < origin_width + 4 or image.height() < label_height + 4:
            raise PreviewError("Preview is too small for visible grid coordinate labels")
        painter.setPen(QColor(0, 0, 0, 180))
        for horizontal in range(0, image.width(), spacing):
            painter.drawLine(horizontal, 0, horizontal, image.height() - 1)
        for vertical in range(0, image.height(), spacing):
            painter.drawLine(0, vertical, image.width() - 1, vertical)
        painter.setPen(QColor(255, 255, 255, 210))
        for horizontal in range(0, image.width(), spacing):
            painter.drawLine(horizontal + 1, 0, horizontal + 1, image.height() - 1)
        for vertical in range(0, image.height(), spacing):
            painter.drawLine(0, vertical + 1, image.width() - 1, vertical + 1)
        labels = [(2, 2, "(0,0)")]
        right, bottom = origin_width + 4, label_height + 4
        for horizontal in range(spacing, image.width(), spacing):
            text = f"({horizontal},0)"
            width = metrics.horizontalAdvance(text) + 6
            if horizontal + 2 >= right and horizontal + width + 2 <= image.width():
                labels.append((horizontal + 2, 2, text))
                right = horizontal + width + 4
        for vertical in range(spacing, image.height(), spacing):
            text = f"(0,{vertical})"
            if (vertical + 2 >= bottom and vertical + label_height + 2 <= image.height()
                    and metrics.horizontalAdvance(text) + 8 <= image.width()):
                labels.append((2, vertical + 2, text))
                bottom = vertical + label_height + 4
        painter.setPen(QColor(255, 255, 255))
        for horizontal, vertical, text in labels:
            box = QRect(horizontal, vertical, metrics.horizontalAdvance(text) + 6, label_height)
            painter.fillRect(box, QColor(0, 0, 0, 230))
            painter.drawText(box, Qt.AlignCenter, text)
    finally:
        painter.end()


def export_region(doc: PreviewDocument, node: Node, *, output_dir: str | Path, filename: str,
                  x: int, y: int, width: int, height: int, layer_id: str | None,
                  mirror=False, scale=1) -> dict[str, str | int | None]:
    """Read only the requested BGRA projection, without changing layer visibility."""
    validate_dimensions(width, height)
    if x < 0 or y < 0 or x + width > doc.width() or y + height > doc.height():
        raise PreviewError("Preview region is outside canvas")
    path = _preview_path(output_dir, filename)
    if doc.fileName() and path.resolve() == Path(doc.fileName()).resolve():
        raise PreviewError("Preview output cannot overwrite the source document")
    pixels = bytes(node.projectionPixelData(x, y, width, height))
    if len(pixels) != 4 * width * height:
        raise PreviewError("Incomplete region pixels")
    image = QImage(pixels, width, height, width * 4, QImage.Format_ARGB32)
    image.setColorSpace(QColorSpace(QColorSpace.SRgb))
    if mirror or scale != 1:
        from .proof import region
        image = region(image, mirror, scale)
        width, height = image.width(), image.height()
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".preview-", dir=path.parent) as temporary:
        raw_path = Path(temporary) / "region.png"
        if not image.save(str(raw_path), "PNG"):
            raise PreviewError("Could not save region preview")
        os.replace(raw_path, path)
    return {"path": str(path), "x": x, "y": y, "width": width, "height": height, "layer_id": layer_id}


def export_preview(doc: PreviewDocument, filename: str, *, output_dir: str | Path,
                   show_grid: bool = False, grid_spacing: float = 100,
                   diff_with_reference: str | Path | None = None) -> dict[str, str | int]:
    """Export on Krita's main thread without editing document pixels or save-name.

    A suffixless basename gains .png; other suffixes and path components fail.
    Returns path/width/height and, for a diff, reference_path/diff_path.
    """
    from krita import InfoObject

    path = _preview_path(output_dir, filename)
    if type(show_grid) is not bool:
        raise PreviewError("show_grid must be boolean")
    if (type(grid_spacing) not in (int, float) or not 8 <= grid_spacing <= MAX_SIDE
            or not math.isfinite(grid_spacing) or int(grid_spacing) != grid_spacing):
        raise PreviewError("grid_spacing must be a finite integer in 8..32768 pixels")
    width, height = doc.width(), doc.height()
    validate_dimensions(width, height)
    spacing = int(grid_spacing)
    if show_grid and math.ceil(width / spacing) + math.ceil(height / spacing) > MAX_GRID_LINES:
        raise PreviewError("Grid exceeds the 2048-line limit; increase grid_spacing")
    directory = path.parent
    diff_path = path.with_name(path.stem + "_diff.png")
    destinations = (path, diff_path) if diff_with_reference is not None else (path,)
    source_name = doc.fileName()
    if source_name and any(target.resolve() == Path(source_name).resolve() for target in destinations):
        raise PreviewError("Preview output cannot overwrite the source document")
    reference_path = Path(diff_with_reference).expanduser().resolve() if diff_with_reference is not None else None
    if reference_path is not None and any(target.resolve() == reference_path for target in destinations):
        raise PreviewError("Preview output cannot overwrite the reference image")
    reference = _read_image(reference_path, (width, height)) if reference_path is not None else None
    directory.mkdir(parents=True, exist_ok=True)
    result: dict[str, str | int] = {"path": str(path), "width": width, "height": height}
    with TemporaryDirectory(prefix=".preview-", dir=directory) as temporary:
        raw_path = Path(temporary) / "projection.png"
        heatmap_path = Path(temporary) / "difference.png"
        config = InfoObject()
        for key, value in (("alpha", True), ("forceSRGB", True), ("downsample", True),
                           ("storeColorSpaceInfo", True), ("indexed", False)):
            config.setProperty(key, value)
        batchmode = doc.batchmode()
        doc.waitForDone()
        try:
            doc.setBatchmode(True)
            if not doc.exportImage(str(raw_path), config):
                raise PreviewError("Krita PNG export failed")
        finally:
            doc.setBatchmode(batchmode)
        image = _read_image(raw_path, (width, height))
        if reference is not None:
            if not _heatmap(image, reference)[0].save(str(heatmap_path), "PNG"):
                raise PreviewError("Could not save difference heatmap")
            result.update(reference_path=str(reference_path), diff_path=str(diff_path))
        if show_grid:
            _grid(image, spacing)
            if not image.save(str(raw_path), "PNG"):
                raise PreviewError("Could not save gridded preview")
        if reference is not None:
            os.replace(heatmap_path, diff_path)
        os.replace(raw_path, path)
    return result
