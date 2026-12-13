"""Tool registry and deterministic Kei tool-manifest exporters."""

import json
from typing import Any, TypedDict

from haikeilabs.agentware.toolspec import ToolSpec, serialize_tool_specs

from .tool import schema_of


class KeiToolRegistration(TypedDict, total=False):
    """Trusted route metadata attached to the registry dispatch entry.

    ``plan`` is the bounded execution plan of a connector tool: required on a
    ``connector_binding`` route, not allowed on a ``harness_executor`` route.
    """

    service: str
    source: str
    operation_class: str
    route: dict[str, dict[str, str]]
    required_capabilities: list[str]
    resource_types: list[dict[str, str]]
    plan: dict[str, Any]


class ToolRegistry:
    """Registry for dispatchable tools, with optional explicit route metadata."""

    def __init__(self) -> None:
        self._tools: dict[str, Any] = {}
        self._registrations: dict[str, KeiToolRegistration] = {}

    def register(self, tool: Any, registration: KeiToolRegistration | None = None) -> None:
        """Register a tool and, optionally, its trusted route registration."""
        self._tools[tool.name] = tool
        self._registrations.pop(tool.name, None)
        if registration is not None:
            self._registrations[tool.name] = registration

    def get(self, name: str) -> tuple[Any, bool]:
        tool = self._tools.get(name)
        return tool, tool is not None

    def registered_action(self, name: str) -> str | None:
        """Return trusted operation_class metadata for an explicitly registered tool."""
        registration = self._registrations.get(name)
        return registration.get("operation_class") if registration is not None else None

    def all(self) -> list[Any]:
        return [self._tools[name] for name in sorted(self._tools)]

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self) -> dict[str, dict[str, Any]]:
        return {
            name: schema
            for name, tool in self._tools.items()
            if (schema := schema_of(tool)) is not None
        }

    def export_kei_tool_manifest(self, *, version: int = 4) -> str:
        """Export explicitly registered tool routes as a v4 manifest.

        v4 is the default. Passing ``version=3`` is no longer supported;
        any value other than 4 raises :class:`ValueError`, and so does a
        registration that is not a valid v4 entry, such as a connector tool
        without a ``plan``.
        """
        if version != 4:
            raise ValueError("only manifest v4 is supported")
        specs = []
        for name in sorted(self._registrations):
            registration = self._registrations[name]
            self._validate_registration(registration)
            capabilities = registration.get("required_capabilities")
            resource_types = registration.get("resource_types")
            specs.append(
                ToolSpec(
                    name=name,
                    description=self._tools[name].description,
                    service=registration["service"],
                    source=registration["source"],
                    operation_class=registration["operation_class"],
                    route=registration["route"],
                    required_capabilities=sorted(capabilities) if capabilities else None,
                    resource_types=sorted(
                        (dict(item) for item in resource_types),
                        key=lambda item: (item["type"], item.get("parent_type", "")),
                    )
                    if resource_types
                    else None,
                    plan=registration.get("plan"),
                )
            )
        return json.dumps(serialize_tool_specs(specs), indent=2, ensure_ascii=False)

    @staticmethod
    def _validate_registration(value: KeiToolRegistration) -> None:
        if not value.get("service", "").strip() or not value.get("source", "").strip():
            raise ValueError("registration requires non-empty service and source")
        if "operations" in value:
            raise ValueError("operations is not a v4 field: declare them in the connector plan")
        if value.get("operation_class") not in ("read", "write"):
            raise ValueError("invalid operation_class")
        route = value.get("route") or {}
        connector = route.get("connector_binding")
        harness = route.get("harness_executor")
        if (connector is None) == (harness is None):
            raise ValueError("route must contain exactly one branch")
        if connector is not None:
            caps = value.get("required_capabilities")
            if (
                not connector.get("agent_id", "").strip()
                or not connector.get("connector_id", "").strip()
                or not caps
                or any(not item.strip() for item in caps)
            ):
                raise ValueError("connector route requires binding and non-empty capabilities")
            return
        if (
            harness is None
            or not harness.get("executor", "").strip()
            or not harness.get("registration", "").strip()
        ):
            raise ValueError("harness route requires explicit identity")
        if "required_capabilities" in value or "resource_types" in value:
            raise ValueError("harness route omits connector-only fields")

    def clear(self) -> None:
        self._tools.clear()
        self._registrations.clear()
