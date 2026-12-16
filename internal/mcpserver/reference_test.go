package mcpserver

import (
	"encoding/json"
	"slices"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func TestDiscoveryCoversPublicRoutes(t *testing.T) {
	session := connectMemory(t, newPlugin(t))
	tools, err := session.ListTools(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	type schema struct {
		Required   []string
		Properties map[string]struct{ Enum []string }
	}
	discovered := map[string]schema{}
	for _, tool := range tools.Tools {
		var input schema
		raw, err := json.Marshal(tool.InputSchema)
		if err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(raw, &input); err != nil {
			t.Fatal(err)
		}
		discovered[tool.Name] = input
	}
	expected := map[string]bool{}
	for action, tc := range toolCases {
		name := "krita_" + tc.tool
		expected[name] = true
		input, ok := discovered[name]
		if !ok {
			t.Fatalf("missing %s", name)
		}
		var args map[string]json.RawMessage
		if err := json.Unmarshal(tc.args, &args); err != nil {
			t.Fatal(err)
		}
		for key := range args {
			if _, ok := input.Properties[key]; !ok {
				t.Errorf("%s: missing %s for %s", name, key, action)
			}
		}
		if args["action"] != nil && (!slices.Contains(input.Required, "action") || !slices.Contains(input.Properties["action"].Enum, action)) {
			t.Errorf("%s does not advertise %s", name, action)
		}
	}
	for name := range discovered {
		if !expected[name] {
			t.Errorf("unexpected public tool %s", name)
		}
	}
}

func TestActionHelpExamplesAndSchemas(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for action, tc := range toolCases {
		if action == "health" {
			continue
		}
		res, err := session.ReadResource(t.Context(), &mcp.ReadResourceParams{URI: "krita://help/" + action})
		if err != nil {
			t.Fatalf("%s: %v", action, err)
		}
		var help struct {
			Tool        string
			Example     json.RawMessage
			InputSchema struct {
				Properties map[string]json.RawMessage
				Required   []string
			}
		}
		if err := json.Unmarshal([]byte(res.Contents[0].Text), &help); err != nil {
			t.Fatal(err)
		}
		if help.Tool != "krita_"+tc.tool {
			t.Fatalf("%s: %s", action, help.Tool)
		}
		if action == "stroke" && (help.InputSchema.Properties["blending_mode"] == nil || help.InputSchema.Properties["radius"] != nil) {
			t.Fatal("stroke help must show brush modes, not sibling fields")
		}
		if action == "get_canvas_region" && (!slices.Contains(help.InputSchema.Required, "region") || help.InputSchema.Properties["x"] != nil) {
			t.Fatal("region help advertised internal coordinates")
		}
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: help.Tool, Arguments: help.Example})
		if err != nil || result.IsError {
			t.Fatalf("example for %s: %+v %v", action, result, err)
		}
		requests := plugin.received()
		var body struct{ Action string }
		if err := json.Unmarshal(requests[len(requests)-1].Body, &body); err != nil || body.Action != action {
			t.Fatalf("%s routed to %s: %v", action, body.Action, err)
		}
	}
}

func TestToolWireParameters(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	for _, tc := range []struct{ tool, action, args, want string }{
		{"view", "diff", `{"diff":[{"frame":3},{"layer_id":"ink"}],"region":[4,6,30,40],"scale":0.5}`, `{"diff":[{"frame":3},{"layer_id":"ink"}],"region":[4,6,30,40],"scale":0.5}`},
		{"view", "get_canvas_region", `{"region":[4,6,30,40],"layer_id":"ink","scale":1.5}`, `{"x":4,"y":6,"width":30,"height":40,"filename":"region.png","layer_id":"ink","scale":1.5}`},
		{"view", "get_color_at", `{"pixel":[3,7]}`, `{"x":3,"y":7}`},
		{"view", "get_canvas", `{"scale":0.1}`, `{"scale":0.1,"filename":"canvas.png","show_grid":false,"grid_spacing":100}`},
		{"paint", "stroke", `{"action":"stroke","points":[[1,2],[3,4]],"async":true,"request_id":"p","dry_run":false}`, `{"points":[[1,2],[3,4]],"pressure":1,"smooth":true,"taper_start":0,"taper_end":0,"preserve_alpha":false,"async":true,"request_id":"p","dry_run":false}`},
		{"batch", "batch", `{"commands":[{"action":"draw","params":{"code":"M 1 2 L 3 4"}}],"preview":"auto","async":false,"request_id":"b","dry_run":true}`, ""},
		{"draw", "draw", `{"code":"M 1 2 L 3 4","trial":"Ink","profile":"lash","async":true,"request_id":"d","preview":{"region":[0,0,20,20],"overview":true,"mirror":false}}`, ""},
		{"job", "job", `{"operation":"wait","request_id":"d","timeout_ms":20000}`, ""},
		{"job", "job", `{"operation":"cancel","job_id":"42"}`, ""},
	} {
		result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_" + tc.tool, Arguments: json.RawMessage(tc.args)})
		if err != nil || result.IsError {
			t.Fatalf("%s: %+v %v", tc.args, result, err)
		}
		requests := plugin.received()
		if tc.want == "" {
			tc.want = tc.args
		}
		assertJSON(t, requests[len(requests)-1].Body, json.RawMessage(`{"action":"`+tc.action+`","params":`+tc.want+`}`))
	}
}

func TestJobPartialFailureKeepsMappingAndImages(t *testing.T) {
	plugin := newPlugin(t)
	session := connectMemory(t, plugin)
	const detail = `"error":"interrupted","completed_count":2,"trial_layer_id":"ink","overview_size":[32,32],"mapping":{"viewport":[10,12,30,40],"coordinate_space":[60,80]}`
	plugin.respond(200, `{`+detail+`,"_png":"AQI=","_overview_png":"AwQ="}`)
	result, err := session.CallTool(t.Context(), &mcp.CallToolParams{Name: "krita_job", Arguments: json.RawMessage(`{"operation":"result","job_id":"42"}`)})
	if err != nil || !result.IsError || len(result.Content) != 3 {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	raw, err := json.Marshal(result.StructuredContent)
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, raw, json.RawMessage(`{`+detail+`}`))
	assertJSON(t, json.RawMessage(result.Content[0].(*mcp.TextContent).Text), raw)
	for i, want := range []string{"\x01\x02", "\x03\x04"} {
		img, ok := result.Content[i+1].(*mcp.ImageContent)
		if !ok || img.MIMEType != "image/png" || string(img.Data) != want {
			t.Fatalf("image %d: %+v", i, img)
		}
	}
}
