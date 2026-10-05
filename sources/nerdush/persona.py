"""Load task roles and independent tones from one shared, extensible catalogue."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nerdush.prompts import load_prompt_file, render_prompt


class PersonaProfile(BaseModel):
    """A stable menu/classifier identity with an optional execution-only profile."""

    model_config = ConfigDict(extra="forbid")
    labels: dict[str, str]
    description: str
    file: str | None = None
    prompt: str = ""

    def label(self, language: str) -> str:
        """Resolve the display name without changing the profile identity."""
        return self.labels.get(language, self.labels.get("en", self.description))


class PersonaSettings(BaseModel):
    """Configured files and defaults; rendered profiles never contain user data."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    catalog_file: str | None = None
    styles_file: str | None = None
    answer_file: str | None = None
    default_role: str = "conversation"
    default_style: str = "neutral"
    roles: dict[str, PersonaProfile] = Field(default_factory=dict)
    styles: dict[str, PersonaProfile] = Field(default_factory=dict)
    answer_prompt: str = ""
    catalog_hash: str = ""

    @field_validator("roles", "styles")
    @classmethod
    def valid_ids(cls, value):
        """Keep catalogue IDs safe and short enough for Telegram callback data."""
        import re
        if any(key == "auto" or not re.fullmatch(r"[a-z][a-z0-9_]{0,23}", key) for key in value):
            raise ValueError("Persona IDs must be short lowercase identifiers, excluding auto")
        return value

    @model_validator(mode="after")
    def defaults_exist(self):
        """Reject a broken deployment catalogue before the bot starts."""
        if self.enabled and (self.default_role not in self.roles or self.default_style not in self.styles):
            raise ValueError("Persona defaults must refer to configured roles and styles")
        return self

    def classifier_catalog(self) -> str:
        """Expose only recognition guidance, without execution examples or markup."""
        return json.dumps({kind: {key: profile.description for key, profile in entries.items()}
                           for kind, entries in (("roles", self.roles), ("styles", self.styles))},
                          ensure_ascii=False, sort_keys=True)

    def resolve(self, understanding: dict, preference: dict) -> dict:
        """Apply explicit turn instructions, saved choices, inference, then defaults."""
        resolved = {}
        for kind, entries, default in (("role", self.roles, self.default_role),
                                       ("style", self.styles, self.default_style)):
            inferred, saved = understanding.get(kind), preference.get(kind)
            if understanding.get(kind + "_explicit") and inferred in entries:
                selected, source = inferred, "request"
            elif saved in entries:
                selected, source = saved, "manual"
            elif inferred in entries:
                selected, source = inferred, "classifier"
            else:
                selected, source = default, "default"
            resolved[kind], resolved[kind + "_source"] = selected, source
        return resolved

    def execution_prompt(self, base: str, resolved: dict) -> str:
        """Compose exactly one chosen role, tone and shared output contract."""
        return "\n\n".join(filter(None, [base, self.roles[resolved["role"]].prompt,
                                              self.styles[resolved["style"]].prompt,
                                              self.answer_prompt]))


def load_persona_settings(spec: dict, *, relative_to: Path) -> dict:
    """Resolve deployment-owned paths once, never a model-generated filename."""
    result = dict(spec)
    if spec.get("answer_file"):
        result["answer_prompt"] = load_prompt_file(relative_to / spec["answer_file"])
    if not spec.get("enabled", False):
        return result
    catalog_path = relative_to / spec["catalog_file"]
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    roles = {}
    for key, entry in catalog["roles"].items():
        roles[key] = {**entry, "prompt": load_prompt_file(catalog_path.parent / entry["file"])}
    styles_path = relative_to / spec["styles_file"]
    style_spec = yaml.safe_load(styles_path.read_text(encoding="utf-8"))
    styles = {key: {**entry, "prompt": render_prompt(entry["prompt"])}
              for key, entry in style_spec["styles"].items()}
    result.update(roles=roles, styles=styles)
    result["catalog_hash"] = hashlib.sha256(json.dumps(
        {"roles": roles, "styles": styles}, ensure_ascii=False, sort_keys=True
    ).encode()).hexdigest()
    return result
