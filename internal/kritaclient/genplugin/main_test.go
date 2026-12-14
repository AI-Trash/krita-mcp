package main

import (
	"bytes"
	"os"
	"testing"
)

func TestPluginContractsCurrent(t *testing.T) {
	installed, err := os.ReadFile("../../../krita-plugin/kritamcp/contract_gen.py")
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(installed, generate()) {
		t.Fatal("Krita and MCP contracts differ; run go generate ./internal/kritaclient")
	}
}
