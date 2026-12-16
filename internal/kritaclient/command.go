package kritaclient

import (
	"encoding/json"
	"fmt"
	"math"
	"slices"
	"strconv"
	"strings"
)

type Command struct {
	action string
	params json.RawMessage
}

func decodeFields(raw json.RawMessage) (Object, error) {
	if len(raw) == 0 {
		return Object{}, nil
	}
	var fields Object
	if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
		return nil, invalid("params", "expected object")
	}
	return fields, nil
}

// ParseTool translates only MCP routing fields. Batches use internal action names directly.
func ParseTool(tool string, raw json.RawMessage) (Command, error) {
	fields, err := decodeFields(raw)
	if err != nil {
		return Command{}, err
	}
	action := tool
	switch tool {
	case "health":
		return Command{action: tool}, healthSchema.validateFields(fields)
	case "view":
		action = "get_canvas"
		for _, key := range []string{"x", "y", "width", "height"} {
			if fields[key] != nil {
				return Command{}, invalid(key, "use region [x,y,w,h] or pixel [x,y]")
			}
		}
		if fields["diff"] != nil {
			action = "diff"
			break
		}
		if fields["region"] != nil || fields["pixel"] != nil {
			key, keys := "region", []string{"x", "y", "width", "height"}
			action = "get_canvas_region"
			if fields["pixel"] != nil {
				if fields["region"] != nil {
					return Command{}, invalid("pixel", "cannot combine with region")
				}
				key, keys, action = "pixel", keys[:2], "get_color_at"
			}
			var values []json.RawMessage
			if json.Unmarshal(fields[key], &values) != nil || len(values) != len(keys) {
				return Command{}, invalid(key, fmt.Sprintf("expected %d integers", len(keys)))
			}
			delete(fields, key)
			for i, name := range keys {
				fields[name] = values[i]
			}
		}
	case "context", "draw", "batch", "job":
		// The tool name is the action.
	default:
		actions, ok := groups[tool]
		if !ok {
			return Command{}, invalid("tool", "unknown tool: "+tool)
		}
		if json.Unmarshal(fields["action"], &action) != nil || !slices.Contains(actions, action) {
			return Command{}, invalid("action", "expected one of: "+strings.Join(actions, ", "))
		}
		delete(fields, "action")
	}
	return parseAction(action, fields)
}

func (c Command) Params() json.RawMessage { return append(json.RawMessage(nil), c.params...) }

func Parse(action string, raw json.RawMessage) (Command, error) {
	fields, err := decodeFields(raw)
	if err != nil {
		return Command{}, err
	}
	return parseAction(action, fields)
}

func parseAction(action string, fields Object) (Command, error) {
	schema, ok := actionSchemas[action]
	if !ok {
		return Command{}, invalid("action", "Unknown action: "+action)
	}
	if err := schema.validateFields(fields); err != nil {
		return Command{}, fmt.Errorf("Invalid %s parameters: %w", action, err)
	}
	// Only Krita can check that a viewport has an effective coordinate_space:
	// the batch or the active document's context (even default) may supply it.
	if raw := fields["preview"]; len(raw) > 0 && raw[0] == '{' {
		var options struct{ Region [4]int }
		if err := json.Unmarshal(raw, &options); err != nil {
			return Command{}, invalid("preview", "invalid region")
		}
		x, y, w, h := options.Region[0], options.Region[1], options.Region[2], options.Region[3]
		if x < 0 || y < 0 || x > 1e9 || y > 1e9 || w > 32768 || h > 32768 || w*h > 16_000_000 {
			return Command{}, invalid("preview", "invalid dimensions")
		}
	}
	if fields["blending_mode"] != nil && (string(fields["eraser"]) == "true" || string(fields["scene"]) == `"erase"`) {
		return Command{}, invalid("blending_mode", "cannot be combined with erasing")
	}
	if fields["frame"] != nil && action != "get_timeline" && action != "seek" && fields["layer_id"] == nil {
		return Command{}, invalid("frame", "targeted painting requires layer_id")
	}
	switch action {
	case "onion_skin":
		if fields["enabled"] != nil && fields["layer_id"] == nil {
			return Command{}, invalid("enabled", "supply layer_id for the native layer switch")
		}
	case "get_timeline", "set_timeline", "playback", "export_animation":
		if string(fields["details"]) == "true" && fields["layer_id"] == nil {
			return Command{}, invalid("details", "supply layer_id to inspect key labels and clone counts")
		}
		if (fields["start"] == nil) != (fields["end"] == nil) {
			return Command{}, invalid("start", "supply both start and end")
		}
		if fields["start"] != nil {
			start, _ := strconv.Atoi(string(fields["start"]))
			end, _ := strconv.Atoi(string(fields["end"]))
			if action == "export_animation" && end-start >= 600 {
				return Command{}, invalid("end", "export at most 600 frames")
			}
			if start > end || (action == "get_timeline" && end-start >= 4096) {
				return Command{}, invalid("end", "expected ordered range; queries limited to 4096 frames")
			}
		} else if action == "set_timeline" && fields["fps"] == nil {
			return Command{}, invalid("fps", "supply fps or start and end")
		}
	case "create_track":
		if fields["sheet"] == nil {
			if (fields["count"] == nil) == (fields["files"] == nil) {
				return Command{}, invalid("count", "supply count or files, not both")
			}
		} else {
			if fields["count"] != nil || fields["step"] != nil {
				return Command{}, invalid("sheet", "use sheet instead of count and step")
			}
			var sheet [][]json.RawMessage
			if err := json.Unmarshal(fields["sheet"], &sheet); err != nil {
				return Command{}, err
			}
			time, _ := strconv.Atoi(string(fields["start"]))
			seen := make(map[string]bool)
			for _, cell := range sheet {
				var name string
				if err := json.Unmarshal(cell[0], &name); err != nil {
					return Command{}, err
				}
				seen[name] = true
				hold, _ := strconv.Atoi(string(cell[1]))
				time += hold
			}
			if time > 100000 {
				return Command{}, invalid("sheet", "exposures exceed frame 99999")
			}
			if fields["files"] != nil {
				var files []string
				if json.Unmarshal(fields["files"], &files) != nil || len(files) != len(seen) {
					return Command{}, invalid("files", "one PNG per drawing in first appearance order")
				}
			}
		}
	case "copy_frame":
		if string(fields["source"]) == string(fields["frame"]) {
			return Command{}, invalid("frame", "source and destination must differ")
		}
	case "set_curve":
		var keys [][2]float64
		if err := json.Unmarshal(fields["keys"], &keys); err != nil {
			return Command{}, err
		}
		for i, key := range keys {
			if i > 0 && key[0] <= keys[i-1][0] {
				return Command{}, invalid("keys", "frames must strictly increase")
			}
			switch string(fields["channel"]) {
			case `"opacity"`:
				if key[1] < 0 || key[1] > 1 {
					return Command{}, invalid("keys", "opacity must be in 0..1")
				}
			case `"scale_x"`, `"scale_y"`:
				if key[1] < 0.01 || key[1] > 100 {
					return Command{}, invalid("keys", "scale must be in 0.01..100")
				}
			}
		}
	case "review_frames":
		if string(fields["mode"]) == `"onion"` {
			var times []int
			if fields["layer_id"] == nil || json.Unmarshal(fields["frames"], &times) != nil || len(times) != 3 || times[0] >= times[1] || times[1] >= times[2] {
				return Command{}, invalid("frames", "onion requires layer_id and three increasing frame numbers")
			}
		}
	case "preview_brush":
		if fields["presets"] != nil && fields["preset"] != nil {
			return Command{}, invalid("presets", "use preset or presets, not both")
		}
	case "list_resources":
		kind := string(fields["kind"])
		if fields["engine"] != nil && kind != `"preset"` {
			return Command{}, invalid("engine", "only for preset resources")
		}
		if fields["model"] != nil && kind != `"color_depth"` && kind != `"profile"` || fields["depth"] != nil && kind != `"profile"` {
			return Command{}, invalid("kind", "model is for color_depth/profile; depth is for profile")
		}
	case "job":
		op := string(fields["operation"])
		if op != `"wait"` && fields["timeout_ms"] != nil {
			return Command{}, invalid("timeout_ms", "only valid for wait")
		}
		if op == `"list"` {
			if fields["job_id"] != nil || fields["request_id"] != nil {
				return Command{}, invalid("list", "only context can filter jobs")
			}
		} else {
			if fields["context"] != nil {
				return Command{}, invalid("context", "only valid for list")
			}
			if (fields["job_id"] == nil) == (fields["request_id"] == nil) {
				return Command{}, invalid("job", "provide exactly one of job_id and request_id")
			}
		}
	case "draw":
		if fields["trial"] != nil && fields["layer_id"] != nil {
			return Command{}, invalid("trial", "cannot combine with layer_id")
		}
	case "context":
		operation := string(fields["operation"])
		if operation == `"clone"` {
			if fields["name"] == nil {
				return Command{}, invalid("name", "clone requires a destination")
			}
		} else if fields["name"] != nil {
			return Command{}, invalid("name", "only valid for clone")
		}
		if operation != `"create"` && operation != `"update"` {
			for _, key := range []string{"layer_id", "coordinate_space", "scale_brush_size"} {
				if fields[key] != nil {
					return Command{}, invalid(key, "only valid for create or update")
				}
			}
		}
		if operation == `"delete"` && (fields["context"] == nil || string(fields["context"]) == `"default"`) {
			return Command{}, invalid("context", "cannot delete default")
		}
	case "transform_layer":
		if fields["translate"] == nil && fields["rotate"] == nil && fields["scale"] == nil && fields["shear"] == nil && fields["crop"] == nil {
			return Command{}, invalid("transform_layer", "provide translate, rotate, scale, shear or crop")
		}
		if raw := fields["shear"]; raw != nil {
			var angles [2]float64
			if err := json.Unmarshal(raw, &angles); err != nil {
				return Command{}, invalid("shear", "expected two angles")
			}
			for _, angle := range angles {
				if math.Mod(math.Abs(angle), 180) == 90 {
					return Command{}, invalid("shear", "undefined at odd multiples of 90 degrees")
				}
			}
		}
	case "modify_selection":
		switch string(fields["operation"]) {
		case `"grow"`, `"shrink"`, `"feather"`, `"border"`:
			if fields["radius"] == nil {
				return Command{}, invalid("radius", "required for this operation")
			}
		case `"move"`:
			if fields["x"] == nil || fields["y"] == nil {
				return Command{}, invalid("move", "provide absolute x and y")
			}
		}
	case "get_canvas":
		if raw := fields["reference"]; raw != nil {
			var path string
			if err := json.Unmarshal(raw, &path); err != nil || strings.TrimSpace(path) == "" || strings.Contains(path, "://") || strings.ContainsRune(path, 0) {
				return Command{}, invalid("reference", "expected a local image path")
			}
		}
	case "fill_selection":
		if string(fields["erase"]) == "true" && (fields["color"] != nil || string(fields["preserve_alpha"]) == "true") {
			return Command{}, invalid("erase", "cannot use color or preserve_alpha")
		}
	case "get_canvas_region":
		// Schema bounds both dimensions to positive integers <= 32768.
		width, _ := strconv.Atoi(string(fields["width"]))
		height, _ := strconv.Atoi(string(fields["height"]))
		if width*height > 16_000_000 {
			return Command{}, invalid("width", "Preview region exceeds 16M pixels")
		}
	case "batch":
		var entries []struct {
			Action string          `json:"action"`
			Params json.RawMessage `json:"params"`
			As     string          `json:"as,omitempty"`
		}
		if err := json.Unmarshal(fields["commands"], &entries); err != nil {
			return Command{}, fmt.Errorf("decode batch: %w", err)
		}
		aliases := make(map[string]bool)
		for index, entry := range entries {
			if _, known := actionSchemas[entry.Action]; !known || entry.Action == "batch" || entry.Action == "context" || entry.Action == "job" || entry.Action == "run_extension" || entry.Action == "review_frames" || entry.Action == "export_animation" || entry.Action == "playback" ||
				entry.Action == "list_tabs" || entry.Action == "switch_tab" || entry.Action == "diff" {
				return Command{}, invalid("commands", fmt.Sprintf("Invalid batch action at index %d: %s", index, entry.Action))
			}
			values, err := decodeFields(entry.Params)
			if err == nil {
				err = validateChild(values, entry.As, aliases)
			}
			var child Command
			if err == nil {
				child, err = parseAction(entry.Action, values)
			}
			if err != nil {
				return Command{}, fmt.Errorf("Invalid batch parameters at index %d: %w", index, err)
			}
			entries[index].Params = child.params
		}
		encoded, err := json.Marshal(entries)
		if err != nil {
			return Command{}, fmt.Errorf("encode batch commands: %w", err)
		}
		fields["commands"] = encoded
	case "stroke":
		if (fields["paths"] == nil) == (fields["points"] == nil) {
			return Command{}, invalid("points", "provide exactly one of points and paths")
		}
		if string(fields["curve"]) == `"bezier"` {
			paths := []json.RawMessage{fields["points"]}
			if fields["paths"] != nil {
				if err := json.Unmarshal(fields["paths"], &paths); err != nil {
					return Command{}, err
				}
			}
			for _, path := range paths {
				var points []json.RawMessage
				if err := json.Unmarshal(path, &points); err != nil {
					return Command{}, err
				}
				if len(points) < 4 || (len(points)-1)%3 != 0 {
					return Command{}, invalid("points", "Cubic Bezier strokes require 3n+1 points, with n >= 1")
				}
			}
		}
	case "fill_polygon", "gradient_polygon":
		feather, err := strconv.ParseFloat(string(fields["feather"]), 64)
		if err != nil {
			return Command{}, fmt.Errorf("decode feather: %w", err)
		}
		if string(fields["preserve_alpha"]) == "true" && (action == "gradient_polygon" || feather > 0) {
			return Command{}, invalid("preserve_alpha", "Generated independent layers do not support preserve_alpha=True")
		}
	}
	params, err := json.Marshal(fields)
	if err != nil {
		return Command{}, fmt.Errorf("encode parameters: %w", err)
	}
	return Command{action, params}, nil
}

func (c Command) MarshalJSON() ([]byte, error) {
	return json.Marshal(struct {
		Action string          `json:"action"`
		Params json.RawMessage `json:"params"`
	}{c.action, c.params})
}

func validateChild(fields Object, alias string, aliases map[string]bool) error {
	for _, key := range []string{"context", "preview", "result_mode", "inline", "async", "request_id", "dry_run", "trial"} {
		if fields[key] != nil {
			return invalid(key, "not allowed in batch children")
		}
	}
	for _, key := range []string{"layer_id", "parent_id", "above_id"} {
		if raw := fields[key]; raw != nil {
			var id string
			if err := json.Unmarshal(raw, &id); err != nil {
				return err
			}
			if name, ok := strings.CutPrefix(id, "$"); ok && !aliases[name] {
				return invalid(key, "unknown batch alias: "+id)
			}
		}
	}
	if alias != "" {
		if aliases[alias] {
			return invalid("as", "duplicate batch alias: "+alias)
		}
		aliases[alias] = true
	}
	return nil
}
