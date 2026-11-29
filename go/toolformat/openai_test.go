package toolformat

import (
	"reflect"
	"testing"
)

// The formatter's real name is OpenAIFormatter; OpenAIFOrmatter stays as a
// deprecated alias of the same type, so old code keeps compiling.
func TestOpenAIFormatterName(t *testing.T) {
	for _, model := range []string{"gpt-4o", "o1-mini", "o3-preview", "GPT-4-turbo"} {
		got := reflect.TypeOf(GetFormatter(model))
		if got != reflect.TypeOf(&OpenAIFormatter{}) {
			t.Errorf("GetFormatter(%q) = %v, want *OpenAIFormatter", model, got)
		}
	}
	if name := reflect.TypeOf(OpenAIFormatter{}).Name(); name != "OpenAIFormatter" {
		t.Errorf("type name = %q, want OpenAIFormatter", name)
	}
}

func TestOpenAIFOrmatterDeprecatedAlias(t *testing.T) {
	var old *OpenAIFOrmatter = &OpenAIFormatter{} //nolint:staticcheck // the deprecated alias must keep working
	if old.ModelFamily() != "openai" {
		t.Errorf("ModelFamily() = %q, want openai", old.ModelFamily())
	}
	if _, ok := GetFormatter("gpt-4o").(*OpenAIFOrmatter); !ok { //nolint:staticcheck // the deprecated alias must keep working
		t.Error("GetFormatter(gpt-4o) is not an *OpenAIFOrmatter")
	}
}
