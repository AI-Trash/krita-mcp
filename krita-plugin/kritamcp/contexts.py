"""Document-local painting environments, used only on Krita's GUI thread.

The default entry holds the initial brush and coordinate defaults. Its actual
painting state is always the live GUI. No document, view or node is cached.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from PyQt5.QtGui import QColor

from .bridge import CommandError, Result

if TYPE_CHECKING:
    from krita import ManagedColor, Resource, Selection


_DEFAULT = "default"
_LIMIT = 64
_SELECTION_ACTIONS = {"select_rect", "select_ellipse", "select_polygon", "select_by_alpha",
                      "modify_selection", "deselect"}
_LAYER_ACTIONS = {"create_layer", "create_group", "duplicate_layer", "move_layer", "ungroup",
                  "delete_layer", "merge_down", "fill_polygon", "gradient_polygon"}


def _active_view(app):
    window = app.activeWindow()
    return window.activeView() if window else None


def _name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 64 or "\0" in value:
        raise CommandError("Expected a nonblank context name of 1..64 characters")
    return value


def _root_id(document):
    from .commands import _node_id
    return _node_id(document.rootNode())


def _active(document):
    from .commands import _node_id
    node = document.activeNode()
    return _node_id(node) if node is not None else None


def _copy_mask(mask):
    if mask is None:
        return None
    if hasattr(mask, "duplicate"):
        return mask.duplicate()
    # Also support bindings exposing only the pixel accessors.
    from .commands import Selection
    copy = Selection()
    x, y, w, h = mask.x(), mask.y(), mask.width(), mask.height()
    if w and h:
        copy.setPixelData(mask.pixelData(x, y, w, h), x, y, w, h)
    return copy


def _set_mask(document, mask):
    if mask is not None or document.selection() is not None:
        document.setSelection(mask)
        document.waitForDone()


@dataclass(frozen=True, slots=True)
class _Brush:
    preset: Resource | None
    color: ManagedColor
    size: float
    opacity: float
    flow: float
    rotation: float
    eraser: bool

    @classmethod
    def capture(cls, view):
        return cls(view.currentBrushPreset(), view.foregroundColor(), view.brushSize(),
                   view.paintingOpacity(), view.paintingFlow(), view.brushRotation(), view.eraserMode())

    def apply(self, view, restore=None):
        # Switching preset or eraser mode can itself change the other values.
        if self.preset is not None and view.currentBrushPreset() != self.preset:
            view.setCurrentBrushPreset(self.preset)
            if restore is not None:
                # Some presets remember edits even after switching back.
                restore.callback(_Brush.capture(view).apply, view)
        view.setEraserMode(self.eraser)
        view.setBrushSize(self.size)
        view.setPaintingOpacity(self.opacity)
        view.setPaintingFlow(self.flow)
        view.setBrushRotation(self.rotation)
        view.setForeGroundColor(self.color)


@dataclass(frozen=True, slots=True)
class _State:
    brush: _Brush
    layer_id: str | None = None
    selection: Selection | None = None
    space: tuple | None = None
    sizes: bool = False

    def result(self, name) -> Result:
        mask = self.selection
        brush = self.brush
        color = brush.color.colorForCanvas(None)
        return {"status": "ok", "context": name, "layer_id": self.layer_id,
                "preset": brush.preset.name() if brush.preset else None, "size": brush.size,
                "color": color.name(QColor.HexArgb if color.alpha() != 255 else QColor.HexRgb),
                "opacity": brush.opacity, "flow": brush.flow, "rotation": brush.rotation,
                "eraser": brush.eraser,
                "selection": None if mask is None else [mask.x(), mask.y(), mask.width(), mask.height()],
                "coordinate_space": list(self.space) if self.space else None,
                "scale_brush_size": self.sizes}


class ContextManager:
    def __init__(self, executor):
        self.executor = executor
        self._documents: dict[str, dict[str, _State]] = {}

    def prune(self):
        live = {_root_id(document) for document in self.executor.app.documents()}
        for key in self._documents.keys() - live:
            del self._documents[key]

    def _states(self, document):
        key = _root_id(document)
        if key not in self._documents:
            view = _active_view(self.executor.app)
            if view is None:
                raise CommandError("No active view")
            self._documents[key] = {_DEFAULT: _State(_Brush.capture(view))}
        return self._documents[key]

    @staticmethod
    def _reserve(states, name):
        if name in states:
            raise CommandError(f"Context already exists: {name}")
        if len(states) >= _LIMIT:
            raise CommandError("Limit of 64 contexts per document reached")

    @staticmethod
    def _fresh(states, document):
        return _State(states[_DEFAULT].brush, _active(document))

    def _ensure(self, document, name):
        states = self._states(document)
        if name not in states:
            self._reserve(states, name)
            states[name] = self._fresh(states, document)
        return states

    def defaults(self, name):
        if _name(name) == _DEFAULT:
            # Do not add a document/view requirement or extra synchronization
            # to ordinary default calls. Seed once, before any GUI brush edit.
            app = self.executor.app
            document = app.activeDocument()
            if document is None or not hasattr(document, "rootNode"):
                return None, False
            states = self._documents.get(_root_id(document))
            if states is None:
                view = _active_view(app)
                if not all(hasattr(view, attr) for attr in (
                        "currentBrushPreset", "foregroundColor", "brushSize", "paintingOpacity",
                        "paintingFlow", "brushRotation", "eraserMode")):
                    return None, False
                states = self._states(document)
        else:
            states = self._ensure(self.executor.document(), name)
        state = states[name]
        return state.space, state.sizes

    def active_id(self, name):
        document = self.executor.app.activeDocument()
        if document is None:
            return None
        if _name(name) == _DEFAULT:
            return _active(document)
        return self._ensure(document, name)[name].layer_id

    @staticmethod
    def _focus(document, node, layer_id):
        if _active(document) != layer_id:
            document.setActiveNode(node)
            document.waitForDone()
            if _active(document) != layer_id:
                raise CommandError("Could not activate context layer")

    def _live(self, document, default):
        return replace(default, brush=_Brush.capture(self.executor.view()),
                       layer_id=_active(document), selection=document.selection())

    def manage(self, params) -> Result:
        from .commands import number, text
        op = params.get("operation")
        if op not in ("create", "list", "get", "update", "clone", "reset", "delete"):
            raise CommandError("Invalid context operation")
        name = _name(params.get("context", _DEFAULT))
        document = self.executor.document()
        states = self._states(document)
        if op == "list":
            return {"status": "ok", "contexts": [
                {"context": key, "layer_id": _active(document) if key == _DEFAULT else state.layer_id}
                for key, state in states.items()]}
        if op == "create":
            self._reserve(states, name)
            state = self._fresh(states, document)
        elif name not in states:
            raise CommandError(f"Unknown context: {name}")
        else:
            state = states[name]

        if op == "delete":
            if name == _DEFAULT:
                raise CommandError("Cannot delete the default context")
            del states[name]
            return {"status": "ok", "context": name}
        if op == "clone":
            dest = _name(params.get("name"))
            self._reserve(states, dest)
            if name == _DEFAULT:
                state = self._live(document, state)
            state = replace(state, selection=_copy_mask(state.selection))
            name = dest
        elif op == "reset":
            state = self._fresh(states, document)
            if name == _DEFAULT:
                state.brush.apply(self.executor.view())
                _set_mask(document, None)
        elif op in ("create", "update"):
            space = params.get("coordinate_space")
            if space is not None:
                if not isinstance(space, (list, tuple)) or len(space) != 2:
                    raise CommandError("Expected coordinate_space [w,h]")
                state = replace(state, space=tuple(number(n, "coordinate_space", .001, 1e9) for n in space))
            sizes = params.get("scale_brush_size")
            if sizes is not None:
                if type(sizes) is not bool:
                    raise CommandError("scale_brush_size must be boolean")
                state = replace(state, sizes=sizes)
            layer_id = params.get("layer_id")
            if layer_id is not None:
                node = self.executor.layer(document, text(layer_id, "layer_id"))
                state = replace(state, layer_id=layer_id)
                if name == _DEFAULT:
                    self._focus(document, node, layer_id)

        result = (self._live(document, state) if name == _DEFAULT else state).result(name)
        if op != "get":
            states[name] = state
        return result

    def _restore_focus(self, document, previous):
        if previous is not None and previous != _active(document):
            try:
                node = self.executor.layer(document, previous)
            except CommandError:
                # The shared tree can lose the GUI layer to a delete/merge.
                return
            self._focus(document, node, previous)

    @contextmanager
    def activate(self, name, action, params):
        if _name(name) == _DEFAULT:
            self.defaults(name)
            yield
            return

        from .commands import PAINT, Action
        document = self.executor.document()
        states = self._ensure(document, name)
        state = states[name]
        app = self.executor.app
        view = _active_view(app)
        if view is None:
            raise CommandError("No active view")
        previous = _active(document)
        target = params.get("layer_id") if action == "set_active_layer" else state.layer_id
        node = None
        if target is None:
            if previous is not None or action not in ("create_layer", "create_group"):
                raise CommandError("No context layer; use set_active_layer, context update or reset")
        else:
            try:
                node = self.executor.layer(document, target)
            except CommandError as error:
                raise CommandError("Context layer not found; use set_active_layer, context update or reset") from error

        # setSelection can add native undo entries. Do not switch masks for
        # brush edits, tree queries or other commands that never use them.
        switch_mask = action in _SELECTION_ACTIONS or Action(action) in PAINT or action == "transform_layer"
        gui_brush = _Brush.capture(view)
        gui_mask = document.selection() if switch_mask else None
        with ExitStack() as restore:
            restore.callback(gui_brush.apply, view)
            if switch_mask:
                restore.callback(_set_mask, document, gui_mask)
            restore.callback(self._restore_focus, document, previous)
            # The executor owns the batch cursor. Between focus changes and
            # yield its expected layer may differ from the real GUI layer.
            self._focus(document, node, target)
            state.brush.apply(view, restore)
            if switch_mask:
                _set_mask(document, _copy_mask(state.selection))
            if app.activeDocument() != document or _active_view(app) != view or _active(document) != target:
                raise CommandError("Context focus changed before dispatch")
            yield
            document.waitForDone()
            if app.activeDocument() != document or _active_view(app) != view:
                raise CommandError("Document/view changed during context dispatch")
            current = _active(document)
            if current != target and action not in _LAYER_ACTIONS:
                raise CommandError("Context layer changed unexpectedly during dispatch")
            if action in ("set_color", "set_brush"):
                state = replace(state, brush=_Brush.capture(view))
            if action in _SELECTION_ACTIONS:
                state = replace(state, selection=_copy_mask(document.selection()))
            if current != state.layer_id:
                state = replace(state, layer_id=current)
            states[name] = state
