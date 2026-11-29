package toolformat

// OpenAIFormatter formats tool calls for OpenAI models (OpenAI-compatible JSON).
type OpenAIFormatter struct {
	GenericFormatter
}

// OpenAIFOrmatter is the old, misspelled name of OpenAIFormatter.
//
// Deprecated: Use OpenAIFormatter. This alias will be removed in a future release.
type OpenAIFOrmatter = OpenAIFormatter

func (f *OpenAIFormatter) ModelFamily() string {
	return "openai"
}
