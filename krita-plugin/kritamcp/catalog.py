"""Read the active Krita resource registry on its GUI thread; never cache native handles."""
from .bridge import CommandError
from .contract_gen import CATEGORIES, RESOURCE_KINDS


def validate(params):
    kind = params.get("kind", "preset")
    if kind not in RESOURCE_KINDS:
        raise CommandError("Unknown resource kind")
    if params.get("category") is not None and params["category"] not in CATEGORIES:
        raise CommandError("Unknown brush category")
    if type(params["limit"]) is not int or not 1 <= params["limit"] <= 10000:
        raise CommandError("limit must be an integer in 1..10000")
    if params["offset"] is not None and (type(params["offset"]) is not int or params["offset"] < 0):
        raise CommandError("offset must be a nonnegative integer")
    if params["details"] is not None and type(params["details"]) is not bool:
        raise CommandError("details must be boolean")
    for field, kinds in (("engine", ("preset",)), ("model", ("profile", "color_depth")), ("depth", ("profile",))):
        value = params.get(field)
        if value is not None and (kind not in kinds or not isinstance(value, str) or not value.strip()):
            raise CommandError(f"Invalid {field} for {kind}")


def _resources(app, kind, params):
    if kind == "filter":
        return app.filters()
    if kind == "filter_strategy":
        return app.filterStrategies()
    if kind == "color_model":
        return app.colorModels()
    if kind in ("color_depth", "profile"):
        model = params["model"] or "RGBA"
        if model not in app.colorModels():
            raise CommandError("Unknown model; list color_model first")
        depths = app.colorDepths(model)
        if kind == "color_depth":
            return depths
        depth = params["depth"] or "U8"
        if depth not in depths:
            raise CommandError("Unknown depth; list color_depth for this model first")
        return app.profiles(model, depth)
    if kind == "extension":
        from .extensions import registrations
        return registrations()
    return app.resources(kind)


def _engine(resource):
    import krita
    from PyQt5.QtCore import QXmlStreamReader
    if not hasattr(krita, "Preset"):
        return None
    xml = QXmlStreamReader(krita.Preset(resource).toXML())
    if xml.readNextStartElement():
        return xml.attributes().value("paintopid") or None
    return None


def _describe(kind, name, resources, engine):
    result = {"name": name}
    if kind == "extension":
        return {**result, **resources[name]}
    if isinstance(resources, dict):
        resource = resources[name]
        result["filename"] = resource.filename()
        if kind == "preset":
            result["engine"] = engine or _engine(resource)
    return result


def listing(app, params):
    kind = params.get("kind", "preset")
    resources = _resources(app, kind, params)
    query = params["filter"].casefold()
    category = params.get("category")
    if category:
        from .brushes import matches
    engine = params["engine"]
    names = sorted((name for name in resources if query in name.casefold()
                    and (not category or matches(name, category))
                    and (not engine or _engine(resources[name]) == engine)),
                   key=lambda name: (name.casefold(), name))
    start = params["offset"] or 0
    page = names[start:start + params["limit"]]
    end = start + len(page)
    result = {"status": "ok", "kind": kind, "count": len(page), "total": len(names),
              "next_offset": end if end < len(names) else None}
    if "kind" not in params:
        result["brushes"] = page
    if params["details"] or kind == "extension":
        result["items"] = [_describe(kind, name, resources, engine) for name in page]
    elif "kind" in params:
        result["items"] = page
    return result
