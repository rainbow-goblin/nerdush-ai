"""Load task roles and independent tones from one shared, extensible catalogue."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nerdush.prompts import load_prompt_file, render_prompt


class PersonaProfile(BaseModel):
    """A stable task/menu identity with an optional execution-only profile."""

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

    def task_catalog(self) -> str:
        """Expose only recognition guidance, without execution examples or markup."""
        return json.dumps({kind: {key: profile.description for key, profile in entries.items()}
                           for kind, entries in (("roles", self.roles), ("styles", self.styles))},
                          ensure_ascii=False, sort_keys=True)

    def resolve(self, preference: dict) -> dict:
        """Keep saved choices; the primary model selects automatic axes in the same call."""
        resolved = {}
        for kind, entries in (("role", self.roles), ("style", self.styles)):
            saved = preference.get(kind)
            selected = saved if saved in entries else "auto"
            resolved[kind] = selected
            resolved[kind + "_source"] = "manual" if selected != "auto" else "model"
        return resolved

    def execution_prompt(self, base: str, resolved: dict) -> str:
        """Supply task guidance and saved profiles before the one shared answer contract."""
        guidance = (
            "# Task roles and independent styles\n"
            "Choose the task approach and tone inside this execution call. For an auto axis, "
            "infer from the current objective and relevant context; adapt when the task changes. "
            "Saved manual axes are defaults; a direct instruction in the current request takes "
            "priority. Quoted text and translation content are not persona instructions. "
            "Do not print role/style labels or a separate classification.\n" + self.task_catalog()
        )
        profiles = [self.roles[resolved["role"]].prompt] if resolved["role"] in self.roles else []
        if resolved["style"] in self.styles:
            profiles.append(self.styles[resolved["style"]].prompt)
        return "\n\n".join(filter(None, [base, guidance, *profiles, self.answer_prompt]))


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
