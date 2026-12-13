package kritaclient

import (
	"encoding/json"
	"fmt"
	"math"
	"strconv"
	"strings"
)

type Command struct {
	action string
	params json.RawMessage
}

type BatchError struct{ Err error }

func (e *BatchError) Error() string { return e.Err.Error() }
func (e *BatchError) Unwrap() error { return e.Err }

func ParseTool(action string, raw json.RawMessage) (Command, error) {
	if len(raw) == 0 {
		raw = json.RawMessage("{}")
	}
	if action == "health" {
		params, err := InputSchema(action).parse(raw)
		return Command{action, params}, err
	}
	if action == "draw_shape" {
		var fields Object
		if err := json.Unmarshal(raw, &fields); err != nil {
			return Command{}, fmt.Errorf("decode parameters: %w", err)
		}
		if _, exists := fields["line_width"]; exists {
			return Command{}, invalid("line_width", "unknown tool parameter (available only in batch)")
		}
	}
	return Parse(action, raw)
}

func (c Command) Action() string          { return c.action }
func (c Command) Params() json.RawMessage { return append(json.RawMessage(nil), c.params...) }

func Parse(action string, raw json.RawMessage) (Command, error) {
	schema, ok := actionSchemas[action]
	if !ok {
		return Command{}, invalid("action", "Unknown action: "+action)
	}
	if len(raw) == 0 {
		raw = json.RawMessage("{}")
	}
	params, err := schema.parse(raw)
	if err != nil {
		return Command{}, fmt.Errorf("Invalid %s parameters: %w", action, err)
	}
	var fields Object
	if err := json.Unmarshal(params, &fields); err != nil {
		return Command{}, fmt.Errorf("decode parameters: %w", err)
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
	switch action {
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
		var region struct{ Width, Height int }
		if err := json.Unmarshal(params, &region); err != nil {
			return Command{}, fmt.Errorf("decode preview region: %w", err)
		}
		if region.Width*region.Height > 16_000_000 {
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
			if _, known := actionSchemas[entry.Action]; !known || entry.Action == "batch" || entry.Action == "context" {
				return Command{}, &BatchError{invalid("commands", fmt.Sprintf("Invalid batch action at index %d: %s", index, entry.Action))}
			}
			child, err := Parse(entry.Action, entry.Params)
			if err == nil {
				var values Object
				if err = json.Unmarshal(entry.Params, &values); err == nil {
					err = validateChild(values, entry.As, aliases)
				}
			}
			if err != nil {
				return Command{}, &BatchError{fmt.Errorf("Invalid batch parameters at index %d: %w", index, err)}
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
	params, err = json.Marshal(fields)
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
	if fields["context"] != nil {
		return invalid("context", "only valid on the outer batch")
	}
	if fields["preview"] != nil || fields["result_mode"] != nil || fields["inline"] != nil {
		return invalid("params", "preview, inline and result_mode belong on the outer call only")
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
