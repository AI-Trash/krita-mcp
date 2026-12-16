"""Compile compact, absolute drawing statements into ordinary paint commands."""
from __future__ import annotations

from collections import ChainMap
from itertools import accumulate, pairwise
import re

from .contract_gen import BLENDS, DRAW_OPTIONS
from .rendering import flatten_bezier

_MAX_PATHS = 1024
_MAX_POINTS = 65536
_PROFILES = {"flat": (0, 0), "hair": (.35, .65), "lash": (0, 1),
             "ink": (.1, .2), "ribbon": (.35, .35)}
_POINT_LIMIT = 4096
_Point = tuple[float, float]
_Path = tuple[str, list[_Point]]


def _number(token: str | None) -> float:
    if not token or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", token, re.ASCII):
        raise ValueError("expected a number")
    value = float(token)
    if not -1e9 <= value <= 1e9:
        raise ValueError("expected a finite number in -1e9..1e9")
    return value


def _checked(points: list[_Point]) -> list[_Point]:
    if any(not (-1e9 <= x <= 1e9 and -1e9 <= y <= 1e9) for x, y in points):
        raise ValueError("transformed coordinates exceed +/-1e9")
    if all(point == points[0] for point in points):
        raise ValueError("path needs two distinct points")
    return points


def _path(words: list[str]) -> _Path:
    # Split command letters even in compact forms like M2,3Q4,5 6,7.
    tokens = re.findall(r"[MLQC]|[^\sMLQC]+", " ".join(words))
    if not tokens or tokens[0] != "M":
        raise ValueError("expected M x y followed by L, Q, C or coordinate pairs")
    cubic = "C" in tokens or "Q" in tokens
    source = iter(tokens[1:])

    def point() -> _Point:
        return _number(next(source, None)), _number(next(source, None))

    points = [point()]
    for op in source:
        if op == "C":
            points.extend((point(), point(), point()))
        elif op == "Q":
            x, y = points[-1]
            u, v = point()
            a, b = point()
            points.extend((((x + 2*u)/3, (y + 2*v)/3), ((a + 2*u)/3, (b + 2*v)/3), (a, b)))
        else:
            a, b = point() if op == "L" else (_number(op), _number(next(source, None)))
            if cubic:
                x, y = points[-1]
                points.extend((((2*x + a)/3, (2*y + b)/3), ((x + 2*a)/3, (y + 2*b)/3)))
            points.append((a, b))
        if len(points) > _POINT_LIMIT:
            raise ValueError("path exceeds 4096 controls")
    return ("bezier" if cubic else "linear"), _checked(points)


def _resolve(words: list[str], paths: dict[str, _Path]) -> _Path:
    if words[:1] != ["use"]:
        return _path(words)
    if len(words) not in (2, 8) or words[1] not in paths:
        raise ValueError("expected use <defined name> [a b c d e f]")
    curve, points = paths[words[1]]
    if len(words) == 8:
        a, b, c, d, e, f = map(_number, words[2:])
        points = _checked([(a*x + c*y + e, b*x + d*y + f) for x, y in points])
    return curve, points


def _outline(points: list[_Point], size: float, profile: str) -> list[_Point]:
    """Offset both sides of the centerline, including exact width breakpoints."""
    begin, finish = _PROFILES[profile if profile != "flat" else "hair"]
    centers = [complex(*p) for i, p in enumerate(points) if not i or p != points[i-1]]
    lengths = list(accumulate((abs(b - a) for a, b in pairwise(centers)), initial=0.0))
    total = lengths[-1]
    if not total:
        raise ValueError("taper needs a nonzero centerline")
    # Sampling only original vertices would make two-point strokes disappear.
    for peak in sorted({begin, 1 - finish}):
        distance = peak * total
        for i, (a, b) in enumerate(pairwise(lengths)):
            if a < distance < b:
                centers.insert(i+1, centers[i] + (centers[i+1] - centers[i]) * ((distance - a) / (b - a)))
                lengths.insert(i+1, distance)
                break
    left, right = [], []
    for i, (center, distance) in enumerate(zip(centers, lengths)):
        t = distance / total
        radius = size * .5 * min(1, t / begin if begin else 1, (1 - t) / finish)
        if not radius:
            left.append((center.real, center.imag))
            continue
        tangent = centers[min(i+1, len(centers)-1)] - centers[max(0, i-1)]
        if not tangent:
            raise ValueError("taper cannot reverse direction at a vertex")
        normal = 1j * (tangent / abs(tangent)) * radius
        a, b = center + normal, center - normal
        left.append((a.real, a.imag))
        right.append((b.real, b.imag))
    return _checked(left + right[::-1])


def _validate(style: dict) -> None:
    if set(style) - DRAW_OPTIONS:
        raise ValueError("unknown drawing option")
    if "blending_mode" in style and style["blending_mode"] not in BLENDS:
        raise ValueError("unsupported brush blending_mode")
    for key in ("preset", "layer_id", "color", "profile"):
        if key in style:
            value = style[key]
            if not isinstance(value, str) or not value.strip() or len(value) > 4096 or "\0" in value:
                raise ValueError(f"invalid {key}")
    if "color" in style and not re.fullmatch(r"#(?:[\da-fA-F]{3}|[\da-fA-F]{6}|[\da-fA-F]{8})", style["color"], re.ASCII):
        raise ValueError("invalid hex color")
    if style.get("profile", "flat") not in _PROFILES:
        raise ValueError("expected profile flat|hair|lash|ink|ribbon")
    for key, low, high in (("size", .01, 1e6), ("opacity", 0, 1), ("flow", 0, 1)):
        if key in style and (type(style[key]) not in (int, float) or not low <= style[key] <= high):
            raise ValueError(f"{key} must be finite in {low}..{high}")
    if type(style.get("eraser", False)) is not bool:
        raise ValueError("eraser must be boolean")


def _paint(words: list[str], paths: dict[str, _Path], style: dict) -> tuple[str, dict, list[_Point]]:
    mode = words[0] if words and words[0] in ("taper", "fill") else "stroke"
    curve, points = _resolve(words if mode == "stroke" else words[1:], paths)
    profile = style.get("profile", "flat")
    if mode == "stroke":
        params = style.copy()
        params.pop("profile", None)
        if profile != "flat":
            if (len(points) - 1) // (3 if curve == "bezier" else 1) > 1024:
                raise ValueError("pressure stroke exceeds 1024 native calls")
            params["taper_start"], params["taper_end"] = _PROFILES[profile]
        params["curve"] = curve
        return "stroke", params, points

    if "blending_mode" in style:
        raise ValueError(f"{mode} is a polygon fill; blending_mode requires a brush stroke")
    if style.get("eraser") or style.get("opacity", 1) != 1 or style.get("flow", 1) != 1:
        raise ValueError(f"{mode} does not support erasing or brush opacity/flow; use an alpha color")
    if curve == "bezier":
        points = flatten_bezier(points)
    if mode == "taper":
        if "size" not in style:
            raise ValueError("taper requires a size; set size or use ink")
        points = _outline(points, style["size"], profile)
    if len(points) > _POINT_LIMIT or len(set(points)) < 3:
        raise ValueError("polygon needs three distinct points and at most 4096 vertices")
    params = {k: style[k] for k in ("layer_id", "frame", "color") if k in style}
    return "fill_polygon", dict(params, smooth=False), points


def compile_drawing(code: str, defaults: dict, variables=None) -> list[dict]:
    """Expand a bounded drawing into raw children for normal mapping and validation."""
    if not isinstance(code, str) or len(code) > 131072 or not code.strip():
        raise ValueError("drawing code must be nonblank text up to 131072 characters")
    if not isinstance(defaults, dict):
        raise ValueError("expected drawing options")
    style = defaults.copy()
    _validate(style)
    paths: dict[str, _Path] = {}
    available = ChainMap(paths, variables) if variables is not None else paths
    children = []
    remaining = _MAX_POINTS
    for line_no, line in enumerate(code.splitlines(), 1):
        for statement in line.split(";"):
            if not statement.strip():
                continue
            try:
                words = statement.replace(",", " ").split()
                if not words:
                    raise ValueError("expected a drawing statement")
                if words[0] == "path":
                    if len(words) < 3 or not re.fullmatch(r"@?[a-zA-Z_]\w{0,63}", words[1]) or words[1] in paths:
                        raise ValueError("expected path <new name> M ...")
                    if words[1].startswith("@") and variables is None:
                        raise ValueError("saved paths require a document context")
                    paths[words[1]] = _path(words[2:])
                    continue
                if words[0] in ("ink", "brush", "profile"):
                    if words[0] == "ink" and len(words) in (3, 4):
                        style.update(color=words[1], size=_number(words[2]))
                        if len(words) == 4:
                            style["opacity"] = _number(words[3])
                    elif words[0] == "brush" and len(words) >= 2:
                        style["preset"] = statement.split(None, 1)[-1].strip()
                    elif words[0] == "profile" and len(words) == 2:
                        style["profile"] = words[1]
                    else:
                        raise ValueError("expected ink #rrggbb size [opacity], brush <preset> or profile <name>")
                    _validate(style)
                    continue
                count, dx, dy = 1, 0, 0
                if words[0] == "repeat":
                    if len(words) < 5 or not re.fullmatch(r"[1-9][0-9]{0,3}", words[1]):
                        raise ValueError("expected repeat N dx dy M ... with positive integer N")
                    count, dx, dy = int(words[1]), _number(words[2]), _number(words[3])
                    words = words[4:]
                if len(children) + count > _MAX_PATHS:
                    raise ValueError("drawing exceeds 1024 paths")
                action, params, points = _paint(words, available, style)
                remaining -= count * len(points)
                if remaining < 0:
                    raise ValueError("drawing exceeds 65536 expanded points")
                for i in range(count):
                    shifted = points if not i else _checked([(x + i*dx, y + i*dy) for x, y in points])
                    children.append({"action": action, "params": dict(params, points=shifted)})
            except ValueError as error:
                raise ValueError(f"drawing line {line_no}: {error}") from None
    saved = {name: value for name, value in paths.items() if name.startswith("@")}
    if saved:
        variables.update((name, (curve, tuple(points))) for name, (curve, points) in saved.items())
        if len(variables) > 64 or sum(len(points) for _, points in variables.values()) > 4096:
            raise ValueError("Saved paths exceed 64 names or 4096 controls in this context")
    elif not children:
        raise ValueError("drawing needs at least one paint statement")
    return children
