package mcpserver

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func TestStdio_whenBuiltBinary_allToolsRoundTrip(t *testing.T) {
	plugin := newPlugin(t)
	session := connectBinary(t, plugin, buildBinary(t))
	info := session.InitializeResult().ServerInfo
	if info.Name != "krita-mcp" || info.Version != "parity-test" || !strings.Contains(info.Description, "abc123") {
		t.Fatalf("build metadata missing: %+v", info)
	}
	tools, err := session.ListTools(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(tools.Tools) != len(toolArguments) {
		t.Fatalf("tools=%d", len(tools.Tools))
	}
	for _, tool := range tools.Tools {
		action := strings.TrimPrefix(tool.Name, "krita_")
		arguments, exists := toolArguments[action]
		if !exists {
			t.Fatalf("unexpected tool %s", tool.Name)
		}
		before := len(plugin.received())
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: tool.Name, Arguments: arguments})
		if err != nil || result.IsError {
			t.Fatalf("%s: result=%+v error=%v", tool.Name, result, err)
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
		if !isLegacy(action) {
			encoded, err := json.Marshal(result.StructuredContent)
			if err != nil {
				t.Fatal(err)
			}
			assertJSON(t, encoded, json.RawMessage(defaultReply))
		}
	}
}

func TestContextScopeAndRouting(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	tools, err := session.ListTools(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, tool := range tools.Tools {
		for _, term := range []string{"context", "live GUI", "active layer", "brush", "color", "selection", "coordinate", "same name", "active document", "pixels", "layer tree", "properties", "history", "files", "No access control"} {
			if !strings.Contains(tool.Description, term) {
				t.Errorf("%s omits %q from context scope", tool.Name, term)
			}
		}
		var args map[string]json.RawMessage
		if err := json.Unmarshal(toolArguments[strings.TrimPrefix(tool.Name, "krita_")], &args); err != nil {
			t.Fatal(err)
		}
		args["context"] = json.RawMessage(`"../ink"`)
		before := len(plugin.received())
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: tool.Name, Arguments: args})
		if err != nil || result.IsError {
			t.Fatalf("%s result=%+v error=%v", tool.Name, result, err)
		}
		requests := plugin.received()[before:]
		if len(requests) != 1 {
			t.Fatalf("%s: requests=%v", tool.Name, requests)
		}
		request := requests[0]
		if tool.Name == "krita_health" {
			if request.Method != "GET" || request.Path != "/health" {
				t.Fatalf("health route: %+v", request)
			}
			continue
		}
		var body struct{ Params struct{ Context string } }
		if err := json.Unmarshal(request.Body, &body); err != nil || body.Params.Context != "../ink" || request.Path != "/" {
			t.Errorf("%s lost or misrouted context: %+v", tool.Name, request)
		}
	}
}

func TestContextBatchErrorsPreventHTTP(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for _, child := range []string{`{"action":"context","params":{"operation":"list"}}`, `{"action":"undo","params":{"context":"ink"}}`} {
		args := json.RawMessage(`{"context":"ink","commands":[{"action":"undo","params":{}},` + child + `]}`)
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_batch", Arguments: args})
		if err != nil || result.IsError || !strings.Contains(result.Content[0].(*mcp.TextContent).Text, "index 1") || len(plugin.received()) != 0 {
			t.Fatalf("child=%s result=%+v error=%v", child, result, err)
		}
	}
}

func TestTools_whenInvalidInputs_preventHTTP(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for _, example := range []struct{ action, arguments string }{
		{"stroke", `{"points":[[0,0],[1,1]],"pressure":2}`},
		{"stroke", `{"points":[[0,0],[1,1]],"curve":"bezier"}`},
		{"draw_shape", `{"shape":"line","x":0,"y":0,"line_width":2}`},
		{"gradient_polygon", `{"points":[[0,0],[1,0],[0,1]],"color":"#000","gradient_end_color":"#fff","preserve_alpha":true}`},
		{"health", `{"context":"\u3000"}`}, {"undo", `{"context":null}`},
		{"set_color", `{"context":false,"color":"#fff"}`},
		{"context", `{"operation":"get","coordinate_space":[100,200]}`},
		{"context", `{"operation":"clone","name":"  "}`},
		{"health", `{"extra":1}`}, {"new_canvas", `{"width":true}`},
		{"set_layer_properties", `{"opacity":"0.5"}`},
		{"get_canvas_region", `{"x":-1,"y":0,"width":2,"height":2}`},
		{"get_canvas_region", `{"x":0,"y":0,"width":4001,"height":4000}`},
		{"get_canvas_region", `{"x":0,"y":0,"width":1,"height":1,"layer_id":""}`},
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
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_fill", Arguments: toolArguments["fill"]})
	if err != nil {
		t.Fatal(err)
	}
	if text, ok := result.Content[0].(*mcp.TextContent); !ok || text.Text != `{"error":"No active layer"}` {
		t.Fatalf("result=%+v", result)
	}
}

func TestTools_whenGeneratedLayer_preservesAllMetadata(t *testing.T) {
	plugin := newPlugin(t)
	detail := `{"status":"ok","mode":"generated_layer","layer_id":"new-layer","target_layer_id":"original-layer","independent_layer":true,"history":"native layer attachment","undo_steps_verified":false}`
	plugin.respond(200, detail)
	session := connectMemory(t, plugin)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_gradient_polygon", Arguments: toolArguments["gradient_polygon"]})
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
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_stroke", Arguments: json.RawMessage(`{"paths":[[[1,2],[3,4]],[[3,4],[5,6]]],"preview":{"region":[0,0,30,20],"scale":2}}`)})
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
	if result.IsError || !strings.Contains(string(encoded), "index 1500") || len(plugin.received()) != 0 {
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
	if len(requests) != 1 {
		t.Fatalf("batch POST count=%d", len(requests))
	}
	assertJSON(t, requests[0].Body, json.RawMessage(`{"action":"batch","params":`+string(arguments)+`}`))
	encoded, err := json.Marshal(result.StructuredContent)
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, encoded, json.RawMessage(detail))
}
