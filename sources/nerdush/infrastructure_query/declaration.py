"""Load prompt/tool prose and attach the shared YAML exchange standard.

This compatibility facade preserves the existing declaration API while keeping
field definitions and form choices in the new standards package. The runtime
installs its explicitly configured instance; this module never selects a file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from nerdush.standards import InterfaceStandard


class ArgumentDeclaration(BaseModel):
    """Descriptive argument metadata, independent of callable field schemas."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    description: str = Field(min_length=1)


class ToolDeclaration(BaseModel):
    """Tool descriptions are prompt content; the standard owns structural types."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    description: str = Field(min_length=1)
    arguments: dict[str, ArgumentDeclaration]


class InfrastructureDeclaration(BaseModel):
    """Prompt YAML plus an injected standard, preserving old consumer accessors."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    prompt: dict[str, Any]
    tools: dict[str, ToolDeclaration]
    runtime_messages: dict[str, str] = Field(default_factory=dict)
    query_guides: dict[str, str] = Field(default_factory=dict)
    _standard: InterfaceStandard | None = PrivateAttr(default=None)

    @property
    def standard(self) -> InterfaceStandard:
        """Require an explicitly configured standard for structural operations."""
        if self._standard is None:
            raise RuntimeError("Infrastructure declaration requires an injected interface standard")
        return self._standard

    @property
    def forms(self):
        """Expose the migration facade without duplicating YAML field or enum lists."""
        return self.standard.forms


_configured_declaration: InfrastructureDeclaration | None = None


def configure_declaration(declaration: InfrastructureDeclaration) -> None:
    """Install the declaration chosen by configuration for legacy isolated consumers."""
    global _configured_declaration
    _ = declaration.standard
    _configured_declaration = declaration


def load_declaration(
    path: str | Path, *, standard: InterfaceStandard | None = None,
) -> InfrastructureDeclaration:
    """Load prompt content from the requested path, attaching an explicit standard."""
    with Path(path).open(encoding="utf-8") as stream:
        document = yaml.safe_load(stream)
    declaration = InfrastructureDeclaration.model_validate(document)
    declaration._standard = standard
    if standard is not None:
        if set(declaration.tools) != set(standard.document["tool_schemas"]):
            raise ValueError("Tool descriptions must match the declared standard tools")
        for name in standard.document["tool_schemas"]:
            standard.tool_arguments(name, declaration)
    return declaration


def default_declaration() -> InfrastructureDeclaration:
    """Return only the instance already installed by runtime configuration."""
    if _configured_declaration is None:
        raise RuntimeError("No infrastructure declaration has been configured")
    return _configured_declaration
