"""Execute explicitly selected YAML display profiles over retained rows.

The model chooses a profile, binds its field IDs to existing result columns and
declares requested exceptions. This module never reads a question, infers a
domain from aliases, acquires data or removes anything from a saved result.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nerdush.presentation.records import projected_keys, record_view
from nerdush.topology2.query_common import QueryError


class FieldPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    labels: dict[str, str]
    observed_label: str
    importance: str
    priority: int = Field(ge=1)
    placement: str
    assessment: str
    note: str
    role: str = ""
    column: dict[str, Any] = Field(default_factory=dict)


class DisplayProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    labels: dict[str, str]
    section: str
    example_context: str
    source_table: str
    fields: dict[str, FieldPreference]


class SelectionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    primary_placements: list[str]
    detail_placements: list[str]
    purpose_placements: dict[str, list[str]]
    owner_role: str
    owner_labels: dict[str, str]
    kind: str
    preserve_columns: bool


class DisplayCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str
    source: dict[str, Any]
    placements: dict[str, str]
    importance: dict[str, str]
    selection: SelectionPolicy
    guidance: str
    profiles: dict[str, DisplayProfile]

    @model_validator(mode="after")
    def validate_catalog(self):
        field_ids = set()
        if not self.selection.owner_labels.get("en"):
            raise ValueError("missing_profile_owner_label")
        policies = [self.selection.primary_placements, self.selection.detail_placements,
                    *self.selection.purpose_placements.values()]
        if any(set(values) - set(self.placements) for values in policies):
            raise ValueError("unknown_display_placement")
        for name, profile in self.profiles.items():
            if not name or not profile.fields or not profile.labels.get("en"):
                raise ValueError("invalid_display_profile:" + name)
            for key, field in profile.fields.items():
                if key in field_ids or not field.labels.get("en"):
                    raise ValueError("duplicate_or_unlabeled_display_field:" + key)
                field_ids.add(key)
                if field.placement not in self.placements or field.importance not in self.importance:
                    raise ValueError("invalid_display_assessment:" + key)
                if set(field.column) & {"key", "label"}:
                    raise ValueError("display_style_cannot_bind_source_columns:" + key)
        if len(field_ids) != self.source["field_count"]:
            raise ValueError("display_assessment_count_mismatch")
        return self

    @classmethod
    def load(cls, path):
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    def validate_standard(self, standard):
        column = standard.models["Column"]
        if self.selection.kind not in standard.forms.presentation.kinds:
            raise ValueError("unsupported_display_profile_kind")
        if set(self.selection.purpose_placements) - set(standard.forms.presentation.purposes):
            raise ValueError("unsupported_display_profile_purpose")
        for profile in self.profiles.values():
            for field in profile.fields.values():
                column.model_validate({"key": "style", "label": field.labels["en"], **field.column})

    def index(self):
        return {key: {"labels": profile.labels, "section": profile.section,
                      "fields": len(profile.fields)} for key, profile in self.profiles.items()}

    def describe(self, name=""):
        if name and name not in self.profiles:
            raise QueryError("unknown_presentation_profile:" + name)
        return {"version": self.version, "guidance": self.guidance,
                "placements": self.placements, "selection": self.selection.model_dump(),
                **({"profile": name, **self.profiles[name].model_dump(exclude={"example_context"})}
                   if name else {"profiles": self.index()})}


@dataclass(frozen=True)
class ProfileColumns:
    primary: tuple
    details: tuple
    owner_key: str | None


def _scalar_shape(value, *, sequences=True):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, dict):
        return set(value) == {"decimal"}
    return (not isinstance(value, (list, tuple))
            or sequences and all(_scalar_shape(v) and not isinstance(v, (list, tuple)) for v in value))


def profile_columns(selection, catalog, rows, keys, *, purpose, language, column_type):
    """Resolve declared field slots; arbitrary query aliases require explicit bindings."""
    if catalog is None or selection.profile not in catalog.profiles:
        raise QueryError("unknown_presentation_profile:" + selection.profile)
    profile = catalog.profiles[selection.profile]
    bindings = selection.bindings
    if set(bindings) - set(profile.fields) or set(selection.requested_fields) - set(bindings):
        raise QueryError("unknown_or_unbound_profile_field:" + selection.profile)
    if set(bindings.values()) - set(keys):
        raise QueryError("unknown_profile_column:" + ",".join(sorted(set(bindings.values()) - set(keys))))
    if selection.owner is not None and selection.owner not in keys:
        raise QueryError("unknown_profile_owner:" + selection.owner)
    if selection.owner is not None and any(not _scalar_shape(row.get(selection.owner), sequences=False) for row in rows):
        raise QueryError("profile_owner_must_be_scalar")
    if len(set(bindings.values())) != len(bindings):
        raise QueryError("profile_fields_require_distinct_column_bindings")
    primary = set(catalog.selection.primary_placements) | set(catalog.selection.purpose_placements.get(purpose, []))
    selected, details, owner = [], [], None
    for field_id, field in sorted(profile.fields.items(), key=lambda item: item[1].priority):
        if field_id not in bindings:
            continue
        requested = field_id in selection.requested_fields
        target = selected if requested or field.placement in primary else details if field.placement in catalog.selection.detail_placements else None
        if target is None:
            continue
        key = bindings[field_id]
        style = field.column
        if not style.get("format") and any(not _scalar_shape(row.get(key)) for row in rows):
            raise QueryError("profile_requires_scalar_projection:" + field_id + ":" + key)
        target.append(column_type(key=key, label=field.labels.get(language, field.labels["en"]), **style))
        if target is selected and field.role == catalog.selection.owner_role:
            if owner is not None:
                raise QueryError("profile_has_multiple_owner_columns")
            owner = key
    if not selected:
        raise QueryError("profile_has_no_primary_bindings:" + selection.profile)
    if selection.owner is not None:
        if owner is not None and owner != selection.owner:
            raise QueryError("profile_owner_binding_conflict")
        owner = selection.owner
        if all(column.key != owner for column in selected):
            labels = catalog.selection.owner_labels
            selected.insert(0, column_type(key=owner, label=labels.get(language, labels["en"])))
    return ProfileColumns(tuple(selected), tuple(details), owner)


def validate_profile_selections(draft, reader, catalog, column_type, *, scope):
    """Check selected profile references and structural bindings before delivery."""
    selections = getattr(draft.presentation, "result_profiles", {})
    if set(selections) - set(draft.presentation.result_refs):
        raise QueryError("unselected_result_profile")
    for reference, selection in selections.items():
        if (reference in draft.presentation.result_columns and draft.presentation.result_columns[reference]) or draft.presentation.columns:
            raise QueryError("choose_profile_or_explicit_columns:" + reference)
        result = reader.result(reference, scope=scope)
        rows, _ = record_view(result.get("rows", []), result.get("column_semantics", {}))
        profile_columns(selection, catalog, rows, projected_keys(result), purpose=draft.presentation.purpose,
                        language="en", column_type=column_type)
        if selection.members is not None:
            source = result.get("group_details", {}).get("source")
            if source is None:
                raise QueryError("profile_members_require_group_details")
            member_rows, _ = record_view(source.get("rows", []), source.get("column_semantics", {}))
            profile_columns(selection.members, catalog, member_rows, projected_keys(source),
                            purpose=draft.presentation.purpose, language="en", column_type=column_type)
