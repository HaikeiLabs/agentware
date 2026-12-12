package toolsync

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/haikeilabs/agentware/go/toolspec"
)

type captureToolManifest struct{ data []byte }

func (c *captureToolManifest) SendTools(_ context.Context, data []byte) error {
	c.data = append([]byte(nil), data...)
	return nil
}

func TestSocketRegistrarSerializesToolSpecsBeforeSending(t *testing.T) {
	client := &captureToolManifest{}
	spec := toolspec.ToolSpec{Name: "local.echo", Description: "Echo", Service: "local", Source: "local", OperationClass: "read", Route: &toolspec.Route{HarnessExecutor: &toolspec.HarnessExecutor{Executor: "local", Registration: "local.echo"}}}
	registrar := SocketRegistrar{Client: client}
	if err := registrar.Send(context.Background(), []toolspec.ToolSpec{spec}); err != nil {
		t.Fatal(err)
	}
	var got, want any
	if err := json.Unmarshal(client.data, &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(`{"schema":"kei.tool-manifest/v4","sync_mode":"replace","tools":[{"name":"local.echo","service":"local","source":"local","operation_class":"read","route":{"harness_executor":{"executor":"local","registration":"local.echo"}},"description":"Echo","enabled":true}]}`), &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("serialized manifest mismatch\ngot:  %s", client.data)
	}
}

func TestSocketRegistrarRejectsInvalidSpecWithoutSending(t *testing.T) {
	client := &captureToolManifest{}
	err := (SocketRegistrar{Client: client}).Send(context.Background(), []toolspec.ToolSpec{{Name: "incomplete", Description: "Missing route", Service: "s", Source: "s", OperationClass: "read"}})
	if err == nil || !strings.Contains(err.Error(), "route is required") {
		t.Fatalf("got %v", err)
	}
	if len(client.data) != 0 {
		t.Fatal("sent invalid ToolSpec")
	}
}

func TestSocketRegistrarDoesNotSendEmptyManifest(t *testing.T) {
	client := &captureToolManifest{}
	err := (SocketRegistrar{Client: client}).Send(context.Background(), nil)
	if err == nil || !errors.Is(err, ErrEmptyManifest) {
		t.Fatalf("got %v, want ErrEmptyManifest", err)
	}
	if len(client.data) != 0 {
		t.Fatal("sent an empty manifest")
	}
}
