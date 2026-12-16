package mcpserver

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func TestStdio_whenBuiltBinary_allToolsRoundTrip(t *testing.T) {
	plugin := newPlugin(t)
	binary := buildBinary(t)
	session := connectBinary(t, plugin, binary)
	info := session.InitializeResult().ServerInfo
	if info.Name != "krita-mcp" || info.Version != "parity-test" || info.WebsiteURL != "https://github.com/AI-Trash/krita-mcp" || !strings.Contains(info.Description, "abc123") {
		t.Fatalf("build metadata missing: %+v", info)
	}
	for action, tc := range toolCases {
		before := len(plugin.received())
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_" + tc.tool, Arguments: tc.args})
		if err != nil || result.IsError {
			t.Fatalf("%s: result=%+v error=%v", action, result, err)
		}
		requests := plugin.received()
		if len(requests) != before+1 {
			t.Fatalf("%s HTTP count=%d", action, len(requests)-before)
		}
		last := requests[len(requests)-1]
		if action == "health" {
			if last.Path != "/health" || last.Method != "GET" {
				t.Fatal("health route changed")
			}
		} else {
			var envelope struct{ Action string }
			if err := json.Unmarshal(last.Body, &envelope); err != nil {
				t.Fatal(err)
			}
			if envelope.Action != action || last.Method != "POST" {
				t.Fatalf("wrong forwarding: %s", last.Body)
			}
		}
		encoded, err := json.Marshal(result.StructuredContent)
		if err != nil {
			t.Fatal(err)
		}
		assertJSON(t, json.RawMessage(result.Content[0].(*mcp.TextContent).Text), encoded)
		if action == "health" {
			var reply map[string]json.RawMessage
			if err := json.Unmarshal(encoded, &reply); err != nil {
				t.Fatal(err)
			}
			var server, update map[string]string
			if err := json.Unmarshal(reply["server"], &server); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(reply["update"], &update); err != nil {
				t.Fatal(err)
			}
			wantFile, err := os.Stat(binary)
			if err != nil {
				t.Fatal(err)
			}
			gotFile, err := os.Stat(server["executable"])
			if err != nil || !os.SameFile(gotFile, wantFile) || server["version"] != info.Version || server["commit"] != "abc123" {
				t.Fatalf("wrong running server: %v", server)
			}
			if update["repository"] != info.WebsiteURL || update["stable"] != info.WebsiteURL+"/releases/latest" || update["snapshot"] != info.WebsiteURL+"/releases/tag/snapshot" || update["instructions"] == "" {
				t.Fatalf("missing release sources: %v", update)
			}
			delete(reply, "server")
			delete(reply, "update")
			encoded, err = json.Marshal(reply)
			if err != nil {
				t.Fatal(err)
			}
		}
		assertJSON(t, encoded, json.RawMessage(defaultReply))
	}
}

func TestHealthWhenKritaOffline(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	plugin.server.Close()
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_health", Arguments: json.RawMessage(`{}`)})
	if err != nil {
		t.Fatal(err)
	}
	var reply struct {
		Error, Version, Plugin string
		Server, Update         map[string]string
	}
	if err := json.Unmarshal([]byte(result.Content[0].(*mcp.TextContent).Text), &reply); err != nil {
		t.Fatal(err)
	}
	if !result.IsError || reply.Error == "" || reply.Version != "" || reply.Plugin != "" || reply.Server["version"] != "test" || reply.Update["stable"] == "" {
		t.Fatalf("offline discovery: %+v", reply)
	}
}

func TestContextRouting(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for _, tc := range toolCases {
		toolName := "krita_" + tc.tool
		var args map[string]json.RawMessage
		if err := json.Unmarshal(tc.args, &args); err != nil {
			t.Fatal(err)
		}
		args["context"] = json.RawMessage(`"../ink"`)
		before := len(plugin.received())
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: toolName, Arguments: args})
		if err != nil || result.IsError {
			t.Fatalf("%s result=%+v error=%v", toolName, result, err)
		}
		requests := plugin.received()[before:]
		if len(requests) != 1 {
			t.Fatalf("%s: requests=%v", toolName, requests)
		}
		request := requests[0]
		if toolName == "krita_health" {
			if request.Method != "GET" || request.Path != "/health" {
				t.Fatalf("health route: %+v", request)
			}
			continue
		}
		var body struct{ Params struct{ Context string } }
		if err := json.Unmarshal(request.Body, &body); err != nil || body.Params.Context != "../ink" || request.Path != "/" {
			t.Errorf("%s lost or misrouted context: %+v", toolName, request)
		}
	}
}

func TestContextBatchErrorsPreventHTTP(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for _, child := range []string{`{"action":"context","params":{"operation":"list"}}`, `{"action":"undo","params":{"context":"ink"}}`} {
		args := json.RawMessage(`{"context":"ink","commands":[{"action":"undo","params":{}},` + child + `]}`)
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_batch", Arguments: args})
		if err != nil || !result.IsError || !strings.Contains(result.Content[0].(*mcp.TextContent).Text, "index 1") || len(plugin.received()) != 0 {
			t.Fatalf("child=%s result=%+v error=%v", child, result, err)
		}
	}
}

func TestTools_whenInvalidInputs_preventHTTP(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for _, example := range []struct{ action, arguments string }{
		{"paint", `{"action":"stroke","points":[[0,0],[1,1]],"pressure":2}`},
		{"paint", `{"action":"stroke","points":[[0,0],[1,1]],"curve":"bezier"}`},
		{"paint", `{"action":"draw_shape","shape":"line","x":0,"y":0,"line_width":0}`},
		{"paint", `{"action":"gradient_polygon","points":[[0,0],[1,0],[0,1]],"color":"#000","gradient_end_color":"#fff","preserve_alpha":true}`},
		{"health", `{"context":"\u3000"}`}, {"document", `{"action":"undo","context":null}`},
		{"brush", `{"action":"set_color","context":false,"color":"#fff"}`},
		{"context", `{"operation":"get","coordinate_space":[100,200]}`},
		{"context", `{"operation":"clone","name":"  "}`},
		{"health", `{"extra":1}`}, {"document", `{"action":"new_canvas","width":true}`},
		{"layer", `{"action":"set_layer_properties","opacity":"0.5"}`},
		{"animation", `{"action":"create_track","name":"A","count":2,"files":["a.png"]}`},
		{"animation", `{"action":"create_track","name":"A","sheet":[["A1",0]]}`},
		{"animation", `{"action":"create_track","name":"A","sheet":[["A1",2]],"step":1}`},
		{"animation", `{"action":"create_track","name":"A","start":99999,"sheet":[["A",2]]}`},
		{"animation", `{"action":"create_track","name":"A","sheet":[["A",1],["B",2]],"files":["x.png"]}`},
		{"animation", `{"action":"copy_frame","layer_id":"target","source":3,"frame":3}`},
		{"animation", `{"action":"label_frames","layer_id":"target","frames":[0],"label":9}`},
		{"animation", `{"action":"set_curve","layer_id":"target","channel":"opacity","keys":[[0,1.2]]}`},
		{"animation", `{"action":"set_curve","layer_id":"target","channel":"scale_y","keys":[[0,0]]}`},
		{"animation", `{"action":"set_curve","layer_id":"target","channel":"x","keys":[[3,2],[2,3]]}`},
		{"animation", `{"action":"set_curve","layer_id":"target","channel":"x","keys":[[1,0],[1,2]]}`},
		{"animation", `{"action":"get_timeline","details":true}`},
		{"document", `{"action":"switch_tab"}`},
		{"batch", `{"commands":[{"action":"switch_tab","params":{"tab_id":"v1"}}]}`},
		{"view", `{"diff":[{}]}`}, {"view", `{"diff":[{},{},{}]}`},
		{"view", `{"diff":[{}, {"frame":-1}]}`}, {"view", `{"diff":[{},{}],"pixel":[0,0]}`},
		{"view", `{"diff":[{}, {"reference":"p.png","layer_id":"a"}]}`},
		{"animation", `{"action":"review_frames","mode":"onion","frames":[0,0,1],"layer_id":"a"}`},
		{"animation", `{"action":"playback","operation":"toggle"}`},
		{"animation", `{"action":"playback","speed_percent":201}`},
		{"animation", `{"action":"playback","speed_percent":24}`},
		{"animation", `{"action":"playback","start":0}`},
		{"animation", `{"action":"playback","start":7,"end":4}`},
		{"animation", `{"action":"keyframe","direction":"backward","layer_id":"alpha"}`},
		{"animation", `{"action":"onion_skin","enabled":true}`},
		{"animation", `{"action":"onion_skin","layer_id":"a","master":1}`},
		{"animation", `{"action":"onion_skin","after":[25,101]}`},
		{"animation", `{"action":"onion_skin","before":[10,10,10,10,10,10,10,10,10,10,10]}`},
		{"animation", `{"action":"onion_skin","past_color":"#1234"}`},
		{"animation", `{"action":"onion_skin","tint":101}`},
		{"animation", `{"action":"export_animation","path":"/tmp/movie.mp4","start":4,"end":604}`},
		{"animation", `{"action":"export_animation","path":"/tmp/movie.gif","end":3}`},
		{"animation", `{"action":"set_timeline","start":2,"end":1}`},
		{"draw", `{"frame":1,"code":"M1 1 L2 2"}`},
		{"layer", `{"action":"undo"}`}, {"document", `{"action":"undo","width":3}`},
		{"paint", `{"action":"fill","params":{"x":1,"y":2}}`}, {"brush", `{}`},
		{"paint", `{"action":"fill","x":1,"y":2,"async":true}`},
		{"view", `{"region":[-1,0,2,2]}`}, {"view", `{"region":[0,0,4001,4000]}`},
		{"view", `{"region":[0,0,1,1],"layer_id":""}`}, {"view", `{"scale":8.1}`},
		{"view", `{"region":[0,0,2,2],"pixel":[1,1]}`}, {"view", `{"pixel":[1,1],"scale":2}`},
		{"view", `{"pixel":[1.2,1]}`}, {"view", `{"region":[0,0,3]}`}, {"view", `{"pixel":[1,1],"x":1}`},
		{"view", `{"x":0,"y":0,"width":1,"height":1}`},
	} {
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_" + example.action, Arguments: json.RawMessage(example.arguments)})
		if err != nil || !result.IsError {
			t.Fatalf("%s: result=%+v error=%v", example.action, result, err)
		}
	}
	if len(plugin.received()) != 0 {
		t.Fatal("invalid tool input reached plugin")
	}
}

func TestTools_whenPaintFails_returnsStructuredError(t *testing.T) {
	plugin := newPlugin(t)
	plugin.respond(500, `{"error":"No active layer"}`)
	session := connectMemory(t, plugin)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_paint", Arguments: toolCases["fill"].args})
	if err != nil {
		t.Fatal(err)
	}
	if text, ok := result.Content[0].(*mcp.TextContent); !result.IsError || !ok || text.Text != `{"error":"No active layer"}` {
		t.Fatalf("result=%+v", result)
	}
}

func TestTools_whenGeneratedLayer_preservesAllMetadata(t *testing.T) {
	plugin := newPlugin(t)
	detail := `{"status":"ok","mode":"generated_layer","layer_id":"new-layer","target_layer_id":"original-layer","independent_layer":true,"history":"native layer attachment","undo_steps_verified":false}`
	plugin.respond(200, detail)
	session := connectMemory(t, plugin)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_paint", Arguments: toolCases["gradient_polygon"].args})
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(result.StructuredContent)
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, encoded, json.RawMessage(detail))
}

func TestPaintingFeedback(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	plugin.respond(200, `{"ok":true,"_png":"iVBORw0KGgo="}`)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_paint", Arguments: json.RawMessage(`{"action":"stroke","paths":[[[1,2],[3,4]],[[3,4],[5,6]]],"preview":{"region":[0,0,30,20],"scale":2}}`)})
	if err != nil || len(result.Content) != 2 {
		t.Fatalf("%+v: %v", result, err)
	}
	img, ok := result.Content[1].(*mcp.ImageContent)
	if !ok || img.MIMEType != "image/png" || string(img.Data) != "\x89PNG\r\n\x1a\n" {
		t.Fatal("missing PNG")
	}
	enc, err := json.Marshal(result.StructuredContent)
	if err != nil || string(enc) != `{"ok":true}` || result.Content[0].(*mcp.TextContent).Text != string(enc) {
		t.Fatalf("unexpected text: %s", enc)
	}
}

func TestTools_whenLateBatchInvalid_returnsErrorWithoutHTTP(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	arguments := json.RawMessage(`{"commands":[` + strings.Repeat(`{"action":"undo","params":{}},`, 1500) + `{"action":"batch","params":{"commands":[]}}]}`)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_batch", Arguments: arguments})
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(result.StructuredContent)
	if err != nil {
		t.Fatal(err)
	}
	if !result.IsError || !strings.Contains(string(encoded), "index 1500") || len(plugin.received()) != 0 {
		t.Fatalf("result=%s requests=%d", encoded, len(plugin.received()))
	}
}

func TestStdio_whenLargeBatch_keepsPayloadAndFailurePrefix(t *testing.T) {
	plugin := newPlugin(t)
	detail := `{"error":"Layer not found","completed_count":1500,"failing_index":1500,"results":[{"status":"ok"}],"failing_result":{"error":"Layer not found"},"atomic":false,"outcome_unknown":true}`
	plugin.respond(500, detail)
	session := connectBinary(t, plugin, buildBinary(t))
	arguments := json.RawMessage(`{"commands":[` + strings.Repeat(`{"action":"set_color","params":{"color":"#fff"}},`, 1500) + `{"action":"undo","params":{}}]}`)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_batch", Arguments: arguments})
	if err != nil {
		t.Fatal(err)
	}
	requests := plugin.received()
	if !result.IsError || len(requests) != 1 {
		t.Fatalf("batch POST count=%d", len(requests))
	}
	assertJSON(t, requests[0].Body, json.RawMessage(`{"action":"batch","params":`+string(arguments)+`}`))
	encoded, err := json.Marshal(result.StructuredContent)
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, encoded, json.RawMessage(detail))
}
