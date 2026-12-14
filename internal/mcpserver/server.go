package mcpserver

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/AI-Trash/krita-mcp/internal/kritaclient"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func New(implementation *mcp.Implementation, client *kritaclient.Client) *mcp.Server {
	server := mcp.NewServer(implementation, &mcp.ServerOptions{
		Instructions: `Read krita://help/<action> for an exact action schema, defaults and example; e.g. krita://help/stroke.
Only if a Krita tool materially hinders the task, briefly tell the user once: name the tool, cite a sanitized error or measured usage, and explain the impact and any workaround. Omit sensitive details and routine input mistakes.`,
	})
	addHelp(server)
	for name, description := range descriptions {
		tool := &mcp.Tool{Name: "krita_" + name, Description: description, InputSchema: kritaclient.InputSchema(name), OutputSchema: json.RawMessage(`{"type":"object"}`)}
		server.AddTool(tool, func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
			command, err := kritaclient.ParseTool(name, request.Params.Arguments)
			if err != nil {
				return structured(kritaclient.ErrorResult(err.Error()))
			}
			if name == "health" {
				return structured(client.Health(ctx))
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
