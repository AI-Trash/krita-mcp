"""All View brush mutations, including preset-local overrides, run on the GUI thread."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from krita import ManagedColor
from PyQt5.QtGui import QColor

from .bridge import CommandError

if TYPE_CHECKING:
    from krita import Resource


def _select(view, preset, restore):
    if preset is not None and preset != view.currentBrushPreset():
        view.setCurrentBrushPreset(preset)
        if restore is not None:
            # Krita remembers edits on each preset. Restore this one before switching back.
            restore.callback(BrushState.capture(view).apply, view)


def _settings(view, *, size=None, opacity=None, flow=None, rotation=None,
              eraser=None, blending_mode=None, color=None):
    # Changing the foreground can disable the eraser. Preserve it unless explicitly overridden.
    if color is not None:
        if eraser is None:
            eraser = view.eraserMode()
        view.setForeGroundColor(color)
    if blending_mode is not None and view.currentBlendingMode() != blending_mode:
        view.setCurrentBlendingMode(blending_mode)
        if view.currentBlendingMode() != blending_mode:
            raise CommandError(f"Krita rejected brush blending mode: {blending_mode}")
    if eraser is not None and view.eraserMode() != eraser:
        view.setEraserMode(eraser)
    if size is not None:
        view.setBrushSize(size)
    if opacity is not None:
        view.setPaintingOpacity(opacity)
    if flow is not None:
        view.setPaintingFlow(flow)
    if rotation is not None:
        view.setBrushRotation(rotation)


@dataclass(frozen=True, slots=True)
class BrushState:
    preset: Resource | None
    color: ManagedColor
    size: float
    opacity: float
    flow: float
    rotation: float
    eraser: bool
    blending_mode: str

    @classmethod
    def capture(cls, view):
        return cls(view.currentBrushPreset(), view.foregroundColor(), view.brushSize(),
                   view.paintingOpacity(), view.paintingFlow(), view.brushRotation(),
                   view.eraserMode(), view.currentBlendingMode())

    def apply(self, view, restore=None):
        _select(view, self.preset, restore)
        _settings(view, eraser=self.eraser, blending_mode=self.blending_mode, size=self.size,
                  opacity=self.opacity, flow=self.flow, rotation=self.rotation, color=self.color)

    def describe(self):
        return {"preset": self.preset.name() if self.preset else None, "size": self.size,
                "opacity": self.opacity, "flow": self.flow, "rotation": self.rotation,
                "eraser": self.eraser, "blending_mode": self.blending_mode}


def resolve_preset(presets, name, exact=False):
    if name in presets:
        return presets[name]
    if not exact:
        key = name.casefold()
        candidates = [option for option in presets if key in option.casefold()]
        if len(candidates) == 1:
            return presets[candidates[0]]
        if candidates:
            raise CommandError(f"Ambiguous preset {name!r}; use a full name: {candidates[:5]}")
    raise CommandError(f"Brush preset not found: {name!r}; use list_brushes")


def apply_brush(app, view, params, restore=None):
    name = params.get("preset")
    if name is not None:
        preset = resolve_preset(app.resources("preset"), name, params.get("exact_match"))
        _select(view, preset, restore)
    mode = params.get("blending_mode")
    color = params.get("color")
    _settings(view, eraser=False if mode else params.get("eraser"), blending_mode=mode,
              size=params.get("size"), opacity=params.get("opacity"), flow=params.get("flow"),
              rotation=params.get("rotation"),
              color=ManagedColor.fromQColor(QColor(color), None) if color is not None else None)


@contextmanager
def brush_settings(app, node, view, params):
    with ExitStack() as restore:
        original = BrushState.capture(view)
        restore.callback(original.apply, view)
        apply_brush(app, view, params, restore)
        if params.get("preserve_alpha") and not node.alphaLocked():
            restore.callback(node.setAlphaLocked, False)
            node.setAlphaLocked(True)
        yield original


@contextmanager
def finish_stroke(document):
    try:
        yield
    finally:
        document.waitForDone()


@contextmanager
def temporary_brush(app, document, node, view, params):
    with brush_settings(app, node, view, params), finish_stroke(document):
        yield
