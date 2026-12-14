package kritaclient

import (
	"encoding/json"
	"os"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

type contractCase struct {
	Action  string          `json:"action"`
	Params  json.RawMessage `json:"params"`
	Valid   bool            `json:"valid"`
	Payload json.RawMessage `json:"payload"`
}

func contractCases(t *testing.T) []contractCase {
	t.Helper()
	data, err := os.ReadFile("testdata/client_reference.json")
	if err != nil {
		t.Fatal(err)
	}
	var reference struct {
		Cases []contractCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &reference); err != nil {
		t.Fatal(err)
	}
	if len(reference.Cases) == 0 {
		t.Fatal("empty contract fixture")
	}
	return reference.Cases
}

func TestParse_whenContractInputs(t *testing.T) {
	for index, example := range contractCases(t) {
		t.Run(example.Action+"/"+strconv.Itoa(index), func(t *testing.T) {
			command, err := Parse(example.Action, example.Params)
			if (err == nil) != example.Valid {
				t.Fatalf("valid=%v error=%v input=%s", example.Valid, err, example.Params)
			}
			if err == nil {
				payload, err := command.MarshalJSON()
				if err != nil {
					t.Fatal(err)
				}
				assertJSON(t, payload, example.Payload)
			}
		})
	}
}

func TestRejectAmbiguousOrInvalidPathsBeforeSending(t *testing.T) {
	for _, args := range []string{
		`{}`,
		`{"paths":[]}`,
		`{"points":[[0,0],[1,1]],"paths":[[[0,0],[1,1]]]}`,
		`{"curve":"bezier","paths":[[[0,0],[1,1],[2,2],[3,3]],[[1,1],[2,2]]]}`,
		`{"points":[[0,0],[1,1]],"viewport":[0,0,0,100]}`,
		`{"points":[[0,0],[1,1]],"preview":{"region":[0,0,5000,5000]}}`,
	} {
		if _, err := Parse("stroke", json.RawMessage(args)); err == nil {
			t.Errorf("accepted %s", args)
		}
	}
}

func TestParse_whenPointCountExceedsPerOperationLimit(t *testing.T) {
	params := json.RawMessage(`{"points":[` + strings.Repeat(`[0,0],`, 4096) + `[1,1]]}`)
	_, err := Parse("stroke", params)
	if err == nil {
		t.Fatal("accepted 4097 points")
	}
}

func TestParse_whenOptionalFalseZeroAndNull(t *testing.T) {
	command, err := Parse("set_layer_properties", json.RawMessage(`{"opacity":0,"visible":false,"preserve_alpha":false,"layer_id":null}`))
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, command.Params(), json.RawMessage(`{"opacity":0,"visible":false,"preserve_alpha":false}`))
}

func TestParse_whenArbitraryInteger(t *testing.T) {
	command, err := Parse("new_canvas", json.RawMessage(`{"width":9007199254740993123456789}`))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(command.Params()), "9007199254740993123456789") {
		t.Fatal("integer precision lost")
	}
}

func assertJSON(t *testing.T, actual, expected json.RawMessage) {
	t.Helper()
	var got, want any
	if err := json.Unmarshal(actual, &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(expected, &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %s; want %s", actual, expected)
	}
}

func TestDeferredCoordinatesAndBatchAliases(t *testing.T) {
	args := json.RawMessage(`{
		"coordinate_space":[100,100],"scale_brush_size":false,
		"commands":[
			{"action":"create_group","params":{"name":"Group"},"as":"group"},
			{"action":"create_layer","params":{"parent_id":"$group","name":"Ink","blending_mode":"normal","opacity":0,"locked":false,"inherit_alpha":true},"as":"ink_1"},
			{"action":"duplicate_layer","params":{"layer_id":"$ink_1","parent_id":"$group","above_id":"$ink_1"},"as":"copy"},
			{"action":"transform_layer","params":{"layer_id":"$copy","translate":[-3,4]}},
			{"action":"modify_selection","params":{"operation":"move","x":0,"y":-1}}
		],"preview":{"region":[0,0,20,30],"mirror":false,"overview":true}
	}`)
	batch, err := ParseTool("batch", args)
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, batch.Params(), args)
	stroke, err := ParseTool("paint", json.RawMessage(`{"action":"stroke","coordinate_space":[10,20],"points":[[0,0],[10,20]]}`))
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, stroke.Params(), json.RawMessage(`{"coordinate_space":[10,20],"points":[[0,0],[10,20]],"pressure":1,"smooth":true,"taper_start":0,"taper_end":0,"preserve_alpha":false}`))
}

func TestContextCoordinateDefaults(t *testing.T) {
	// A stored coordinate space can satisfy both viewport requirements. The
	// explicit false must survive as an override even inside a named batch.
	params := json.RawMessage(`{"context":"ink","viewport":[0,0,20,20],"scale_brush_size":false,
		"preview":{"region":[0,0,10,10],"scale":2},
		"commands":[{"action":"select_rect","params":{"x":1,"y":1,"width":2,"height":2,"viewport":[0,0,10,10]}}]}`)
	command, err := ParseTool("batch", params)
	if err != nil {
		t.Fatal(err)
	}
	assertJSON(t, command.Params(), params)
}

func TestContextNames(t *testing.T) {
	for _, key := range []string{"context", "name"} {
		for _, value := range []any{nil, 42, true, "", "\n\t\u3000", strings.Repeat("墨", 65), strings.Repeat("墨", 64)} {
			fields := map[string]any{"operation": "clone", "context": "source", "name": "destination"}
			fields[key] = value
			args, err := json.Marshal(fields)
			if err != nil {
				t.Fatal(err)
			}
			command, err := ParseTool("context", args)
			if value == strings.Repeat("墨", 64) {
				if err != nil {
					t.Fatal(err)
				}
				assertJSON(t, command.Params(), args)
			} else if err == nil {
				t.Errorf("accepted %s", args)
			}
		}
	}
}

func TestBrushBlendConflicts(t *testing.T) {
	for _, pair := range [][2]string{
		{"set_brush", `{"blending_mode":"unknown"}`},
		{"stroke", `{"points":[[1,2],[4,5]],"eraser":true,"blending_mode":"multiply"}`},
		{"preview_brush", `{"scene":"erase","blending_mode":"screen"}`},
	} {
		if _, err := Parse(pair[0], json.RawMessage(pair[1])); err == nil {
			t.Errorf("accepted %s", pair[1])
		}
	}
}

func TestCatalogLimits(t *testing.T) {
	for _, tc := range [][2]string{
		{"list_resources", `{"kind":"unregistered"}`},
		{"list_resources", `{"kind":"filter","model":"RGBA"}`},
		{"list_brushes", `{"offset":-1}`},
		{"preview_brush", `{"preset":"A","presets":["B","C"]}`},
		{"preview_brush", `{"presets":["B"]}`},
		{"batch", `{"commands":[{"action":"run_extension","params":{"name":"abc.def"}}]}`},
	} {
		if _, err := Parse(tc[0], json.RawMessage(tc[1])); err == nil {
			t.Errorf("accepted %s", tc[1])
		}
	}
}

func TestInvalidStudioParameters(t *testing.T) {
	for _, tc := range []struct{ action, params string }{
		{"draw", `{}`}, {"draw", `{"code":" \n "}`}, {"draw", `{"code":3}`},
		{"draw", `{"code":"M 0 1 L 1 2","profile":"other"}`}, {"draw", `{"code":"M 0 1 L 1 2","layer_id":"A","trial":"Ink"}`},
		{"draw", `{"code":"M 0 1 L 1 2","trial":" "}`}, {"draw", `{"code":"M 0 1 L 1 2","async":1}`},
		{"draw", `{"code":"M 0 1 L 1 2","request_id":"\u3000"}`}, {"draw", `{"code":"M 0 1 L 1 2","request_id":"` + strings.Repeat("x", 129) + `"}`},
		{"stroke", `{"points":[[1,1],[2,2]],"preview":{"region":[0,0,1,2],"viewport":[0,0,10,10]}}`},
		{"clear", `{"preview":{"region":[0,0,1,2],"coordinate_space":[10,10]}}`},
		{"clear", `{"preview":{"region":[0,0,1,2],"scale_brush_size":true}}`},
		{"job", `{"operation":"list","request_id":"a"}`}, {"job", `{"operation":"list","job_id":"x"}`},
		{"job", `{"operation":"cancel"}`}, {"job", `{"operation":"status","job_id":"a","request_id":"x"}`},
		{"job", `{"operation":"result","job_id":"a","context":"x"}`}, {"job", `{"operation":"status","job_id":"a","timeout_ms":0}`},
		{"job", `{"operation":"wait","request_id":"id","timeout_ms":20001}`}, {"job", `{"operation":"wait","job_id":"a","timeout_ms":-1}`},
		{"batch", `{"commands":[{"action":"job","params":{"operation":"list"}}]}`},
		{"batch", `{"commands":[{"action":"draw","params":{"code":"M 0 1 L 1 2","trial":"Ink"}}]}`},
		{"batch", `{"commands":[{"action":"draw","params":{"code":"M 0 1 L 1 2","dry_run":false}}]}`},
		{"batch", `{"commands":[{"action":"draw","params":{"code":"M 0 1 L 1 2","request_id":"x"}}]}`},
		{"batch", `{"commands":[{"action":"stroke","params":{"points":[[0,1],[1,2]],"async":false}}]}`},
		{"transform_layer", `{"layer_id":"a"}`},
		{"transform_layer", `{"translate":[0.5,1]}`},
		{"transform_layer", `{"scale":[1,0]}`},
		{"transform_layer", `{"crop":[1,2,3,-1]}`},
		{"transform_layer", `{"shear":[-90,2]}`},
		{"modify_selection", `{"operation":"move","x":1}`},
		{"modify_selection", `{"operation":"grow"}`},
		{"modify_selection", `{"operation":"shrink","radius":0}`},
		{"modify_selection", `{"operation":"expand","radius":1}`},
		{"select_by_alpha", `{"combine":"or"}`},
		{"create_layer", `{"opacity":1.01}`},
		{"set_layer_properties", `{"inherit_alpha":1}`},
		{"list_layers", `{"bounds":0}`},
		{"list_brushes", `{"category":"missing"}`},
		{"preview_brush", `{"scene":"mix"}`},
		{"preview_brush", `{"colors":["#fff"]}`},
		{"preview_brush", `{"colors":["#fff",42]}`},
		{"get_canvas", `{"reference":"https://example.org/a.png"}`},
		{"get_canvas", `{"regions":[{"rect":[0,0,10,10],"scale":0.01}]}`},
		{"get_canvas", `{"regions":[{"label":"missing rect"}]}`},
		{"get_canvas", `{"columns":9}`},
		{"get_canvas", `{"thumbnail_size":31}`},
		{"get_canvas", `{"offset":-1}`},
		{"get_canvas", `{"limit":65}`},
		{"get_canvas_region", `{"x":0,"y":0,"width":1,"height":1,"scale":9}`},
		{"batch", `{"commands":[{"action":"create_layer","params":{},"as":"bad name"}]}`},
		{"batch", `{"commands":[{"action":"create_layer","params":{"parent_id":"$later"}}]}`},
		{"batch", `{"commands":[{"action":"create_layer","params":{},"as":"a"},{"action":"create_layer","params":{},"as":"a"}]}`},
	} {
		if _, err := Parse(tc.action, json.RawMessage(tc.params)); err == nil {
			t.Errorf("accepted %s %s", tc.action, tc.params)
		}
	}
}
