"""Native layer transforms and selection operations in document coordinates."""
from __future__ import annotations

import math
import sys

from PyQt5.QtCore import QPointF
from krita import Selection

from .bridge import CommandError


_TRANSFORMS = ("scale", "rotate", "shear", "translate", "crop")
_RADIUS = ("grow", "shrink", "border", "feather")
_COMBINE = {"add": "add", "subtract": "subtract", "intersect": "intersect",
            "xor": "symmetricdifference"}


def _integer(name, value):
    if type(value) is not int or not -(2**31) <= value < 2**31:
        raise ValueError(f"{name} must be a signed 32-bit integer")
    return value


def _number(name, value):
    if type(value) not in (float, int) or not -sys.float_info.max <= value <= sys.float_info.max:
        raise ValueError(f"{name} must be a finite number")


def _validate_transform(params):
    layer_id = params.get("layer_id")
    if layer_id is not None and (not isinstance(layer_id, str) or not layer_id.strip()):
        raise ValueError("layer_id must be a nonempty string")
    if not any(params.get(key) is not None for key in _TRANSFORMS):
        raise ValueError("Provide at least one of scale, rotate, shear, translate or crop")
    for key in _TRANSFORMS:
        value = params.get(key)
        if value is None:
            continue
        if key == "rotate":
            _number(key, value)
            continue
        size = 4 if key == "crop" else 2
        if not isinstance(value, (list, tuple)) or len(value) != size:
            raise ValueError(f"{key} must have {size} elements")
        for component in value:
            if key in ("translate", "crop"):
                _integer(key, component)
            else:
                _number(key, component)
        if key == "scale" and min(value) <= 0:
            raise ValueError("scale factors must be positive")
        if key == "shear" and any(angle % 180 == 90 for angle in value):
            raise ValueError("shear cannot be an odd multiple of 90 degrees")
        if key == "crop":
            x, y, w, h = value
            if w <= 0 or h <= 0:
                raise ValueError("crop dimensions must be positive")
            _integer("crop right", x + w - 1)
            _integer("crop bottom", y + h - 1)


def validate(action, params):
    """Check all arguments before issuing any native edits, including in batches."""
    action = getattr(action, "value", action)
    if action == "transform_layer":
        _validate_transform(params)
    elif action == "modify_selection":
        op = params.get("operation")
        if op not in (*_RADIUS, "smooth", "invert", "move", "dilate", "erode"):
            raise ValueError("Invalid selection operation")
        radius = params.get("radius")
        if op in _RADIUS or radius is not None:
            if _integer("radius", radius) <= 0:
                raise ValueError("radius must be positive")
        for key in ("x", "y"):
            if op == "move" or params.get(key) is not None:
                _integer(key, params.get(key))


def _scaled(length, factor):
    target = length * factor
    if not 0 < target < 2**31:
        raise ValueError("Cannot scale empty or oversized layer dimensions")
    return max(1, round(target))


def transform(document, node, params):
    """Scale about the content center, rotate, shear, translate, then crop."""
    validate("transform_layer", params)
    if node.locked():
        raise CommandError("Cannot transform a locked layer")
    document.waitForDone()
    scale = params.get("scale")
    delta = params.get("translate")
    if delta is not None:
        position = node.position()
        _integer("translated x", position.x() + delta[0])
        _integer("translated y", position.y() + delta[1])
    if scale is not None:
        bounds = node.bounds()
        w = _scaled(bounds.width(), scale[0])
        h = _scaled(bounds.height(), scale[1])
        center = QPointF(bounds.x() + bounds.width() / 2, bounds.y() + bounds.height() / 2)
        node.scaleNode(center, w, h, "Bicubic")
    # libkis rotateNode takes radians; shearNode takes degrees directly.
    if params.get("rotate") is not None:
        node.rotateNode(math.radians(params["rotate"]))
    if params.get("shear") is not None:
        node.shearNode(*params["shear"])
    if delta is not None:
        # move sets the absolute device offset, not the visible bounds origin.
        position = node.position()
        node.move(position.x() + delta[0], position.y() + delta[1])
    if params.get("crop") is not None:
        node.cropNode(*params["crop"])
    document.refreshProjection()
    document.waitForDone()
    return {"status": "ok", "layer_id": node.uniqueId().toString().strip("{}"),
            "bounds": list(node.bounds().getRect())}


def combine(document, selection, mode):
    """Keep the previous mask intact for Krita's setSelection undo command."""
    if mode != "replace":
        if mode not in _COMBINE:
            raise ValueError("Invalid selection combine mode")
        current = document.selection()
        if current is not None:
            result = current.duplicate()
            getattr(result, _COMBINE[mode])(selection)
            selection = result
        elif mode in ("subtract", "intersect"):
            selection = Selection()
    document.setSelection(selection)
    document.waitForDone()
    return selection


def _move(current, x, y):
    # Selection.move sets a hidden paint-device offset, whereas Selection.x/y
    # report the tight mask bounds. Rebase the mask, including partial coverage,
    # so repeated absolute moves work even after filtering or combining masks.
    left, top = current.x(), current.y()
    width, height = current.width(), current.height()
    _integer("selection right", x + width - 1)
    _integer("selection bottom", y + height - 1)
    result = Selection()
    rows = max(1, (1 << 20) // max(1, width))
    for offset in range(0, height, rows):
        count = min(rows, height - offset)
        data = current.pixelData(left, top + offset, width, count)
        result.setPixelData(data, x, y + offset, width, count)
    return result


def modify(document, params):
    validate("modify_selection", params)
    document.waitForDone()
    current = document.selection()
    if current is None:
        raise CommandError("An active selection is required")
    op = params["operation"]
    radius = params.get("radius")
    if op == "move":
        result = _move(current, params["x"], params["y"])
    elif op == "invert":
        # Detached masks need not have document-sized default bounds.
        result = Selection()
        result.select(0, 0, document.width(), document.height(), 255)
        result.subtract(current)
    else:
        result = current.duplicate()
        if op == "shrink":
            result.shrink(radius, radius, False)
        elif op in ("grow", "border"):
            getattr(result, op)(radius, radius)
        elif op == "feather":
            result.feather(radius)
        else:
            getattr(result, op)()
    combine(document, result, "replace")
    return {"status": "ok", "operation": op,
            "bounds": [result.x(), result.y(), result.width(), result.height()]}
