"""Explicit opt-in by trusted, installed Krita plugins. No RPC imports or menu dispatch."""
import json
import math
import re

from .bridge import CommandError


_operations = {}
_types = {"string": str, "integer": int, "number": (int, float), "boolean": bool}


def register(name, handler, *, description, parameters, effects):
    """Register a namespaced operation with required scalar parameters on the GUI thread."""
    if not re.fullmatch(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*", name) or len(name) > 128 or name in _operations:
        raise ValueError("Expected a unique plugin.operation name")
    if not callable(handler) or not isinstance(description, str) or not description.strip() or effects not in ("read", "document"):
        raise ValueError("Expected a handler, description and read/document effects")
    if not isinstance(parameters, dict) or any(not isinstance(k, str) or not k or v not in _types for k, v in parameters.items()):
        raise ValueError("Expected parameter names and scalar type names")
    _operations[name] = (handler, {"description": description, "parameters": dict(parameters), "effects": effects})


def unregister(name):
    del _operations[name]


def registrations():
    return {name: spec for name, (_, spec) in _operations.items()}


def resolve(name, arguments):
    if name not in _operations:
        raise CommandError("Unknown extension; list kind=extension for registered operations")
    handler, spec = _operations[name]
    fields = spec["parameters"]
    if not isinstance(arguments, dict) or arguments.keys() != fields.keys():
        raise CommandError(f"Expected arguments: {fields}")
    for key, kind in fields.items():
        value = arguments[key]
        if (not isinstance(value, _types[kind]) or (type(value) is bool and kind != "boolean")
                or (type(value) is float and not math.isfinite(value))):
            raise CommandError(f"Expected {kind} for {key}")
    return handler


def invoke(handler, name, arguments):
    result = handler(**arguments)
    # Reject unsupported native objects and NaN before returning to the HTTP thread.
    json.dumps(result, allow_nan=False)
    return {"status": "ok", "name": name, "result": result}
