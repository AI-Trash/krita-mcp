package kritaclient

import (
	"iter"
	"maps"
	"slices"
)

//go:generate go run ./genplugin

var (
	text          = &Schema{Type: "string"}
	nonempty      = &Schema{Type: "string", MinLength: 1}
	color         = matching(`^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$`)
	integer       = &Schema{Type: "integer"}
	positiveInt   = &Schema{Type: "integer", ExclusiveMinimum: pointer(0.0)}
	positive      = &Schema{Type: "number", ExclusiveMinimum: pointer(0.0)}
	unit          = &Schema{Type: "number", Minimum: pointer(0.0), Maximum: pointer(1.0)}
	coordinate    = &Schema{Type: "number", Minimum: pointer(-1e9), Maximum: pointer(1e9)}
	flag          = &Schema{Type: "boolean"}
	blend         = enumeration("normal", "multiply", "screen", "add", "overlay")
	pair          = &Schema{Type: "array", Items: coordinate, MinItems: 2, MaxItems: 2}
	strokePoint   = &Schema{Type: "array", PrefixItems: []*Schema{coordinate, coordinate, unit}, MinItems: 2, MaxItems: 3}
	strokePoints  = &Schema{Type: "array", Items: strokePoint, MinItems: 2, MaxItems: 4096}
	polygonPoints = &Schema{Type: "array", Items: pair, MinItems: 3, MaxItems: 4096}
	polygonFields = map[string]*Schema{
		"points": polygonPoints, "color": nullable(color), "smooth": defaulted(flag, "true"),
		"feather":        defaulted(&Schema{Type: "number", Minimum: pointer(0.0), Maximum: pointer(256.0)}, "0.0"),
		"preserve_alpha": defaulted(flag, "false"),
	}
	actionSchemas = makeContracts()
)

func makeContracts() map[string]*Schema {
	brush := map[string]*Schema{
		"preset": nullable(nonempty), "size": nullable(positive), "opacity": nullable(unit),
		"flow": nullable(unit), "rotation": {Type: "number", Minimum: pointer(-360.0), Maximum: pointer(360.0)},
		"eraser": flag, "exact_match": flag, "blending_mode": blend,
	}
	preview := maps.Clone(brush)
	preview["filename"] = defaulted(nonempty, `"brush.png"`)
	preview["color"] = nullable(color)
	preview["scene"] = enumeration("stroke", "blend", "smudge", "deform", "erase", "pressure")
	preview["colors"] = &Schema{Type: "array", Items: color, MinItems: 2, MaxItems: 2}
	preview["presets"] = &Schema{Type: "array", Items: nonblank(4096), MinItems: 2, MaxItems: 12}
	listing := map[string]*Schema{
		"filter": defaulted(text, `""`), "offset": {Type: "integer", Minimum: pointer(0.0)},
		"limit":   defaulted(&Schema{Type: "integer", Minimum: pointer(1.0), Maximum: pointer(10000.0)}, "20"),
		"details": flag, "engine": nonblank(128),
	}
	brushes := maps.Clone(listing)
	brushes["category"] = enumeration("blender", "smudge", "deform", "wet", "airbrush", "pencil", "ink", "texture")
	listing["kind"] = enumeration("preset", "brush", "gradient", "pattern", "palette", "workspace", "filter", "filter_strategy", "color_model", "color_depth", "profile", "extension")
	listing["model"], listing["depth"] = nonempty, nonempty
	gradient := maps.Clone(polygonFields)
	gradient["color"] = color
	gradient["gradient_end_color"] = color
	gradient["gradient_type"] = defaulted(enumeration("linear", "radial"), `"linear"`)
	gradient["direction"] = defaulted(coordinate, "0.0")
	rect := object(map[string]*Schema{"x": integer, "y": integer, "width": positiveInt, "height": positiveInt}, "x", "y", "width", "height")
	region := &Schema{Type: "array", PrefixItems: []*Schema{integer, integer, positiveInt, positiveInt}, MinItems: 4, MaxItems: 4}
	zoom := &Schema{Type: "number", Minimum: pointer(.1), Maximum: pointer(8.0)}
	space := &Schema{Type: "array", Items: positive, MinItems: 2, MaxItems: 2}
	viewport := &Schema{Type: "array", PrefixItems: []*Schema{coordinate, coordinate, positive, positive}, MinItems: 4, MaxItems: 4}
	feedbackRegion := object(map[string]*Schema{"region": region, "scale": zoom, "layer_id": nonempty, "overview": flag, "mirror": flag}, "region")
	frame := &Schema{Type: "integer", Minimum: pointer(0.0), Maximum: pointer(99999.0)}
	interval := &Schema{Type: "integer", Minimum: pointer(1.0), Maximum: pointer(100000.0)}
	percent := &Schema{Type: "integer", Minimum: pointer(0.0), Maximum: pointer(100.0)}
	opacities := &Schema{Type: "array", Items: percent, MaxItems: 10}
	tintColor := matching(`^#[0-9a-fA-F]{6}$`)
	channel := enumeration("opacity", "x", "y", "scale_x", "scale_y", "rotation", "shear_x", "shear_y", "rotation_x", "rotation_y")
	canvasRegion := object(map[string]*Schema{"rect": region, "scale": zoom, "label": text}, "rect")
	imageSource := &Schema{AnyOf: []*Schema{
		object(map[string]*Schema{"frame": frame, "layer_id": nonempty}),
		object(map[string]*Schema{"reference": nonempty}, "reference"),
	}}
	requestID := nonblank(128)
	schemas := map[string]*Schema{
		"get_timeline": object(map[string]*Schema{
			"layer_id": nonempty, "frame": frame, "start": frame, "end": frame,
			"details": flag,
		}),
		"set_timeline": object(map[string]*Schema{
			"fps": {Type: "integer", Minimum: pointer(1.0), Maximum: pointer(240.0)}, "start": frame, "end": frame,
		}),
		"create_track": object(map[string]*Schema{
			"name": nonempty, "start": defaulted(frame, "0"), "step": interval,
			"sheet": {Type: "array", MinItems: 1, MaxItems: 120, Items: &Schema{
				Type: "array", PrefixItems: []*Schema{nonblank(32), interval}, MinItems: 2, MaxItems: 2,
			}},
			"count": {Type: "integer", Minimum: pointer(1.0), Maximum: pointer(120.0)},
			"files": {Type: "array", Items: nonempty, MinItems: 1, MaxItems: 120},
		}, "name"),
		"copy_frame": object(map[string]*Schema{
			"layer_id": nonempty, "source": frame, "frame": frame, "linked": defaulted(flag, "false"),
		}, "layer_id", "source", "frame"),
		"label_frames": object(map[string]*Schema{
			"layer_id": nonempty, "frames": {Type: "array", Items: frame, MinItems: 1, MaxItems: 120},
			"label": {Type: "integer", Minimum: pointer(0.0), Maximum: pointer(8.0)},
		}, "layer_id", "frames", "label"),
		"set_curve": object(map[string]*Schema{
			"layer_id": nonempty, "channel": channel, "interpolation": defaulted(enumeration("linear", "hold", "bezier"), `"linear"`),
			"keys": {Type: "array", MinItems: 1, MaxItems: 120, Items: &Schema{
				Type: "array", PrefixItems: []*Schema{frame, coordinate}, MinItems: 2, MaxItems: 2,
			}},
		}, "layer_id", "channel", "keys"),
		"get_curve": object(map[string]*Schema{
			"layer_id": nonempty, "channel": channel, "frame": frame,
		}, "layer_id", "channel"),
		"make_unique": object(map[string]*Schema{"layer_id": nonempty, "frame": frame}, "layer_id", "frame"),
		"seek":        object(map[string]*Schema{"frame": frame}, "frame"),
		"playback": object(map[string]*Schema{
			"operation": defaulted(enumeration("status", "play", "pause", "stop"), `"status"`),
			"start":     frame, "end": frame, "drop_frames": flag,
			"speed_percent": {Type: "integer", Minimum: pointer(25.0), Maximum: pointer(200.0)},
		}),
		"keyframe": object(map[string]*Schema{"layer_id": nonempty, "direction": enumeration("previous", "next")}, "layer_id", "direction"),
		"onion_skin": object(map[string]*Schema{
			"layer_id": nonempty, "enabled": flag, "master": flag, "before": opacities, "after": opacities,
			"tint": percent, "past_color": tintColor, "future_color": tintColor,
		}),
		"export_animation": object(map[string]*Schema{"path": nonempty, "start": frame, "end": frame}, "path"),
		"review_frames": object(map[string]*Schema{
			"frames": {Type: "array", Items: frame, MinItems: 1, MaxItems: 16}, "layer_id": nonempty,
			"mode": defaulted(enumeration("sheet", "onion"), `"sheet"`), "region": region,
			"columns":        defaulted(&Schema{Type: "integer", Minimum: pointer(1.0), Maximum: pointer(8.0)}, "3"),
			"thumbnail_size": defaulted(&Schema{Type: "integer", Minimum: pointer(32.0), Maximum: pointer(1024.0)}, "384"),
		}, "frames"),
		"job": object(map[string]*Schema{
			"operation": enumeration("list", "status", "result", "wait", "cancel"),
			"job_id":    nonblank(0), "request_id": requestID,
			"timeout_ms": {Type: "integer", Minimum: pointer(0.0), Maximum: pointer(20000.0)},
		}, "operation"),
		"draw": object(map[string]*Schema{
			"code": nonblank(0), "trial": nonblank(0), "preset": nonempty,
			"size": positive, "color": color, "opacity": unit, "flow": unit, "eraser": flag, "blending_mode": blend,
			"profile": enumeration("flat", "hair", "lash", "ink", "ribbon"),
		}, "code"),
		"context": object(map[string]*Schema{
			"operation": enumeration("create", "list", "get", "update", "clone", "reset", "delete"),
			"name":      contextName, "layer_id": nonempty, "coordinate_space": space, "scale_brush_size": flag,
		}, "operation"),
		"new_canvas": object(map[string]*Schema{
			"width": defaulted(positiveInt, "800"), "height": defaulted(positiveInt, "600"),
			"name": defaulted(text, `"New Canvas"`), "background": defaulted(color, `"#1a1a2e"`),
		}),
		"set_color": object(map[string]*Schema{"color": color}, "color"),
		"set_brush": object(brush), "preview_brush": object(preview),
		"stroke": object(map[string]*Schema{
			"points": strokePoints, "pressure": defaulted(unit, "1.0"), "size": nullable(positive),
			"color": nullable(color), "opacity": nullable(unit), "smooth": defaulted(flag, "true"),
			"curve": nullable(enumeration("linear", "bezier")), "taper_start": defaulted(unit, "0.0"),
			"taper_end": defaulted(unit, "0.0"), "preserve_alpha": defaulted(flag, "false"),
			"paths": {Type: "array", MinItems: 1, Items: strokePoints},
		}),
		"fill": object(map[string]*Schema{"x": integer, "y": integer, "radius": defaulted(positiveInt, "50")}, "x", "y"),
		"draw_shape": object(map[string]*Schema{
			"shape": enumeration("rectangle", "ellipse", "line"), "x": integer, "y": integer,
			"width": defaulted(positiveInt, "100"), "height": defaulted(positiveInt, "100"),
			"fill": defaulted(flag, "true"), "stroke": defaulted(flag, "false"),
			"x2": nullable(integer), "y2": nullable(integer), "line_width": defaulted(positive, "2.0"),
		}, "shape", "x", "y"),
		"list_tabs":  object(nil),
		"switch_tab": object(map[string]*Schema{"tab_id": nonempty}, "tab_id"),
		"diff": object(map[string]*Schema{
			"diff": {Type: "array", Items: imageSource, MinItems: 2, MaxItems: 2}, "region": region, "scale": zoom,
		}, "diff"),
		"get_canvas_region": object(map[string]*Schema{
			"scale": zoom, "mirror": flag,
			"x":        {Type: "integer", Minimum: pointer(0.0), Maximum: pointer(1e9)},
			"y":        {Type: "integer", Minimum: pointer(0.0), Maximum: pointer(1e9)},
			"width":    {Type: "integer", Minimum: pointer(1.0), Maximum: pointer(32768.0)},
			"height":   {Type: "integer", Minimum: pointer(1.0), Maximum: pointer(32768.0)},
			"layer_id": nullable(nonempty), "filename": defaulted(nonempty, `"region.png"`),
		}, "x", "y", "width", "height"),
		"get_canvas": object(map[string]*Schema{
			"scale":    zoom,
			"filename": defaulted(nonempty, `"canvas.png"`), "show_grid": defaulted(flag, "false"),
			"grid_spacing":        defaulted(&Schema{Type: "integer", Minimum: pointer(8.0), Maximum: pointer(32768.0)}, "100"),
			"diff_with_reference": nullable(nonempty),
			"mirror":              flag, "reference": nonempty, "mode": enumeration("canvas", "layers"),
			"regions":        {Type: "array", Items: canvasRegion, MinItems: 1, MaxItems: 64},
			"columns":        {Type: "integer", Minimum: pointer(1.0), Maximum: pointer(8.0)},
			"thumbnail_size": {Type: "integer", Minimum: pointer(32.0), Maximum: pointer(512.0)},
			"offset":         {Type: "integer", Minimum: pointer(0.0)},
			"limit":          {Type: "integer", Minimum: pointer(1.0), Maximum: pointer(64.0)},
		}),
		"undo": object(nil), "redo": object(nil), "list_layers": object(map[string]*Schema{"bounds": flag}),
		"deselect": object(nil), "get_current_brush": object(nil),
		"clear":            object(map[string]*Schema{"color": defaulted(color, `"#1a1a2e"`)}),
		"save":             object(map[string]*Schema{"path": nonempty}, "path"),
		"open_file":        object(map[string]*Schema{"path": nonempty}, "path"),
		"get_color_at":     object(map[string]*Schema{"x": integer, "y": integer}, "x", "y"),
		"list_brushes":     object(brushes),
		"list_resources":   object(listing, "kind"),
		"run_extension":    object(map[string]*Schema{"name": nonblank(128), "arguments": {Type: "object"}}, "name"),
		"fill_polygon":     object(polygonFields, "points"),
		"gradient_polygon": object(gradient, "points", "color", "gradient_end_color"),
		"transform_layer": object(map[string]*Schema{
			"layer_id": nonempty, "crop": region, "scale": space,
			"translate": {Type: "array", Items: integer, MinItems: 2, MaxItems: 2},
			"rotate":    {Type: "number"},
			"shear":     {Type: "array", Items: &Schema{Type: "number"}, MinItems: 2, MaxItems: 2},
		}),
		"modify_selection": object(map[string]*Schema{
			"operation": enumeration("grow", "shrink", "feather", "smooth", "invert", "border", "move", "dilate", "erode"),
			"radius":    positiveInt, "x": integer, "y": integer,
		}, "operation"),
		"create_layer": object(map[string]*Schema{
			"locked": flag, "inherit_alpha": flag, "opacity": unit,
			"name": defaulted(nonempty, `"Paint Layer"`), "blending_mode": defaulted(blend, `"normal"`),
			"parent_id": nonempty, "above_id": nonempty,
		}),
		"create_group": object(map[string]*Schema{
			"name": defaulted(nonempty, `"Group"`), "parent_id": nonempty, "above_id": nonempty,
		}),
		"move_layer": object(map[string]*Schema{
			"layer_id": nonempty, "parent_id": nonempty, "above_id": nonempty,
		}, "layer_id", "parent_id"),
		"duplicate_layer": object(map[string]*Schema{
			"layer_id": nonempty, "name": nonempty, "parent_id": nonempty, "above_id": nonempty,
		}, "layer_id"),
		"ungroup": object(map[string]*Schema{"layer_id": nonempty}, "layer_id"),
		"set_layer_properties": object(map[string]*Schema{
			"locked": flag, "inherit_alpha": flag,
			"layer_id": nullable(nonempty), "name": nullable(nonempty), "opacity": nullable(unit),
			"visible": nullable(flag), "blending_mode": nullable(blend), "preserve_alpha": nullable(flag),
		}),
		"set_active_layer": object(map[string]*Schema{"layer_id": nonempty}, "layer_id"),
		"delete_layer":     object(map[string]*Schema{"layer_id": nonempty}, "layer_id"),
		"merge_down":       object(map[string]*Schema{"layer_id": nonempty}, "layer_id"),
		"select_rect":      rect, "select_ellipse": rect,
		"select_polygon":  object(map[string]*Schema{"points": polygonPoints, "smooth": defaulted(flag, "false")}, "points"),
		"select_by_alpha": object(map[string]*Schema{"threshold": defaulted(&Schema{Type: "integer", Minimum: pointer(1.0), Maximum: pointer(255.0)}, "1")}),
		"fill_selection":  object(map[string]*Schema{"color": nullable(color), "preserve_alpha": defaulted(flag, "false")}),
		"batch": object(map[string]*Schema{"commands": {Type: "array", MinItems: 1, Items: object(map[string]*Schema{
			"action": nonempty, "params": {Type: "object"}, "as": matching(`^[A-Za-z_][A-Za-z0-9_]*$`),
		}, "action", "params")}}, "commands"),
	}
	maps.Copy(schemas["stroke"].Properties, brush)
	feedback := &Schema{AnyOf: []*Schema{enumeration("auto", "detail", "canvas", "layer"), flag, feedbackRegion}}
	combine := enumeration("replace", "add", "subtract", "intersect", "xor")
	for _, action := range []string{"select_rect", "select_ellipse", "select_polygon", "select_by_alpha"} {
		schemas[action].Properties["combine"] = combine
	}
	mode := enumeration("summary", "errors", "full")
	for _, action := range []string{"draw", "stroke", "fill", "draw_shape", "fill_selection", "clear", "fill_polygon", "gradient_polygon", "batch"} {
		fields := schemas[action].Properties
		fields["result_mode"], fields["preview"] = mode, feedback
		if action != "batch" {
			fields["layer_id"] = nonempty
			if action != "gradient_polygon" {
				fields["frame"] = frame
			}
		}
	}
	for _, schema := range []*Schema{
		schemas["draw"], schemas["batch"], schemas["stroke"], schemas["fill"], schemas["draw_shape"],
		schemas["fill_polygon"], schemas["gradient_polygon"], schemas["select_polygon"], rect,
		schemas["get_canvas"], schemas["get_canvas_region"], schemas["transform_layer"], schemas["modify_selection"],
	} {
		schema.Properties["viewport"] = viewport
		schema.Properties["coordinate_space"] = space
		schema.Properties["scale_brush_size"] = flag
	}
	for _, action := range []string{"get_canvas", "get_canvas_region", "preview_brush"} {
		schemas[action].Properties["inline"] = flag
	}
	for _, action := range []string{"draw", "batch", "stroke", "set_timeline", "create_track", "copy_frame", "make_unique", "label_frames", "set_curve", "seek", "playback", "keyframe", "onion_skin", "export_animation"} {
		fields := schemas[action].Properties
		fields["async"], fields["request_id"], fields["dry_run"] = flag, requestID, flag
	}
	schemas["fill_selection"].Properties["erase"] = flag
	schemas["list_layers"].Properties["result_mode"] = enumeration("summary", "full")
	for _, schema := range schemas {
		if schema.Properties == nil {
			schema.Properties = make(map[string]*Schema)
		}
		schema.Properties["context"] = contextName
	}
	return schemas
}

// Each group's first occurrence of a field supplies its discovery schema.
// Put the broadest variant first (e.g. stroke also accepts pressure points).
// Dispatch validates against the chosen action, including its required fields.
var groups = map[string][]string{
	"animation": {"get_timeline", "set_timeline", "create_track", "copy_frame", "label_frames", "set_curve", "get_curve", "make_unique", "seek", "review_frames", "playback", "keyframe", "onion_skin", "export_animation"},
	"catalog":   {"list_resources", "run_extension"},
	"document":  {"list_tabs", "switch_tab", "new_canvas", "open_file", "save", "undo", "redo"},
	"layer":     {"list_layers", "set_layer_properties", "create_layer", "create_group", "set_active_layer", "move_layer", "duplicate_layer", "transform_layer", "merge_down", "ungroup", "delete_layer"},
	"selection": {"select_rect", "select_ellipse", "select_polygon", "select_by_alpha", "modify_selection", "fill_selection", "deselect"},
	"brush":     {"preview_brush", "set_color", "set_brush", "get_current_brush", "list_brushes"},
	"paint":     {"stroke", "fill", "draw_shape", "fill_polygon", "gradient_polygon", "clear"},
}

// Actions yields read-only wire schemas shared by the plugin generator and MCP help.
func Actions() iter.Seq2[string, *Schema] { return maps.All(actionSchemas) }

// ToolForAction returns the public route for a validated internal action.
func ToolForAction(action string) string {
	for tool, actions := range groups {
		if slices.Contains(actions, action) {
			return tool
		}
	}
	switch action {
	case "get_canvas", "get_canvas_region", "get_color_at", "diff":
		return "view"
	}
	return action
}

var healthSchema = object(map[string]*Schema{"context": contextName})

func InputSchema(tool string) *Schema {
	switch tool {
	case "health":
		return healthSchema
	case "context", "job", "batch":
		return actionSchemas[tool]
	case "draw":
		fields := maps.Clone(actionSchemas[tool].Properties)
		// The bridge defaults to auto only for standalone draw, never a batch child.
		fields["preview"] = defaulted(fields["preview"], `"auto"`)
		return object(fields, "code")
	case "view":
		fields := maps.Clone(actionSchemas["get_canvas"].Properties)
		fields["diff"] = actionSchemas["diff"].Properties["diff"]
		fields["show_grid"] = flag
		grid := *fields["grid_spacing"]
		grid.Default = nil
		fields["grid_spacing"] = &grid
		region := actionSchemas["get_canvas_region"].Properties
		fields["filename"] = nonempty
		fields["layer_id"] = region["layer_id"]
		fields["region"] = &Schema{Type: "array", PrefixItems: []*Schema{region["x"], region["y"], region["width"], region["height"]}, MinItems: 4, MaxItems: 4}
		fields["pixel"] = &Schema{Type: "array", Items: integer, MinItems: 2, MaxItems: 2}
		return object(fields)
	}
	actions := groups[tool]
	if len(actions) == 0 {
		return nil
	}
	fields := map[string]*Schema{"action": enumeration(actions...)}
	for _, action := range actions {
		for name, field := range actionSchemas[action].Properties {
			if fields[name] == nil {
				// Action-specific defaults must not leak to sibling actions.
				if field.Default != nil {
					copy := *field
					copy.Default = nil
					field = &copy
				}
				fields[name] = field
			}
		}
	}
	return object(fields, "action")
}
