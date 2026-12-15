package mcpserver

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"runtime"

	"github.com/AI-Trash/krita-mcp/internal/kritaclient"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const repository = "https://github.com/AI-Trash/krita-mcp"

func New(version, commit, built string, client *kritaclient.Client) *mcp.Server {
	implementation := &mcp.Implementation{
		Name: "krita-mcp", Title: "Krita MCP", Version: version, WebsiteURL: repository,
		Description: fmt.Sprintf("Krita MCP bridge (commit %s, built %s)", commit, built),
	}
	server := mcp.NewServer(implementation, &mcp.ServerOptions{
		Instructions: `Read krita://help/<action> for an exact action schema, defaults and example; e.g. krita://help/stroke.
For Krita MCP updates, call krita_health for versions, installation paths and official releases.
Only if a Krita tool materially hinders the task, briefly tell the user once: name the tool, cite a sanitized error or measured usage, and explain the impact and any workaround. Omit sensitive details and routine input mistakes.`,
	})
	addHelp(server)
	executable, _ := os.Executable()
	binary, _ := json.Marshal(map[string]string{
		"name": implementation.Name, "version": version, "commit": commit, "built": built,
		"executable": executable, "os": runtime.GOOS, "arch": runtime.GOARCH,
	})
	update, _ := json.Marshal(map[string]string{
		"repository": repository, "stable": repository + "/releases/latest", "snapshot": repository + "/releases/tag/snapshot",
		"instructions": "Use stable unless a snapshot is requested. Verify SHA256SUMS. Update the server binary and the entire kritamcp folder plus its sibling kritamcp.desktop from the same release. Preserve open work, restart Krita, reconnect MCP and verify both versions with krita_health.",
	})
	for name, description := range descriptions {
		tool := &mcp.Tool{Name: "krita_" + name, Description: description, InputSchema: kritaclient.InputSchema(name), OutputSchema: json.RawMessage(`{"type":"object"}`)}
		server.AddTool(tool, func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
			command, err := kritaclient.ParseTool(name, request.Params.Arguments)
			if err != nil {
				return structured(kritaclient.ErrorResult(err.Error()))
			}
			if name == "health" {
				result := client.Health(ctx)
				result["server"], result["update"] = binary, update
				return structured(result)
			}
			return structured(client.Send(ctx, command))
		})
	}
	return server
}

func structured(result kritaclient.Object) (*mcp.CallToolResult, error) {
	content := []mcp.Content{nil}
	for _, key := range []string{"_png", "_overview_png"} {
		raw, ok := result[key]
		if !ok {
			continue
		}
		delete(result, key)
		var png []byte
		if err := json.Unmarshal(raw, &png); err != nil {
			message := fmt.Sprintf("decode %s: %v", key, err)
			field := "error"
			if result[field] != nil {
				field = "preview_error"
			}
			result[field], _ = json.Marshal(message)
			continue
		}
		if len(png) > 0 {
			content = append(content, &mcp.ImageContent{MIMEType: "image/png", Data: png})
		}
	}
	encoded, err := json.Marshal(result)
	if err != nil {
		return nil, err
	}
	content[0] = &mcp.TextContent{Text: string(encoded)}
	return &mcp.CallToolResult{Content: content, StructuredContent: result, IsError: result["error"] != nil}, nil
}
