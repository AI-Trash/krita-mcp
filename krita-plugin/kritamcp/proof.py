"""Read-only sRGB canvas comparisons and contact sheets for Krita's GUI thread."""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt5.QtCore import QRect, Qt
from PyQt5.QtGui import QColor, QColorSpace, QFont, QImage, QImageReader, QPainter

from . import preview
from .preview import PreviewError, validate_dimensions


def _validate_scale(scale):
    if type(scale) not in (int, float) or not .1 <= scale <= 8:
        raise PreviewError("scale must be a finite number in 0.1..8")


def _scaled_size(width, height, scale):
    validate_dimensions(width, height)
    size = max(1, round(width * scale)), max(1, round(height * scale))
    validate_dimensions(*size)
    return size


def _reference_path(value):
    if (not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value
            or "://" in value or value.startswith(("//", "\\\\"))):
        raise PreviewError("reference must be a local image path")
    try:
        path = Path(value).expanduser().resolve()
        if not path.is_file() or not 0 < path.stat().st_size <= preview.MAX_FILE_BYTES:
            raise PreviewError("Reference must be a nonempty file no larger than 128MiB")
    except (OSError, RuntimeError) as error:
        raise PreviewError("Cannot access reference image") from error
    return path


def validate_diff(params):
    from .animation import frame_number
    inputs = params['diff']
    if not isinstance(inputs, list) or len(inputs) != 2:
        raise PreviewError('diff requires exactly two image sources')
    for item in inputs:
        if not isinstance(item, dict):
            raise PreviewError('Expected an image source object')
        if set(item) == {'reference'}:
            _reference_path(item['reference'])
            continue
        if set(item) - {'layer_id', 'frame'}:
            raise PreviewError('Use a local reference or optional layer_id and frame')
        if 'frame' in item:
            frame_number(item['frame'])
        if 'layer_id' in item:
            from .compiler import text
            text(item['layer_id'], 'layer_id')
    _validate_scale(params['scale'])
    if params['region'] is not None:
        _validate_regions([{'rect': params['region']}])
        validate_dimensions(*params['region'][2:])


def _layout(count, columns, width, height, labels):
    columns = min(columns, count)
    rows = (count + columns - 1) // columns
    if labels:
        width = max(width, 80)
        height += 22
    validate_dimensions(columns * width, rows * height)
    return columns, rows, width, height


def _validate_regions(regions):
    if not isinstance(regions, list) or not 1 <= len(regions) <= 64:
        raise PreviewError("regions must contain 1..64 entries")
    for item in regions:
        if not isinstance(item, dict) or set(item) - {"rect", "scale", "label"}:
            raise PreviewError("Regions require an object with rect and optional scale and label")
        rect = item.get("rect")
        if (not isinstance(rect, (list, tuple)) or len(rect) != 4 or any(type(n) is not int for n in rect)
                or min(rect[:2]) < 0 or min(rect[2:]) < 1):
            raise PreviewError("Region rect requires nonnegative integer x,y and positive integer w,h")
        label = item.get("label", "")
        if not isinstance(label, str) or len(label) > 4096 or "\0" in label:
            raise PreviewError("Invalid region label")
        _validate_scale(item.get("scale", 1))


def _region_layout(regions, columns, compare, canvas_width, canvas_height):
    # Logical coordinates may only become native pixels on the GUI thread.
    width = height = 0
    for item in regions:
        x, y, w, h = item["rect"]
        if x + w > canvas_width or y + h > canvas_height:
            raise PreviewError("Preview region is outside canvas")
        tw, th = _scaled_size(w, h, item.get("scale", 1))
        width, height = max(width, tw), max(height, th)
    labels = compare or any(item.get("label") for item in regions)
    count = len(regions) * (2 if compare else 1)
    return _layout(count, columns, width, height, labels)


def validate(action, params):
    """Validate proof options without accessing Krita or requiring a GUI thread."""
    action = getattr(action, "value", action)
    if action not in ("get_canvas", "get_canvas_region"):
        return
    if type(params.get("mirror", False)) is not bool:
        raise PreviewError("mirror must be boolean")
    _validate_scale(params.get("scale", 1))
    if action == "get_canvas_region":
        return
    mode = params.get("mode", "canvas")
    if mode not in ("canvas", "layers"):
        raise PreviewError("mode must be canvas or layers")
    for key, low, high in (("columns", 1, 8), ("thumbnail_size", 32, 512), ("limit", 1, 64)):
        value = params.get(key, low)
        if type(value) is not int or not low <= value <= high:
            raise PreviewError(f"{key} must be an integer in {low}..{high}")
    if type(params.get("offset", 0)) is not int or params.get("offset", 0) < 0:
        raise PreviewError("offset must be a nonnegative integer")
    regions, reference = params.get("regions"), params.get("reference")
    if mode == "layers" and (regions is not None or reference is not None
                             or params.get("show_grid") or params.get("diff_with_reference") is not None):
        raise PreviewError("Layer sheets cannot be combined with regions, reference, grid or diff")
    if regions is not None:
        _validate_regions(regions)
    if reference is not None:
        _reference_path(reference)


def region(image: QImage, mirror: bool, scale: float) -> QImage:
    """Scale and horizontally reflect a crop without altering the input image."""
    if type(mirror) is not bool:
        raise PreviewError("mirror must be boolean")
    _validate_scale(scale)
    size = _scaled_size(image.width(), image.height(), scale)
    if size != (image.width(), image.height()):
        image = image.scaled(*size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    if mirror:
        image = image.mirrored(True, False)
    if image.isNull():
        raise PreviewError("Could not allocate region preview")
    return image


def _sheet(layout, tiles, mirror):
    """Stream tiles into an alpha-preserving sheet. Only the captions are opaque."""
    columns, rows, width, height = layout
    sheet = QImage(columns * width, rows * height, QImage.Format_RGBA8888)
    if sheet.isNull():
        raise PreviewError("Could not allocate proof sheet")
    sheet.fill(Qt.transparent)
    painter = QPainter(sheet)
    if not painter.isActive():
        raise PreviewError("Could not paint proof sheet")
    try:
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        font = None
        for index, (source, rect, w, h, label) in enumerate(tiles):
            x, y = index % columns * width, index // columns * height
            painter.save()
            if mirror:
                painter.translate(x + w, y)
                painter.scale(-1, 1)
            else:
                painter.translate(x, y)
            painter.drawImage(QRect(0, 0, w, h), source, rect)
            painter.restore()
            if label:
                if font is None:
                    font = QFont()
                    font.setPixelSize(12)
                    painter.setFont(font)
                bar = QRect(x, y + height - 22, width, 22)
                painter.fillRect(bar, QColor(32, 32, 36))
                painter.setPen(Qt.white)
                text = painter.fontMetrics().elidedText(label, Qt.ElideRight, width - 8)
                painter.drawText(bar, Qt.AlignCenter | Qt.TextSingleLine, text)
    finally:
        painter.end()
    return sheet


def _srgb(source):
    return (source.colorModel() == "RGBA" and source.colorDepth() == "U8"
            and source.colorProfile() == "sRGB-elle-V2-srgbtrc.icc")


def compare(executor, params, checkpoint):
    """Compare native pixels before scaling; only seek on a detached document."""
    from contextlib import nullcontext
    from . import animation
    inputs = params['diff']
    crop = params['region']
    doc = executor.document(wait=False) if any('reference' not in item for item in inputs) else None
    frames = any('frame' in item and 'layer_id' not in item for item in inputs)
    if frames:
        from .playback import clean_projection

    def source(item):
        checkpoint()
        if 'reference' in item:
            image = preview._read_image(_reference_path(item['reference']), None)
            if not crop:
                return image
            if crop[0] + crop[2] > image.width() or crop[1] + crop[3] > image.height():
                raise PreviewError('Region outside reference')
            return image.copy(*crop)
        x, y, w, h = crop or (0, 0, doc.width(), doc.height())
        validate_dimensions(w, h)
        if x + w > doc.width() or y + h > doc.height():
            raise PreviewError('Region outside canvas')
        rect = QRect(x, y, w, h)
        frame = item.get('frame')
        if frame is not None and not doc.fullClipRangeStartTime() <= frame <= doc.fullClipRangeEndTime():
            raise PreviewError('Frame outside clip')
        node = executor.layer(doc, item['layer_id']) if 'layer_id' in item else None
        if not _srgb(node or doc):
            raise PreviewError('Comparison requires standard sRGB RGBA/U8')
        if node is not None:
            if frame is None:
                return _projection(node, rect)
            if node.type() != 'paintlayer' or not node.animated():
                raise PreviewError('A layer frame requires an animated paint layer')
            cel = animation._cel(node, animation._source(node, frame), rect)
            return cel.convertToFormat(QImage.Format_RGBA8888)
        if frames:
            animation._seek(projection, doc.currentTime() if frame is None else frame)
        return _projection(projection.rootNode(), rect)

    with clean_projection(executor) if frames else nullcontext():
        projection = doc.clone() if frames else doc
        if frames and not projection:
            raise PreviewError('Cannot clone document for comparison')
        first, second = map(source, inputs)
    if first.size() != second.size():
        raise PreviewError('Image dimensions differ; specify a common region')
    checkpoint()
    w, h = first.width(), first.height()
    area = crop or [0, 0, w, h]
    heatmap, count, bounds = preview._heatmap(first, second, area[:2])
    factor = min(params['scale'], 1536 / max(w, h))
    if factor != 1:
        heatmap = heatmap.scaled(max(1, round(w * factor)), max(1, round(h * factor)),
                                 Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return {'status': 'ok', 'changed_pixels': count, 'bounds': bounds, 'region': area,
            **preview._encode(heatmap)}


def _projection(node, rect):
    width, height = rect.width(), rect.height()
    validate_dimensions(width, height)
    pixels = bytes(node.projectionPixelData(*rect.getRect()))
    if len(pixels) != 4 * width * height:
        raise PreviewError("Incomplete projection pixels")
    # Krita's RGBA/U8 projection is straight BGRA. Own the buffer beyond this call.
    image = QImage(pixels, width, height, 4 * width, QImage.Format_ARGB32)
    image = image.convertToFormat(QImage.Format_RGBA8888)
    if image.isNull():
        raise PreviewError("Could not allocate projection preview")
    return image


def _layers(document, params, result):
    document.waitForDone()
    offset, limit = params.get("offset", 0), params.get("limit", 16)
    size = params.get("thumbnail_size", 160)
    # Match list_layers order, including groups, without activating or unhiding nodes.
    nodes = []
    stack = document.rootNode().childNodes()[::-1]
    total = 0
    while stack:
        node = stack.pop()
        stack.extend(reversed(node.childNodes()))
        if node.type().endswith("mask"):
            continue
        if offset <= total < offset + limit:
            nodes.append(node)
        total += 1
    if not nodes:
        raise PreviewError("No layers at the requested offset")
    layout = _layout(len(nodes), params.get("columns", 2), size, size, True)
    result.update(offset=offset, count=len(nodes), total=total,
                  layer_ids=[node.uniqueId().toString().strip("{}") for node in nodes])

    def tiles():
        bounds = QRect(0, 0, document.width(), document.height())
        for index, node in enumerate(nodes, offset + 1):
            if not _srgb(node):
                raise PreviewError("Layer proofs require standard sRGB RGBA/U8 layers")
            rect = node.bounds().intersected(bounds)
            if rect.isEmpty():
                image = QImage(1, 1, QImage.Format_RGBA8888)
                image.fill(Qt.transparent)
            else:
                image = _projection(node, rect)
            scaled = image.size().scaled(size, size, Qt.KeepAspectRatio)
            label = f"{index}. {node.name()[:4096]}"
            yield image, image.rect(), max(1, scaled.width()), max(1, scaled.height()), label

    return _sheet(layout, tiles(), params.get("mirror", False))


def _canvas(document, params, directory, reference, result):
    width, height = document.width(), document.height()
    regions = params.get("regions")
    mirror = params.get("mirror", False)
    diff = params.get("diff_with_reference")
    columns = params.get("columns", 2)
    managed = bool(diff or params.get("show_grid")) or not _srgb(document)
    if managed or not regions:
        validate_dimensions(width, height)
    if reference and not regions:
        regions = [{"rect": [0, 0, width, height]}]
    if regions:
        layout = _region_layout(regions, columns, reference is not None, width, height)

    # Read just the requested rectangles on standard sRGB canvases. Other
    # profiles use Krita's managed PNG export, as for full-canvas grids/diffs.
    image = None
    if managed:
        exported = preview.export_preview(document, "canvas.png", output_dir=directory,
                                          show_grid=params.get("show_grid", False) and not mirror,
                                          grid_spacing=params.get("grid_spacing", 100),
                                          diff_with_reference=diff)
        image = preview._read_image(Path(exported["path"]), (width, height))
        if diff:
            result["reference_path"] = exported["reference_path"]
            result["diff_path"] = exported["diff_path"]
        if mirror and params.get("show_grid"):
            # Mirror the grid in advance so its labels read correctly after reflection.
            spacing = int(params.get("grid_spacing", 100))
            if (width - 1) // spacing + (height - 1) // spacing + 2 > preview.MAX_GRID_LINES:
                raise PreviewError("Grid exceeds the 2048-line limit; increase grid_spacing")
            image = region(image, True, 1)
            preview._grid(image, spacing)
            if not regions:
                return image
            image = region(image, True, 1)
    else:
        document.waitForDone()
        root = document.rootNode()
        if not regions:
            image = _projection(root, QRect(0, 0, width, height))
    if not regions:
        return region(image, mirror, 1)

    baseline = None
    if reference:
        size = QImageReader(str(reference)).size()
        baseline = preview._read_image(reference, (size.width(), size.height()))
        result["comparison_path" if diff else "reference_path"] = str(reference)

    def tiles():
        for item in regions:
            x, y, w, h = item["rect"]
            tw, th = _scaled_size(w, h, item.get("scale", 1))
            rect = QRect(x, y, w, h)
            source = image if image is not None else _projection(root, rect)
            label = item.get("label", "")
            caption = ("Canvas " + label).rstrip() if baseline is not None else label
            yield source, rect if image is not None else source.rect(), tw, th, caption
            if baseline is not None:
                # Corresponding normalized crop, preserving aspect ratio for unlike references.
                sx, sy = baseline.width() / width, baseline.height() / height
                box = QRect(int(x * sx), int(y * sy), max(1, round(w * sx)), max(1, round(h * sy)))
                box = box.intersected(baseline.rect())
                fit = box.size().scaled(tw, th, Qt.KeepAspectRatio)
                yield baseline, box, max(1, fit.width()), max(1, fit.height()), ("Reference " + label).rstrip()

    return _sheet(layout, tiles(), mirror)


def brush_sheet(path, names, samples):
    """Stream native swatches into the same labelled proof format as layer sheets."""
    rect = QRect(0, 0, 512, 160)
    def tiles():
        for name, node in zip(names, samples):
            yield _projection(node, rect), rect, 512, 160, name

    image = _sheet(_layout(len(names), 2, 512, 160, True), tiles(), False)
    image.setColorSpace(QColorSpace(QColorSpace.SRgb))
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".proof-", dir=path.parent) as temporary:
        staged = Path(temporary) / "brushes.png"
        if not image.save(str(staged), "PNG"):
            raise PreviewError("Could not save brush sheet")
        os.replace(staged, path)
    return {"path": str(path), "width": image.width(), "height": image.height(), "presets": names}


def render(document, params, output_dir):
    """Render a proof to a private staging directory before publishing the PNG."""
    validate("get_canvas", params)
    path = preview._preview_path(output_dir, params.get("filename", "canvas.png"))
    diff_path = path.with_name(path.stem + "_diff.png")
    reference = _reference_path(params["reference"]) if params.get("reference") else None
    diff = params.get("diff_with_reference")
    protected = [value for value in (document.fileName(), reference, diff) if value]
    for destination in ((path, diff_path) if diff else (path,)):
        for source in protected:
            original = Path(source).expanduser().resolve()
            if (destination.resolve() == original or
                    (destination.exists() and original.exists() and destination.samefile(original))):
                raise PreviewError("Preview output cannot overwrite the source document or reference image")
    result = {"status": "ok", "path": str(path)}
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".proof-", dir=path.parent) as temporary:
        directory = Path(temporary)
        if params.get("mode") == "layers":
            image = _layers(document, params, result)
        else:
            image = _canvas(document, params, directory, reference, result)
        if params.get("scale", 1) != 1:
            image = region(image, False, params["scale"])
        image.setColorSpace(QColorSpace(QColorSpace.SRgb))
        staged = directory / "proof.png"
        if not image.save(str(staged), "PNG"):
            raise PreviewError("Could not save proof PNG")
        if diff:
            os.replace(result["diff_path"], diff_path)
            result["diff_path"] = str(diff_path)
        os.replace(staged, path)
    result.update(width=image.width(), height=image.height())
    return result
