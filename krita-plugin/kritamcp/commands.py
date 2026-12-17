"""Validated command execution on Krita's GUI thread.

Generated pixels are written only to detached nodes, never to existing artwork.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
from time import monotonic
from types import MappingProxyType
from uuid import uuid4
from typing import TYPE_CHECKING, Callable, Final, assert_never

from PyQt5.QtCore import QPoint, QRectF
from PyQt5.QtGui import QColor, QImage, QPainter, QPainterPath
from krita import InfoObject, ManagedColor, Selection

from .bridge import CommandError, Json, Result
from .brush_state import BrushState, apply_brush, brush_settings, finish_stroke, temporary_brush
from .compiler import (MAPPABLE, PAINT, Action, Command, PathLookup, check_draw_budget, color,
                       prepare, prepare_one, viewport)
from .rendering import MAX_PIXELS, apply_selection_bgra, build_path, polygon_patch

if TYPE_CHECKING:
    from krita import Document, Node, View


def _node_id(node) -> str:
    return node.uniqueId().toString().strip("{}")


SRGB_PROFILE: Final = "sRGB-elle-V2-srgbtrc.icc"
# Only path construction can vary without reapplying brush or target state.
_STROKE_GEOMETRY = frozenset(("points", "smooth", "curve", "pressure", "taper_start", "taper_end"))
_STROKE_TURN_SECONDS = .05
_STROKES_PER_TURN = 8
UNDO_STEPS_NOTE: Final = "undo_steps is an expected maximum based on completed native calls, not observed history; no-op paths and integer rounding can produce fewer undo entries"


@dataclass(frozen=True, slots=True)
class BatchContext:
    document: Document | None
    view: View | None
    layer: Node | None


class BatchExecution:
    """Mutable cursor retaining one validated batch and its completed prefix."""

    def __init__(self, executor: CommandExecutor, command: Command):
        self.executor = executor
        if command.path_scope is not None and executor.contexts.paths(command.context) is not command.path_scope:
            raise CommandError("Document or saved paths changed since submission; submit a fresh draw")
        self.children = command.children
        self.ink_bounds = None
        if "trial" in command.params:
            # Resolve document-relative pressure budgets before creating even a trial layer.
            self.children = tuple(executor.resolve_geometry(child, command.context) for child in self.children)
            check_draw_budget(self.children)
        self.aliases = {}
        self.command = command
        self.results: list[Result] = []
        self.expected = self.context()
        self.check_request: Callable[[], None] = lambda: None

    def context(self) -> BatchContext:
        app = self.executor.app
        document = app.activeDocument()
        window = app.activeWindow()
        return BatchContext(document, window.activeView() if window else None, document.activeNode() if document else None)

    def check(self) -> None:
        self.check_request()
        self.executor.single_view(self.executor.app.activeDocument())
        if self.context() != self.expected:
            raise CommandError("Batch context changed; stopped before next mutation")

    def accept_context(self, document: Document, layer: Node | None, *, view: View | None = None) -> None:
        self.expected = BatchContext(document, self.expected.view if view is None else view, layer)

    def trial_info(self):
        if self.command.params.get("trial") and self.results:
            return {"trial_layer_id": self.results[0]["layer_id"]}
        return {}

    def failure(self, result: Result) -> Result:
        return {**self.trial_info(), "error": result["error"], "completed_count": len(self.results), "results": self.results,
                "failing_index": len(self.results), "failing_result": result, "atomic": False,
                "retry_safe": False, "outcome_uncertain": result.get("outcome_uncertain", False)}

    def stop(self) -> Result:
        return self.failure({"error": "Bridge is shutting down; batch stopped before next command",
                             "execution_started": False, "outcome_uncertain": False, "retry_safe": True})

    def child(self) -> Command:
        child = self.children[len(self.results)]
        if self.command.context != "default":
            child = replace(child, context=self.command.context)
        if self.aliases:
            from .coordinates import resolve
            params = resolve(child.params, self.aliases)
            if params is not child.params:
                child = replace(child, params=MappingProxyType(params))
        return child

    def advance_stroke(self, result: Result) -> bool:
        """The last child of a turn is committed by step, after GUI restoration."""
        index = len(self.results) + 1
        if index >= self.turn_end or monotonic() >= self.deadline:
            return False
        current, following = self.children[index - 1], self.children[index]
        if (following.action is not Action.STROKE or current.space != following.space
                or current.sizes != following.sizes or current.use_defaults != following.use_defaults):
            return False
        if any(following.params[k] != v for k, v in current.params.items() if k not in _STROKE_GEOMETRY):
            return False
        if not self.advance():
            return False
        self.results.append(result)
        return True

    def step(self, checkpoint: Callable[[], None], advance: Callable[[], bool] = lambda: True) -> Result | None:
        child = self.child()
        if child.action is Action.STROKE:
            self.turn_end = min(len(self.children), len(self.results) + _STROKES_PER_TURN)
            self.deadline = monotonic() + _STROKE_TURN_SECONDS
            self.advance = advance
        self.check_request = checkpoint
        self.executor.batch_context = self
        try:
            result = self.executor.execute(child, self.check)
        finally:
            self.executor.batch_context = None
        if "error" in result:
            return self.failure(result)
        if child.alias:
            self.aliases[child.alias] = result["layer_id"]
        self.results.append(result)
        if len(self.results) == len(self.children):
            warnings: list[str] = []
            results: list[Result] = []
            for child_result in self.results:
                compact = dict(child_result)
                for key in ("undo_steps_note", "fidelity_warning"):
                    note = compact.get(key)
                    if isinstance(note, str) and note:
                        if note not in warnings:
                            warnings.append(note)
                        del compact[key]
                results.append(compact)
            document = self.executor.app.activeDocument()
            active = document.activeNode() if document else None
            result = {**self.trial_info(), "status": "ok", "completed_count": len(self.results), "results": results,
                      "active_layer_id": _node_id(active) if active else None,
                      "atomic": False, **({"warnings": warnings} if warnings else {})}
            if "trial" in self.command.params:
                result["native_calls"] = sum(row.get("native_calls", 0) for row in self.results)
            if self.aliases:
                result["aliases"] = self.aliases
            if document and self.command.context != "default":
                result["active_layer_id"] = self.executor.contexts.active_id(self.command.context)
            if "saved_paths" in self.command.params:
                self.executor.contexts.save_paths(self.command, result)
            return self.executor.with_preview(self.command, result, self.ink_bounds)
        return None


class CommandExecutor:
    """Krita adapter; execute runs on the GUI thread, not HTTP workers."""

    def __init__(self, app, output_dir: str):
        self.app = app
        self.output_dir = output_dir
        self.batch_context: BatchExecution | None = None
        from .contexts import ContextManager
        self.contexts = ContextManager(self)
        self._tabs = {}

    def resolve_geometry(self, command, context):
        space, sizes = command.space, command.sizes
        if command.use_defaults:
            space, sizes = self.contexts.defaults(context)
        if not space or command.action not in MAPPABLE:
            return replace(command, use_defaults=False) if command.use_defaults else command
        document = self.document()
        mapping = viewport([0, 0, document.width(), document.height()], list(space))
        mapped = prepare_one(command.action, command.params, mapping, sizes=sizes)
        preview = command.preview
        if preview and preview.get("region"):
            from .coordinates import geometry
            preview = geometry(preview, mapping, False)
        return replace(mapped, preview=preview, context=context, alias=command.alias,
                       result_mode=command.result_mode)

    def begin(self, command: Command | PathLookup, checkpoint: Callable[[], None]) -> Result | BatchExecution:
        try:
            if isinstance(command, PathLookup):
                return {"paths": self.contexts.paths(command.context)}
            return BatchExecution(self, command) if command.is_batch else self.execute(command, checkpoint)
        except (CommandError, ValueError, RuntimeError) as error:
            return {"error": str(error), "execution_started": False, "retry_safe": True}

    def execute(self, command: Command | Json, checkpoint: Callable[[], None] = lambda: None) -> Result:
        execution_started = False
        try:
            prepared = command if isinstance(command, Command) else prepare(command, path_lookup=self.contexts.paths)
            if prepared.action is Action.BATCH:
                batch = BatchExecution(self, prepared)
                while True:
                    result = batch.step(checkpoint)
                    if result is not None:
                        return result
            checkpoint()
            if prepared.action is Action.DRAW:
                return self.contexts.save_paths(prepared, {"status": "ok"})
            if prepared.action in (Action.LIST_TABS, Action.SWITCH_TAB):
                execution_started = prepared.action is Action.SWITCH_TAB
                return self.tabs(prepared.params.get("tab_id"))
            if prepared.action is Action.DIFF:
                from .proof import compare
                return compare(self, prepared.params, checkpoint)
            if prepared.action is Action.CONTEXT:
                self.document()
                return self.contexts.manage(prepared.params)
            if prepared.action in (Action.LIST_BRUSHES, Action.LIST_RESOURCES):
                from .catalog import listing
                return listing(self.app, prepared.params)
            if prepared.action is Action.RUN_EXTENSION:
                from .extensions import invoke, resolve
                name = prepared.params["name"]
                arguments = prepared.params["arguments"] or {}
                handler = resolve(name, arguments)
                execution_started = True
                return invoke(handler, name, arguments)
            execution_started = True
            if prepared.action in (Action.NEW_CANVAS, Action.OPEN_FILE, Action.SAVE, Action.UNDO, Action.REDO):
                result = self.dispatch(prepared, checkpoint)
                if prepared.action in (Action.NEW_CANVAS, Action.OPEN_FILE) and prepared.context != "default":
                    self.contexts.defaults(prepared.context)
                return result
            prepared = self.resolve_geometry(prepared, prepared.context)
            if prepared.context == "default":
                return self.execute_current(prepared, checkpoint)
            batch = self.batch_context
            with self.contexts.activate(prepared.context, prepared.action.value, prepared.params):
                if batch:
                    batch.accept_context(batch.expected.document, batch.expected.document.activeNode())
                    batch.check()
                result = self.execute_current(prepared, checkpoint)
            if batch:
                batch.accept_context(batch.expected.document, batch.expected.document.activeNode())
                batch.check()
            return result
        except Exception as error:
            if not isinstance(error, (CommandError, RuntimeError, OSError, ValueError, TypeError, ImportError)):
                import traceback
                traceback.print_exc()
            return {"error": str(error), "execution_started": execution_started,
                    "outcome_uncertain": execution_started,
                    "retry_safe": False if execution_started else True}

    def _ink_bounds(self, prepared, brush_size=None):
        batch = self.batch_context
        options = batch.command.preview if batch else prepared.preview
        if options and options.get("source") in ("auto", "detail") and prepared.action in PAINT:
            from .preview import ink_bounds
            if brush_size is None:
                brush_size = self.view().brushSize()
            bounds = ink_bounds(prepared.params, brush_size, batch.ink_bounds if batch else None)
            if batch:
                batch.ink_bounds = bounds
            return bounds

    def execute_current(self, prepared, checkpoint):
        bounds = self._ink_bounds(prepared)
        if prepared.action in PAINT and prepared.params["layer_id"] is not None:
            if prepared.params.get("frame") is not None:
                from .animation import target_frame
                target_frame(self, prepared.params["layer_id"], prepared.params["frame"])
            with self.paint_target(prepared.params["layer_id"]) as allowed:
                result = self.dispatch(prepared, checkpoint)
                if result.get("layer_id"):
                    allowed.append(self.layer(self.document(), result["layer_id"]))
                return self.with_preview(prepared, result, bounds)
        return self.with_preview(prepared, self.dispatch(prepared, checkpoint), bounds)

    @contextmanager
    def paint_target(self, layer_id):
        document = self.document()
        view = self.view()
        previous = document.activeNode()
        node = self.layer(document, layer_id)
        self.check_unlocked(node)
        if node.type() != "paintlayer" or not node.visible():
            raise CommandError("Target must be a visible paint layer")
        batch = self.batch_context
        allowed = [node]
        try:
            if node != previous:
                document.setActiveNode(node)
                document.waitForDone()
                self.check_focus(document, view, (node,))
                if batch:
                    batch.accept_context(document, node)
            yield allowed
        finally:
            # Never override a user's focus change during a native operation.
            if document.activeNode() != previous:
                self.check_focus(document, view, tuple(allowed))
                document.setActiveNode(previous)
                document.waitForDone()
                self.check_focus(document, view, (previous,))
            if batch:
                batch.accept_context(document, previous)

    def with_preview(self, command, result, bounds=None):
        options = command.preview
        if not options or "error" in result:
            return result
        try:
            from .preview import feedback, inline_image
            if options.get("source") == "export":
                image = inline_image(filename=result["path"])
                if "mapping" in result:
                    result["mapping"]["coordinate_space"] = image["preview_size"]
                return {**result, **image}
            document = self.document()
            if command.is_batch and command.use_defaults and options.get("region"):
                space, _ = self.contexts.defaults(command.context)
                if space:
                    command = replace(command, space=space)
            if command.space and options.get("region"):
                from .coordinates import geometry
                options = geometry(options, viewport([0, 0, document.width(), document.height()], list(command.space)), False)
            node = document.rootNode()
            if options.get("source") == "layer" or "layer_id" in options:
                layer_id = options.get("layer_id")
                if not layer_id and command.is_batch and command.context != "default":
                    layer_id = self.contexts.active_id(command.context)
                node = self.layer(document, layer_id)
            source = document if node == document.rootNode() else node
            self.rgba_u8(source)
            if source.colorProfile() != SRGB_PROFILE:
                raise CommandError("Inline previews require standard sRGB")
            document.waitForDone()
            return {**result, **feedback(document, node, options, bounds)}
        except (CommandError, OSError, RuntimeError, ValueError, TypeError) as error:
            # The paint already succeeded: callers must not replay it for a failed preview.
            return {**result, "preview_error": str(error), "retry_safe": False}

    def tabs(self, tab_id):
        active = self.app.activeWindow()
        current = active.activeView() if active else None
        tabs, views = [], {}
        for window in self.app.windows():
            for view in window.views():
                doc = view.document()
                if doc is None:
                    continue
                # Wrappers can change between calls. View equality compares native instances.
                key = next((key for key, old in self._tabs.items() if old == view), None) or uuid4().hex
                views[key] = view
                tabs.append({"tab_id": key, "name": doc.name(), "path": doc.fileName(),
                             "width": doc.width(), "height": doc.height(), "active": current is not None and view == current})
        self._tabs = views
        if tab_id is None:
            return {"status": "ok", "tabs": tabs}
        if tab_id not in views:
            raise CommandError("Unknown or closed tab; list_tabs to refresh")
        view = views[tab_id]
        if view != current:
            window = view.window()
            if window != active:
                window.activate()
            window.showView(view)
            view.setVisible()
        active = self.app.activeWindow()
        if not active or active.activeView() != view or self.app.activeDocument() != view.document():
            raise CommandError("Krita did not activate the requested tab; check list_tabs")
        return {"status": "ok", "tab_id": tab_id}

    def single_view(self, document: Document | None) -> None:
        if document is not None and sum(view.document() == document
                                        for window in self.app.windows() for view in window.views()) > 1:
            raise CommandError("Multiple views of the document are ambiguous; close extra views before executing")

    def check_focus(self, document: Document, view: View, allowed: tuple[Node | None, ...]) -> None:
        window = self.app.activeWindow()
        if (self.app.activeDocument() != document
                or (window.activeView() if window else None) != view):
            raise CommandError("Document/view changed; stopped without changing focus")
        self.single_view(document)
        if document.activeNode() not in allowed:
            raise CommandError("Active layer changed externally; stopped without changing focus")

    def document(self, *, wait=True):
        document = self.app.activeDocument()
        if document is None:
            raise CommandError("No active document")
        if wait:
            document.waitForDone()
        self.single_view(document)
        if self.batch_context is not None:
            self.batch_context.check()
        return document

    def view(self):
        if self.batch_context is not None:
            self.batch_context.check()
        window = self.app.activeWindow()
        view = window.activeView() if window else None
        if view is None:
            raise CommandError("No active view")
        return view

    def layer(self, document, layer_id=None):
        def find(node):
            if _node_id(node) == layer_id:
                return node
            for child in node.childNodes():
                found = find(child)
                if found is not None:
                    return found
            return None
        node = find(document.rootNode()) if layer_id is not None else document.activeNode()
        if node is None:
            raise CommandError("Layer not found")
        return node

    def paint_layer(self, document):
        node = self.layer(document)
        if node.type() != "paintlayer" or node.locked() or not node.visible():
            raise CommandError("Active layer must be an unlocked visible paint layer")
        return node

    def rgba_u8(self, document, node=None):
        source = node if node is not None else document
        if source.colorModel() != "RGBA" or source.colorDepth() != "U8":
            raise CommandError("Raw BGRA operations require RGBA/U8")

    def srgb_components(self, source: ManagedColor) -> tuple[int, int, int, int]:
        model, depth, profile = source.colorModel(), source.colorDepth(), source.colorProfile()
        if (SRGB_PROFILE not in self.app.profiles("RGBA", "U8")
                or profile not in self.app.profiles(model, depth)):
            raise CommandError("Source or standard sRGB color profile is unavailable")
        converted = ManagedColor(model, depth, profile)
        converted.setComponents(source.components())
        if not converted.setColorSpace("RGBA", "U8", SRGB_PROFILE):
            raise CommandError("Color conversion to standard sRGB failed")
        red, green, blue, alpha = (max(0, min(255, round(value * 255)))
                                   for value in converted.componentsOrdered())
        return red, green, blue, alpha

    def preview_brush(self, params, checkpoint):
        from . import brushes, proof
        from .brush_state import resolve_preset
        from .preview import export_preview, _preview_path
        names = params.get("presets")
        if names:
            resources = self.app.resources("preset")
            for name in names:
                resolve_preset(resources, name, True)
        original = self.document()
        previous = self.view()
        window = self.app.activeWindow()
        path = _preview_path(self.output_dir, params["filename"])
        if original.fileName() and os.path.realpath(original.fileName()) == str(path.resolve()):
            raise CommandError("Preview cannot overwrite the source document")
        sample = self.app.createDocument(512, 160, "Brush preview", "RGBA", "U8", SRGB_PROFILE, 120.0)
        if sample is None:
            raise CommandError("Could not create brush preview")
        def layer():
            node = sample.createNode("Sample", "paintlayer")
            if params["scene"] == "deform":
                brushes.seed_grid(node, params["colors"])
            if not sample.rootNode().addChildNode(node, None):
                raise CommandError("Could not attach sample layer")
            sample.setActiveNode(node)
            return node

        try:
            first = layer()
            view = window.addView(sample)
            if view is None or self.app.activeDocument() != sample:
                raise CommandError("Could not activate sample view")
            if names:
                def swatches():
                    for index, name in enumerate(names):
                        if self.batch_context:
                            self.batch_context.check_request()
                        else:
                            checkpoint()
                        node = layer() if index else first
                        self.check_focus(sample, view, (node,))
                        state = brushes.sample(self, sample, node, view, dict(params, preset=name, exact_match=True))
                        if state["preset"] != name:
                            raise CommandError(f"Could not activate preset: {name}")
                        sample.waitForDone()
                        yield node
                        node.setVisible(False)
                result = proof.brush_sheet(path, names, swatches())
                return {"status": "ok", **result}
            state = brushes.sample(self, sample, first, view, params)
            result = export_preview(sample, params["filename"], output_dir=self.output_dir)
            return {"status": "ok", **result, **state}
        finally:
            sample.setModified(False)
            sample.close()
            if self.app.activeDocument() != original:
                window.showView(previous)

    def native_path(self, document, node, path, params, *, filled=False, outline=True):
        with temporary_brush(self.app, document, node, self.view(), params):
            return self._paint_path(node, path, filled=filled, outline=outline)

    @staticmethod
    def _paint_path(node, path, *, filled=False, outline=True):
        node.paintPath(path, "ForegroundColor" if outline else "None", "ForegroundColor" if filled else "None")
        return {"status": "ok", "engine": "native", "mode": "path", "native_calls": 1,
                "undo_steps": 1, "undo_steps_verified": False, "undo_steps_note": UNDO_STEPS_NOTE,
                "fidelity_warning": None}

    def stroke(self, command, checkpoint):
        document = self.document()
        node = self.paint_layer(document)
        view = self.view()
        batch = self.batch_context
        calls = 0
        try:
            with brush_settings(self.app, node, view, command.params) as original:
                while True:
                    params = command.params
                    with finish_stroke(document):
                        if not command.samples:
                            path = build_path(params["points"], smooth=params["smooth"], curve=params["curve"])
                            result = self._paint_path(node, path)
                        else:
                            for first, second in zip(command.samples, command.samples[1:]):
                                checkpoint()
                                self.check_focus(document, view, (node,))
                                node.paintLine(QPoint(round(first[0]), round(first[1])), QPoint(round(second[0]), round(second[1])), first[2], second[2], "ForegroundColor")
                                calls += 1
                                if calls % 32 == 0:
                                    document.waitForDone()
                                    self.check_focus(document, view, (node,))
                    if command.samples:
                        self.check_focus(document, view, (node,))
                        result = {"status": "ok", "engine": "native", "mode": "pressure_segments", "native_calls": calls,
                                  "undo_steps": calls, "undo_steps_verified": False, "undo_steps_note": UNDO_STEPS_NOTE,
                                  "fidelity_warning": "Separate native strokes with integer coordinates; not continuous-smudge parity"}
                    if not batch or not batch.advance_stroke(result):
                        break
                    calls = 0
                    # Stay inside the same named context and paint_target, but validate each new child.
                    try:
                        checkpoint()
                        command = self.resolve_geometry(batch.child(), batch.command.context)
                        self._ink_bounds(command, original.size)
                        self.document()
                        self.paint_layer(document)
                        if params["layer_id"] is not None:
                            self.check_unlocked(node)
                        frame = params["frame"]
                        if frame is not None and (document.currentTime() != frame or not node.hasKeyframeAtTime(frame)):
                            raise CommandError("Target frame changed before next stroke")
                        self.check_focus(document, view, (node,))
                    except (CommandError, RuntimeError, ValueError, TypeError) as error:
                        return {"error": str(error), "execution_started": False, "outcome_uncertain": False, "retry_safe": True}
            if command.samples:
                self.check_focus(document, view, (node,))
            return result
        except (CommandError, RuntimeError, ValueError, TypeError) as error:
            if not command.samples:
                raise
            return {"error": str(error), "engine": "native", "mode": "pressure_segments",
                    "native_calls": calls, "undo_steps": calls, "undo_steps_verified": False,
                    "undo_steps_note": UNDO_STEPS_NOTE, "outcome_uncertain": True,
                    "retry_safe": False, "fidelity_warning": "Earlier segments may remain; failing native call outcome is unverified"}

    def generated(self, document, params):
        view = self.view()
        target = self.layer(document)
        parent = target.parentNode()
        if parent is None or parent.locked() or not parent.visible():
            raise CommandError("Target requires an unlocked visible parent")
        self.rgba_u8(document)
        profile = document.colorProfile()
        profiles = self.app.profiles("RGBA", "U8")
        if SRGB_PROFILE not in profiles or profile not in profiles:
            raise CommandError("Document or standard sRGB color profile is unavailable")
        rgba = color(params["color"]).getRgb() if params["color"] is not None else self.srgb_components(view.foregroundColor())
        end = color(params["gradient_end_color"]).getRgb() if params.get("gradient_end_color") else None
        patch = polygon_patch(params["points"], document.width(), document.height(), color=rgba,
                              smooth=params["smooth"], feather=params["feather"], gradient_end_color=end,
                              gradient_type=params.get("gradient_type", "linear"), direction=params.get("direction", 0))
        if patch is None:
            return {"status": "ok", "mode": "generated_layer", "layer_id": None, "changed": False}
        x, y, width, height, pixels = patch
        selected = document.selection()
        if selected is not None:
            pixels = apply_selection_bgra(pixels, selected.pixelData(x, y, width, height))
        layer = document.createNode("Generated Polygon", "paintlayer")
        self.rgba_u8(document, layer)
        if not layer.setColorSpace("RGBA", "U8", SRGB_PROFILE):
            raise CommandError("Detached generated layer conversion to standard sRGB failed")
        if not layer.setPixelData(pixels, x, y, width, height):
            raise CommandError("Detached generated pixel write failed")
        if not layer.setColorSpace("RGBA", "U8", profile):
            raise CommandError("Detached generated layer conversion to document profile failed")
        if not parent.addChildNode(layer, target):
            raise CommandError("Generated layer attachment failed")
        document.refreshProjection()
        document.waitForDone()
        try:
            self.check_focus(document, view, (target, layer))
            if document.activeNode() != layer:
                document.setActiveNode(layer)
            if self.batch_context is not None:
                self.batch_context.accept_context(document, layer)
        except CommandError as error:
            return {"error": f"Generated layer attached, but execution stopped: {error}",
                    "layer_id": _node_id(layer), "target_layer_id": _node_id(target),
                    "independent_layer": True, "execution_started": True,
                    "outcome_uncertain": True, "retry_safe": False}
        return {"status": "ok", "mode": "generated_layer", "layer_id": _node_id(layer),
                "target_layer_id": _node_id(target), "independent_layer": True,
                "history": "native layer attachment; target pixels and identity unchanged"}

    def select_path(self, document, path, combine_mode):
        box = path.boundingRect().toAlignedRect()
        box = box.intersected(QRectF(0, 0, document.width(), document.height()).toAlignedRect())
        x, y, width, height = box.x(), box.y(), box.width(), box.height()
        selected = Selection()
        if width > 0 and height > 0:
            if width * height > MAX_PIXELS:
                raise CommandError("Selection exceeds 4M pixel budget")
            image = QImage(width, height, QImage.Format_ARGB32)
            image.fill(0)
            painter = QPainter(image)
            try:
                from PyQt5.QtCore import Qt
                painter.setRenderHint(QPainter.Antialiasing)
                painter.translate(-x, -y)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(255, 255, 255))
                painter.drawPath(path)
            finally:
                painter.end()
            selected.setPixelData(image.constBits().asstring(image.sizeInBytes())[3::4], x, y, width, height)
        from .studio import combine
        selected = combine(document, selected, combine_mode)
        return {"status": "ok", "bbox": [selected.x(), selected.y(), selected.width(), selected.height()]}

    def layer_info(self, node) -> Result:
        return {"layer_id": _node_id(node), "name": node.name(), "type": node.type(),
                "opacity": node.opacity() / 255, "visible": node.visible(), "blending_mode": node.blendingMode(),
                "preserve_alpha": node.alphaLocked() if node.type() == "paintlayer" else None,
                "locked": node.locked(), "inherit_alpha": node.inheritAlpha(),
                 "parent_id": _node_id(node.parentNode()) if node.parentNode() else None}

    @staticmethod
    def check_unlocked(node, moving=None):
        while node is not None:
            if node == moving:
                raise CommandError("Cannot move a group into its descendant")
            if node.locked():
                raise CommandError("Layer or ancestor is locked")
            node = node.parentNode()

    @staticmethod
    def attach(document, node, parent, above):
        if not parent.addChildNode(node, above):
            raise CommandError("Native layer attachment failed")
        document.waitForDone()
        siblings = parent.childNodes()
        index = siblings.index(above) + 1 if above else len(siblings) - 1
        if not siblings or index >= len(siblings) or siblings[index] != node:
            raise CommandError("Native layer placement could not be verified")

    def relocate(self, document, node, parent, above):
        # addChildNode requires a detached node. Keep the original handle and
        # position so a failed attachment need not leave the artwork detached.
        old = node.parentNode()
        siblings = old.childNodes()
        index = siblings.index(node)
        previous = siblings[index - 1] if index else None
        if old == parent and (previous == above if above else index == len(siblings) - 1):
            return
        if not node.remove():
            raise CommandError("Native layer removal failed")
        try:
            document.waitForDone()
            self.attach(document, node, parent, above)
        except Exception as error:
            if node.parentNode() is None:
                self.attach(document, node, old, previous)
                raise CommandError("Move failed; layer reattached to source parent. Verify order") from error
            raise

    def organize(self, command: Command) -> Result:
        document = self.document()
        view = self.view()
        root = document.rootNode()
        active = document.activeNode()
        params = command.params
        action = command.action
        source = self.layer(document, params["layer_id"]) if "layer_id" in params else None
        if source is not None:
            if source == root or not source.parentNode() or source.type() not in ("paintlayer", "grouplayer"):
                raise CommandError("Expected an attached paint layer or group, not the root")
            self.check_unlocked(source)
        if action is Action.UNGROUP:
            if source.type() != "grouplayer":
                raise CommandError("Ungroup requires a group")
            parent = source.parentNode()
            children = source.childNodes()
            for child in children:
                if child.type() not in ("paintlayer", "grouplayer") or child.locked():
                    raise CommandError("Ungroup requires unlocked paint layers or groups; masks cannot be lifted")
            anchor = source
            for child in children:
                self.relocate(document, child, parent, anchor)
                anchor = child
            if source.childNodes() or not source.remove():
                raise CommandError("Could not remove empty group; verify layer tree")
            document.waitForDone()
            node = children[-1] if children else document.activeNode()
            result = {"ungrouped_layer_id": params["layer_id"],
                      "child_ids": [_node_id(child) for child in children]}
        else:
            target = source or active
            if params["above_id"]:
                above = self.layer(document, params["above_id"])
            elif params["parent_id"] or target == root:
                above = None
            else:
                above = target
            if params["parent_id"]:
                parent = root if params["parent_id"] == "root" else self.layer(document, params["parent_id"])
            else:
                parent = above.parentNode() if above else root
            if not parent or parent.type() != "grouplayer" or (above and above.parentNode() != parent):
                raise CommandError("Expected a group parent and a sibling in that group")
            self.check_unlocked(parent, source if action is Action.MOVE_LAYER else None)
            if action is Action.MOVE_LAYER:
                node = source
                self.relocate(document, node, parent, above)
            else:
                if action is Action.DUPLICATE_LAYER:
                    node = source.duplicate()
                    if node is None:
                        raise CommandError("Native duplication failed")
                    node.setName(params["name"] or source.name() + " copy")
                elif action is Action.CREATE_GROUP:
                    node = document.createGroupLayer(params["name"])
                else:
                    node = document.createNode(params["name"], "paintlayer")
                    node.setBlendingMode(params["blending_mode"])
                    node.setInheritAlpha(params["inherit_alpha"])
                    node.setOpacity(round(params["opacity"] * 255))
                    node.setLocked(params["locked"])
                self.attach(document, node, parent, above)
            result = self.layer_info(node)
        self.check_focus(document, view, (active, node, None, parent))
        if node is not None and node != root:
            document.setActiveNode(node)
        if self.batch_context is not None:
            self.batch_context.accept_context(document, node)
        document.waitForDone()
        current = document.activeNode()
        return {"status": "ok", **result, "active_layer_id": _node_id(current) if current else None}

    def layer_operation(self, command: Command) -> Result:
        try:
            document = self.document()
            view = self.view()
            node = self.layer(document, command.params["layer_id"])
            parent = node.parentNode()
            if parent is None or node == document.rootNode():
                raise CommandError("Root or detached nodes cannot be removed or merged")
            if node.locked() or parent.locked():
                raise CommandError("Layer and parent must be unlocked")
            before = parent.childNodes()
            if node not in before:
                raise CommandError("Layer is not attached")
            index = before.index(node)
            lower = before[index - 1] if index else None
            if command.action is Action.MERGE_DOWN and (lower is None or lower.locked()):
                raise CommandError("Merge requires an unlocked lower sibling")
            active = document.activeNode()
            self.check_focus(document, view, (active,))
        except CommandError as error:
            return {"error": str(error), "execution_started": False,
                    "outcome_uncertain": False, "retry_safe": True}
        layer_id = _node_id(node)
        try:
            match command.action:
                case Action.DELETE_LAYER:
                    cursor = active
                    while cursor is not None and cursor != node:
                        cursor = cursor.parentNode()
                    loses_focus = cursor == node
                    survivor = active
                    upper = before[index + 1] if index + 1 < len(before) else None
                    if loses_focus:
                        survivor = lower or upper or (parent if parent != document.rootNode() else None)
                    removed = node.remove()
                    document.waitForDone()
                    if not removed:
                        raise CommandError("Native layer removal failed; outcome unverified")
                    self.check_focus(document, view, (active, lower, upper, survivor, None,
                                                     document.rootNode() if survivor is None else survivor)
                                     if loses_focus else (active,))
                    current = document.activeNode()
                    if loses_focus and current is not None and current in (lower, upper, survivor):
                        survivor = current
                    if survivor is not None:
                        survivor = self.layer(document, _node_id(survivor))
                    if survivor is not None and current != survivor:
                        document.setActiveNode(survivor)
                    if self.batch_context is not None:
                        self.batch_context.accept_context(document, survivor if survivor is not None else current)
                    return {"status": "ok", "deleted_layer_id": layer_id,
                            "active_layer_id": _node_id(survivor) if survivor else None}
                case Action.MERGE_DOWN:
                    document.setActiveNode(node)
                    if self.batch_context is not None:
                        self.batch_context.accept_context(document, node)
                    returned = node.mergeDown()
                    document.waitForDone()
                    after = parent.childNodes()
                    if (len(after) != len(before) - 1 or node in after
                            or after[:index - 1] != before[:index - 1]
                            or after[index:] != before[index + 1:]):
                        raise CommandError("Merge outcome unverified; sibling replacement was not confirmed")
                    merged = after[index - 1]
                    if merged in before and merged != lower:
                        raise CommandError("Merge outcome ambiguous; expected lower sibling was not replaced")
                    if returned is not None and returned in after:
                        if returned != merged:
                            raise CommandError("Merge returned an unexpected attached layer; outcome ambiguous")
                        merged = after[after.index(returned)]
                    self.check_focus(document, view, (node, lower, merged, None))
                    document.setActiveNode(merged)
                    if self.batch_context is not None:
                        self.batch_context.accept_context(document, merged)
                    return {"status": "ok", **self.layer_info(merged), "merged_layer_id": layer_id,
                            "active_layer_id": _node_id(merged)}
                case unreachable:
                    assert_never(unreachable)
        except (CommandError, RuntimeError, ValueError, TypeError) as error:
            return {"error": str(error), "layer_id": layer_id, "execution_started": True,
                    "outcome_uncertain": True, "retry_safe": False}

    def dispatch(self, command: Command, checkpoint: Callable[[], None]) -> Result:
        params = command.params
        match command.action:
            case Action.BATCH | Action.DRAW | Action.LIST_TABS | Action.SWITCH_TAB | Action.DIFF:
                raise CommandError("Drawing and batch execution require a prepared cursor")
            case Action.PLAYBACK | Action.KEYFRAME | Action.ONION_SKIN:
                from .playback import execute
                return execute(self, command.action.value, params)
            case Action.EXPORT_ANIMATION:
                from .render import export_animation
                return export_animation(self, params, checkpoint)
            case (Action.GET_TIMELINE | Action.SET_TIMELINE | Action.CREATE_TRACK | Action.SEEK | Action.REVIEW_FRAMES
                  | Action.COPY_FRAME | Action.LABEL_FRAMES | Action.SET_CURVE | Action.GET_CURVE | Action.MAKE_UNIQUE):
                from .animation import execute
                return execute(self, command.action.value, params, checkpoint)
            case Action.MODIFY_SELECTION:
                from .studio import modify
                return modify(self.document(), params)
            case Action.TRANSFORM_LAYER:
                from .studio import transform
                document = self.document()
                node = self.layer(document, params["layer_id"])
                self.check_unlocked(node)
                return transform(document, node, params)
            case Action.NEW_CANVAS:
                window = self.app.activeWindow()
                if window is None:
                    raise CommandError("No active window")
                if SRGB_PROFILE not in self.app.profiles("RGBA", "U8"):
                    raise CommandError("Standard sRGB color profile is unavailable")
                document = self.app.createDocument(params["width"], params["height"], params["name"], "RGBA", "U8", SRGB_PROFILE, 120.0)
                if document is None:
                    raise CommandError("Could not create document")
                root = document.rootNode()
                initial = root.childNodes()
                background = document.createNode("Background", "paintlayer")
                red, green, blue, alpha = color(params["background"]).getRgb()
                if alpha and not background.setPixelData(bytes((blue, green, red, alpha)) * (params["width"] * params["height"]), 0, 0, params["width"], params["height"]):
                    raise CommandError("Detached background write failed")
                if not root.addChildNode(background, None):
                    raise CommandError("Background attachment failed")
                layer = document.createNode("paint", "paintlayer")
                if not root.addChildNode(layer, background):
                    raise CommandError("Paint layer attachment failed")
                for default in initial:
                    if not default.remove():
                        raise CommandError("Could not remove initial canvas layer")
                document.setActiveNode(layer)
                view = window.addView(document)
                if self.batch_context is not None:
                    self.batch_context.accept_context(document, layer, view=view)
                document.refreshProjection()
                document.waitForDone()
                return {"status": "ok", "width": document.width(), "height": document.height(), "name": document.name()}
            case Action.SET_COLOR | Action.SET_BRUSH | Action.GET_CURRENT_BRUSH:
                view = self.view()
                if command.action is not Action.GET_CURRENT_BRUSH:
                    apply_brush(self.app, view, params)
                if command.action is Action.SET_COLOR:
                    return {"status": "ok", "color": params["color"]}
                return {"status": "ok", **BrushState.capture(view).describe()}
            case Action.PREVIEW_BRUSH:
                return self.preview_brush(params, checkpoint)
            case Action.LIST_BRUSHES | Action.LIST_RESOURCES | Action.RUN_EXTENSION:
                raise CommandError("Catalog commands require the live application")
            case Action.OPEN_FILE:
                window = self.app.activeWindow()
                if window is None:
                    raise CommandError("No active window")
                document = self.app.openDocument(params["path"])
                if document is None:
                    raise CommandError("Failed to open file")
                view = window.addView(document)
                if self.batch_context is not None:
                    self.batch_context.accept_context(document, document.activeNode(), view=view)
                document.waitForDone()
                return {"status": "ok", "path": params["path"], "name": document.name(), "width": document.width(), "height": document.height()}
            case Action.UNDO | Action.REDO:
                document = self.document()
                action = self.app.action("edit_" + command.action.value)
                if action is None or not action.isEnabled():
                    raise CommandError("History action unavailable")
                action.trigger()
                document.waitForDone()
                if self.batch_context is not None:
                    self.batch_context.accept_context(document, document.activeNode())
                return {"status": "ok", "requested": command.action.value, "history_verified": False,
                        "warning": "Native history request issued; enabled QAction does not prove a history change"}
            case Action.SAVE:
                document = self.document()
                batchmode = document.batchmode()
                kra = params["path"].lower().endswith(".kra")
                original_filename = document.fileName() if kra else None
                completed = False
                try:
                    document.setBatchmode(True)
                    saved = document.saveAs(params["path"]) if kra else document.exportImage(params["path"], InfoObject())
                    document.waitForDone()
                    if not saved or not os.path.isfile(params["path"]):
                        raise CommandError("Save/export failed")
                    completed = True
                finally:
                    try:
                        if kra and not completed:
                            document.setFileName(original_filename)
                    finally:
                        document.setBatchmode(batchmode)
                return {"status": "ok", "path": params["path"]}
            case Action.GET_CANVAS:
                from .preview import export_preview
                document = self.document()
                sheet = params["regions"] or params["reference"] or params["mode"] == "layers"
                if params["mirror"] or sheet or params["scale"] != 1:
                    from .proof import render
                    result = render(document, params, self.output_dir)
                else:
                    result = export_preview(document, params["filename"], output_dir=self.output_dir,
                                            show_grid=params["show_grid"], grid_spacing=params["grid_spacing"],
                                            diff_with_reference=params["diff_with_reference"])
                if not sheet and not params["mirror"]:
                    result["mapping"] = {"viewport": [0, 0, document.width(), document.height()],
                                         "coordinate_space": [result["width"], result["height"]]}
                return {"status": "ok", **result}
            case Action.GET_CANVAS_REGION:
                from .preview import export_region, attach_mapping
                document = self.document()
                document.waitForDone()
                layer_id = params["layer_id"]
                node = document.rootNode() if layer_id is None else self.layer(document, layer_id)
                source = document if layer_id is None else node
                self.rgba_u8(source)
                if source.colorProfile() != SRGB_PROFILE:
                    raise CommandError("Region previews require standard sRGB; use get_canvas for other profiles")
                result = export_region(document, node, output_dir=self.output_dir, **params)
                if not params["mirror"]:
                    attach_mapping(result, [params[k] for k in ("x", "y", "width", "height")])
                return {"status": "ok", **result}
            case Action.GET_COLOR_AT:
                document = self.document()
                self.rgba_u8(document)
                if not 0 <= params["x"] < document.width() or not 0 <= params["y"] < document.height():
                    raise CommandError("Pixel is outside canvas")
                pixel = bytes(document.rootNode().projectionPixelData(params["x"], params["y"], 1, 1))
                if len(pixel) != 4:
                    raise CommandError("Could not read pixel")
                profile = document.colorProfile()
                if profile not in self.app.profiles("RGBA", "U8"):
                    raise CommandError("Document color profile is unavailable")
                sampled = ManagedColor("RGBA", "U8", profile)
                sampled.setComponents([value / 255 for value in pixel])
                red, green, blue, _converted_alpha = self.srgb_components(sampled)
                alpha = pixel[3]
                return {"status": "ok", "color": f"#{red:02x}{green:02x}{blue:02x}", "r": red, "g": green, "b": blue, "a": alpha}
            case Action.STROKE:
                return self.stroke(command, checkpoint)
            case Action.FILL_POLYGON | Action.GRADIENT_POLYGON:
                document = self.document()
                if command.action is Action.GRADIENT_POLYGON or params["feather"] > 0:
                    return self.generated(document, params)
                return self.native_path(document, self.paint_layer(document), build_path(params["points"], smooth=params["smooth"], closed=True), params, filled=True, outline=False)
            case Action.FILL | Action.DRAW_SHAPE | Action.CLEAR | Action.FILL_SELECTION:
                document = self.document()
                node = self.paint_layer(document)
                path = QPainterPath()
                match command.action:
                    case Action.FILL:
                        path.addEllipse(QRectF(params["x"] - params["radius"], params["y"] - params["radius"], params["radius"] * 2, params["radius"] * 2))
                        return self.native_path(document, node, path, params, filled=True, outline=False)
                    case Action.DRAW_SHAPE:
                        match params["shape"]:
                            case "rectangle":
                                path.addRect(QRectF(params["x"], params["y"], params["width"], params["height"]))
                            case "ellipse":
                                path.addEllipse(QRectF(params["x"], params["y"], params["width"], params["height"]))
                            case "line":
                                path.moveTo(params["x"], params["y"])
                                path.lineTo(params["x2"] if params["x2"] is not None else params["x"] + params["width"], params["y2"] if params["y2"] is not None else params["y"] + params["height"])
                        filled = params["shape"] != "line" and params["fill"]
                        outline = params["shape"] == "line" or params["stroke"] or not filled
                        return self.native_path(document, node, path, {**params, "size": params["line_width"]}, filled=filled, outline=outline)
                    case Action.CLEAR | Action.FILL_SELECTION:
                        if command.action is Action.FILL_SELECTION and document.selection() is None:
                            raise CommandError("No active selection")
                        if params.get("erase"):
                            if node.alphaLocked():
                                raise CommandError("Cannot erase an alpha-locked layer")
                            selected = document.selection()
                            if selected.width() <= 0 or selected.height() <= 0:
                                raise CommandError("Selection is empty")
                            clear = self.app.action("clear")
                            if clear is None or not clear.isEnabled():
                                raise CommandError("Clear selection action unavailable")
                            clear.trigger()
                            document.waitForDone()
                            return {"status": "ok"}
                        path.addRect(QRectF(0, 0, document.width(), document.height()))
                        result = self.native_path(document, node, path, params, filled=True, outline=False)
                        result["semantics"] = "Native foreground fill respecting active selection, opacity and alpha lock; not a raw pixel replacement"
                        return result
                    case unreachable:
                        assert_never(unreachable)
            case Action.CREATE_LAYER | Action.CREATE_GROUP | Action.MOVE_LAYER | Action.DUPLICATE_LAYER | Action.UNGROUP:
                return self.organize(command)
            case Action.SET_LAYER_PROPERTIES:
                document = self.document()
                node = self.layer(document, params["layer_id"])
                if params["preserve_alpha"] is not None and node.type() != "paintlayer":
                    raise CommandError("Alpha lock requires paint layer")
                if params["name"] is not None:
                    node.setName(params["name"])
                if params["opacity"] is not None:
                    node.setOpacity(round(params["opacity"] * 255))
                if params["visible"] is not None:
                    node.setVisible(params["visible"])
                if params["blending_mode"] is not None:
                    node.setBlendingMode(params["blending_mode"])
                if params["preserve_alpha"] is not None:
                    node.setAlphaLocked(params["preserve_alpha"])
                if params["inherit_alpha"] is not None:
                    node.setInheritAlpha(params["inherit_alpha"])
                if params["locked"] is not None:
                    node.setLocked(params["locked"])
                document.refreshProjection()
                document.waitForDone()
                return {"status": "ok", **self.layer_info(node)}
            case Action.DELETE_LAYER | Action.MERGE_DOWN:
                return self.layer_operation(command)
            case Action.LIST_LAYERS:
                document = self.document()
                layers = []
                def visit(parent):
                    for child in parent.childNodes():
                        layers.append(self.layer_info(child))
                        if params["bounds"]:
                            layers[-1]["bounds"] = list(child.bounds().getRect())
                        visit(child)
                visit(document.rootNode())
                return {"status": "ok", "layers": layers, "root_id": _node_id(document.rootNode()),
                        "active_layer_id": _node_id(document.activeNode()) if document.activeNode() else None}
            case Action.SET_ACTIVE_LAYER:
                document = self.document()
                node = self.layer(document, params["layer_id"])
                document.setActiveNode(node)
                if self.batch_context is not None:
                    self.batch_context.accept_context(document, node)
                return {"status": "ok", "layer_id": _node_id(node)}
            case Action.SELECT_RECT | Action.SELECT_ELLIPSE | Action.SELECT_POLYGON:
                document = self.document()
                path = QPainterPath()
                match command.action:
                    case Action.SELECT_RECT:
                        path.addRect(QRectF(params["x"], params["y"], params["width"], params["height"]))
                    case Action.SELECT_ELLIPSE:
                        path.addEllipse(QRectF(params["x"], params["y"], params["width"], params["height"]))
                    case Action.SELECT_POLYGON:
                        path = build_path(params["points"], smooth=params["smooth"], closed=True)
                    case unreachable:
                        assert_never(unreachable)
                return self.select_path(document, path, params["combine"])
            case Action.SELECT_BY_ALPHA:
                document = self.document()
                node = self.layer(document)
                self.rgba_u8(document, node)
                box = node.bounds().intersected(QRectF(0, 0, document.width(), document.height()).toAlignedRect())
                width, height = box.width(), box.height()
                if width * height > MAX_PIXELS:
                    raise CommandError("Alpha selection exceeds 4M pixels")
                selected = Selection()
                if width > 0 and height > 0:
                    pixels = bytes(node.pixelData(box.x(), box.y(), width, height))
                    if len(pixels) != width * height * 4:
                        raise CommandError("Incomplete alpha pixels")
                    mask = bytes(255 if alpha >= params["threshold"] else 0 for alpha in pixels[3::4])
                    selected.setPixelData(mask, box.x(), box.y(), width, height)
                from .studio import combine
                selected = combine(document, selected, params["combine"])
                return {"status": "ok", "bbox": [selected.x(), selected.y(), selected.width(), selected.height()]}
            case Action.DESELECT:
                self.document().setSelection(None)
                return {"status": "ok"}
            case unreachable:
                assert_never(unreachable)
