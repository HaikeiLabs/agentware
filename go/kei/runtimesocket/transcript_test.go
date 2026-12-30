package runtimesocket

import (
	"context"
	"encoding/json"
	"testing"
)

func TestCloseTranscriptSessionSendsExactCloseOnlyPayload(t *testing.T) {
	d := startDaemon(t, jsonResponse(202, nil))
	client := &Client{Env: tokenEnv(d.path)}
	const run = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70"
	if err := client.CloseTranscriptSession(context.Background(), run); err != nil {
		t.Fatal(err)
	}
	requests := d.requests()
	if len(requests) != 1 || requests[0].Method != "POST" || requests[0].Path != "/v1/transcript-records" {
		t.Fatalf("requests=%+v", requests)
	}
	if requests[0].Authorization != "Bearer "+testToken {
		t.Fatal("runtime token was not sent in authorization header")
	}
	body := requests[0].Body.(map[string]any)
	if body["agent_run_id"] != run || body["session_closed"] != true || len(body["records"].([]any)) != 0 || len(body) != 3 {
		t.Fatalf("body=%+v", body)
	}
}

func TestPushTranscriptRecordsUsesAuthenticatedC10Route(t *testing.T) {
	d := startDaemon(t, jsonResponse(202, nil))
	client := &Client{Env: tokenEnv(d.path)}
	const run = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70"
	record := json.RawMessage(`{"trace":{"agent_run_id":"` + run + `"},"native":{"text":"safe"}}`)
	if err := client.PushTranscriptRecords(context.Background(), run, []json.RawMessage{record}); err != nil {
		t.Fatal(err)
	}
	requests := d.requests()
	if len(requests) != 1 || requests[0].Method != "POST" || requests[0].Path != "/v1/transcript-records" {
		t.Fatalf("requests=%+v", requests)
	}
	if requests[0].Authorization != "Bearer "+testToken {
		t.Fatal("runtime token was not sent in authorization header")
	}
	body := requests[0].Body.(map[string]any)
	if body["agent_run_id"] != run || len(body["records"].([]any)) != 1 {
		t.Fatalf("body=%+v", body)
	}
}
