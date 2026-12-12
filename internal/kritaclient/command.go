package kritaclient

import (
	"encoding/json"
	"fmt"
	"strconv"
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
	if (fields["viewport"] == nil) != (fields["coordinate_space"] == nil) {
		return Command{}, invalid("viewport", "provide both viewport and coordinate_space")
	}
	if raw := fields["preview"]; len(raw) > 0 && raw[0] == '{' {
		var options struct {
			Region [4]int
			Scale  float64
		}
		if err := json.Unmarshal(raw, &options); err != nil {
			return Command{}, invalid("preview", "invalid region")
		}
		x, y, w, h := options.Region[0], options.Region[1], options.Region[2], options.Region[3]
		if x < 0 || y < 0 || x > 1e9 || y > 1e9 || w > 32768 || h > 32768 || w*h > 16_000_000 {
			return Command{}, invalid("preview", "invalid dimensions")
		}
	}
	switch action {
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
		}
		if err := json.Unmarshal(fields["commands"], &entries); err != nil {
			return Command{}, fmt.Errorf("decode batch: %w", err)
		}
		children := make([]json.RawMessage, 0, len(entries))
		for index, entry := range entries {
			if _, known := actionSchemas[entry.Action]; !known || entry.Action == "batch" {
				return Command{}, &BatchError{invalid("commands", fmt.Sprintf("Invalid batch action at index %d: %s", index, entry.Action))}
			}
			child, err := Parse(entry.Action, entry.Params)
			if err == nil {
				var values Object
				if err = json.Unmarshal(entry.Params, &values); err == nil && (values["preview"] != nil || values["result_mode"] != nil || values["inline"] != nil) {
					err = invalid("params", "preview, inline and result_mode belong on the outer call only")
				}
			}
			if err != nil {
				return Command{}, &BatchError{fmt.Errorf("Invalid batch parameters at index %d: %w", index, err)}
			}
			encoded, err := child.MarshalJSON()
			if err != nil {
				return Command{}, fmt.Errorf("encode batch child: %w", err)
			}
			children = append(children, encoded)
		}
		encoded, err := json.Marshal(children)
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
