"""Validated command execution on Krita's GUI thread.

Generated pixels are written only to detached nodes, never to existing artwork.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from enum import Enum
import math
import os
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Final, Mapping, TypeAlias, assert_never

from PyQt5.QtCore import QPoint, QRectF
from PyQt5.QtGui import QColor, QImage, QPainter, QPainterPath
from krita import InfoObject, ManagedColor, Selection

from .bridge import CommandError, Json, Result
from .rendering import MAX_CHORD, MAX_PIXELS, apply_selection_bgra, build_path, polygon_patch, sample_stroke

if TYPE_CHECKING:
    from krita import Document, Node, View


def _node_id(node) -> str:
    return node.uniqueId().toString().strip("{}")


class Action(Enum):
    CONTEXT = "context"
    TRANSFORM_LAYER = "transform_layer"
    MODIFY_SELECTION = "modify_selection"
    NEW_CANVAS = "new_canvas"
    SET_COLOR = "set_color"
    SET_BRUSH = "set_brush"
    PREVIEW_BRUSH = "preview_brush"
    DRAW = "draw"
    STROKE = "stroke"
    FILL = "fill"
    DRAW_SHAPE = "draw_shape"
    GET_CANVAS = "get_canvas"
    GET_CANVAS_REGION = "get_canvas_region"
    UNDO = "undo"
    REDO = "redo"
    CLEAR = "clear"
    SAVE = "save"
    OPEN_FILE = "open_file"
    GET_COLOR_AT = "get_color_at"
    LIST_BRUSHES = "list_brushes"
    GET_CURRENT_BRUSH = "get_current_brush"
    FILL_POLYGON = "fill_polygon"
    GRADIENT_POLYGON = "gradient_polygon"
    CREATE_LAYER = "create_layer"
    CREATE_GROUP = "create_group"
    MOVE_LAYER = "move_layer"
    DUPLICATE_LAYER = "duplicate_layer"
    UNGROUP = "ungroup"
    SET_LAYER_PROPERTIES = "set_layer_properties"
    LIST_LAYERS = "list_layers"
    SET_ACTIVE_LAYER = "set_active_layer"
    DELETE_LAYER = "delete_layer"
    MERGE_DOWN = "merge_down"
    SELECT_RECT = "select_rect"
    SELECT_ELLIPSE = "select_ellipse"
    SELECT_POLYGON = "select_polygon"
    SELECT_BY_ALPHA = "select_by_alpha"
    DESELECT = "deselect"
    FILL_SELECTION = "fill_selection"
    BATCH = "batch"


Value: TypeAlias = Json | tuple[tuple[float, ...], ...]
MAX_NATIVE_CALLS: Final = 1024
SRGB_PROFILE: Final = "sRGB-elle-V2-srgbtrc.icc"
BLENDS: Final = ("normal", "multiply", "screen", "add", "overlay")
UNDO_STEPS_NOTE: Final = "undo_steps is an expected maximum based on completed native calls, not observed history; no-op paths and integer rounding can produce fewer undo entries"
BRUSH_DEFAULTS: Final = dict(preset=None, size=None, opacity=None, flow=None, rotation=None,
                            eraser=None, exact_match=False)
DEFAULTS: Final = {
    Action.TRANSFORM_LAYER: dict(layer_id=None, translate=None, rotate=None, scale=None, shear=None, crop=None),
    Action.MODIFY_SELECTION: dict(operation=None, radius=None, x=None, y=None),
    Action.NEW_CANVAS: dict(width=800, height=600, name="New Canvas", background="#1a1a2e"),
    Action.SET_COLOR: dict(color="#ffffff"),
    Action.SET_BRUSH: BRUSH_DEFAULTS,
    Action.PREVIEW_BRUSH: dict(**BRUSH_DEFAULTS, filename="brush.png", color=None),
    Action.STROKE: dict(**BRUSH_DEFAULTS, points=None, pressure=1, color=None,
                        smooth=True, curve=None, taper_start=0, taper_end=0, preserve_alpha=False),
    Action.FILL: dict(x=0, y=0, radius=50),
    Action.DRAW_SHAPE: dict(shape="rectangle", x=0, y=0, width=100, height=100,
                            fill=True, stroke=False, x2=None, y2=None, line_width=2),
    Action.GET_CANVAS_REGION: dict(x=None, y=None, width=None, height=None, layer_id=None, filename="region.png"),
    Action.GET_CANVAS: dict(filename="canvas.png", show_grid=False, grid_spacing=100,
                            diff_with_reference=None),
    Action.UNDO: {}, Action.REDO: {}, Action.CLEAR: dict(color="#1a1a2e"),
    Action.SAVE: dict(path=None), Action.OPEN_FILE: dict(path=None),
    Action.GET_COLOR_AT: dict(x=0, y=0), Action.LIST_BRUSHES: dict(filter="", limit=50),
    Action.GET_CURRENT_BRUSH: {},
    Action.FILL_POLYGON: dict(points=None, color=None, smooth=True, feather=0, preserve_alpha=False),
    Action.GRADIENT_POLYGON: dict(points=None, color=None, gradient_end_color=None,
                                 gradient_type="linear", direction=0, smooth=True, feather=0,
                                 preserve_alpha=False),
    Action.CREATE_LAYER: dict(name="Paint Layer", blending_mode="normal", parent_id=None, above_id=None),
    Action.CREATE_GROUP: dict(name="Group", parent_id=None, above_id=None),
    Action.MOVE_LAYER: dict(layer_id=None, parent_id=None, above_id=None),
    Action.DUPLICATE_LAYER: dict(layer_id=None, name=None, parent_id=None, above_id=None),
    Action.UNGROUP: dict(layer_id=None),
    Action.SET_LAYER_PROPERTIES: dict(layer_id=None, name=None, opacity=None, visible=None,
                                     blending_mode=None, preserve_alpha=None),
    Action.LIST_LAYERS: {}, Action.SET_ACTIVE_LAYER: dict(layer_id=None),
    Action.DELETE_LAYER: dict(layer_id=None), Action.MERGE_DOWN: dict(layer_id=None),
    Action.SELECT_RECT: dict(x=None, y=None, width=None, height=None),
    Action.SELECT_ELLIPSE: dict(x=None, y=None, width=None, height=None),
    Action.SELECT_POLYGON: dict(points=None, smooth=False),
    Action.SELECT_BY_ALPHA: dict(threshold=1), Action.DESELECT: {},
    Action.FILL_SELECTION: dict(color=None, preserve_alpha=False, erase=False),
    Action.BATCH: dict(commands=None),
    Action.CONTEXT: dict(operation=None, name=None, layer_id=None, coordinate_space=None, scale_brush_size=None),
}


PAINT = {Action.STROKE, Action.FILL_POLYGON, Action.GRADIENT_POLYGON, Action.DRAW_SHAPE,
         Action.FILL_SELECTION, Action.CLEAR, Action.FILL}
POINT_ACTIONS = {Action.STROKE, Action.FILL_POLYGON, Action.GRADIENT_POLYGON, Action.SELECT_POLYGON}
EXPORT = {Action.GET_CANVAS, Action.GET_CANVAS_REGION, Action.PREVIEW_BRUSH}
DEFAULTS[Action.LIST_BRUSHES].update(category=None)
DEFAULTS[Action.PREVIEW_BRUSH].update(scene="stroke", colors=None)
DEFAULTS[Action.LIST_LAYERS].update(bounds=False)
DEFAULTS[Action.CREATE_LAYER].update(locked=False, inherit_alpha=False, opacity=1)
DEFAULTS[Action.SET_LAYER_PROPERTIES].update(locked=None, inherit_alpha=None)
DEFAULTS[Action.GET_CANVAS].update(mirror=False, scale=1, regions=None, columns=2, reference=None,
                                   mode="canvas", thumbnail_size=128, offset=0, limit=16)
DEFAULTS[Action.GET_CANVAS_REGION].update(mirror=False, scale=1)
for _action in (Action.SELECT_RECT, Action.SELECT_ELLIPSE, Action.SELECT_POLYGON, Action.SELECT_BY_ALPHA):
    DEFAULTS[_action]["combine"] = "replace"
MAPPABLE = POINT_ACTIONS | {Action.SELECT_RECT, Action.SELECT_ELLIPSE, Action.GET_CANVAS,
                            Action.GET_CANVAS_REGION, Action.DRAW_SHAPE, Action.FILL,
                            Action.MODIFY_SELECTION, Action.TRANSFORM_LAYER}
for _action in PAINT:
    DEFAULTS[_action]["layer_id"] = None


@dataclass(frozen=True, slots=True)
class Command:
    action: Action
    params: Mapping[str, Value]
    children: tuple[Command, ...] = ()
    samples: tuple[tuple[float, float, float], ...] = ()
    preview: Mapping | None = None
    result_mode: str = "summary"
    alias: str | None = None
    space: tuple | None = None
    sizes: bool = False
    context: str = "default"
    use_defaults: bool = False

    def response(self, result: Result) -> Result:
        if self.result_mode == "full":
            return result
        from .responses import summarize
        return summarize(self, result)

    @property
    def is_batch(self) -> bool:
        return self.action is Action.BATCH


def number(value, name: str, low: float, high: float) -> float:
    if (type(value) not in (int, float) or not low <= value <= high
            or not math.isfinite(value)):
        raise CommandError(f"{name} must be finite in {low}..{high}")
    return value


def text(value, name: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value) or len(value) > 4096 or "\0" in value:
        raise CommandError(f"Invalid {name}")
    return value


def color(value) -> QColor:
    result = QColor(text(value, "color"))
    if not result.isValid():
        raise CommandError("Invalid color")
    return result


def viewport(values, space):
    if values is None and space is None:
        return None
    if not isinstance(values, list) or len(values) != 4 or not isinstance(space, list) or len(space) != 2:
        raise CommandError("Use viewport [x,y,w,h] with coordinate_space [w,h]")
    x, y = (number(value, "origin", -1e9, 1e9) for value in values[:2])
    w, h, sx, sy = (number(value, "extent", .001, 1e9) for value in values[2:] + space)
    return x, y, w / sx, h / sy


def preview_options(value):
    if value is False:
        return None
    if value is True:
        return {"source": "canvas"}
    if value in ("canvas", "layer", "auto"):
        return {"source": value}
    if not isinstance(value, dict) or set(value) - {"region", "scale", "layer_id", "mirror", "overview"}:
        raise CommandError("Expected auto, canvas, layer or preview region")
    if any(type(value.get(key, False)) is not bool for key in ("mirror", "overview")):
        raise CommandError("mirror and overview must be boolean")
    rect = value.get("region")
    if not isinstance(rect, list) or len(rect) != 4 or any(type(n) is not int for n in rect):
        raise CommandError("Expected integer preview region [x,y,w,h]")
    x, y, width, height = rect
    number(value.get("scale", 1), "scale", .1, 8)
    if min(x, y) < 0 or max(x, y) > 1e9:
        raise CommandError("Invalid preview origin")
    from .preview import validate_dimensions
    validate_dimensions(width, height)
    if "layer_id" in value:
        text(value["layer_id"], "layer_id")
    return {**value, "region": tuple(rect)}


def context_name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 64 or "\0" in value:
        raise CommandError("context must be a nonblank name of up to 64 characters")
    return value


def management(context, supplied):
    operation = supplied.get("operation")
    allowed = {"operation"}
    if operation in ("create", "update"):
        allowed.update(("layer_id", "coordinate_space", "scale_brush_size"))
    elif operation == "clone":
        allowed.add("name")
        context_name(supplied.get("name"))
    elif operation not in ("list", "get", "reset", "delete"):
        raise CommandError("Invalid context operation")
    if set(supplied) - allowed:
        raise CommandError("Invalid context operation parameters")
    if "layer_id" in supplied:
        text(supplied["layer_id"], "layer_id")
    if "coordinate_space" in supplied:
        viewport([0, 0, 1, 1], supplied["coordinate_space"])
    if type(supplied.get("scale_brush_size", False)) is not bool:
        raise CommandError("scale_brush_size must be boolean")
    return Command(Action.CONTEXT, MappingProxyType(dict(supplied, context=context)), context=context)


def prepare(raw: Json, *, nested: bool = False, mapping=None, space=None, sizes=False) -> Command:
    """Normalize multi-path inputs to independent commands before queueing."""
    if not isinstance(raw, dict) or set(raw) - {"action", "params"}:
        raise CommandError("Expected action/params object")
    try:
        action = Action(raw.get("action"))
    except (ValueError, TypeError):
        raise CommandError(f"Unknown action: {raw.get('action')}") from None
    supplied = raw.get("params", {})
    if not isinstance(supplied, dict):
        raise CommandError("Invalid or unknown parameters")
    supplied = supplied.copy()
    if nested and ("context" in supplied or action is Action.CONTEXT):
        raise CommandError("Set context only on the outer batch")
    context = context_name(supplied.pop("context", "default"))
    if action is Action.CONTEXT:
        return management(context, supplied)
    mode = "summary"
    preview = None
    if not nested and action in PAINT | {Action.LIST_LAYERS, Action.BATCH, Action.DRAW}:
        mode = supplied.pop("result_mode", mode)
        if mode not in ("summary", "full", "errors"):
            raise CommandError("Invalid result_mode")
    if not nested and action in PAINT | {Action.BATCH, Action.DRAW}:
        preview = preview_options(supplied.pop("preview", "auto" if action is Action.DRAW else False))
    if not nested and action in EXPORT:
        inline = supplied.pop("inline", True)
        if type(inline) is not bool:
            raise CommandError("inline must be boolean")
        if inline:
            preview = {"source": "export"}
    if action in MAPPABLE or action in (Action.BATCH, Action.DRAW):
        sizes = supplied.pop("scale_brush_size", sizes)
        if type(sizes) is not bool:
            raise CommandError("scale_brush_size must be boolean")
        if "viewport" in supplied or "coordinate_space" in supplied:
            size = supplied.pop("coordinate_space", None)
            rect = supplied.pop("viewport", None)
            if rect is None and size is not None:
                viewport([0, 0, 1, 1], size)
                space, mapping = tuple(size), None
            else:
                mapping, space = viewport(rect, size), None
        if sizes and not (space or mapping):
            raise CommandError("scale_brush_size requires coordinate_space")
    else:
        space = mapping = None
    if preview and mapping:
        from .coordinates import geometry
        preview = geometry(preview, mapping, False)
    if action is Action.DRAW:
        from .drawing import compile_drawing
        trial = text(supplied.pop("trial"), "trial") if "trial" in supplied else None
        if trial and (nested or "layer_id" in supplied):
            raise CommandError("trial requires a standalone draw without layer_id")
        code = supplied.pop("code", None)
        if not isinstance(code, str) or set(supplied) - {
                "preset", "color", "size", "opacity", "flow", "eraser", "layer_id", "profile"}:
            raise CommandError("draw needs code and supported brush options")
        entries = compile_drawing(code, supplied)
        if trial:
            entries.insert(0, {"action": "create_layer", "params": {"name": trial}})
        children = tuple(_prepare_one(Action(entry["action"]), entry["params"], mapping, space, sizes)
                         for entry in entries)
        _check_draw_budget(children)
        if preview and preview.get("source") == "layer" and supplied.get("layer_id"):
            preview = dict(preview, layer_id=supplied["layer_id"])
        return Command(Action.BATCH, MappingProxyType({"trial": trial}), children, preview=preview,
                       result_mode=mode, context=context, space=space, use_defaults=not (space or mapping))
    if action is Action.STROKE and "paths" in supplied:
        paths = supplied.pop("paths")
        if "points" in supplied or not isinstance(paths, list) or not paths:
            raise CommandError("Supply either points or nonempty paths")
        children = tuple(_prepare_one(action, dict(supplied, points=points), mapping, space, sizes) for points in paths)
        return Command(Action.BATCH, MappingProxyType({}), children, preview=preview, result_mode=mode,
                       space=space, context=context, use_defaults=not (space or mapping))
    if action is Action.BATCH:
        commands = supplied.get("commands")
        if nested or set(supplied) != {"commands"} or not isinstance(commands, list) or not commands:
            raise CommandError("Batch requires a nonempty command list; nested batch is forbidden")
        from .coordinates import check_references
        children = []
        defined = set()
        for raw_child in commands:
            check_references(raw_child, defined)
            entry = raw_child.copy()
            name = entry.pop("as", None)
            child = prepare(entry, nested=True, mapping=mapping, space=space, sizes=sizes)
            if name:
                child = replace(child, alias=name)
            if child.is_batch:
                children.extend(child.children)
            else:
                children.append(child)
        return Command(action, MappingProxyType({}), tuple(children), preview=preview, result_mode=mode,
                       space=space, context=context, use_defaults=not (space or mapping))
    command = _prepare_one(action, supplied, mapping, space, sizes)
    return replace(command, preview=preview, result_mode=mode, context=context) if preview or mode != "summary" or context != "default" else command


def _check_draw_budget(children):
    if sum(len(child.samples) - 1 if child.samples else 1 for child in children) > 16384:
        raise CommandError("Drawing exceeds 16384 native steps; split it or use taper instead of pressure")


def _prepare_one(action, supplied, mapping, space=None, sizes=False):
    if set(supplied) - DEFAULTS[action].keys():
        raise CommandError("Invalid or unknown parameters")
    params = DEFAULTS[action] | supplied
    for key in ("locked", "inherit_alpha", "bounds", "mirror"):
        if params.get(key) is not None and type(params[key]) is not bool:
            raise CommandError(f"{key} must be boolean")
    if params.get("combine", "replace") not in ("replace", "add", "subtract", "intersect", "xor"):
        raise CommandError("Invalid selection combination")
    if action in (Action.TRANSFORM_LAYER, Action.MODIFY_SELECTION):
        from . import studio
        studio.validate(action.value, params)
    if action is Action.PREVIEW_BRUSH:
        from . import brushes
        brushes.validate(params)
    if action is Action.LIST_BRUSHES and params["category"] not in (None, "blender", "smudge", "deform", "wet", "airbrush", "pencil", "ink", "texture"):
        raise CommandError("Unknown brush category")
    if action in (Action.GET_CANVAS, Action.GET_CANVAS_REGION):
        from . import proof
        proof.validate(action.value, params)
    if mapping:
        from .coordinates import geometry
        params = geometry(params, mapping, sizes)
    if action is Action.FILL_SELECTION and params["erase"]:
        if params["color"] is not None or params["preserve_alpha"]:
            raise CommandError("erase cannot be combined with color or preserve_alpha")
    for key, value in params.items():
        if value is None and DEFAULTS[action][key] is not None:
            raise CommandError(f"{key} must not be null")
    if params.get("rotation") is not None:
        number(params["rotation"], "rotation", -360, 360)
    for key in ("smooth", "preserve_alpha", "fill", "stroke", "show_grid", "visible", "eraser", "exact_match", "erase"):
        if key in params and params[key] is not None and type(params[key]) is not bool:
            raise CommandError(f"{key} must be boolean")
        if key in supplied and supplied[key] is None and DEFAULTS[action][key] is not None:
            raise CommandError(f"{key} must be boolean")
    for key in ("color", "background", "gradient_end_color"):
        if key in params and params[key] is not None:
            color(params[key])
    if action is Action.SET_COLOR and params["color"] is None:
        raise CommandError("color is required")
    if action is Action.GRADIENT_POLYGON and (params["color"] is None or params["gradient_end_color"] is None):
        raise CommandError("Gradient requires color and gradient_end_color")
    for key in ("x", "y", "x2", "y2", "direction"):
        if key in params and params[key] is not None:
            number(params[key], key, -1e9, 1e9)
    for key in ("width", "height", "radius", "size", "line_width", "grid_spacing"):
        if key in params and params[key] is not None:
            number(params[key], key, .01, 1_000_000)
    for key in ("opacity", "flow", "pressure", "taper_start", "taper_end"):
        if key in params and params[key] is not None:
            number(params[key], key, 0, 1)
    if "feather" in params:
        number(params["feather"], "feather", 0, 256)
    for key in ("name", "preset", "layer_id", "parent_id", "above_id", "filter"):
        if key in params and params[key] is not None:
            text(params[key], key, empty=key == "filter")
    if params.get("blending_mode") is not None and params["blending_mode"] not in BLENDS:
        raise CommandError("Unsupported blending_mode")
    if "shape" in params and params["shape"] not in ("rectangle", "ellipse", "line"):
        raise CommandError("Unsupported shape")
    if "curve" in params and params["curve"] not in (None, "linear", "bezier"):
        raise CommandError("curve must be linear, bezier or null")
    if "gradient_type" in params and params["gradient_type"] not in ("linear", "radial"):
        raise CommandError("gradient_type must be linear or radial")
    if action in (Action.SAVE, Action.OPEN_FILE):
        path = os.path.abspath(os.path.expanduser(text(params["path"], "path")))
        if not os.path.splitext(path)[1]:
            raise CommandError("File path requires an extension")
        if action is Action.OPEN_FILE and not os.path.isfile(path):
            raise CommandError("File not found")
        if action is Action.SAVE and not os.path.isdir(os.path.dirname(path)):
            raise CommandError("Output directory does not exist")
        params["path"] = path
    if action in (Action.GET_CANVAS, Action.GET_CANVAS_REGION, Action.PREVIEW_BRUSH):
        filename = text(params["filename"], "filename")
        if (len(filename) > 200 or filename.startswith(".") or any(separator in filename for separator in ("/", "\\", ":"))
                or any(ord(character) < 32 for character in filename)
                or os.path.splitext(filename)[1].lower() not in ("", ".png")):
            raise CommandError("filename must be a PNG basename")
    if action is Action.GET_CANVAS_REGION:
        from .preview import validate_dimensions
        if any(type(params[key]) is not int for key in ("x", "y", "width", "height")):
            raise CommandError("Preview region requires integer x, y, width and height")
        if min(params["x"], params["y"]) < 0:
            raise CommandError("Preview region coordinates must be nonnegative")
        validate_dimensions(params["width"], params["height"])
    if action is Action.GET_CANVAS:
        spacing = number(params["grid_spacing"], "grid_spacing", 8, 32768)
        if int(spacing) != spacing:
            raise CommandError("grid_spacing must be an integer")
        if params["diff_with_reference"] is not None:
            reference = os.path.abspath(os.path.expanduser(text(params["diff_with_reference"], "reference path")))
            if not os.path.isfile(reference):
                raise CommandError("Reference file not found")
            params["diff_with_reference"] = reference
    if action in (Action.NEW_CANVAS, Action.SELECT_RECT, Action.SELECT_ELLIPSE):
        for key in (("width", "height") if action is Action.NEW_CANVAS else ("x", "y", "width", "height")):
            if type(params[key]) is not int:
                raise CommandError(f"{key} must be an integer")
        if params["width"] * params["height"] > MAX_PIXELS:
            raise CommandError("Pixel area exceeds 4M budget")
    if action is Action.GET_COLOR_AT and any(type(params[key]) is not int for key in ("x", "y")):
        raise CommandError("Pixel coordinates must be integers")
    if action in (Action.SET_ACTIVE_LAYER, Action.DELETE_LAYER, Action.MERGE_DOWN,
                  Action.MOVE_LAYER, Action.DUPLICATE_LAYER, Action.UNGROUP) and params["layer_id"] is None:
        raise CommandError("layer_id is required")
    if action is Action.MOVE_LAYER:
        if params["parent_id"] is None:
            raise CommandError("parent_id is required")
        if params["layer_id"] in (params["parent_id"], params["above_id"]):
            raise CommandError("Cannot move a layer into or above itself")
    if action is Action.LIST_BRUSHES:
        if type(params["limit"]) is not int or not 1 <= params["limit"] <= 10000:
            raise CommandError("limit must be an integer in 1..10000")
    if action is Action.SELECT_BY_ALPHA:
        if type(params["threshold"]) is not int or not 1 <= params["threshold"] <= 255:
            raise CommandError("threshold must be an integer in 1..255")
    samples = ()
    if "points" in params:
        points = params["points"]
        minimum = 2 if action is Action.STROKE else 3
        if not isinstance(points, (list, tuple)) or not minimum <= len(points) <= 4096:
            raise CommandError(f"Expected {minimum}..4096 points")
        frozen_points = []
        for point in points:
            if not isinstance(point, (list, tuple)) or len(point) not in ((2, 3) if action is Action.STROKE else (2,)):
                raise CommandError("Expected coordinate pairs (stroke also accepts pressure triples)")
            frozen_points.append(tuple(number(value, "point", 0 if index == 2 else -1e9,
                                                1 if index == 2 else 1e9) for index, value in enumerate(point)))
        if mapping is not None:
            x, y, sx, sy = mapping
            frozen_points = [(number(x + pt[0] * sx, "mapped x", -1e9, 1e9),
                              number(y + pt[1] * sy, "mapped y", -1e9, 1e9), *pt[2:]) for pt in frozen_points]
        params["points"] = tuple(frozen_points)
        if action is not Action.STROKE and len(set(params["points"])) < 3:
            raise CommandError("Polygon requires three distinct points")
        build_path(params["points"], smooth=params["smooth"], curve=params.get("curve"),
                   closed=action is not Action.STROKE)
        if action is Action.STROKE and (params["pressure"] != 1 or params["taper_start"] or params["taper_end"]
                                        or any(len(point) == 3 and point[2] != 1 for point in params["points"])):
            knots = params["points"][::3] if params["curve"] == "bezier" else params["points"]
            minimum_length = sum(math.dist(first[:2], second[:2]) for first, second in zip(knots, knots[1:]))
            if len(knots) - 1 > MAX_NATIVE_CALLS or minimum_length > MAX_NATIVE_CALLS * MAX_CHORD:
                raise CommandError("Pressure stroke exceeds 1024 native calls")
            samples = tuple(sample_stroke(params["points"], smooth=params["smooth"], curve=params["curve"],
                                           pressure=params["pressure"], taper_start=params["taper_start"],
                                           taper_end=params["taper_end"]))
            if len(samples) - 1 > MAX_NATIVE_CALLS:
                raise CommandError("Pressure stroke exceeds 1024 native calls")
    if (action is Action.GRADIENT_POLYGON or (action is Action.FILL_POLYGON and params["feather"] > 0)) and params["preserve_alpha"]:
        raise CommandError("Generated independent layers do not support preserve_alpha")
    return Command(action, MappingProxyType(params), samples=samples, space=space, sizes=sizes,
                   use_defaults=action in MAPPABLE and not (mapping or space))


@dataclass(frozen=True, slots=True)
class BatchContext:
    document: Document | None
    view: View | None
    layer: Node | None


class BatchExecution:
    """Mutable cursor retaining one validated batch and its completed prefix."""

    def __init__(self, executor: CommandExecutor, command: Command):
        self.executor = executor
        self.children = command.children
        self.ink_bounds = None
        if "trial" in command.params:
            # Resolve document-relative pressure budgets before creating even a trial layer.
            self.children = tuple(executor.resolve_geometry(child, command.context) for child in self.children)
            _check_draw_budget(self.children)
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

    def step(self, checkpoint: Callable[[], None]) -> Result | None:
        child = self.children[len(self.results)]
        if self.command.context != "default":
            child = replace(child, context=self.command.context)
        self.check_request = checkpoint
        self.executor.batch_context = self
        try:
            if self.aliases:
                from .coordinates import resolve
                params = resolve(child.params, self.aliases)
                if params is not child.params:
                    child = replace(child, params=MappingProxyType(params))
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

    def resolve_geometry(self, command, context):
        space, sizes = command.space, command.sizes
        if command.use_defaults:
            space, sizes = self.contexts.defaults(context)
        if not space or command.action not in MAPPABLE:
            return replace(command, use_defaults=False) if command.use_defaults else command
        document = self.document()
        mapping = viewport([0, 0, document.width(), document.height()], list(space))
        mapped = _prepare_one(command.action, command.params, mapping, sizes=sizes)
        preview = command.preview
        if preview and preview.get("region"):
            from .coordinates import geometry
            preview = geometry(preview, mapping, False)
        return replace(mapped, preview=preview, context=context, alias=command.alias,
                       result_mode=command.result_mode)

    def begin(self, command: Command, checkpoint: Callable[[], None]) -> Result | BatchExecution:
        try:
            return BatchExecution(self, command) if command.is_batch else self.execute(command, checkpoint)
        except (CommandError, ValueError, RuntimeError) as error:
            return {"error": str(error), "execution_started": False, "retry_safe": True}

    def execute(self, command: Command | Json, checkpoint: Callable[[], None] = lambda: None) -> Result:
        execution_started = False
        try:
            prepared = command if isinstance(command, Command) else prepare(command)
            if prepared.action is Action.BATCH:
                batch = BatchExecution(self, prepared)
                while True:
                    result = batch.step(checkpoint)
                    if result is not None:
                        return result
            checkpoint()
            if prepared.action is Action.CONTEXT:
                self.document()
                return self.contexts.manage(prepared.params)
            execution_started = True
            if prepared.action in (Action.NEW_CANVAS, Action.OPEN_FILE, Action.SAVE, Action.UNDO,
                                   Action.REDO, Action.LIST_BRUSHES):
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

    def execute_current(self, prepared, checkpoint):
        bounds = None
        batch = self.batch_context
        options = batch.command.preview if batch else prepared.preview
        if options and options.get("source") == "auto" and prepared.action in PAINT:
            from .preview import ink_bounds
            bounds = ink_bounds(prepared.params, self.view().brushSize(), batch.ink_bounds if batch else None)
            if batch:
                batch.ink_bounds = bounds
        if prepared.action in PAINT and prepared.params["layer_id"] is not None:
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

    def document(self):
        document = self.app.activeDocument()
        if document is None:
            raise CommandError("No active document")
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

    @staticmethod
    def brush_state(view):
        preset = view.currentBrushPreset()
        return {"preset": preset.name() if preset else None, "size": view.brushSize(),
                "opacity": view.paintingOpacity(), "flow": view.paintingFlow(),
                "rotation": view.brushRotation(), "eraser": view.eraserMode()}

    def apply_brush(self, view, params):
        name = params.get("preset")
        if name is not None:
            presets = self.app.resources("preset")
            preset = presets.get(name)
            if preset is None and not params["exact_match"]:
                preset = next((item for key, item in presets.items() if name.lower() in key.lower()), None)
            if preset is None:
                raise CommandError("Brush preset not found")
            view.setCurrentBrushPreset(preset)
        for key, setter in (("eraser", view.setEraserMode), ("size", view.setBrushSize),
                            ("opacity", view.setPaintingOpacity), ("flow", view.setPaintingFlow),
                            ("rotation", view.setBrushRotation)):
            if params.get(key) is not None:
                setter(params[key])

    @contextmanager
    def brush(self, document, node, params, *, sample_view=None):
        view = sample_view or self.view()
        with ExitStack() as restore:
            restore.callback(node.setAlphaLocked, node.alphaLocked())
            restore.callback(view.setForeGroundColor, view.foregroundColor())
            restore.callback(view.setPaintingOpacity, view.paintingOpacity())
            restore.callback(view.setBrushSize, view.brushSize())
            if params.get("preset") or params.get("rotation") is not None:
                restore.callback(view.setBrushRotation, view.brushRotation())
            if params.get("preset") or params.get("flow") is not None:
                restore.callback(view.setPaintingFlow, view.paintingFlow())
            if params.get("preset") or params.get("eraser") is not None:
                restore.callback(view.setEraserMode, view.eraserMode())
            if params.get("preset"):
                restore.callback(view.setCurrentBrushPreset, view.currentBrushPreset())
            self.apply_brush(view, params)
            if params.get("color") is not None:
                view.setForeGroundColor(ManagedColor.fromQColor(color(params["color"]), None))
            if params.get("preserve_alpha"):
                node.setAlphaLocked(True)
            try:
                yield
            finally:
                document.waitForDone()

    def preview_brush(self, params):
        from .preview import export_preview, _preview_path
        original = self.document()
        previous = self.view()
        window = self.app.activeWindow()
        path = _preview_path(self.output_dir, params["filename"])
        if original.fileName() and os.path.realpath(original.fileName()) == str(path.resolve()):
            raise CommandError("Preview cannot overwrite the source document")
        sample = self.app.createDocument(512, 160, "Brush preview", "RGBA", "U8", SRGB_PROFILE, 120.0)
        if sample is None:
            raise CommandError("Could not create brush preview")
        try:
            node = sample.createNode("Sample", "paintlayer")
            if params["scene"] == "deform":
                from .brushes import seed_grid
                seed_grid(node, params["colors"])
            if not sample.rootNode().addChildNode(node, None):
                raise CommandError("Could not attach sample layer")
            sample.setActiveNode(node)
            view = window.addView(sample)
            if view is None or self.app.activeDocument() != sample:
                raise CommandError("Could not activate sample view")
            from .brushes import sample as paint_sample
            state = paint_sample(self, sample, node, view, params)
            result = export_preview(sample, params["filename"], output_dir=self.output_dir)
            return {"status": "ok", **result, **state}
        finally:
            sample.setModified(False)
            sample.close()
            if self.app.activeDocument() != original:
                window.showView(previous)

    def native_path(self, document, node, path, params, *, filled=False, outline=True):
        with self.brush(document, node, params):
            node.paintPath(path, "ForegroundColor" if outline else "None", "ForegroundColor" if filled else "None")
        return {"status": "ok", "engine": "native", "mode": "path", "native_calls": 1,
                "undo_steps": 1, "undo_steps_verified": False, "undo_steps_note": UNDO_STEPS_NOTE,
                "fidelity_warning": None}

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
            case Action.BATCH | Action.DRAW:
                raise CommandError("Drawing and batch execution require a prepared cursor")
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
            case Action.SET_COLOR:
                view = self.view()
                view.setForeGroundColor(ManagedColor.fromQColor(color(params["color"]), None))
                return {"status": "ok", "color": params["color"]}
            case Action.SET_BRUSH:
                view = self.view()
                self.apply_brush(view, params)
                return {"status": "ok", **self.brush_state(view)}
            case Action.GET_CURRENT_BRUSH:
                return {"status": "ok", **self.brush_state(self.view())}
            case Action.PREVIEW_BRUSH:
                return self.preview_brush(params)
            case Action.LIST_BRUSHES:
                from .brushes import matches
                brushes = [name for name in self.app.resources("preset") if params["filter"].lower() in name.lower()
                           and (not params["category"] or matches(name, params["category"]))][:params["limit"]]
                return {"status": "ok", "brushes": brushes, "count": len(brushes)}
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
                document = self.document()
                node = self.paint_layer(document)
                if not command.samples:
                    return self.native_path(document, node, build_path(params["points"], smooth=params["smooth"], curve=params["curve"]), params)
                calls = 0
                view = self.view()
                try:
                    with self.brush(document, node, params):
                        for first, second in zip(command.samples, command.samples[1:]):
                            checkpoint()
                            self.check_focus(document, view, (node,))
                            node.paintLine(QPoint(round(first[0]), round(first[1])), QPoint(round(second[0]), round(second[1])), first[2], second[2], "ForegroundColor")
                            calls += 1
                            if calls % 32 == 0:
                                document.waitForDone()
                                self.check_focus(document, view, (node,))
                    self.check_focus(document, view, (node,))
                except (CommandError, RuntimeError, ValueError, TypeError) as error:
                    return {"error": str(error), "engine": "native", "mode": "pressure_segments",
                            "native_calls": calls, "undo_steps": calls, "undo_steps_verified": False,
                            "undo_steps_note": UNDO_STEPS_NOTE, "outcome_uncertain": True,
                            "retry_safe": False, "fidelity_warning": "Earlier segments may remain; failing native call outcome is unverified"}
                return {"status": "ok", "engine": "native", "mode": "pressure_segments", "native_calls": calls,
                        "undo_steps": calls, "undo_steps_verified": False, "undo_steps_note": UNDO_STEPS_NOTE,
                        "fidelity_warning": "Separate native strokes with integer coordinates; not continuous-smudge parity"}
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
