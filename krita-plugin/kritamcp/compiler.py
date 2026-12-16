"""Validate request data and compile it to immutable commands without touching a live view."""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import math
import os
from types import MappingProxyType
from typing import Final, Mapping, TypeAlias

from PyQt5.QtGui import QColor

from .bridge import CommandError, Json, Result
from .contract_gen import BLENDS, FIELDS
from .rendering import MAX_CHORD, MAX_PIXELS, build_path, sample_stroke


class Action(Enum):
    CONTEXT = "context"
    TRANSFORM_LAYER = "transform_layer"
    MODIFY_SELECTION = "modify_selection"
    NEW_CANVAS = "new_canvas"
    LIST_TABS = "list_tabs"
    SWITCH_TAB = "switch_tab"
    DIFF = "diff"
    GET_TIMELINE = "get_timeline"
    SET_TIMELINE = "set_timeline"
    CREATE_TRACK = "create_track"
    COPY_FRAME = "copy_frame"
    LABEL_FRAMES = "label_frames"
    SET_CURVE = "set_curve"
    GET_CURVE = "get_curve"
    MAKE_UNIQUE = "make_unique"
    SEEK = "seek"
    REVIEW_FRAMES = "review_frames"
    PLAYBACK = "playback"
    KEYFRAME = "keyframe"
    ONION_SKIN = "onion_skin"
    EXPORT_ANIMATION = "export_animation"
    SET_COLOR = "set_color"
    LIST_RESOURCES = "list_resources"
    RUN_EXTENSION = "run_extension"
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

# Wire fields and defaults come from the same contract as MCP discovery. These
# local defaults apply only when the protocol deliberately omits a field.
DEFAULTS = {Action(name): values for name, values in FIELDS.items()}
DEFAULTS[Action.SET_COLOR].update(color="#ffffff")
DEFAULTS[Action.FILL].update(x=0, y=0)
DEFAULTS[Action.DRAW_SHAPE].update(shape="rectangle", x=0, y=0)
DEFAULTS[Action.GET_COLOR_AT].update(x=0, y=0)
for _action in (Action.SET_BRUSH, Action.PREVIEW_BRUSH, Action.STROKE):
    DEFAULTS[_action]["exact_match"] = False
PAINT = {Action.STROKE, Action.FILL_POLYGON, Action.GRADIENT_POLYGON, Action.DRAW_SHAPE,
         Action.FILL_SELECTION, Action.CLEAR, Action.FILL}
POINT_ACTIONS = {Action.STROKE, Action.FILL_POLYGON, Action.GRADIENT_POLYGON, Action.SELECT_POLYGON}
EXPORT = {Action.GET_CANVAS, Action.GET_CANVAS_REGION, Action.PREVIEW_BRUSH}
DEFAULTS[Action.PREVIEW_BRUSH].update(scene="stroke")
DEFAULTS[Action.LIST_LAYERS].update(bounds=False)
DEFAULTS[Action.CREATE_LAYER].update(locked=False, inherit_alpha=False, opacity=1)
DEFAULTS[Action.GET_CANVAS].update(mirror=False, scale=1, columns=2, mode="canvas", thumbnail_size=128, offset=0, limit=16)
DEFAULTS[Action.FILL_SELECTION].update(erase=False)
DEFAULTS[Action.GET_CANVAS_REGION].update(mirror=False, scale=1)
DEFAULTS[Action.DIFF].update(scale=1)
for _action in (Action.SELECT_RECT, Action.SELECT_ELLIPSE, Action.SELECT_POLYGON, Action.SELECT_BY_ALPHA):
    DEFAULTS[_action]["combine"] = "replace"
MAPPABLE = POINT_ACTIONS | {Action.SELECT_RECT, Action.SELECT_ELLIPSE, Action.GET_CANVAS,
                            Action.GET_CANVAS_REGION, Action.DRAW_SHAPE, Action.FILL,
                            Action.MODIFY_SELECTION, Action.TRANSFORM_LAYER}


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
    path_scope: Mapping | None = None

    def response(self, result: Result) -> Result:
        if self.result_mode == "full":
            return result
        from .responses import summarize
        return summarize(self, result)

    @property
    def is_batch(self) -> bool:
        return self.action is Action.BATCH

    def plan(self, raw) -> Result:
        """Count submitted commands separately from expanded steps and painted paths."""
        action = raw["action"]
        paths = sum(child.action in (Action.STROKE, Action.FILL_POLYGON, Action.GRADIENT_POLYGON)
                    for child in self.children) if self.is_batch else int(self.action is Action.STROKE)
        return {"action": action, "context": self.context,
                "command_count": len(raw["params"]["commands"]) if action == "batch" else 1,
                "step_count": len(self.children) if self.is_batch else 1, "path_count": paths}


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
    if value in ("canvas", "layer", "auto", "detail"):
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


@dataclass(frozen=True, slots=True)
class PathLookup:
    context: str


def prepare(raw: Json, *, nested: bool = False, mapping=None, space=None, sizes=False, path_lookup=None) -> Command:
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
    if nested and action in (Action.EXPORT_ANIMATION, Action.PLAYBACK,
                              Action.LIST_TABS, Action.SWITCH_TAB, Action.DIFF):
        raise CommandError(f"{action.value} is standalone")
    if action in (Action.PLAYBACK, Action.ONION_SKIN, Action.KEYFRAME) and context != "default":
        raise CommandError("Animation controls use the live GUI context")
    if nested and action is Action.REVIEW_FRAMES:
        raise CommandError("review_frames is standalone; inline images are not batch results")
    if action is Action.RUN_EXTENSION and (nested or context != "default"):
        raise CommandError("Extensions run standalone in the live GUI context")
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
        if not isinstance(code, str):
            raise CommandError("draw needs code and supported brush options")
        scope = path_lookup(context) if path_lookup and "@" in code else None
        variables = dict(scope) if scope is not None else None
        entries = compile_drawing(code, supplied, variables)
        draw_params = {"trial": trial}
        if variables is not None:
            updates = {k: v for k, v in variables.items() if scope.get(k) is not v}
            if updates:
                if nested:
                    raise CommandError("Define @paths in a standalone draw before the batch")
                draw_params["saved_paths"] = MappingProxyType(updates)
        if not entries:
            if trial or supplied or mapping or space:
                raise CommandError("A path definition alone takes no paint, trial or coordinate options")
            return Command(Action.DRAW, MappingProxyType(draw_params), context=context, path_scope=scope,
                           result_mode=mode)
        if trial:
            entries.insert(0, {"action": "create_layer", "params": {"name": trial}})
        children = tuple(prepare_one(Action(entry["action"]), entry["params"], mapping, space, sizes)
                         for entry in entries)
        check_draw_budget(children)
        if preview and preview.get("source") == "layer" and supplied.get("layer_id"):
            preview = dict(preview, layer_id=supplied["layer_id"])
        return Command(Action.BATCH, MappingProxyType(draw_params), children, preview=preview, path_scope=scope,
                       result_mode=mode, context=context, space=space, use_defaults=not (space or mapping))
    if action is Action.STROKE and "paths" in supplied:
        paths = supplied.pop("paths")
        if "points" in supplied or not isinstance(paths, list) or not paths:
            raise CommandError("Supply either points or nonempty paths")
        children = tuple(prepare_one(action, dict(supplied, points=points), mapping, space, sizes) for points in paths)
        return Command(Action.BATCH, MappingProxyType({}), children, preview=preview, result_mode=mode,
                       space=space, context=context, use_defaults=not (space or mapping))
    if action is Action.BATCH:
        commands = supplied.get("commands")
        if nested or set(supplied) != {"commands"} or not isinstance(commands, list) or not commands:
            raise CommandError("Batch requires a nonempty command list; nested batch is forbidden")
        from .coordinates import check_references
        children = []
        defined = set()
        scope = None

        def batch_paths(_):
            nonlocal scope
            if scope is None:
                scope = path_lookup(context)
            return scope

        for raw_child in commands:
            check_references(raw_child, defined)
            entry = raw_child.copy()
            name = entry.pop("as", None)
            child = prepare(entry, nested=True, mapping=mapping, space=space, sizes=sizes,
                            path_lookup=batch_paths if path_lookup else None)
            if name:
                child = replace(child, alias=name)
            if child.is_batch:
                children.extend(child.children)
            else:
                children.append(child)
        if scope is not None and any(c.action in (Action.NEW_CANVAS, Action.OPEN_FILE) for c in children):
            raise CommandError("Use saved paths after switching documents, in a separate request")
        return Command(action, MappingProxyType({}), tuple(children), preview=preview, result_mode=mode, path_scope=scope,
                       space=space, context=context, use_defaults=not (space or mapping))
    command = prepare_one(action, supplied, mapping, space, sizes)
    return replace(command, preview=preview, result_mode=mode, context=context) if preview or mode != "summary" or context != "default" else command


def check_draw_budget(children):
    if sum(len(child.samples) - 1 if child.samples else 1 for child in children) > 16384:
        raise CommandError("Drawing exceeds 16384 native steps; split it or use taper instead of pressure")


def prepare_one(action, supplied, mapping, space=None, sizes=False):
    if set(supplied) - DEFAULTS[action].keys():
        raise CommandError("Invalid or unknown parameters")
    params = DEFAULTS[action] | supplied
    if action is Action.SWITCH_TAB:
        text(params["tab_id"], "tab_id")
    if action is Action.DIFF:
        from .proof import validate_diff
        validate_diff(params)
    for key in ("locked", "inherit_alpha", "bounds", "mirror"):
        if params.get(key) is not None and type(params[key]) is not bool:
            raise CommandError(f"{key} must be boolean")
    if params.get("combine", "replace") not in ("replace", "add", "subtract", "intersect", "xor"):
        raise CommandError("Invalid selection combination")
    if action in (Action.PLAYBACK, Action.KEYFRAME, Action.ONION_SKIN):
        from .playback import validate
        validate(action.value, params)
    if action is Action.EXPORT_ANIMATION:
        from .render import validate
        validate(params)
    if action in (Action.GET_TIMELINE, Action.SET_TIMELINE, Action.CREATE_TRACK, Action.SEEK, Action.REVIEW_FRAMES,
                  Action.COPY_FRAME, Action.LABEL_FRAMES, Action.SET_CURVE, Action.GET_CURVE, Action.MAKE_UNIQUE):
        from .animation import validate
        validate(action.value, params)
    if action in PAINT and params.get("frame") is not None:
        from .animation import frame_number
        frame_number(params["frame"])
        if not params.get("layer_id") or params.get("feather"):
            raise CommandError("frame requires layer_id and a direct paint operation (no feather)")
    if action in (Action.TRANSFORM_LAYER, Action.MODIFY_SELECTION):
        from . import studio
        studio.validate(action.value, params)
    if action is Action.PREVIEW_BRUSH:
        from . import brushes
        brushes.validate(params)
    if params.get("blending_mode") is not None and (params.get("eraser") or params.get("scene") == "erase"):
        raise CommandError("Cannot combine brush blending_mode with erasing")
    if action in (Action.LIST_RESOURCES, Action.LIST_BRUSHES):
        from .catalog import validate
        validate(params)
    if action is Action.RUN_EXTENSION:
        text(params["name"], "name")
        if params["arguments"] is not None and not isinstance(params["arguments"], dict):
            raise CommandError("Extension arguments must be an object")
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
        if key == "direction" and action is Action.KEYFRAME:
            continue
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
