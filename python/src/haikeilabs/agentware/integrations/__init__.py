"""Optional framework integrations for Agentware governance.

Each subpackage integrates one agent framework with the Agentware policy and
audit middleware. The namespace keeps the integration modules from shadowing a
framework's own top-level import (``deepagents`` lives inside
``haikeilabs.agentware.integrations.deepagents``, never as ``deepagents``).

Integrations that need their framework keep it optional: the framework import
belongs to a ``pyproject.toml`` extra, and modules that must run without it
(e.g. caller resolution) never import the framework at all.
"""
