# Extending Krita MCP

- Prefer Krita's native APIs. Share brush state and restoration across drawing, previews and contexts; keep pure geometry independent of the GUI.
- Compile new syntax into existing commands. The compiler owns validation and work counts; sync and async requests share one queue that only schedules work and tracks progress.
- Define wire fields in `internal/kritaclient/contracts.go`. Run `go generate ./internal/kritaclient` to refresh the plugin contract and keep action help consistent with it.
- Verify changes in an isolated Krita instance. Check pixels and restored GUI state as well as successful replies; test replay for mutations.
