package mcpserver

import (
	"context"
	"encoding/json"
	"maps"

	"github.com/AI-Trash/krita-mcp/internal/kritaclient"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// Examples use public arguments. Group routing and parameter rules come from the contract.
var examples = map[string]string{
	"get_timeline":         `{}`,
	"set_timeline":         `{"fps":24,"start":0,"end":47}`,
	"create_track":         `{"name":"Ball","count":4,"step":3}`,
	"copy_frame":           `{"layer_id":"eyes","source":6,"frame":10,"linked":true}`,
	"label_frames":         `{"layer_id":"eyes","frames":[0,6,8],"label":3}`,
	"set_curve":            `{"layer_id":"art","channel":"opacity","keys":[[0,1],[12,0.2]]}`,
	"get_curve":            `{"layer_id":"art","channel":"opacity","frame":6}`,
	"make_unique":          `{"layer_id":"eyes","frame":10}`,
	"seek":                 `{"frame":6}`,
	"review_frames":        `{"frames":[0,3,6],"columns":3}`,
	"playback":             `{"operation":"status"}`,
	"keyframe":             `{"layer_id":"eyes","direction":"next"}`,
	"onion_skin":           `{"layer_id":"eyes","enabled":true,"before":[60,25],"after":[40],"tint":75}`,
	"export_animation":     `{"path":"/tmp/preview.gif","start":0,"end":23}`,
	"new_canvas":           `{"width":640,"height":480}`,
	"open_file":            `{"path":"/art/study.kra"}`,
	"save":                 `{"path":"/art/study.kra"}`,
	"draw":                 `{"code":"ink #243146 5; M10 80 Q40 15 70 80","blending_mode":"multiply"}`,
	"get_canvas":           `{"scale":0.5}`,
	"get_canvas_region":    `{"region":[10,12,140,90],"scale":2}`,
	"get_color_at":         `{"pixel":[32,40]}`,
	"create_layer":         `{"name":"Ink"}`,
	"create_group":         `{"name":"Sketch"}`,
	"set_active_layer":     `{"layer_id":"<layer UUID>"}`,
	"move_layer":           `{"layer_id":"<layer UUID>","parent_id":"<group UUID>"}`,
	"set_layer_properties": `{"opacity":0.7}`,
	"duplicate_layer":      `{"layer_id":"<layer UUID>","name":"Trial"}`,
	"transform_layer":      `{"translate":[15,-4]}`,
	"merge_down":           `{"layer_id":"<layer UUID>"}`,
	"ungroup":              `{"layer_id":"<group UUID>"}`,
	"delete_layer":         `{"layer_id":"<layer UUID>"}`,
	"list_layers":          `{"bounds":true}`,
	"select_rect":          `{"x":0,"y":0,"width":80,"height":80}`,
	"select_ellipse":       `{"x":10,"y":10,"width":50,"height":30}`,
	"select_polygon":       `{"points":[[1,2],[15,8],[4,18]]}`,
	"select_by_alpha":      `{"threshold":128}`,
	"modify_selection":     `{"operation":"grow","radius":4}`,
	"fill_selection":       `{"color":"#ff9c40"}`,
	"set_color":            `{"color":"#683ca5"}`,
	"set_brush":            `{"size":16,"blending_mode":"multiply"}`,
	"list_resources":       `{"kind":"preset","filter":"Pencil","details":true}`,
	"run_extension":        `{"name":"studio.canvas_size","arguments":{}}`,
	"list_brushes":         `{"category":"smudge"}`,
	"preview_brush":        `{"scene":"blend","blending_mode":"screen"}`,
	"stroke":               `{"points":[[5,5],[45,40]],"size":8,"blending_mode":"multiply"}`,
	"fill":                 `{"x":45,"y":45,"radius":15}`,
	"draw_shape":           `{"shape":"ellipse","x":25,"y":25,"width":55,"height":20}`,
	"fill_polygon":         `{"points":[[0,0],[45,10],[10,35]]}`,
	"gradient_polygon":     `{"points":[[0,0],[45,10],[10,35]],"color":"#f90","gradient_end_color":"#fe8"}`,
	"clear":                `{"color":"#fff"}`,
	"batch":                `{"commands":[{"action":"create_layer","params":{"name":"Ink"},"as":"ink"},{"action":"draw","params":{"layer_id":"$ink","code":"M0 0 L30 40"}}]}`,
	"context":              `{"operation":"create","context":"ink"}`,
	"job":                  `{"operation":"list"}`,
}

func resultGuide(tool, action string) string {
	switch action {
	case "get_timeline":
		return "Returns document fps, inclusive clip and playback ranges, current frame and per-layer keyframes. Scan up to 4096 frames; narrow with start/end or layer_id. source is the key held at the inspected frame (null before the first key). Use details:true with layer_id for [frame,color label,other linked keys count] rows."
	case "set_timeline":
		return "Set fps and/or inclusive clip start and end (both required together); does not retime drawings. Returns the observed timeline."
	case "create_track":
		return "New raster track. Give count or canvas-sized PNG files (sRGB RGBA/U8), optional start/step. Or sheet:[[drawing ID,held frames],...] instead of count/step: repeated IDs are native clones. Optional files: one per distinct ID, first use order. Returns drawings (ID to first key) and keyframes including transparent lead/tail keys. Up to 120 entries, 64M input pixels. Batch alias supported."
	case "copy_frame":
		return "Copy one exact raster key into an empty frame of the same layer. Independent by default; linked:true shares pixels and color label. Never replaces a key. Avoid source or destination cells carrying other channel keys."
	case "label_frames":
		return "Set the Krita color index (0 clears, 1..8 color) on exact raster keys. Linked drawings share the color; use make_unique first to label just one."
	case "set_curve":
		return "Add or update native [frame,value] keys in ascending order. interpolation: linear, hold or bezier. Opacity 0..1 targets a layer. Transform x/y in pixels, scale_x/y factors 0.01..100, rotation in degrees around the mask origin, shear_x/y and rotation_x/y use a native transform mask. A layer creates or reuses its only mask; specify the mask UUID when ambiguous. Returns the edited layer_id."
	case "get_curve":
		return "Read native keys as [frame,value,interpolation] and sample at frame (default: playhead). Requires one layer or mask. Does not scrub the document."
	case "make_unique":
		return "Detach an exact cloned key, preserving its pixels. Future edits no longer affect its siblings."
	case "seek":
		return "Move the shared playhead to frame, including holds. Returns the observed frame. Inspect with krita_view."
	case "playback":
		return "Control the native animation preview (default status). play and pause are idempotent; stop returns to the playback origin. speed_percent 25..200 and drop_frames affect preview, not document FPS. Optional inclusive start/end set a loop within the clip via the timeline selection. Reports live displayed current_frame and playing. Pause before editing."
	case "keyframe":
		return "Move to the previous or next exact raster key on layer_id, within the clip. No wrapping; found=false leaves the playhead unchanged."
	case "onion_skin":
		return "Native Krita onions. Omit settings to inspect. enabled is per animated paint layer, requires layer_id. Global master, before/after (nearest first, 0..10 opacity percentages, [] disables side), tint (0..100), past_color and future_color (#RRGGBB) persist across documents. Use review_frames mode onion for a non-mutating proof."
	case "export_animation":
		return "Export a new local .gif or .mp4, or PNG sequence to a new folder. Defaults to the full clip; optional inclusive start/end. Uses document FPS and a clone, ignores preview speed; silent video, GIF up to 50 fps. Standard sRGB RGBA/U8. Up to 600 frames and 256M total pixels. Use async with request_id for long jobs. No screen capture."
	case "review_frames":
		return "Standalone inline PNG. Sheet of composited frames or raw paint layer cels (layer_id). mode=onion needs a layer_id and three increasing frames: earlier cyan, later red, middle in original colors. Use region for a common crop. Does not move the live playhead."
	case "list_resources", "list_brushes":
		return "items (brushes for list_brushes), count, total and next_offset. details adds filename and native engine if available. Use engine for an exact preset engine ID, category for a name hint only. Retry with a wider filter if empty. Profiles default to RGBA/U8."
	case "run_extension":
		return "Standalone only. Inspect kind=extension first; all declared arguments required. Returns name and result. A failed document operation may have modified the canvas; inspect before retrying."
	case "preview_brush":
		return "Returns a PNG path, dimensions and native settings or ordered presets on a two-column sheet. Use full names from list_brushes if missing or ambiguous. Requires a canvas."
	case "draw", "stroke", "batch":
		return "Summary reports completed steps for batches; full includes per-step results. Async returns job_id; wait/result retrieve output. Errors can leave a completed prefix. Never repeat paint for preview_error; inspect with view."
	}
	return map[string]string{
		"layer":     "List returns active and layers; use returned UUIDs. Refresh after merge/delete.",
		"document":  "Creation returns dimensions, file operations report their path or document. Verify undo/redo with view.",
		"view":      "PNG path and dimensions or RGBA color. Reuse mapping when present. Reduce region or scale if oversized.",
		"brush":     "Settings are native values. Query get_current_brush after a preset change.",
		"selection": "Selection changes affect later painting. Deselect to remove clipping.",
		"job":       "List returns jobs; other operations report state and completed_count. Inspect the canvas if expired.",
		"context":   "List returns contexts. Reset stale layer references or select an existing layer.",
		"paint":     "Summary reports ok and any new layer ID. Check partial failures before retrying.",
	}[tool]
}

func addHelp(server *mcp.Server) {
	for action, schema := range kritaclient.Actions() {
		tool := kritaclient.ToolForAction(action)
		uri := "krita://help/" + action
		server.AddResource(&mcp.Resource{URI: uri, Name: "krita_" + tool + ": " + action, MIMEType: "application/json"},
			func(context.Context, *mcp.ReadResourceRequest) (*mcp.ReadResourceResult, error) {
				body, err := actionHelp(tool, action, schema)
				if err != nil {
					return nil, err
				}
				return &mcp.ReadResourceResult{Contents: []*mcp.ResourceContents{{URI: uri, MIMEType: "application/json", Text: string(body)}}}, nil
			})
	}
}

func actionHelp(tool, action string, schema *kritaclient.Schema) ([]byte, error) {
	input := *schema
	args := map[string]any{}
	if example := examples[action]; example != "" {
		if err := json.Unmarshal([]byte(example), &args); err != nil {
			return nil, err
		}
	}
	switch {
	case tool == "view":
		input.Properties = maps.Clone(schema.Properties)
		for _, field := range []string{"x", "y", "width", "height"} {
			delete(input.Properties, field)
		}
		if action != "get_canvas" {
			key := "region"
			if action == "get_color_at" {
				key = "pixel"
			}
			input.Properties[key] = kritaclient.InputSchema(tool).Properties[key]
			input.Required = []string{key}
		}
	case tool == "draw":
		input = *kritaclient.InputSchema(tool)
	case tool != action:
		args["action"] = action
		input.Properties = maps.Clone(schema.Properties)
		input.Properties["action"] = &kritaclient.Schema{Type: "string", Enum: []string{action}}
		input.Required = append([]string{"action"}, schema.Required...)
	}
	return json.Marshal(map[string]any{"tool": "krita_" + tool, "description": descriptions[tool], "inputSchema": input, "example": args, "result": resultGuide(tool, action)})
}
