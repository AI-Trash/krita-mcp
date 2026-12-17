package mcpserver

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/AI-Trash/krita-mcp/internal/kritaclient"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

var toolCases = map[string]struct {
	tool string
	args json.RawMessage
}{
	"context":              {"context", json.RawMessage(`{"operation":"get"}`)},
	"transform_layer":      {"layer", json.RawMessage(`{"action":"transform_layer","translate":[-4,2],"rotate":30,"scale":[1.5,1],"shear":[5,0],"crop":[0,0,40,50]}`)},
	"modify_selection":     {"selection", json.RawMessage(`{"action":"modify_selection","operation":"move","x":0,"y":-2}`)},
	"preview_brush":        {"brush", json.RawMessage(`{"action":"preview_brush","preset":"Basic","scene":"blend","colors":["#f00","#00f"],"size":8.5,"flow":0.5,"rotation":45,"eraser":false,"exact_match":true}`)},
	"create_group":         {"layer", json.RawMessage(`{"action":"create_group","name":"Hair","parent_id":"root"}`)},
	"move_layer":           {"layer", json.RawMessage(`{"action":"move_layer","layer_id":"layer-1","parent_id":"root","above_id":"layer-2"}`)},
	"duplicate_layer":      {"layer", json.RawMessage(`{"action":"duplicate_layer","layer_id":"layer-1"}`)},
	"ungroup":              {"layer", json.RawMessage(`{"action":"ungroup","layer_id":"group-1"}`)},
	"get_canvas_region":    {"view", json.RawMessage(`{"region":[8,16,64,32],"mirror":true,"scale":2,"layer_id":"layer-1"}`)},
	"health":               {"health", json.RawMessage(`{}`)},
	"get_timeline":         {"animation", json.RawMessage(`{"action":"get_timeline"}`)},
	"set_timeline":         {"animation", json.RawMessage(`{"action":"set_timeline","fps":24,"start":0,"end":47}`)},
	"create_track":         {"animation", json.RawMessage(`{"action":"create_track","name":"Ball","count":4,"step":3}`)},
	"copy_frame":           {"animation", json.RawMessage(`{"action":"copy_frame","layer_id":"eyes","source":6,"frame":10,"linked":true}`)},
	"label_frames":         {"animation", json.RawMessage(`{"action":"label_frames","layer_id":"eyes","frames":[0,6,8],"label":3}`)},
	"set_curve":            {"animation", json.RawMessage(`{"action":"set_curve","layer_id":"art","channel":"opacity","keys":[[0,1],[12,0.2]]}`)},
	"get_curve":            {"animation", json.RawMessage(`{"action":"get_curve","layer_id":"art","channel":"opacity","frame":6}`)},
	"make_unique":          {"animation", json.RawMessage(`{"action":"make_unique","layer_id":"eyes","frame":10}`)},
	"seek":                 {"animation", json.RawMessage(`{"action":"seek","frame":6}`)},
	"review_frames":        {"animation", json.RawMessage(`{"action":"review_frames","frames":[0,3,6],"columns":3}`)},
	"playback":             {"animation", json.RawMessage(`{"action":"playback","operation":"status"}`)},
	"keyframe":             {"animation", json.RawMessage(`{"action":"keyframe","layer_id":"eyes","direction":"next"}`)},
	"onion_skin":           {"animation", json.RawMessage(`{"action":"onion_skin","layer_id":"eyes","enabled":true,"before":[60,25],"after":[40],"tint":75}`)},
	"export_animation":     {"animation", json.RawMessage(`{"action":"export_animation","path":"/tmp/preview.gif","start":0,"end":23}`)},
	"new_canvas":           {"document", json.RawMessage(`{"action":"new_canvas"}`)},
	"set_color":            {"brush", json.RawMessage(`{"action":"set_color","color":"#123456"}`)},
	"set_brush":            {"brush", json.RawMessage(`{"action":"set_brush","preset":"Basic","size":20,"opacity":0.8}`)},
	"stroke":               {"paint", json.RawMessage(`{"action":"stroke","points":[[1.25,2.5,0.25],[20,20]],"curve":"linear","async":false,"request_id":"s1","dry_run":true}`)},
	"fill":                 {"paint", json.RawMessage(`{"action":"fill","x":20,"y":30}`)},
	"draw_shape":           {"paint", json.RawMessage(`{"action":"draw_shape","shape":"rectangle","x":20,"y":30,"line_width":2}`)},
	"list_tabs":            {"document", json.RawMessage(`{"action":"list_tabs"}`)},
	"switch_tab":           {"document", json.RawMessage(`{"action":"switch_tab","tab_id":"view-1"}`)},
	"diff":                 {"view", json.RawMessage(`{"diff":[{},{"frame":12}]}`)},
	"get_canvas":           {"view", json.RawMessage(`{"scale":0.5,"show_grid":true,"mirror":false,"diff_with_reference":"/tmp/reference.png"}`)},
	"undo":                 {"document", json.RawMessage(`{"action":"undo"}`)},
	"redo":                 {"document", json.RawMessage(`{"action":"redo"}`)},
	"clear":                {"paint", json.RawMessage(`{"action":"clear"}`)},
	"save":                 {"document", json.RawMessage(`{"action":"save","path":"/tmp/art.kra"}`)},
	"get_color_at":         {"view", json.RawMessage(`{"pixel":[20,30]}`)},
	"list_brushes":         {"brush", json.RawMessage(`{"action":"list_brushes","category":"ink"}`)},
	"list_resources":       {"catalog", json.RawMessage(`{"action":"list_resources","kind":"palette","limit":3}`)},
	"run_extension":        {"catalog", json.RawMessage(`{"action":"run_extension","name":"studio.canvas_size","arguments":{}}`)},
	"open_file":            {"document", json.RawMessage(`{"action":"open_file","path":"/tmp/art.kra"}`)},
	"fill_polygon":         {"paint", json.RawMessage(`{"action":"fill_polygon","points":[[0,0],[20,0],[0,20]]}`)},
	"gradient_polygon":     {"paint", json.RawMessage(`{"action":"gradient_polygon","points":[[0,0],[20,0],[0,20]],"color":"#000000","gradient_end_color":"#ffffff","gradient_type":"radial"}`)},
	"create_layer":         {"layer", json.RawMessage(`{"action":"create_layer"}`)},
	"set_layer_properties": {"layer", json.RawMessage(`{"action":"set_layer_properties","opacity":0,"visible":false}`)},
	"list_layers":          {"layer", json.RawMessage(`{"action":"list_layers","bounds":true}`)},
	"set_active_layer":     {"layer", json.RawMessage(`{"action":"set_active_layer","layer_id":"layer-1"}`)},
	"delete_layer":         {"layer", json.RawMessage(`{"action":"delete_layer","layer_id":"layer-1"}`)},
	"merge_down":           {"layer", json.RawMessage(`{"action":"merge_down","layer_id":"layer-1"}`)},
	"select_rect":          {"selection", json.RawMessage(`{"action":"select_rect","x":0,"y":0,"width":20,"height":30}`)},
	"select_ellipse":       {"selection", json.RawMessage(`{"action":"select_ellipse","x":0,"y":0,"width":20,"height":30}`)},
	"select_polygon":       {"selection", json.RawMessage(`{"action":"select_polygon","points":[[0,0],[20,0],[0,20]]}`)},
	"select_by_alpha":      {"selection", json.RawMessage(`{"action":"select_by_alpha"}`)},
	"deselect":             {"selection", json.RawMessage(`{"action":"deselect"}`)},
	"fill_selection":       {"selection", json.RawMessage(`{"action":"fill_selection"}`)},
	"get_current_brush":    {"brush", json.RawMessage(`{"action":"get_current_brush"}`)},
	"batch":                {"batch", json.RawMessage(`{"commands":[{"action":"deselect","params":{}}]}`)},
	"draw":                 {"draw", json.RawMessage(`{"code":"ink #000000 3; M 1 2 Q 3 4 5 6","profile":"hair","trial":"Ink","async":true,"request_id":"probe"}`)},
	"job":                  {"job", json.RawMessage(`{"operation":"list"}`)},
}

const defaultReply = `{"status":"ok","plugin":"kritamcp","version":"0.15.1","brushes":["Basic"],"color":"#123456","r":18,"g":52,"b":86,"name":"Art","width":800,"height":600,"path":"/tmp/canvas.png","diff_path":"/tmp/canvas_diff.png"}`

type receivedRequest struct {
	Method, Path string
	Body         json.RawMessage
}
type pluginFixture struct {
	server   *httptest.Server
	mu       sync.Mutex
	requests []receivedRequest
	reply    string
	status   int
}

func newPlugin(t *testing.T) *pluginFixture {
	t.Helper()
	plugin := &pluginFixture{reply: defaultReply, status: 200}
	plugin.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			return
		}
		plugin.mu.Lock()
		plugin.requests = append(plugin.requests, receivedRequest{r.Method, r.URL.Path, body})
		status, reply := plugin.status, plugin.reply
		plugin.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		if _, err := io.WriteString(w, reply); err != nil {
			t.Error(err)
		}
	}))
	t.Cleanup(plugin.server.Close)
	return plugin
}

func (p *pluginFixture) respond(status int, reply string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.status, p.reply = status, reply
}

func (p *pluginFixture) received() []receivedRequest {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]receivedRequest(nil), p.requests...)
}

func connectMemory(t *testing.T, plugin *pluginFixture) *mcp.ClientSession {
	t.Helper()
	httpClient := kritaclient.New(plugin.server.URL)
	t.Cleanup(httpClient.Close)
	server := New("test", "none", "unknown", httpClient)
	first, second := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(t.Context(), first, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := serverSession.Close(); err != nil {
			t.Error(err)
		}
	})
	client := mcp.NewClient(&mcp.Implementation{Name: "contract-test", Version: "1"}, nil)
	session, err := client.Connect(t.Context(), second, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := session.Close(); err != nil {
			t.Error(err)
		}
	})
	return session
}

func buildBinary(t *testing.T) string {
	t.Helper()
	binary := filepath.Join(t.TempDir(), "krita-mcp.exe")
	ctx, cancel := context.WithTimeout(t.Context(), 120*time.Second)
	defer cancel()
	command := exec.CommandContext(ctx, "go", "build", "-ldflags=-X main.version=parity-test -X main.commit=abc123 -X main.date=2026-10-14", "-o", binary, "./cmd/krita-mcp")
	command.Dir = filepath.Join("..", "..")
	if output, err := command.CombinedOutput(); err != nil {
		t.Fatalf("build: %v: %s", err, output)
	}
	return binary
}

func connectBinary(t *testing.T, plugin *pluginFixture, binary string) *mcp.ClientSession {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 120*time.Second)
	t.Cleanup(cancel)
	command := exec.CommandContext(ctx, binary)
	command.Env = append(os.Environ(), "KRITA_URL="+plugin.server.URL)
	command.Dir = t.TempDir()
	client := mcp.NewClient(&mcp.Implementation{Name: "stdio-contract-test", Version: "1"}, nil)
	session, err := client.Connect(t.Context(), &mcp.CommandTransport{Command: command}, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := session.Close(); err != nil {
			t.Error(err)
		}
	})
	return session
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
