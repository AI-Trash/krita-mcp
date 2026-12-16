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
	"draw":                 `{"code":"ink #243146 5; path @arc M10 50 Q25 10 40 50; use @arc; use @arc -1 0 0 1 120 0"}`,
	"list_tabs":            `{}`,
	"switch_tab":           `{"tab_id":"id-from-list_tabs"}`,
	"diff":                 `{"diff":[{},{"frame":12}],"region":[0,0,128,128]}`,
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

// Keep the tool list short. An action's help can explain syntax the schema cannot express.
func actionDescription(tool, action string) string {
	switch action {
	case "draw":
		return `Separate statements with ; or newline. Start with absolute M x y; append L x y, Q cx cy x y or C ax ay bx by x y. Extra pairs draw lines.
Style lasts until changed in this call: ink #RRGGBB size [opacity], brush <preset name>, profile flat|hair|lash|ink|ribbon. Plain paths use the brush. fill closes a contour; taper fills a variable-width outline (needs size, defaults to hair). Both require opacity=flow=1, eraser off and no blending_mode.
path p M... defines local geometry. path @p M... saves it across calls in the same document/context. Define @p in standalone draw, alone without paint/coordinate options or alongside painting. Only success saves definitions; redefining affects future uses, not existing pixels. Reuse with the current style and coordinates.
[repeat N dx dy] [fill|taper] use @p [a b c d e f] maps (x,y) to (a*x+c*y+e,b*x+d*y+f). N includes the original. Example: use @arc -1 0 0 1 120 0 mirrors across x=60. A local name works the same way. Replace use and its arguments with M... for inline geometry.
trial creates an editable layer on standalone draw without layer_id. frame with layer_id moves to an exact key. preview defaults to auto; use detail for a smaller image, false to skip, or {"region":[0,0,100,100],"scale":2,"overview":true}.`
	case "batch":
		return `Give each step an action and params ({} if empty). Use as on a layer-creating step; reference it later as $name in layer_id, parent_id or above_id. For views use get_canvas, get_canvas_region (x,y,width,height) or get_color_at (x,y).
Set context, preview, result_mode, async, request_id and dry_run on the batch. No inline or trial in children. Define @paths in a separate draw; use them in a batch without new_canvas or open_file.
Standalone only: batch, context, job, list_tabs, switch_tab, diff, playback, review_frames, export_animation and run_extension.`
	case "context":
		return `Omitted context or default uses the live GUI. Each named context in a document keeps its brush, color, active layer, selection, coordinate defaults and saved paths. Pixels, layers, files and undo history are shared. Clone with {"operation":"clone","context":"ink","name":"detail"} for an independent copy of the state, including @paths. Reset clears saved paths; delete releases a non-default context. Neither erases artwork. Closing the document discards its contexts.`
	case "job":
		return `Draw, stroke, batch and animation actions with async in their schema (e.g. create_track and export_animation) accept async:true to enqueue, or request_id alone to wait synchronously with a recoverable record. Reuse an ID only for the same request; a changed payload conflicts. dry_run validates without painting or saving paths.
list accepts only an optional context filter. Give exactly one job_id or request_id for status, wait, result or cancel. Only wait accepts timeout_ms (0..20000, default 20000). Cancel stops between steps; completed work remains.`
	case "diff":
		return `Standalone. Pass exactly two sources in diff: {} for the current canvas, {"layer_id":"..."}, {"frame":12} for a composite, both frame and layer_id for a held animated paint cel, or {"reference":"/art/a.png"}. Use equal dimensions or a shared region [x,y,w,h] inside both. Live sources require standard sRGB RGBA/U8. No filename, inline, mirror or top-level layer_id.`
	case "get_canvas":
		return "Use {} for the canvas. For sheets use regions (rect, optional label and scale), a local reference, or mode:layers. mirror flips the preview only. inline:false returns file metadata. For a two-source heatmap see krita://help/diff."
	case "get_canvas_region":
		return "Crop region [x,y,w,h] in canvas pixels, optionally from layer_id. scale changes output size; mirror flips the image only. inline:false returns file metadata."
	case "get_color_at":
		return "Sample the composite at pixel [x,y]. Returns color only."
	case "stroke":
		return "Use points for one stroke or paths for several. Each has 2..4096 [x,y,pressure?] points; curve:bezier requires 3n+1. Brush settings and blending_mode are temporary. frame with layer_id moves to an exact animation key."
	}
	return descriptions[tool]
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
	case "diff":
		return "Inline PNG only. Black means identical, red marks RGBA differences (including hidden RGB). changed_pixels and absolute bounds [x,y,w,h] use original pixels; bounds is null if identical. scale changes only the PNG, capped at 1536 pixels per side. The live playhead stays put."
	case "list_tabs", "switch_tab":
		return "Standalone. list_tabs returns views with tab_id, name, path, dimensions and active. Use a live tab_id to switch GUI focus. Closed IDs expire."
	case "review_frames":
		return "Standalone inline PNG. Sheet of composited frames or raw paint layer cels (layer_id). mode=onion needs a layer_id and three increasing frames: earlier cyan, later red, middle in original colors. Use region for a common crop. Does not move the live playhead."
	case "list_resources", "list_brushes":
		return "items (brushes for list_brushes), count, total and next_offset. details adds filename and native engine if available. Use engine for an exact preset engine ID, category for a name hint only. Retry with a wider filter if empty. Profiles default to RGBA/U8."
	case "run_extension":
		return "Standalone only. Inspect kind=extension first; all declared arguments required. Returns name and result. A failed document operation may have modified the canvas; inspect before retrying."
	case "preview_brush":
		return "Returns a PNG path, dimensions and native settings or ordered presets on a two-column sheet. Use full names from list_brushes if missing or ambiguous. Requires a canvas."
	case "draw", "stroke", "batch":
		return "Summary reports completed batch steps; full includes per-step results. Draw returns saved_paths for new definitions and trial_layer_id for a trial. async:true returns job_id; dry_run validates without painting. Failures may leave completed work. For preview_error inspect with krita_view; never replay the paint."
	}
	return map[string]string{
		"layer":     "List returns active and layers; use returned UUIDs. Refresh after merge/delete.",
		"document":  "Creation returns dimensions, file operations report their path or document. Verify undo/redo with view.",
		"view":      "PNG path and dimensions or RGBA color. Reuse mapping when present. Reduce region or scale if oversized.",
		"brush":     "Settings are native values. Query get_current_brush after a preset change.",
		"selection": "Selection changes affect later painting. Deselect to remove clipping.",
		"job":       "Check state and completed_count. wait and result include output and previews once finished. If a record expires, inspect the document before resubmitting.",
		"context":   "list returns contexts. get includes paths when present (up to 64 names and 4096 control points per context). Reset stale layer references or select an existing layer.",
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
		if action == "get_canvas_region" || action == "get_color_at" {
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
	return json.Marshal(map[string]any{"tool": "krita_" + tool, "description": actionDescription(tool, action), "inputSchema": input, "example": args, "result": resultGuide(tool, action)})
}
