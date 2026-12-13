"""Language-level tool declarations and the runtime manifest v3/v4 serializers."""

import json
import re
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from haikeilabs.agentware.llm.request import ToolDefinition

MANIFEST_SCHEMA = "kei.tool-manifest/v3"
MANIFEST_SCHEMA_V4 = "kei.tool-manifest/v4"

_SYNC_MODES = ("replace", "merge")
_NAME_PATTERN = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")
_SOURCE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ManifestV3Error(Exception):
    """A kei.tool-manifest/v3 document could not be loaded.

    ``code`` is one of the README error codes (invalid_json,
    unsupported_schema, unknown_field, missing_field, invalid_type,
    invalid_operation_class, invalid_route, duplicate_tool_name) and is the
    stable, machine-checkable part of the error. The message is generic on
    purpose: it names the rule that failed, never the field's value.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ToolRegistrar(Protocol):
    """Runtime socket client interface used to submit a serialized manifest."""

    async def register_tools(self, manifest: Mapping[str, Any]) -> dict[str, Any]: ...


@dataclass
class ToolSpec:
    """A model tool declaration with optional explicit runtime routing metadata."""

    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    service: str | None = None
    source: str | None = None
    operation_class: str | None = None
    route: dict[str, Any] | None = None
    required_capabilities: list[str] | None = None
    resource_types: list[dict[str, str]] | None = None
    enabled: bool = True
    plan: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ToolSpec":
        """Create a ToolSpec from a plain JSON object."""
        return cls(**value)

    @classmethod
    def from_tool_definition(cls, value: ToolDefinition) -> "ToolSpec":
        """Adapt an existing model-only definition without inventing wire metadata."""
        return cls(name=value.name, description=value.description, parameters=value.input_schema)

    @property
    def input_schema(self) -> dict[str, Any]:
        """Compatibility property consumed by existing model formatters."""
        return self.parameters

    def to_tool_definition(self) -> ToolDefinition:
        """Convert to the existing LLM request model for legacy entry points."""
        return ToolDefinition(
            name=self.name, description=self.description, input_schema=self.parameters
        )

    def to_wire(self) -> dict[str, Any]:
        """Validate runtime metadata and return this tool's manifest v3 entry.

        Deprecated: use :meth:`to_wire_v4`.
        """
        _warn_deprecated("ToolSpec.to_wire", "to_wire_v4")
        return self._wire_v3()

    def _wire_v3(self) -> dict[str, Any]:
        """Return the v3 entry, which :meth:`to_wire_v4` builds on."""
        for field_name in ("service", "source", "operation_class", "route"):
            value = getattr(self, field_name)
            if value is None or value == "":
                raise ValueError(f"{field_name} is required")
        if self.operation_class not in ("read", "write"):
            raise ValueError("operation_class must be read or write")
        route = self.route
        if not isinstance(route, dict) or len(route) != 1:
            raise ValueError("route must contain exactly one route kind")
        route_kind, route_value = next(iter(route.items()))
        if route_kind not in ("harness_executor", "connector_binding") or not isinstance(
            route_value, dict
        ):
            raise ValueError("route must contain exactly one route kind")
        if route_kind == "harness_executor":
            if not route_value.get("executor") or not route_value.get("registration"):
                raise ValueError("harness_executor route requires executor and registration")
        elif not route_value.get("agent_id") or not route_value.get("connector_id"):
            raise ValueError("connector_binding route requires agent_id and connector_id")

        result: dict[str, Any] = {
            "name": self.name,
            "service": self.service,
            "source": self.source,
            "operation_class": self.operation_class,
            "route": self.route,
        }
        if self.required_capabilities is not None:
            result["required_capabilities"] = self.required_capabilities
        if self.resource_types is not None:
            result["resource_types"] = self.resource_types
        result["description"] = self.description
        result["enabled"] = self.enabled
        return result

    def to_wire_v4(self) -> dict[str, Any]:
        """Validate runtime metadata and return this tool's manifest v4 entry.

        The v4 entry is the v3 one plus ``plan``, which a connector_binding
        route requires and a harness_executor route must not carry. The entry
        is checked by the rules :func:`parse_manifest_v4` applies, so whatever
        is returned loads again; a violation raises :class:`ValueError`, as a
        missing field does in :meth:`to_wire`.
        """
        wire = self._wire_v3()
        if self.plan is not None:
            wire["plan"] = self.plan
        try:
            _v4_validate_tool("tool", wire, set())
        except ManifestV3Error as exc:
            raise ValueError(f"tool {self.name!r}: {exc}") from exc
        return wire


_TOOL_FIELD_TYPES: dict[str, type] = {
    "name": str,
    "description": str,
    "service": str,
    "source": str,
    "operation_class": str,
    "route": dict,
    "required_capabilities": list,
    "resource_types": list,
    "parameters": dict,
    "enabled": bool,
}

_V4_TOOL_FIELDS = {
    "name",
    "source",
    "operation_class",
    "service",
    "description",
    "enabled",
    "route",
    "required_capabilities",
    "resource_types",
    "plan",
}

_HARNESS_ROUTE_FIELDS = {"executor", "registration"}
_CONNECTOR_ROUTE_FIELDS = {"agent_id", "connector_id"}


def _warn_deprecated(old: str, new: str) -> None:
    """Warn the caller of the deprecated function that calls this one."""
    warnings.warn(
        f"{old} is deprecated; use {new}. The v3 function will be removed in a future release.",
        DeprecationWarning,
        stacklevel=3,
    )


def _fail(code: str, message: str) -> ManifestV3Error:
    return ManifestV3Error(code, f"tool manifest: {message}")


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _parse_route(index: int, tool: Mapping[str, Any]) -> None:
    """Validate tools[i].route and its kind-specific rules."""
    route = tool["route"]
    if len(route) != 1:
        raise _fail("invalid_route", f"tools[{index}].route must hold exactly one route kind")
    kind, value = next(iter(route.items()))
    if kind not in ("harness_executor", "connector_binding"):
        raise _fail("unknown_field", f"tools[{index}].route has an unknown route kind")
    if not isinstance(value, dict):
        raise _fail("invalid_route", f"tools[{index}].route.{kind} must be an object")
    if kind == "harness_executor":
        if set(value) != _HARNESS_ROUTE_FIELDS or not all(
            _nonempty_str(value[name]) for name in _HARNESS_ROUTE_FIELDS
        ):
            raise _fail(
                "invalid_route",
                "tools["
                + str(index)
                + "].route.harness_executor needs non-empty executor and registration",
            )
        if "required_capabilities" in tool:
            raise _fail(
                "invalid_route",
                "tools["
                + str(index)
                + "].required_capabilities must not be present on a harness route",
            )
        if "resource_types" in tool:
            raise _fail(
                "invalid_route",
                f"tools[{index}].resource_types must not be present on a harness route",
            )
        return
    if set(value) != _CONNECTOR_ROUTE_FIELDS or not all(
        _nonempty_str(value[name]) for name in _CONNECTOR_ROUTE_FIELDS
    ):
        raise _fail(
            "invalid_route",
            "tools["
            + str(index)
            + "].route.connector_binding needs non-empty agent_id and connector_id",
        )
    capabilities = tool.get("required_capabilities")
    if (
        not isinstance(capabilities, list)
        or not capabilities
        or not all(_nonempty_str(capability) for capability in capabilities)
    ):
        raise _fail(
            "invalid_route",
            "tools["
            + str(index)
            + "] needs a non-empty required_capabilities array of strings on a connector route",
        )
    resource_types = tool.get("resource_types")
    if resource_types is not None and not resource_types:
        raise _fail(
            "invalid_route", f"tools[{index}].resource_types must not be empty on a connector route"
        )


def _parse_resource_types(index: int, tool: Mapping[str, Any]) -> None:
    for position, entry in enumerate(tool.get("resource_types") or []):
        if not isinstance(entry, dict):
            raise _fail(
                "invalid_type", f"tools[{index}].resource_types[{position}] must be an object"
            )
        if not _nonempty_str(entry.get("type")):
            raise _fail(
                "missing_field",
                f"tools[{index}].resource_types[{position}].type is missing or empty",
            )
        if "parent_type" in entry and not isinstance(entry["parent_type"], str):
            raise _fail(
                "invalid_type",
                f"tools[{index}].resource_types[{position}].parent_type must be a string",
            )


def _parse_tool(index: int, tool: Mapping[str, Any], seen_names: set[str]) -> ToolSpec:
    for key in tool:
        if key not in _TOOL_FIELD_TYPES:
            raise _fail("unknown_field", f"tools[{index}] has an unknown field")
    for key, expected in _TOOL_FIELD_TYPES.items():
        if key in tool and not isinstance(tool[key], expected):
            raise _fail("invalid_type", f"tools[{index}].{key} has the wrong type")
    for key in ("name", "description", "service", "source"):
        if not _nonempty_str(tool.get(key)):
            raise _fail("missing_field", f"tools[{index}].{key} is missing or empty")
    operation_class = tool.get("operation_class")
    if not _nonempty_str(operation_class):
        raise _fail(
            "missing_field", "tools[" + str(index) + "].operation_class is missing or empty"
        )
    if operation_class not in ("read", "write"):
        raise _fail(
            "invalid_operation_class",
            "tools[" + str(index) + "].operation_class must be read or write",
        )
    if "route" not in tool:
        raise _fail("missing_field", f"tools[{index}].route is missing")
    _parse_route(index, tool)
    _parse_resource_types(index, tool)
    name = tool["name"]
    if name in seen_names:
        raise _fail("duplicate_tool_name", f"tools[{index}] repeats a tool name")
    seen_names.add(name)
    return ToolSpec(
        name=name,
        description=tool["description"],
        parameters=tool.get("parameters", {}),
        service=tool["service"],
        source=tool["source"],
        operation_class=operation_class,
        route=tool["route"],
        required_capabilities=tool.get("required_capabilities"),
        resource_types=tool.get("resource_types"),
        enabled=tool.get("enabled", True),
    )


# ---------------------------------------------------------------------------
# v4 parser helpers
# ---------------------------------------------------------------------------

_V4_MAX_TOOLS = 256
_V4_MAX_NAME_LEN = 128
_V4_MAX_SERVICE_LEN = 64
_V4_MAX_DESC_LEN = 1024
_V4_MAX_SCHEMA_DEPTH = 16
_V4_MAX_PROPERTIES = 64
_V4_MAX_ITEMS = 256
_V4_MAX_PLAN_NODES = 256
_V4_MIN_OPS = 1
_V4_MAX_OPS = 32


def _v4_obj(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail("invalid_type", "expected object")
    return value


def _v4_str(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail("missing_field", "expected nonempty string")
    return value


def _v4_strings(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise _fail("invalid_type", "expected nonempty array")
    result = [_v4_str(item) for item in value]
    if len(set(result)) != len(result):
        raise _fail("duplicate_tool_name", "duplicate entry")
    return result


def _v4_fields(value: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(value.keys()) - allowed
    if unknown:
        raise _fail("unknown_field", f"unknown field: {sorted(unknown)}")


def _v4_schema(value: Any, depth: int = 0) -> None:
    """Validate a bounded JSON-Schema subset (closed object schemas)."""
    if depth > _V4_MAX_SCHEMA_DEPTH:
        raise _fail("invalid_type", "schema too deep")
    s = _v4_obj(value)
    schema_type = s.get("type")
    if schema_type == "object":
        if s.get("additionalProperties") is not False:
            raise _fail("invalid_type", "schema must be closed (additionalProperties: false)")
        properties = s.get("properties", {})
        if not isinstance(properties, dict):
            raise _fail("invalid_type", "properties must be an object")
        if len(properties) > _V4_MAX_PROPERTIES:
            raise _fail("invalid_type", "too many properties")
        for child in properties.values():
            _v4_schema(child, depth + 1)
    elif schema_type == "array":
        max_items = s.get("maxItems")
        if type(max_items) is not int or not 0 <= max_items <= _V4_MAX_ITEMS:  # bool is an int
            raise _fail("invalid_type", "invalid maxItems")
        _v4_schema(s.get("items"), depth + 1)
    elif schema_type in ("string", "number", "integer", "boolean", "null"):
        pass
    else:
        raise _fail("invalid_type", "invalid schema type")


def _v4_bounded(value: Any, depth: int = 0, count: list[int] | None = None) -> None:
    """Check that provider_input stays within bounds (depth <= 16, nodes <= 256)."""
    if count is None:
        count = [0]
    count[0] += 1
    if count[0] > _V4_MAX_PLAN_NODES or depth > _V4_MAX_SCHEMA_DEPTH:
        raise _fail("invalid_type", "provider input exceeds bounds")
    if isinstance(value, dict):
        for child in value.values():
            _v4_bounded(child, depth + 1, count)
    elif isinstance(value, list):
        for child in value:
            _v4_bounded(child, depth + 1, count)


def _v4_reference(value: Any, args_schema: dict[str, Any], context_schema: dict[str, Any]) -> None:
    """Validate a resource reference resolves against the plan schemas."""
    ref = _v4_obj(value)
    _v4_fields(ref, {"from", "pointer", "field", "type"})
    source_from = ref.get("from")
    if source_from == "args":
        pointer = _v4_str(ref.get("pointer"))
        match = re.match(r"^/([^/]+)$", pointer)
        if not match:
            raise _fail("invalid_type", "invalid reference pointer")
        key = match.group(1)
        source_schema = args_schema
    elif source_from == "context":
        key = _v4_str(ref.get("field"))
        source_schema = context_schema
        required = source_schema.get("required", [])
        if not isinstance(required, list) or key not in required:
            raise _fail("invalid_type", "context reference must be a required property")
    else:
        raise _fail("invalid_type", "invalid reference source")

    props = source_schema.get("properties", {})
    if not isinstance(props, dict) or key not in props:
        raise _fail("invalid_type", "reference path not found")
    prop = _v4_obj(props[key])
    if prop.get("type") != ref.get("type"):
        raise _fail("invalid_type", "reference type mismatch")


def _v4_validate_plan(tool: dict[str, Any]) -> None:
    """Validate the plan block of a connector-bound tool."""
    if "plan" not in tool:
        raise _fail("missing_field", "plan is required on a connector_binding route")
    caps = _v4_strings(tool.get("required_capabilities"))
    plan = _v4_obj(tool.get("plan"))
    _v4_fields(plan, {"args_schema", "context_schema", "operations"})

    args_schema = _v4_obj(plan.get("args_schema"))
    context_schema = _v4_obj(plan.get("context_schema"))
    if args_schema.get("type") != "object":
        raise _fail("invalid_type", "args_schema must be an object")
    if context_schema.get("type") != "object":
        raise _fail("invalid_type", "context_schema must be an object")
    _v4_schema(args_schema)
    _v4_schema(context_schema)

    operations = plan.get("operations")
    if (
        not isinstance(operations, list)
        or len(operations) < _V4_MIN_OPS
        or len(operations) > _V4_MAX_OPS
    ):
        raise _fail("invalid_type", "plan requires between 1 and 32 operations")

    # Validate resource_types entries.
    resources: list[dict[str, Any]] = []
    if "resource_types" in tool:
        raw_resources = tool["resource_types"]
        if not isinstance(raw_resources, list):
            raise _fail("invalid_type", "resource_types must be an array")
        for entry in raw_resources:
            r = _v4_obj(entry)
            _v4_fields(r, {"type", "parent_type"})
            _v4_str(r.get("type"))
            if "parent_type" in r:
                _v4_str(r["parent_type"])
            resources.append(r)

    ids: set[str] = set()
    used_caps: set[str] = set()
    has_resource = False

    for op_value in operations:
        op = _v4_obj(op_value)
        _v4_fields(
            op,
            {"id", "capability", "resource", "provider_resource_template", "provider_input"},
        )
        op_id = _v4_str(op.get("id"))
        if op_id in ids:
            raise _fail("duplicate_tool_name", "duplicate operation id")
        ids.add(op_id)

        capability = _v4_str(op.get("capability"))
        if capability not in caps:
            raise _fail("invalid_type", "operation capability not in required_capabilities")
        used_caps.add(capability)

        template = _v4_str(op.get("provider_resource_template"))

        if "provider_input" not in op:
            raise _fail("missing_field", "provider_input is required")
        _v4_bounded(op["provider_input"])

        if "resource" not in op:
            # No resource: template must be literal (no braces).
            if "{" in template or "}" in template:
                raise _fail("invalid_type", "literal template cannot contain braces")
            continue

        has_resource = True
        resource = _v4_obj(op["resource"])
        _v4_fields(resource, {"type", "id", "parent"})
        res_type = _v4_str(resource.get("type"))

        parent_type: str | None = None
        if "id" in resource:
            _v4_reference(resource["id"], args_schema, context_schema)
        if "parent" in resource:
            parent = _v4_obj(resource["parent"])
            _v4_fields(parent, {"type", "id"})
            parent_type = _v4_str(parent.get("type"))
            if "id" not in parent:
                raise _fail("missing_field", "resource parent id is required")
            _v4_reference(parent["id"], args_schema, context_schema)

        # Resource type must be declared in resource_types.
        found = any(
            entry.get("type") == res_type and entry.get("parent_type", "") == (parent_type or "")
            for entry in resources
        )
        if not found:
            raise _fail("invalid_type", "undeclared resource type")

        # Template placeholders must match resource shape.
        has_id = "id" in resource
        has_parent = parent_type is not None
        if ("{resource.id}" in template) != has_id or ("{parent.id}" in template) != has_parent:
            raise _fail("invalid_type", "template placeholders do not match resource shape")
        rest = template.replace("{resource.id}", "").replace("{parent.id}", "")
        if "{" in rest or "}" in rest:
            raise _fail("invalid_type", "stray braces in template")

    # Capabilities used must exactly equal required_capabilities.
    if used_caps != set(caps):
        raise _fail("invalid_type", "operation capabilities do not match required_capabilities")
    if not has_resource and resources:
        raise _fail("invalid_type", "resource_types declared without resource operations")


def _v4_validate_route(where: str, t: dict[str, Any]) -> None:
    """Validate a tool's route and the fields that route requires or forbids.

    A connector_binding route requires a valid ``plan``; a harness_executor
    route must not carry ``plan``, ``required_capabilities`` or
    ``resource_types``.
    """
    route = _v4_obj(t.get("route"))
    _v4_fields(route, {"harness_executor", "connector_binding"})
    if len(route) != 1:
        raise _fail("invalid_route", f"{where}.route must contain exactly one branch")

    if "harness_executor" in route:
        harness = _v4_obj(route["harness_executor"])
        _v4_fields(harness, {"executor", "registration"})
        _v4_str(harness.get("executor"))
        _v4_str(harness.get("registration"))
        for forbidden in ("plan", "required_capabilities", "resource_types"):
            if forbidden in t:
                raise _fail("invalid_route", f"harness route must not carry {forbidden}")
    else:
        binding = _v4_obj(route["connector_binding"])
        _v4_fields(binding, {"agent_id", "connector_id"})
        _v4_str(binding.get("agent_id"))
        _v4_str(binding.get("connector_id"))
        _v4_validate_plan(t)


def _v4_validate_tool(where: str, tool: Any, seen_names: set[str]) -> None:
    """Validate one v4 tool entry; ``where`` names it in errors."""
    t = _v4_obj(tool)
    _v4_fields(t, _V4_TOOL_FIELDS)

    name = _v4_str(t.get("name"))
    if len(name) > _V4_MAX_NAME_LEN or not _NAME_PATTERN.fullmatch(name):
        raise _fail("invalid_type", f"{where}.name is invalid")
    if name in seen_names:
        raise _fail("duplicate_tool_name", f"{where} repeats a tool name")
    seen_names.add(name)

    source = _v4_str(t.get("source"))
    if not _SOURCE_PATTERN.fullmatch(source):
        raise _fail("invalid_type", f"{where}.source is invalid")

    service = _v4_str(t.get("service"))
    if len(service) > _V4_MAX_SERVICE_LEN or any(c.isspace() for c in service):
        raise _fail("invalid_type", f"{where}.service is invalid")

    description = t.get("description")
    if not isinstance(description, str) or len(description) > _V4_MAX_DESC_LEN:
        raise _fail("invalid_type", f"{where}.description is invalid")

    op_class = t.get("operation_class")
    if op_class not in ("read", "write"):
        raise _fail("invalid_operation_class", f"{where}.operation_class must be read or write")

    if "enabled" in t and not isinstance(t["enabled"], bool):
        raise _fail("invalid_type", f"{where}.enabled must be a boolean")

    _v4_validate_route(where, t)


def parse_manifest_v4(data: bytes | str) -> list[ToolSpec]:
    """Parse a kei.tool-manifest/v4 document into typed ToolSpecs.

    Strict: unknown fields, wrong types, missing required fields, invalid
    routes, duplicate tool names, and plan validation failures all raise
    :class:`ManifestV3Error`. Tools come back in file order.
    """
    try:
        document = json.loads(data)
    except ValueError:
        raise _fail("invalid_json", "the manifest is not valid JSON") from None
    if not isinstance(document, dict):
        raise _fail("invalid_type", "the manifest must be a JSON object")
    _v4_fields(document, {"schema", "sync_mode", "tools"})
    if document.get("schema") != MANIFEST_SCHEMA_V4:
        raise _fail("unsupported_schema", f"the manifest schema is not {MANIFEST_SCHEMA_V4}")
    if document.get("sync_mode", "replace") not in _SYNC_MODES:
        raise _fail("invalid_type", "sync_mode must be replace or merge")
    tools = document.get("tools")
    if not isinstance(tools, list):
        raise _fail("missing_field", "the manifest is missing tools")
    if len(tools) > _V4_MAX_TOOLS:
        raise _fail("invalid_type", "too many tools (max 256)")
    seen_names: set[str] = set()
    specs: list[ToolSpec] = []
    for index, tool in enumerate(tools):
        _v4_validate_tool(f"tools[{index}]", tool, seen_names)
        # Build a ToolSpec from the validated entry.
        t = tool if isinstance(tool, dict) else {}
        route = t.get("route", {})
        spec = ToolSpec(
            name=t.get("name", ""),
            description=t.get("description", ""),
            parameters={},
            service=t.get("service"),
            source=t.get("source"),
            operation_class=t.get("operation_class"),
            route=route,
            required_capabilities=t.get("required_capabilities"),
            resource_types=t.get("resource_types"),
            enabled=t.get("enabled", True),
        )
        # Attach plan if present.
        if "plan" in t:
            spec.plan = t["plan"]
        specs.append(spec)
    return specs


def load_manifest_v4(path: str | Path) -> list[ToolSpec]:
    """Read and parse a kei.tool-manifest/v4 file into typed ToolSpecs.

    A missing or unreadable file raises the platform OSError;
    document problems raise :class:`ManifestV3Error`.
    """
    return parse_manifest_v4(Path(path).read_bytes())


def parse_manifest_v3(data: bytes | str) -> list[ToolSpec]:
    """Parse a kei.tool-manifest/v3 document into typed ToolSpecs.

    Deprecated: use :func:`parse_manifest_v4`.

    Strict: unknown fields, wrong types, missing or empty required fields,
    unknown operation classes, malformed routes, and duplicate tool names
    all raise :class:`ManifestV3Error` with the README error code. Tools
    come back in file order. The error message names the rule, never the
    field's value.
    """
    _warn_deprecated("parse_manifest_v3", "parse_manifest_v4")
    return _parse_v3(data)


def _parse_v3(data: bytes | str) -> list[ToolSpec]:
    try:
        document = json.loads(data)
    except ValueError:
        raise _fail("invalid_json", "the manifest is not valid JSON") from None
    if not isinstance(document, dict):
        raise _fail("invalid_type", "the manifest must be a JSON object")
    if document.get("schema") != MANIFEST_SCHEMA:
        raise _fail("unsupported_schema", f"the manifest schema is not {MANIFEST_SCHEMA}")
    for key in document:
        if key not in ("schema", "tools"):
            raise _fail("unknown_field", "the manifest has an unknown field")
    if "tools" not in document:
        raise _fail("missing_field", "the manifest is missing tools")
    tools = document["tools"]
    if not isinstance(tools, list):
        raise _fail("invalid_type", "tools must be an array")
    seen_names: set[str] = set()
    specs: list[ToolSpec] = []
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            raise _fail("invalid_type", f"tools[{index}] must be an object")
        specs.append(_parse_tool(index, tool, seen_names))
    return specs


def load_manifest_v3(path: str | Path) -> list[ToolSpec]:
    """Read and parse a kei.tool-manifest/v3 file into typed ToolSpecs.

    Deprecated: use :func:`load_manifest_v4`.

    A missing or unreadable file raises the platform OSError (e.g.
    FileNotFoundError); document problems raise :class:`ManifestV3Error`.
    """
    _warn_deprecated("load_manifest_v3", "load_manifest_v4")
    return _parse_v3(Path(path).read_bytes())


def serialize_tool_specs(specs: list[ToolSpec], *, sync_mode: str = "replace") -> dict[str, Any]:
    """Serialize and validate runtime-routed ToolSpecs as a v4 manifest.

    ``sync_mode`` is ``replace`` (the default) or ``merge``; anything else
    raises :class:`ValueError` before a document is produced.
    """
    if sync_mode not in _SYNC_MODES:
        raise ValueError("sync_mode must be replace or merge")
    return {
        "schema": MANIFEST_SCHEMA_V4,
        "sync_mode": sync_mode,
        "tools": [spec.to_wire_v4() for spec in specs],
    }


def serialize_tool_specs_v3(specs: list[ToolSpec]) -> dict[str, Any]:
    """Serialize and validate runtime-routed ToolSpecs as a v3 manifest (legacy).

    Deprecated: use :func:`serialize_tool_specs`.
    """
    _warn_deprecated("serialize_tool_specs_v3", "serialize_tool_specs")
    return _serialize_v3(specs)


def _serialize_v3(specs: list[ToolSpec]) -> dict[str, Any]:
    return {"schema": MANIFEST_SCHEMA, "tools": [spec._wire_v3() for spec in specs]}


def serialize_tool_specs_v4(specs: list[ToolSpec], *, sync_mode: str = "replace") -> dict[str, Any]:
    """Serialize and validate runtime-routed ToolSpecs as a v4 manifest.

    Alias for :func:`serialize_tool_specs` kept for explicit callers.
    """
    return serialize_tool_specs(specs, sync_mode=sync_mode)


async def register_tool_specs(
    client: ToolRegistrar, specs: list[ToolSpec], *, sync_mode: str = "replace"
) -> dict[str, Any]:
    """Serialize and register ToolSpecs through the runtime Unix socket client.

    ``sync_mode`` is ``replace`` (the default), which removes the tools this
    installation registered earlier that are not in ``specs``, or ``merge``,
    which keeps them; anything else raises :class:`ValueError` before
    anything is sent.
    """
    return await client.register_tools(serialize_tool_specs(specs, sync_mode=sync_mode))


__all__ = [
    "MANIFEST_SCHEMA",
    "MANIFEST_SCHEMA_V4",
    "ManifestV3Error",
    "ToolSpec",
    "load_manifest_v3",
    "load_manifest_v4",
    "parse_manifest_v3",
    "parse_manifest_v4",
    "register_tool_specs",
    "serialize_tool_specs",
    "serialize_tool_specs_v3",
    "serialize_tool_specs_v4",
]
