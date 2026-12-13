"""Preset name filters and native previews for the temporary 512 × 160 document."""
from __future__ import annotations

from contextlib import contextmanager
import re


# Preset resources expose names, not a reliable engine/category classification.
# A brush may belong to several categories (e.g. Blender Wet).
_CATEGORIES = {
    "blender": ("blend", "mixer", "mixing", "smudg"),
    "smudge": ("smudg", "smear", "finger", "push", "blend"),
    "deform": ("deform", "distort", "liquify", "warp", "pinch", "bloat", "twirl"),
    "wet": ("wet", "watercolor", "watercolour", "aquarelle", "wash"),
    "airbrush": ("airbrush", "spray"),
    "pencil": ("pencil", "graphite", "charcoal", "sketch"),
    "ink": ("ink", "calligraph", "fineliner", "liner", "nib"),
    "texture": ("textur", "grain", "bristle", "chalk", "sponge", "pattern", "noise"),
}
_SCENES = ("stroke", "blend", "smudge", "deform", "erase", "pressure")
_DEFAULT_COLORS = ("#ef7047", "#397bc9")


def matches(name: str, category: str | None) -> bool:
    """Match common preset families, ignoring case and separators."""
    if not category:
        return True
    folded = name.casefold()
    if category == "ink":
        # Avoid matching pencil as pen, or pink as ink.
        return any(word == "pen" or word.startswith(_CATEGORIES["ink"])
                   for word in re.findall(r"[a-z]+", folded))
    if category == "deform" and any(term in name for term in ("形变", "变形", "扭曲", "液化")):
        return True
    compact = re.sub(r"[^a-z]+", "", folded)
    return any(term in compact for term in _CATEGORIES.get(category, ()))


def validate(params) -> None:
    """Validate scene options before creating or activating a sample view."""
    if params.get("scene", "stroke") not in _SCENES:
        raise ValueError("scene must be stroke, blend, smudge, deform, erase or pressure")
    colors = params.get("colors")
    if colors is None:
        return
    if not isinstance(colors, list) or len(colors) != 2:
        raise ValueError("colors must be an array of exactly two color strings")
    from PyQt5.QtGui import QColor

    for value in colors:
        if (not isinstance(value, str) or not 1 <= len(value) <= 4096
                or "\0" in value or not QColor(value).isValid()):
            raise ValueError("colors must contain two valid color strings")


@contextmanager
def _brush(executor, document, node, view, params):
    # Krita can remember edits per preset. Undo the overrides while that
    # preset is still selected, then restore the original view's brush.
    if params.get("preset"):
        preset = {"preset": params["preset"], "exact_match": params.get("exact_match", False)}
        with executor.brush(document, node, preset, sample_view=view):
            with executor.brush(document, node, dict(params, preset=None), sample_view=view):
                yield
    else:
        with executor.brush(document, node, params, sample_view=view):
            yield


def seed_grid(node, colors):
    """Seed two pixel-identical grids before attaching the temporary RGBA/U8 layer."""
    from PyQt5.QtGui import QColor, QImage, QPainter, QPen

    background, lines = colors or ("#f5f7fa", "#204760")
    tile = QImage(512, 80, QImage.Format_ARGB32)
    tile.fill(QColor(background))
    painter = QPainter(tile)
    try:
        painter.setPen(QPen(QColor(lines), 2))
        for x in range(0, 512, 16):
            painter.drawLine(x, 0, x, 79)
        for y in range(8, 80, 16):
            painter.drawLine(0, y, 511, y)
    finally:
        painter.end()
    if not node.setPixelData(tile.constBits().asstring(tile.sizeInBytes()) * 2, 0, 0, 512, 160):
        raise RuntimeError("Could not seed deformation preview")


def _swatches(executor, document, node, view, colors):
    """Lay down identical touching bands on the actual paint device."""
    from PyQt5.QtCore import QPoint

    seed = dict(preset="b) Basic-1", exact_match=True, eraser=False,
                size=60, opacity=1, flow=1, rotation=0)
    with _brush(executor, document, node, view, seed):
        for color, start, end in ((colors[0], 50, 256), (colors[1], 278, 462)):
            with executor.brush(document, node, {"color": color}, sample_view=view):
                for y in (40, 120):
                    node.paintLine(QPoint(start, y), QPoint(end, y), 1.0, 1.0, "ForegroundColor")


@contextmanager
def _row(document, y):
    """Keep large dabs from changing the other half of the comparison."""
    from krita import Selection

    previous = document.selection()
    band = Selection()
    band.select(0, y, 512, 80, 255)
    try:
        document.setSelection(band)
        document.waitForDone()
        yield
    finally:
        try:
            document.waitForDone()
        finally:
            document.setSelection(previous)
            document.waitForDone()


def sample(executor, sample_document, node, view, params) -> dict:
    """Paint in the already active sample view and report the tested brush."""
    from PyQt5.QtCore import QPoint
    from PyQt5.QtGui import QPainterPath

    scene = params.get("scene", "stroke")
    if scene in ("blend", "smudge", "erase"):
        _swatches(executor, sample_document, node, view, params.get("colors") or _DEFAULT_COLORS)
    if scene == "erase":
        params = dict(params, eraser=True)

    with _brush(executor, sample_document, node, view, params):
        state = executor.brush_state(view)
        if scene == "stroke":
            # Preserve the full-size single-stroke preview.
            path = QPainterPath()
            path.moveTo(36, 92)
            path.cubicTo(160, -90, 340, 250, 476, 68)
            node.paintPath(path, "ForegroundColor", "None")
            return state

        if scene == "pressure":
            with _row(sample_document, 0):
                node.paintLine(QPoint(36, 40), QPoint(476, 40), 1.0, 1.0, "ForegroundColor")

        with _row(sample_document, 80):
            if scene == "pressure":
                node.paintLine(QPoint(36, 120), QPoint(476, 120), 0.05, 1.0, "ForegroundColor")
            elif scene == "smudge":
                # One uninterrupted pull across the boundary retains pickup.
                node.paintLine(QPoint(174, 120), QPoint(446, 120), 1.0, 1.0, "ForegroundColor")
            else:
                path = QPainterPath()
                if scene == "blend":
                    # Work back and forth through the seam in a single stroke.
                    path.moveTo(202, 101)
                    path.cubicTo(394, 101, 118, 120, 296, 120)
                    path.cubicTo(394, 120, 118, 139, 310, 139)
                elif scene == "deform":
                    path.moveTo(192, 120)
                    path.cubicTo(234, 68, 278, 172, 320, 120)
                else:  # erase
                    path.moveTo(62, 132)
                    path.cubicTo(174, 68, 338, 172, 450, 108)
                node.paintPath(path, "ForegroundColor", "None")
        return state
