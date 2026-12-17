# Krita MCP Server

Let an MCP client paint in [Krita](https://krita.org/), manage layers and selections,
and inspect non-destructive PNG previews. This project has **no drawing CLI**: the
`krita-mcp` binary runs the stdio MCP server (or prints build metadata with
`krita-mcp --version`).

## Architecture

```text
MCP client -> krita-mcp (Go stdio binary) -> loopback HTTP -> Krita Python plugin
```

- `cmd/krita-mcp/`: standalone Go entrypoint (`krita-mcp` for stdio MCP, `krita-mcp --version` for build info).
- `internal/mcpserver/`: 13 MCP tools with structured results and inline PNGs.
- `internal/kritaclient/`: strict Go command/batch validation and single-attempt loopback `net/http` transport.
- `krita-plugin/kritamcp/`: HTTP handoff and native painting on Krita's GUI thread,
  geometry preparation, generated polygon layers and selection masking, and preview export.

## Updates

Call `krita_health` with `{}` before updating. The running Go server reports
`server.version`, `server.executable`, `server.os` and `server.arch`. The loaded Python
plugin reports `version` and, from 0.14.0, `plugin_dir`. These are running versions;
replacing files does not reload either process. Older plugins omit the path. If
Krita is offline, the tool returns the connection error with `server` and `update`
metadata. Discovery does not contact GitHub. The MCP handshake also identifies the
[official repository](https://github.com/AI-Trash/krita-mcp) in `serverInfo.websiteUrl`.

Use the [latest stable release](https://github.com/AI-Trash/krita-mcp/releases/latest)
(`update.stable`) by default, or `update.snapshot` for development builds. Verify
both archives against the same release's `SHA256SUMS`. Preserve open work and quit
Krita before replacing the executable, the entire `kritamcp` folder and the adjacent
`kritamcp.desktop`. Restart Krita, reconnect the MCP client, and call `krita_health`
again to confirm both versions. No model calls or API keys are required.

## Installation

End users who extract a prebuilt `krita-mcp_<VERSION>_<OS>_<ARCH>.tar.zst` release
archive do not need external Python or Go installed. Extract the `krita-mcp`
executable (`krita-mcp.exe` on Windows) and install the Krita plugin separately.
A mutable development [snapshot release](https://github.com/AI-Trash/krita-mcp/releases/tag/snapshot)
is available. Building from source
requires Go 1.25+ (tested with Go 1.26.1).

Use a Krita build exposing native `Node.paintPath` and `Node.paintLine`. Those APIs
were probed on macOS Krita 5.3.4.1 with Krita's bundled Python 3.13 (the plugin
uses only Python standard library modules plus Krita's bundled `PyQt5`/`PyKrita`,
with a minimum of Python 3.11 for `typing.assert_never`, and no external `pip` packages).
That probe is **not** a claim that every complete plugin workflow, installer/importer
path, or native Windows/Linux runtime has been verified in the live application.
There is no raster-brush fallback.

### Install the Krita Plugin

Import `krita-mcp-plugin_<VERSION>.zip` in Krita via **Tools > Scripts > Import Python Plugin...**,
or copy **the entire** `krita-plugin/kritamcp/` directory (every `.py` module) and
`krita-plugin/kritamcp.desktop` into Krita's Python plugin directory:

| OS | Directory |
|----|-----------|
| Windows | `%APPDATA%\krita\pykrita\` |
| Linux | `~/.local/share/krita/pykrita/` |
| macOS | `~/Library/Application Support/krita/pykrita/` |

Do not copy only `__init__.py`: the plugin imports sibling modules. Replace the
old folder as a whole when updating. Enable **Krita MCP Bridge** in
**Settings > Configure Krita > Python Plugin Manager**, then **restart Krita**.
Keep a Krita window open. New documents use RGBA/U8; generated pixels, alpha
selection, and pixel sampling require the document/layer color space **RGBA, 8-bit
unsigned integer (U8)**. Convert incompatible documents before running those operations.

### Build or Install the Go Server

Build from a local checkout (requires Go 1.25+, tested with Go 1.26.1):

```sh
go build -o krita-mcp ./cmd/krita-mcp
```

On Windows, build `-o krita-mcp.exe`. You can also install with `go install`:

```sh
# Development branch:
go install github.com/AI-Trash/krita-mcp/cmd/krita-mcp@dev

# Published release tag (once a vX.Y.Z tag is published):
go install github.com/AI-Trash/krita-mcp/cmd/krita-mcp@vX.Y.Z
```

`go install` places the binary in `$GOBIN` or `$(go env GOPATH)/bin` (typically
`~/go/bin/krita-mcp` on macOS/Linux and `%USERPROFILE%\go\bin\krita-mcp.exe` on
Windows). Builds without release `-ldflags` report default metadata
(`krita-mcp dev (commit none, built unknown)`). `go install` installs only the
external MCP server binary; it does **not** download or install the Krita Python
plugin, which must still be imported from the plugin `.zip` or copied into `pykrita`.

### Configure an MCP Client

For Claude Desktop or another stdio MCP client, pass the absolute executable path
(`C:\\absolute\\path\\to\\krita-mcp.exe` on Windows):

```json
{
  "mcpServers": {
    "krita": {
      "command": "/absolute/path/to/krita-mcp",
      "args": [],
      "env": {"KRITA_URL": "http://127.0.0.1:5678"}
    }
  }
}
```

The server communicates with the plugin using `POST /` and
`{"action": "stroke", "params": {...}}`. `GET /health` and `GET /info` report
plugin health/version, installation directory and capabilities; the current base plugin version is `0.14.0`.
The HTTP bridge rejects every request carrying an `Origin` header and requires
`Content-Type: application/json` for command POSTs. Browser access is not supported.
These restrictions do not authenticate callers: local processes remain
unauthenticated, so the bridge is not a secure remote service.

| Setting | Default | Configuration |
|---------|---------|---------------|
| Plugin bind | `127.0.0.1` | Loopback only |
| Plugin port | `5678` | `KRITA_MCP_PORT` in Krita's launch environment; restart Krita |
| Client URL | `http://127.0.0.1:5678` | `KRITA_URL` in the MCP server environment |
| Preview output | `~/krita-mcp-output` | Fixed in plugin code; no runtime configuration setting |

Changing the plugin port requires a matching client URL. Application launchers
may not inherit variables set only in an unrelated terminal.

For separate Krita processes, launch each with its own port, for example
`KRITA_MCP_PORT=5680 krita --nosplash` and `KRITA_URL=http://127.0.0.1:5680 krita-mcp`.
On macOS launch `/Applications/krita.app/Contents/MacOS/krita` directly. Check
`krita_health` before painting. A port separates connections, not preferences,
resources or output files; use separate profiles or distinct output names.

## Tools

Use **krita_draw** for a few strokes, look at the returned PNG, then send the next
visual decision. Use **krita_view** to reframe, **krita_batch** to combine operations
and **krita_job** to track longer work. MCP results are structured objects. On
errors, inspect the completed prefix before deciding whether more painting is safe.
Grouped tools take a flat `action` and only that action's fields. Batch entries instead
use `{action, params, as?}` with the same action names.

For an action's input schema, defaults and example, read the MCP resource
`krita://help/<action>`, e.g. `krita://help/stroke` or `krita://help/transform_layer`.
View topics are `get_canvas`, `get_canvas_region`, `get_color_at` and `diff`. Help is local
and requires no open canvas.

| Tool | Actions or direct arguments |
|---|---|
| `krita_health` | Server and plugin versions, installation paths, repository and update instructions; no canvas required |
| `krita_document` | `list_tabs`, `switch_tab` (tab_id), `new_canvas` (width, height, name, background), `open_file` or `save` (path), `undo`, `redo` |
| `krita_animation` | `get_timeline`, `set_timeline`, `seek`, `create_track`, `copy_frame`, `make_unique`, `label_frames`, `set_curve`, `get_curve`, `review_frames`, `playback`, `keyframe`, `onion_skin`, `export_animation` |
| `krita_draw` | `code`, optional brush defaults, `trial`, preview and mapping |
| `krita_view` | Whole canvas by default, `region:[x,y,w,h]` for a crop, `pixel:[x,y]` for a color, or sheets and comparisons |
| `krita_paint` | `stroke` (points or paths), `fill` (circle), `draw_shape`, `fill_polygon`, `gradient_polygon`, `clear` |
| `krita_layer` | `list_layers`, `create_layer`, `create_group`, `set_active_layer`, `set_layer_properties`, `move_layer`, `duplicate_layer`, `transform_layer`, `merge_down`, `ungroup`, `delete_layer` |
| `krita_selection` | `select_rect`, `select_ellipse`, `select_polygon`, `select_by_alpha`, `modify_selection`, `fill_selection`, `deselect` |
| `krita_catalog` | `list_resources` discovers loaded assets, filter IDs, color capabilities and registered extensions; `run_extension` invokes an explicitly registered operation |
| `krita_brush` | `list_brushes`, `get_current_brush`, `set_brush`, `set_color`, `preview_brush` |
| `krita_context` | Manage per-document [painting contexts](#painting-contexts) with `operation` |
| `krita_batch` | Sequential, non-atomic `commands`, including `draw`; no nested batches, job or context management |
| `krita_job` | `operation`: list, status, wait, result, cancel |

Coordinates are canvas pixels from the top left, x right and y down. Hex colors use
`#RGB`, `#RRGGBB` or Qt's alpha-first `#AARRGGBB`. Use one view per document.
New canvases start on a transparent paint layer above the background. Use absolute
local paths and save to a fresh `.kra` to keep layers. Save an image extension for export.

Use `krita_document` with `{"action":"list_tabs"}`, then
`{"action":"switch_tab","tab_id":"…"}` using a returned ID. IDs identify open
views, even with identical names. Closing a tab invalidates its ID. Switching
is standalone and changes GUI focus for anyone using this Krita instance.

## Draw, inspect, refine

```json
{"name":"krita_document","arguments":{"action":"new_canvas","width":960,"height":720,"background":"#fffefa"}}
```

```json
{"name":"krita_draw","arguments":{"trial":"Arcs","code":"ink #19344c 5; path arc M180 200 Q240 90 330 190; taper use arc; ink #cb5638 2; repeat 4 0 7 taper use arc 1 0 0 1 0 14"}}
```

- Separate statements with newlines or semicolons. Absolute `M x y` starts a path;
  mix `L x y`, `Q cx cy x y` and `C ax ay bx by x y`. Extra pairs are straight lines.
- `ink #RRGGBB size [opacity]`, `brush preset name` and `profile flat|hair|lash|ink|ribbon`
  last for the rest of this call or until changed. Top-level defaults: `preset`,
  `color`, `size`, `opacity`, `flow`, `eraser`, `blending_mode`, `profile` and `layer_id`.
- Ordinary paths use the native brush. Non-flat profiles use segmented pressure;
  `taper M...` makes a variable-width filled outline in one native call (requires size,
  defaults to hair). `fill M...` closes and fills a contour. Both fills use color and
  target, not brush texture; disable erasing and use unit opacity and flow.
- `path @arc M10 40 Q30 0 50 40` saves the original geometry in the current
  document and painting context. A later `use @arc -1 0 0 1 110 0` mirrors it
  using that call's brush, ink and coordinate system. Redefine it to change
  future uses only. Definitions work alone or with paint in a standalone draw;
  batches can read saved paths. Only successful draws publish definitions.
  Context get lists saved names; clone copies them, reset clears them. Limit:
  64 names and 4096 control points per context, in memory until document close.
- `path name M...` stores geometry only for this call. `use name [a b c d e f]` applies
  `(x,y) -> (ax+cy+e,bx+dy+f)`. Prefix a path or use with `repeat N dx dy` for N
  translated copies including the original. Repetition precedes fill/taper.
- `trial:"name"` creates a real, editable paint layer before painting. Use it only on
  standalone draw without `layer_id`. Keep it, or hide it via `krita_layer` with
  `action:"set_layer_properties"`, the returned `trial_layer_id` as `layer_id` and
  `visible:false`. This is not a sandbox or a rollback. Trial creation counts as a step.
- A draw accepts up to 131072 characters, 1024 expanded paths, 65536 output points
  and 16384 prepared native steps. Each pressure path is limited to 1024 native
  calls. Use taper for a solid ink silhouette, or split at a visual decision.

Standalone draw uses `preview:"auto"`: one framed PNG, plus a small overall image for
local work. Framing estimates the area from path controls and pen width, **not**
changed pixels. For an exact crop use `preview:{"region":[60,40,200,100],"scale":2,"overview":true}`.
Use `preview:false` to omit images or `"canvas"` / `"layer"` to choose a projection.
Structured paint and batches default to no preview; set it on the outer call.

```json
{"name":"krita_view","arguments":{"region":[100,80,300,200],"scale":2}}
```

For an unmirrored single image copy **both fields of the returned mapping** into
the next call. For instance, if the crop above came back at 600 by 400:

```json
{"name":"krita_draw","arguments":{"viewport":[100,80,300,200],"coordinate_space":[600,400],"scale_brush_size":true,"code":"ink #273548 4; taper M100 125 C200 30 310 60 460 144"}}
```

The mapping belongs to the main image, never the overview. Do not reuse it after
resizing or switching documents. Mirror and sheet previews omit it. Brush sizes
stay in canvas pixels unless `scale_brush_size:true` (geometric mean of axis scales).
Use `coordinate_space` alone to target the whole canvas. `scale` on a view scales
the exported PNG, including whole-canvas views; the inline image is capped at
1536 pixels on its longer side. `inline:false` returns file metadata for canvas and
region exports. `diff` always returns an inline image.
A `preview_error` does not undo painting. Request a fresh view, never replay the paint.

## Frame-by-frame animation

Use zero-based frames and inclusive ranges. On an open canvas, this creates three
independent transparent keys, holds each for three frames and paints the middle key:

```json
{"name":"krita_batch","arguments":{"commands":[
  {"action":"set_timeline","params":{"fps":24,"start":0,"end":8}},
  {"action":"create_track","params":{"name":"Ball","count":3,"step":3},"as":"ball"},
  {"action":"draw","params":{"layer_id":"$ball","frame":3,"code":"ink #fb6833 8; M 40 40 L 60 40"}}
]}}
```

- Use the returned alias UUID in later calls. Instead of `count`, supply ordered
  local `files` (canvas-sized still PNGs on an sRGB RGBA/U8 canvas). `start` defaults
  to 0, `step` to 1. Krita adds a transparent key at 0 for a later start; it is
  included in `keyframes`. Keep requested keys inside the clip, up to 120 inputs
  and 64M input pixels. The Animation Timeline docker can stay hidden.
- `get_timeline` lists paint layers and exact keys (scan up to 4096 frames with
  `start` and `end`). `frame` inspects the held `source` key without moving the
  playhead. `seek` moves it for everyone. Setting the clip also sets the playback range.
- On draw or direct paint, specify both `layer_id` and `frame` to move to an exact key.
  Held slots are rejected: editing key 3 changes frames 3–5 in this example.
  Krita clones also share pixels. Omit `frame` to use normal live behavior.
- For a labeled inline sheet, call `krita_animation` with
  `{"action":"review_frames","frames":[0,3,6]}`. Add `layer_id` for raw cels
  and their source keys, or also `"mode":"onion"` for a cyan previous and red next
  frame behind the original middle one. Use `region:[x,y,w,h]` to inspect the same
  crop. Review is standalone, uses standard sRGB RGBA/U8, and leaves the playhead alone.
  Save the editable animation as a new `.kra`.

### Playback and export

Use `krita_animation` directly. No screen recording, accessibility permission or
OS automation is needed. Check pixels with `review_frames` or `krita_view`; use
playback to watch the animation in Krita.

- `{"action":"playback","operation":"play","start":8,"end":23,"speed_percent":50,"drop_frames":false}`
  loops that inclusive range at half speed. This selects the range on the timeline
  and moves an out-of-range playhead to the start. Clip duration and document FPS
  stay unchanged. Pause before changing the loop. Timeline selection can change
  the loop later. Speed is 25–200%; dropping frames is a shared Krita setting.
  Use `pause` to hold the displayed frame and `stop` to return to the playback origin.
  Omit `operation` to read `playing`, the displayed `current_frame`, speed, drop mode and ranges.
- `{"action":"keyframe","layer_id":"UUID","direction":"previous"}` moves to the
  strictly previous raster key, including the source of a hold. Use `next` for
  the other direction. No wrap: `found:false` leaves the playhead in place.
- `{"action":"onion_skin","layer_id":"UUID","enabled":true,"master":true,"before":[60,25],"after":[40],"tint":75,"past_color":"#00b5cb","future_color":"#ed445b"}`
  toggles the native lightbulb on an animated paint layer with a transparent
  background. Only `enabled` is layer-specific. The other controls are **shared
  Krita preferences**. Read them first by omitting settings; keep the reply to
  restore them. Each side lists up to 10 opacity percentages, nearest first;
  zero skips a neighbor and `[]` disables a side. For a temporary proof, use
  `review_frames` with `mode:"onion"`. The animation dockers can stay hidden.
- `{"action":"export_animation","path":"/tmp/preview.mp4","start":0,"end":47,"async":true,"request_id":"shot-1"}`
  writes a silent MP4 (odd dimensions padded to even), looping GIF (up to 50 fps)
  or, for a new directory path without an extension, numbered PNGs such as
  `frame-00000.png`. Provide an existing parent and a new destination. Uses the
  full clip by default, document FPS and a clone. Previews do not change the live
  playhead. GIF and MP4 require FFmpeg bundled with Krita or on PATH. Standard
  sRGB RGBA/U8 only; at most 600 frames, 16M pixels per frame and 256M total.

Playback and export are standalone. Use the live GUI context for the transport,
key navigation and native onion controls. All four support job controls.

### Exposure sheets and editable curves

For a 24-frame blink, set the clip to 0..23 and call `krita_animation`:

```json
{"action":"create_track","name":"Eyes","sheet":[["A1",6],["A2",2],["A3",2],["A2",2],["A1",12]]}
```

Each pair is a drawing ID and a duration in frames. Paint the returned
`drawings` entries once (A1 at 0, A2 at 6, A3 at 8). Frames 10 and 12 are
native clones of 6 and 0, not extra paint jobs. The IDs are local to this sheet;
keep the returned map. Optionally provide one PNG per distinct ID in first-use
order. Use `start` to offset the sheet; omit `step` and `count`. A shorter sheet
gets a blank key immediately after its last exposure. At most 120 entries.

- `copy_frame` takes `layer_id`, an exact `source` and an empty destination `frame`.
  Copies are independent unless `linked:true`. Scalar keys in either cell block
  a transfer. Use `make_unique` with `layer_id` and `frame` before revising one clone.
- `label_frames` takes `layer_id`, exact `frames` and `label` (1..8, 0 clears).
  Clones share both pixels and color. Use `get_timeline` with `layer_id` and
  `details:true` for [frame, color, number of other clones] rows.
- For in-betweens, review three frames in onion mode with a shared region. Clip
  a local correction with `select_rect`, draw on an exact key, then `deselect`.
- `set_curve` accepts `layer_id`, `channel` and increasing `keys`, e.g. `[[0,1],[12,0]]`
  for `opacity` (0..1). Choose `linear` (default), `hold` or `bezier` interpolation.
  Transform channels are `x`, `y` (canvas pixels), `scale_x`, `scale_y` (factors),
  `rotation` (Z), `rotation_x`, `rotation_y` (degrees), `shear_x` and `shear_y`.
  Transform keys use the mask's origin. Target a mask or its parent; the first
  write creates a mask if absent. Use its UUID if multiple masks exist. Krita
  initializes the other transform channels too. Existing keys at the specified
  times are updated. `get_curve` samples a channel at `frame` and lists its native keys.
  The Animation Timeline and Animation Curves dockers may remain hidden.
  Curves interpolate properties; draw changes in facial structure by hand.

## Jobs and recovery

```json
{"name":"krita_draw","arguments":{"code":"ink #225e83 2; repeat 24 0 6 M20 20 L110 70","async":true,"request_id":"weave-01"}}
```

```json
{"name":"krita_job","arguments":{"operation":"wait","request_id":"weave-01","timeout_ms":5000}}
```

- Draw, batch, stroke, set_timeline, seek, create_track, copy_frame, make_unique,
  label_frames, set_curve, playback, keyframe, onion_skin and export_animation accept `dry_run:true` for static
  validation and `command_count`, `path_count` and `step_count` without painting or saving paths.
  It cannot check live brush availability, layer state or the eventual canvas scale.
- Use `async:true` to enqueue and return, or supply `request_id` alone to wait synchronously
  with a recoverable record. Choose a new ID (1–128 characters) per intended edit.
  The same ID and payload reuse the original job across clients. Changed content
  conflicts. A dropped connection does not mean that the drawing stopped.
- Give exactly one of `job_id` or `request_id` for status, result, cancel or wait
  (0–20000 ms). List accepts an optional context filter. Job queries bypass the
  painting queue. Wait and result include terminal results and previews. Inspect
  `state`, `completed_count` and `elapsed_ms`. Cancellation stops between steps and
  leaves completed work in place. Do not resubmit a failed prefix under a new ID.
- Records are local to the live plugin. Terminal retention is bounded by 15 minutes
  and 128 jobs; result payloads share a 64 MiB budget. After eviction or a restart,
  inspect the document before submitting again. No persistent exactly-once guarantee.

## Painting contexts

Pass `context` on **each call**. Omitting it or passing `"default"` uses the live
Krita GUI. There is no global switch. A name is a nonblank string of 1–64
characters, never a path. Contexts belong to the **active document**, with a
limit of 64 including `default`. The same name in another document refers to
separate state. Ordinary document calls create a missing name on first use,
copying the default brush settings, foreground color and active layer but
starting with no selection.

- **Isolated by name:** active layer, brush preset, size, opacity, flow, rotation,
  eraser, brush blending mode, foreground color, selection mask and coordinate defaults. Named calls
  do not leave their painting settings in the interactive GUI. Callers using the
  same name share those settings.
- **Shared by everyone:** the active document, pixels, layer tree and layer
  properties, undo/redo history and files (including preview filenames).
  A context is **not access control** or a private canvas. Use different layers
  for different agents. An undo can affect another agent's work, and opening a
  new document changes the target for everyone. Krita still runs commands on
  its GUI thread.

For example, give one agent `ink` and have it use that name on every tool.
Call `krita_context` separately from batches. On `krita_batch`, set `context`
only on the outer call; neither a child `context` parameter nor an action named
`context` is allowed.

```json
{"name":"krita_context","arguments":{"operation":"create","context":"ink","coordinate_space":[1000,1000],"scale_brush_size":true}}
```

```json
{"name":"krita_batch","arguments":{"context":"ink","commands":[
  {"action":"create_layer","params":{"name":"Ink"}},
  {"action":"set_color","params":{"color":"#274055"}},
  {"action":"stroke","params":{"points":[[100,100],[900,900]],"size":3}}
]}}
```

`krita_context` requires `operation`. `context` names the target or source:

| Operation | Behavior |
|---|---|
| `create` | Create a new name. Optionally set `layer_id`, `coordinate_space` or `scale_brush_size`. |
| `list` | Return the active document's `contexts` array. |
| `get` | Inspect an existing context without creating it. |
| `update` | Change `layer_id`, `coordinate_space` or `scale_brush_size` on an existing context. Omitted settings stay unchanged. |
| `clone` | Copy state, including the selection and saved paths, into an independent context. Supply the destination in `name`, e.g. `{"operation":"clone","context":"ink","name":"detail"}`. No layers or pixels are copied. |
| `reset` | Clear saved paths and reinitialize painting state while keeping the name. |
| `delete` | Release an existing context without deleting artwork. Cannot delete `default`. |

`create`, `get`, `update`, `clone` and `reset` return a flat object with
`context`, `layer_id`, `preset`, `size`, `color`, `opacity`, `flow`, `rotation`,
`eraser`, `blending_mode`, `selection` (null or bounds), `coordinate_space` and `scale_brush_size`.
When paths are saved, `paths` lists their names.
The coordinate defaults apply on tools that support them. Use two positive
numbers `[width,height]` and a boolean; explicit call options, including `false`,
override stored defaults without changing them.

If a saved layer UUID disappears, for example after another agent merges layers,
painting must not silently move to the GUI's active layer. Use `krita_layer` (`action:"list_layers"`)
to find a valid UUID, then `krita_layer` (`action:"set_active_layer"`) with the affected `context`
or `krita_context` with `operation:"update"` and `layer_id`. Use `reset` instead
if you want to discard that context's painting settings.

## Native editing

Use `krita_catalog` with `{"action":"list_resources","kind":"preset","filter":"Pencil","limit":8,"details":true}`.
Built-in and installed bundle presets share the same live catalog. Follow `next_offset`
as `offset` until null. Details include the filename and the native preset engine when
available. Use `engine:"colorsmudge"` to select presets by native engine before pagination.
Category filters in `list_brushes` are name hints, not engine detection.

Compare candidates on a temporary document with `krita_brush`
`{"action":"preview_brush","presets":["b) Basic-1","b) Basic-5 Size"],"size":24}`.
Supply 2 to 12 distinct exact names from the list. Read the sheet left to right, then down.
Pass a chosen name to `set_brush`, `stroke` or `draw`. Use `preview:"detail"` for one
automatically framed image up to 512 pixels without an overview, or false for text only.

Other catalog kinds are read-only inventories: `brush` (tips), `gradient`, `pattern`,
`palette`, `workspace`, `filter`, `filter_strategy`, `color_model`, `color_depth` and
`profile`. Specify `model` for depths or `model` and `depth` for profiles (defaults RGBA/U8).
Listing a resource does not execute a filter or change your active painting resources.

Trusted installed Python plugins can opt in on the GUI thread:

```python
from krita import Krita
from kritamcp.extensions import register, unregister

def canvas_size():
    doc = Krita.instance().activeDocument()
    return [doc.width(), doc.height()] if doc else None

register("studio.canvas_size", canvas_size, description="Active dimensions or null",
         parameters={}, effects="read")
# On plugin unload: unregister("studio.canvas_size")
```

Query `kind:"extension"` to inspect descriptions, effects (read or document) and required
scalar parameters (string, integer, number or boolean). Invoke standalone in the live
context with `{"action":"run_extension","name":"studio.canvas_size","arguments":{}}`.
Handlers return JSON, must not open dialogs or block, and are not sandboxed. Effects
are declarations, not permission enforcement. Unregistered menu actions are unavailable.

- `krita_brush` (`action:"list_brushes"`) accepts category blender, smudge, deform, wet, pencil, ink, texture or airbrush.
  Matches are name hints, not engine metadata. Preview scenes: stroke, pressure (constant vs ramp),
  blend, smudge, erase and deform (top before, bottom after). Optional colors set two swatches
  or the grid background and lines. The scene selects a test pattern, not the preset.
- To push an existing contour, find a candidate with `{"category":"deform"}`, then try
  `krita_brush` (`action:"preview_brush"`) with e.g. `{"scene":"deform","preset":"v) Distort Move","exact_match":true,"size":56}`.
  Look for bent lines, not extra paint. Use the exact tested preset with `krita_paint` (`action:"stroke"`) on a
  duplicate containing pixels, without taper or pressure to preserve path continuity.
  This uses the brush engine, not the Liquify transform tool.
- create_layer accepts opacity, inherit_alpha and locked. Use set_layer_properties to edit
  them; inherit_alpha clips against lower layers, preserve_alpha locks existing pixels.
  list_layers accepts bounds=true. Use layer UUIDs, not names.
- transform_layer operates on layer_id or the active layer: scale [sx,sy] factors,
  rotate degrees, shear [x,y] degrees, translate [dx,dy], crop [x,y,w,h], in that order.
  Native transforms resample content and can require several undos. Duplicate first.
- Selection tools accept combine: replace, add, subtract, intersect or xor.
  modify_selection changes the mask only: grow/shrink/border/feather require radius;
  move takes absolute x,y; invert/smooth/dilate/erode need no radius.
- get_canvas accepts mirror, columns and regions (each with rect [x,y,w,h], optional
  label and scale), reference for comparison, or mode layers with thumbnail_size,
  offset and limit. get_canvas_region accepts mirror and scale. Preview only.
- Batch entries may bind create_group, create_layer, duplicate_layer, merge_down or
  gradient_polygon using as. Only later layer_id, parent_id and above_id may reference
  the name with a $ prefix. Aliases expire after one batch. UUIDs remain canonical.

```json
{"commands":[{"action":"create_group","as":"hair","params":{"name":"Hair"}},
{"action":"create_layer","as":"light","params":{"name":"Light","parent_id":"$hair","inherit_alpha":true}}]}
```

## Structured painting

Use `krita_paint` with `action:"stroke"` and exactly one of `points` or `paths`.
Each path is independent. Use `layer_id` for a temporary target. For transparent
removal use `krita_selection` with `action:"fill_selection", erase:true`, a nonempty
selection and unlocked alpha. A clear fills with color; it does not erase.

```json
{"name":"krita_batch","arguments":{"commands":[
  {"action":"create_layer","as":"mark","params":{"name":"Marks"}},
  {"action":"draw","params":{"layer_id":"$mark","code":"ink #296874 3; M30 50 Q50 10 90 50"}},
  {"action":"stroke","params":{"layer_id":"$mark","paths":[[[34,58],[79,58]],[[38,66],[73,66]]]}}
],"preview":"auto"}}
```

Default `result_mode:"summary"` reports completed steps and sparse results. Use
`"errors"` to omit successful rows or `"full"` for diagnostics. Indexes are zero-based
and refer to expanded steps, not source lines. A failure may have drawn part of
the failing step. Never retry a mutation just because feedback was interrupted.

## Native Stroke and Polygon Semantics

Brush options also apply temporarily to `krita_paint` (`action:"stroke"`). Size accepts fractional pixels;
flow and opacity are 0..1, rotation is in degrees (-360..360), eraser is boolean.
Full names win. Partial matches must be unique; use `exact_match=true` to disable partial matching.
The current brush query reports native values (Krita may round or normalize them).
`blending_mode` sets the native brush composite mode (normal, multiply, screen,
add or overlay), independent of layer blending. Use `set_brush` to persist it, or
pass it to `preview_brush`, `stroke` or brush paths in `krita_draw` for a temporary
override. Setting a mode turns erasing off; do not combine it with `eraser:true`,
the erase preview scene or geometric `fill`/`taper` statements. For wet mixing,
choose a smudge preset; changing the composite mode does not switch brush engines.
Preview requires an active document and returns a 512×160 PNG; it briefly switches
views. Use distinct PNG basenames for multiple previews.

Stroke points are `[x,y]` or `[x,y,pressure]`, with at least two points. Scalar
pressure and point pressure are each 0..1 and multiply. `curve=None` uses
Catmull-Rom smoothing when `smooth=True`, otherwise straight segments. Explicit
`curve='linear'` or `'bezier'` overrides smooth; cubic Bezier requires **3n+1**
control points, n >= 1. Tapers are fractions 0..1 of total path length. The current
preset governs pressure-to-width response and hardness; **there is no hardness
argument**. Per-call color/size/opacity and temporary alpha lock are restored.

When scalar and all point pressures equal 1 and no taper is requested, strokes
use one native `paintPath`, including pressure triples whose pressure values are
all 1. Nonunit scalar/point pressure or taper uses sampled native `paintLine`
segments. This is **not a continuous human stroke**: segments reset brush/smudge
state, may change spacing and alpha buildup, round sampled coordinates to
integers, and are expected to produce multiple undo steps. Sampled pressure
chords are bounded to 4 pixels (previously 2); synchronization occurs every
32 native calls plus a final flush, rather than after each segment. This reduces
synchronization overhead while retaining independent native undo entries and
integer-coordinate precision; it does not combine the segments into one undo
step or provide fractional native pressure coordinates. Numeric `undo_steps`
is an **expected, unverified count**, with `undo_steps_verified=False`; native
no-ops can produce a different actual history count. Inspect `engine`, `mode`,
`native_calls`, `undo_steps`, `undo_steps_verified`, and `fidelity_warning` in the result.

Solid unfeathered polygons use native fill on the active layer. Polygon points
are coordinate pairs, at least three distinct vertices; smoothing closes a
Catmull-Rom contour. Feather is 0..256 pixels.

**Every gradient and feathered fill creates an independent new paint layer.**
Raw `setPixelData` on an attached target damaged native undo in API experiments,
so generated data is written to a detached new node before attachment. Results
include `layer_id`, `target_layer_id`, `independent_layer`, and `history` when a
layer is created. There is no automatic merge or promise of preserving the
current layer's alpha: `preserve_alpha=True` is rejected for generated operations.
Active selection clips generated pixels; the target layer's pixels and identity
are left unchanged. An entirely out-of-bounds polygon can return `changed=False`
and `layer_id=None` instead of creating a layer. After attachment, the generated
layer remains active, including within a batch. Creating layer A, generating G,
then creating B places B above G, with G above A. Painting after generating G
targets G until another layer is activated or created.

Gradients accept `linear` or `radial`. Linear direction is degrees: 0 is
left-to-right, 90 top-to-bottom. Radial gradients center on the polygon bounding
box, from `color` in the center to `gradient_end_color` outward. Blending modes
are `normal`, `multiply`, `screen`, `add`, and `overlay`. Layer opacity is 0..1;
`preserve_alpha` on layer properties sets persistent native alpha lock.

## Previews, Batches and Limits

Compare any two sources with `krita_view`, e.g.
`{"diff":[{"frame":10},{"frame":12}],"region":[0,0,240,160],"scale":0.5}`.
Each input is `{}` (current composite), `{"layer_id":"…"}`, a frame (optionally
with an animated paint layer for its held cel), or `{"reference":"/art/a.png"}`.
Use equal dimensions or a common crop inside both sources. The result is an
inline heatmap and the original RGBA `changed_pixels` count and `bounds`
(absolute [x,y,w,h], null when identical). Scale affects only the PNG, capped
at 1536 pixels per side. No file is written. Live sources require sRGB RGBA/U8.

Canvas and region exports from `krita_view` return `path`, `width`, `height`, and optional separate
`diff_path`/`reference_path`. Filename must be a PNG basename; a suffixless name
gains `.png`. A grid is applied to the exported **copy**, never document pixels.
Grid spacing is an integer 8..32768 pixels. Reference images must match canvas
dimensions. Diff compares ungridded 8-bit sRGB RGBA: black is identical; red shows
maximum channel error (minimum visible intensity 48). Untagged references are
assumed sRGB. Source documents and reference images are protected from overwrite.

`krita_view` with `region` reads only the requested rectangle at native resolution.
Use integer canvas coordinates, positive dimensions and a PNG basename. The rectangle
must fit inside the canvas; preview limits apply to the rectangle, not the whole canvas.
It returns `path`, `x`, `y`, `width`, `height` and `layer_id` (null for the canvas).
Pass an ID from `krita_layer` (`action:"list_layers"`) to read that node's projection without changing
visibility, selection or focus. This is not a simulation of compositing over other
layers. Use distinct filenames for multiple previews. Region reads require standard
sRGB (`sRGB-elle-V2-srgbtrc.icc`) RGBA/U8; use `krita_view` for other profiles.

Both client and plugin validate all batch payloads before mutation. Only the plugin schedules incremental execution on Krita's main
thread. Requests wake the GUI through a queued Qt signal instead of polling.
Within one request, adjacent strokes with matching brush settings, layer and
frame can share a temporary brush for a short GUI turn. Each stroke still paints
separately, with its own progress, cancellation boundary and native undo history.
Krita gets control back between groups with the original brush restored. Other
requests never interleave with the active batch.
An unexpected document, view or layer change stops the batch and reports its
completed prefix. Individual native paint calls cannot pause and are not split into
smaller strokes; they can still block the GUI until they finish. Runtime execution
is sequential, **not atomic**: there is no atomic parameter, snapshot,
rollback, or automatic undo. On failure prior changes remain. Full results include
`completed_count`, `results`, `atomic=False`; failures additionally include
`failing_index` and `failing_result`. Nested batches are forbidden. A failed
pressure stroke itself may already have painted some native segments.

Full successful batches retain per-command results and their unique query data, but
move `undo_steps_note` and `fidelity_warning` strings into a top-level
`warnings` list. Warning strings appear once, in first-seen order; `warnings` is
omitted when there are none. Failure results and single-command responses keep
their original warning fields. Generated layers becoming active are expected
batch context changes; unrelated document/view/layer changes still stop a batch.

Draws, batches and multi-path strokes have **no HTTP read timeout**, so long native work can finish.
Their connect and write timeouts stay finite (120 seconds).
Client export/save (`get_canvas`, `get_canvas_region` and `save`) timeouts are **120 seconds**, ordinary
commands **30 seconds**, and `health`/`info` **5 seconds**. These Go HTTP client
timeouts are fixed per command category, with no connection-pool wait limit or
runtime timeout override.
Draws, batches and multi-path strokes have no plugin queue deadline; non-batch requests retain a bounded
admission deadline. The queue holds at most 32 pending requests. A queued operation
can be cancelled before execution; an already executing operation may have an
**unknown outcome**. Neither timeouts nor HTTP transport failures are automatically
retried. Inspect Krita and partial results before retrying a mutation. There is no
hard 60-requests/minute throttle.

The whole batch request and accumulated results are retained in memory; removing
total-count/work and HTTP body-size ceilings does **not** promise infinite memory
or rendering resources. Plugin bounds still include 32 pending requests and 4096
points per operation. Existing per-operation raster bounds are distinct: generated
patches/selections/new canvases have a 4M-pixel budget; several BGRA images and
selection masks can coexist in memory. Previews allow 16M pixels, 32768 pixels
per side, 128 MiB encoded images and 2048 grid lines. Native undo/redo requests
return `history_verified=False`: an enabled QAction does not prove history
changed. Pressure operations may need multiple steps. Save checkpoints.

## Versioning and Releases

The root [`version`](version) file holds a stable SemVer base (`0.13.0`, without a `v` prefix).

- **`main` (stable releases)**: Pushing to `main` publishes `v<VERSION>` as a
  non-prerelease using `andelf/nightly-release`, as in LavaFishing. Reusing a
  version can advance its tag and replace existing assets; releases are not
  protected against overwrites. Bump [`version`](version) for a new stable release.
- **`dev` (mutable snapshots)**: Pushing to `dev` replaces the `snapshot` tag and
  prerelease with version `<VERSION>-dev.<12-char-commit-sha>` using
  `andelf/nightly-release`. Prereleases are excluded from GitHub's latest stable
  release. New snapshot runs cancel older runs. The action only advances tags
  fast-forward; non-fast-forward history can fail after old assets are removed.
- **Workflow structure**: [`.github/workflows/stable.yml`](.github/workflows/stable.yml)
  and [`.github/workflows/snapshot.yml`](.github/workflows/snapshot.yml) each contain
  one push-only publication job: checkout, Go setup/cache, version extraction,
  UPX installation, plugin packaging, GoReleaser build, and release publication.
  There are no PR triggers or verification jobs. Each checks out the exact event
  SHA with full history and grants `contents: write` for publication.
  Stable and snapshot publication have both been verified on GitHub.
- **Release artifacts**: The workflows and [`.goreleaser.yaml`](.goreleaser.yaml)
  use GoReleaser `v2.18.3` and UPX `v5.2.1` (installed via
  `jaxxstorm/action-install-gh-release`) to build six CGO-disabled server archives
  (`krita-mcp_<VERSION>_<OS>_<ARCH>.tar.zst` for `darwin`, `linux`, and `windows` on
  `amd64` and `arm64`), the Krita importer archive `krita-mcp-plugin_<VERSION>.zip`
  (with only the archive copy of `kritamcp/bridge.py` stamped to `<VERSION>`),
  and `SHA256SUMS`. The plugin ZIP is staged outside `dist` while GoReleaser cleans
  and builds; GoReleaser generates checksums for all seven archives.
- **Compression**: GoReleaser's native `tar.zst` archiving is used directly without
  custom compression helpers or custom zstd level/thread overrides. Native UPX
  `compress: best` runs on `linux` and `windows` (`amd64` and `arm64`),
  while `darwin` binaries are left unpacked because UPX does not support modern macOS.
  The plugin `.zip` is the sole `.zip` asset because Krita's **Import Python Plugin**
  action expects a `.zip` archive.
- **Local GoReleaser check**: `.goreleaser.yaml` reads `RELEASE_VERSION` and
  `PLUGIN_ZIP` from the environment and requires `upx` on `PATH` (with `UPX` unset)
  when running `goreleaser check` or `goreleaser release --snapshot --clean --skip=publish`.

## Verification and Credits

Run the Go server tests and static checks:

```sh
go test ./...
go test -race ./...
go vet ./...
```

Run the plugin Python unit tests (Python 3.11+):

```sh
python3 -B -m unittest discover -s tests -p "test_*.py" -v
```

`tests/test_bridge.py` and the pure-geometry tests in `tests/test_rendering.py`
run with the Python standard library alone. Qt-dependent tests in
`tests/test_rendering.py` and `tests/test_lifecycle.py` skip automatically when
`PyQt5` is unavailable; set `KRITA_MCP_TEST_PYTHON` (plus optional
`KRITA_MCP_TEST_PYTHONHOME` and `KRITA_MCP_TEST_FRAMEWORK_PATH`) to run
`tests/test_lifecycle.py` against a real Qt/Krita Python runtime, and provide
`PyQt5` (plus `PyKrita` for `tests/test_preview.py`) on `PYTHONPATH` for
`tests/test_commands.py` and `tests/test_preview.py`.

Unit tests and CI cross-builds do not substitute for live Krita QA across target
operating systems. Isolated native functional tests on macOS Krita 5.3.4.1 pass,
but isolated Krita exits with `SIGSEGV` (`-11`); that shutdown crash remains
unresolved. Crash-free shutdown, live plugin installation/importer GUI workflows,
and native Windows/Linux runtime execution are not verified.

Architecture and painting-workflow ideas were inspired by MIT-licensed
[edithatogo/krita-cli](https://github.com/edithatogo/krita-cli); this remains an MCP
bridge, not a CLI port. Release workflow design was inspired by
[teamsunset/LavaFishing](https://github.com/teamsunset/LavaFishing). MCP protocol
handling uses [`github.com/modelcontextprotocol/go-sdk`](https://github.com/modelcontextprotocol/go-sdk)
(`v1.8.0`). This project's [LICENSE](LICENSE) remains unchanged (MIT).
