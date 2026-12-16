"""Compact HTTP results without losing queries, warnings or partial failure information."""
from __future__ import annotations

from .commands import UNDO_STEPS_NOTE
from .compiler import Action, PAINT


def compact_layers(result):
    rows = []
    for node in result["layers"]:
        extra = {}
        if node["type"] != "paintlayer":
            extra["type"] = node["type"]
        if node["parent_id"] != result["root_id"]:
            extra["parent"] = node["parent_id"]
        for key, default in (("visible", True), ("opacity", 1), ("blending_mode", "normal")):
            if node[key] != default:
                extra[key] = node[key]
        for key in ("locked", "inherit_alpha", "bounds"):
            if node.get(key):
                extra[key] = node[key]
        if node["preserve_alpha"]:
            extra["preserve_alpha"] = True
        row = [node["layer_id"], node["name"]]
        if extra:
            row.append(extra)
        rows.append(row)
    return {"active": result["active_layer_id"], "layers": rows}


def summarize(command, result):
    if command.action not in PAINT and command.action not in (Action.LIST_LAYERS, Action.BATCH):
        return result
    failed = "error" in result
    if failed and "results" not in result:
        return {"ok": False, **result}
    if command.action is Action.LIST_LAYERS:
        return compact_layers(result)
    reply = {"ok": not failed}
    for key in ("_png", "preview_size", "_overview_png", "overview_size", "mapping", "trial_layer_id", "saved_paths",
                "preview_error", "retry_safe", "outcome_uncertain", "execution_started"):
        if key in result:
            reply[key] = result[key]
    warnings = [note for note in result.get("warnings", ()) if note != UNDO_STEPS_NOTE]
    if command.is_batch:
        if result.get("aliases"):
            reply["aliases"] = result["aliases"]
        reply["completed"] = result["completed_count"]
        if "native_calls" in result:
            reply["native_calls"] = result["native_calls"]
        if "active_layer_id" in result:
            reply["active"] = result["active_layer_id"]
        if failed:
            reply.update(failed=result["failing_index"], partial=bool(reply["completed"]),
                         error=result["error"], failing_result=result["failing_result"])
        keep = command.result_mode != "errors"
        for index, (child, value) in enumerate(zip(command.children, result["results"])):
            for key in ("fidelity_warning", "undo_steps_note"):
                note = value.get(key)
                if note and note != UNDO_STEPS_NOTE and note not in warnings:
                    warnings.append(note)
            if not keep:
                continue
            if child.action in PAINT:
                value = {k: value[k] for k in ("changed", "layer_id", "target_layer_id") if k in value}
            elif child.action is Action.LIST_LAYERS:
                value = compact_layers(value)
            elif child.action in (Action.SET_COLOR, Action.SET_BRUSH, Action.SET_ACTIVE_LAYER):
                continue
            elif child.action in (Action.CREATE_GROUP, Action.CREATE_LAYER, Action.DUPLICATE_LAYER):
                value = {"layer_id": value["layer_id"]}
            if value:
                reply.setdefault("results", []).append([index, value])
    else:
        for key in ("layer_id", "target_layer_id", "changed"):
            if key in result:
                reply[key] = result[key]
        if result.get("fidelity_warning"):
            warnings.append(result["fidelity_warning"])
    if warnings:
        reply["warnings"] = warnings
    return reply
