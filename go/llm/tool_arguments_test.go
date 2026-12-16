package llm

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

type toolArgumentsCase struct {
	Name         string `json:"name"`
	Arguments    string `json:"arguments"`
	FinishReason string `json:"finish_reason"`
	Expected     struct {
		Arguments map[string]any `json:"arguments"`
		Repaired  bool           `json:"repaired"`
		Error     bool           `json:"error"`
	} `json:"expected"`
}

func loadToolArgumentsCases(t *testing.T) []toolArgumentsCase {
	t.Helper()
	raw, err := os.ReadFile("../../fixtures/llm/tool-arguments/cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []toolArgumentsCase
	if err = json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	return cases
}

func TestToolArgumentsFixtures(t *testing.T) {
	for _, tc := range loadToolArgumentsCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			encoded, err := json.Marshal(tc.Arguments)
			if err != nil {
				t.Fatal(err)
			}
			var call wireResponseToolCall
			call.ID = "call-1"
			call.Function.Name = "t"
			call.Function.Arguments = encoded

			calls, err := fromWireToolCalls([]wireResponseToolCall{call}, tc.FinishReason)
			repaired, ok := RepairToolArguments(tc.Arguments, tc.FinishReason)
			if tc.Expected.Error {
				if err == nil {
					t.Fatalf("want an error, got args %v", calls[0].Args)
				}
				if ok {
					t.Fatalf("RepairToolArguments repaired %q", tc.Arguments)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(calls[0].Args, tc.Expected.Arguments) {
				t.Errorf("args = %v, want %v", calls[0].Args, tc.Expected.Arguments)
			}
			if ok != tc.Expected.Repaired {
				t.Errorf("repaired = %v, want %v", ok, tc.Expected.Repaired)
			}
			if ok {
				var got map[string]any
				if err := json.Unmarshal([]byte(repaired), &got); err != nil || !reflect.DeepEqual(got, tc.Expected.Arguments) {
					t.Errorf("repaired string %q does not decode to %v", repaired, tc.Expected.Arguments)
				}
			}
		})
	}
}

func TestToolArgumentsStrictWithoutFinishReason(t *testing.T) {
	encoded, _ := json.Marshal(`{"issue_number": 412`)
	var call wireResponseToolCall
	call.Function.Name = "t"
	call.Function.Arguments = encoded
	if _, err := fromWireToolCalls([]wireResponseToolCall{call}, ""); err == nil {
		t.Fatal("want an error without a tool_calls finish")
	}
}
