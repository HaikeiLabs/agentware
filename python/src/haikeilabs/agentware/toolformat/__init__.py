"""Toolformat package - Model-specific tool formatting."""

from .formatter import (
    AnthropicFormatter,
    DeepSeekFormatter,
    GenericFormatter,
    GLMFormatter,
    MiniMaxFormatter,
    OpenAIFormatter,
    ParsedToolCall,
    QwenFormatter,
    ToolFormatter,
    _deprecated_alias,
    get_formatter,
)
from .harmony import (
    HARMONY_JSON_CONTENT_TYPE,
    HARMONY_STOP_TOKENS,
    HarmonyCompletion,
    HarmonyFormatter,
    HarmonyMessage,
    HarmonySystem,
    parse_harmony_completion,
    render_harmony_message,
    render_harmony_prompt,
)

__all__ = [
    "AnthropicFormatter",
    "DeepSeekFormatter",
    "GenericFormatter",
    "GLMFormatter",
    "HARMONY_JSON_CONTENT_TYPE",
    "HARMONY_STOP_TOKENS",
    "HarmonyCompletion",
    "HarmonyFormatter",
    "HarmonyMessage",
    "HarmonySystem",
    "MiniMaxFormatter",
    "OpenAIFormatter",
    "ParsedToolCall",
    "QwenFormatter",
    "ToolFormatter",
    "get_formatter",
    "parse_harmony_completion",
    "render_harmony_message",
    "render_harmony_prompt",
]


def __getattr__(name: str) -> type[OpenAIFormatter]:
    # Deprecated names (OpenAIFOrmatter) warn and return the renamed class.
    return _deprecated_alias(__name__, name)
