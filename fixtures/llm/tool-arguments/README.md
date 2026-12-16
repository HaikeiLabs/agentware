# Tool-call arguments: the one repair

`cases.json` pins how an OpenAI-compatible backend decodes a tool call's
`function.arguments` string, given the choice's `finish_reason`.

Arguments are parsed as strict JSON first. Exactly one malformation is
repaired: a JSON object whose final closing brace is missing, when the server
ended the turn with `finish_reason: "tool_calls"`. The repair appends one `}`
and accepts the result only if it then parses as a JSON object. Anything else
(a `length` or `stop` finish, two missing braces, an unterminated string, a
trailing comma, single quotes, a non-object) fails the same way it did before.

The "bedrock mantle" cases are argument strings captured verbatim from Amazon
Bedrock's OpenAI-compatible endpoint (`bedrock-mantle`, `/v1/chat/completions`)
serving `qwen.qwen3-coder-480b-a35b-instruct` on 2026-12-15, at temperature 0.
The same requests through Bedrock's Converse API returned complete arguments,
so the brace is lost in that endpoint's tool-call conversion, not by the model.
A truncated reply (`finish_reason: "length"`) can end at a value boundary
(`{"n": 41` cut from `4129`), which is why only a `tool_calls` finish is
repaired.

Every language replays these same cases.
