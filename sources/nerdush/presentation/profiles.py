"""Execute explicitly selected YAML display profiles over retained rows.

The model chooses a profile, binds its field IDs to existing result columns and
declares requested exceptions. This module never reads a question, infers a
domain from aliases, acquires data or removes anything from a saved result.
"""
from __future__ import annotations

import json
from decimal import InvalidOperation
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nerdush.presentation.records import profile_record_view
from nerdush.presentation.units import compact_rate
from nerdush.topology2.field_references import same_value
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
    sources: list[str] = Field(default_factory=list)
    binding_keys: list[str] = Field(default_factory=list)
    scalar_only: bool = False


class DisplayProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    labels: dict[str, str]
    section: str
    example_context: str
    source_table: str
    fields: dict[str, FieldPreference]
    preserve_columns: bool | None = None
    row_keys: list[str] = Field(default_factory=list)
    owner_heading: bool = False
    query_guides: list[str] = Field(default_factory=list)


class SelectionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    primary_placements: list[str]
    detail_placements: list[str]
    purpose_placements: dict[str, list[str]]
    owner_role: str
    owner_labels: dict[str, str]
    kind: str
    preserve_columns: bool
    require_profiles: bool = False
    implicit_details: bool = False
    custom_profile: str = "custom"


class DisplayCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str
    source: dict[str, Any]
    placements: dict[str, str]
    importance: dict[str, str]
    selection: SelectionPolicy
    guidance: str
    profiles: dict[str, DisplayProfile]
    field_policies: dict[str, dict[str, Any]] = Field(default_factory=dict)
    custom_guidance: str = ""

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
            if set(profile.row_keys) - set(profile.fields):
                raise ValueError("unknown_profile_row_key:" + name)
            binding_keys = set(profile.fields)
            for key, field in profile.fields.items():
                if key in field_ids or not field.labels.get("en"):
                    raise ValueError("duplicate_or_unlabeled_display_field:" + key)
                field_ids.add(key)
                if field.placement not in self.placements or field.importance not in self.importance:
                    raise ValueError("invalid_display_assessment:" + key)
                if set(field.column) & {"key", "label"}:
                    raise ValueError("display_style_cannot_bind_source_columns:" + key)
                if (len(field.binding_keys) != len(set(field.binding_keys))
                        or any(not alias or alias in binding_keys for alias in field.binding_keys)):
                    raise ValueError("duplicate_profile_binding_key:" + key)
                binding_keys.update(field.binding_keys)
        if len(field_ids) != self.source["field_count"]:
            raise ValueError("display_assessment_count_mismatch")
        for identity, policy in self.field_policies.items():
            if "." not in identity or policy.get("placement", "table") not in self.placements:
                raise ValueError("invalid_display_field_policy:" + identity)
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
        return {**{key: {"labels": profile.labels, "section": profile.section,
                       "fields": len(profile.fields),
                       "bindings": {identity: {"label": field.labels['en'],
                           "keys": field.binding_keys, "placement": field.placement}
                           for identity, field in profile.fields.items()}}
                  for key, profile in self.profiles.items()},
                self.selection.custom_profile: {"description": self.custom_guidance}}

    def describe(self, name=""):
        custom = name == self.selection.custom_profile
        if name and name not in self.profiles and not custom:
            raise QueryError("unknown_presentation_profile:" + name)
        return {"version": self.version, "guidance": self.guidance,
                "placements": self.placements, "selection": self.selection.model_dump(),
                "field_policies": self.field_policies,
                **({"profile": name, "guidance": self.custom_guidance} if custom else
                   {"profile": name, **self.profiles[name].model_dump(exclude={"example_context"})}
                   if name else {"profiles": self.index()})}


@dataclass(frozen=True)
class ProfileColumns:
    primary: tuple
    details: tuple
    owner_key: str | None
    preserve_columns: bool = False
    owner_heading: bool = False


def field_policy(catalog, metadata):
    """Match declared canonical field identities, never question text or captions."""
    if catalog is None or not metadata.get("kind") or not metadata.get("field"):
        return {}
    return {**catalog.field_policies.get("*." + metadata["field"], {}),
            **catalog.field_policies.get(metadata["kind"] + "." + metadata["field"], {})}


def same_object(left, right):
    """A matching attribute type/value cannot attest to the same component."""
    return bool(left.get("object_scope") and left["object_scope"] == right.get("object_scope"))


def display_columns(primary, details, rows, metadata, catalog, *, requested=(), purpose="overview", language="en", apply_labels=True):
    """Apply YAML visibility and explicit equivalences to either layout form."""
    visible = []
    output = [[], []]
    for target, columns in zip(output, (primary, details), strict=True):
        for original in columns:
            spec = metadata.get(original.key, {})
            policy = field_policy(catalog, spec)
            placement = policy.get("placement", "table")
            if placement == "hidden" or (placement == "on_request" and original.key not in requested):
                continue
            if placement == "diagnostic" and purpose != "diagnosis" and original.key not in requested:
                continue
            column = original.model_copy()
            labels = policy.get("labels", {})
            if labels and apply_labels:
                column.label = labels.get(language, labels.get("en", column.label))
            identity = (spec.get("kind"), spec.get("field")) if spec.get("kind") and spec.get("field") else None
            equivalence = policy.get("equivalent")
            duplicate = next((old for old, old_identity, old_equivalence in visible
                if (old.key == column.key or same_object(spec, metadata.get(old.key, {}))
                    and (identity is not None and identity == old_identity
                         or equivalence and equivalence == old_equivalence))
                and old.unit == column.unit and old.display_unit == column.display_unit
                and all(same_value(row.get(old.key), row.get(column.key)) for row in rows)
                and any(row.get(column.key) is not None for row in rows)), None)
            if duplicate is None:
                visible.append((column, identity, equivalence))
                target.append(column)
    return tuple(output[0]), tuple(output[1])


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


def _source_identities(metadata):
    """Follow declared expression operands, not labels or observed values."""
    identities = set()
    if metadata.get('kind') and metadata.get('field'):
        identities.add(metadata['kind'] + '.' + metadata['field'])
    for operand in metadata.get('operands', []):
        if isinstance(operand, dict):
            identities.update(_source_identities(operand))
    return identities


def profile_columns(selection, catalog, rows, keys, *, purpose, language, column_type, metadata=None):
    """Resolve declared field slots; arbitrary query aliases require explicit bindings."""
    metadata = metadata or {}
    custom = catalog is not None and selection.profile == catalog.selection.custom_profile
    if catalog is None or selection.profile not in catalog.profiles and not custom:
        raise QueryError("unknown_presentation_profile:" + selection.profile)
    bindings = dict(selection.bindings)
    requested_fields = list(selection.requested_fields)
    profile = catalog.profiles.get(selection.profile)
    if profile is not None:
        # Only aliases explicitly declared in YAML are accepted. Query column
        # names and captions do not supply semantic matches.
        aliases = {alias: field_id for field_id, field in profile.fields.items() for alias in field.binding_keys}
        resolved = {}
        for key, value in bindings.items():
            field_id = aliases.get(key, key)
            if field_id in resolved and resolved[field_id] != value:
                raise QueryError("conflicting_profile_bindings:" + selection.profile + ":" + field_id)
            resolved[field_id] = value
        bindings = resolved
        requested_fields = [aliases.get(key, key) for key in requested_fields]
        # requested_fields may refer to an exact, uniquely bound column. This
        # is a reference translation through the model's own binding, not a
        # guess based on a column name or its value.
        by_column = {}
        for field_id, value in bindings.items():
            by_column.setdefault(value, []).append(field_id)
        requested_fields = [key if key in profile.fields or len(by_column.get(key, [])) != 1
                            else by_column[key][0] for key in requested_fields]
    if custom:
        if not selection.reason.strip():
            raise QueryError("custom_profile_requires_reason; use a matching named YAML profile when it covers the requested shape")
        if bindings:
            raise QueryError("custom_profile_uses_columns_not_bindings")
        declared = [*selection.columns, *selection.details]
        if not selection.columns:
            raise QueryError("custom_profile_requires_primary_columns")
        unknown = ({column.key for column in declared} | set(requested_fields)) - set(keys)
        if unknown:
            raise QueryError("unknown_custom_profile_column:" + json.dumps({"unknown": sorted(unknown), "available_columns": sorted(keys)}, ensure_ascii=False))
        if len({column.key for column in declared}) != len(declared):
            raise QueryError("custom_primary_and_details_must_be_distinct")
        for column in declared:
            if not column.format and any(not _scalar_shape(row.get(column.key)) for row in rows):
                raise QueryError("profile_requires_scalar_projection:" + column.key)
        selected, details, owner = list(selection.columns), list(selection.details), None
    elif selection.columns or selection.details:
        raise QueryError("named_profile_uses_bindings_not_custom_columns")
    elif set(bindings) - set(profile.fields) or set(requested_fields) - set(bindings):
        raise QueryError("unknown_or_unbound_profile_field:" + selection.profile + ":" + json.dumps({
            "unknown_fields": sorted(set(bindings) - set(profile.fields)),
            "unbound_requested_fields": sorted(set(requested_fields) - set(bindings)),
            "available_fields": {key: {"label": value.labels['en'], "binding_keys": value.binding_keys}
                                 for key, value in profile.fields.items()},
            "bindings": bindings, "available_columns": sorted(keys)}, ensure_ascii=False))
    if set(bindings.values()) - set(keys):
        raise QueryError("unknown_profile_column:" + ",".join(sorted(set(bindings.values()) - set(keys))))
    if selection.owner is not None and selection.owner not in keys:
        raise QueryError("unknown_profile_owner:" + selection.owner)
    if selection.owner is not None and any(not _scalar_shape(row.get(selection.owner), sequences=False) for row in rows):
        raise QueryError("profile_owner_must_be_scalar")
    if len(set(bindings.values())) != len(bindings):
        raise QueryError("profile_fields_require_distinct_column_bindings")
    primary = set(catalog.selection.primary_placements) | set(catalog.selection.purpose_placements.get(purpose, []))
    if not custom:
        selected, details, owner = [], [], None
    for field_id, field in sorted(profile.fields.items(), key=lambda item: item[1].priority) if profile else ():
        if field_id not in bindings:
            continue
        if field.placement == "hidden":
            continue
        requested = field_id in requested_fields
        target = selected if requested or field.placement in primary else details if field.placement in catalog.selection.detail_placements else None
        if target is None:
            continue
        key = bindings[field_id]
        origin = metadata.get(key, {})
        identities = _source_identities(origin)
        if field.sources and (identities - set(field.sources) or origin.get('aggregation') and not identities):
            actual = ','.join(sorted(identities)) or str(origin.get('aggregation'))
            raise QueryError("profile_field_source_mismatch:" + field_id + ":expected=" + ",".join(field.sources) + ":actual=" + actual)
        style = field.column
        if style.get('display_unit') == 'compact_rate':
            for row in rows:
                value = row.get(key)
                if value is None or value in origin.get('unknown_values', []):
                    continue
                try:
                    compact_rate(value, style['unit'])
                except (InvalidOperation, ValueError, TypeError, KeyError) as exc:
                    raise QueryError('profile_quantity_requires_numeric_projection:' + json.dumps({
                        'profile': selection.profile, 'field': field_id, 'column': key,
                        'unit': style.get('unit'), 'actual_type': type(value).__name__,
                        'recovery': 'Select the raw numeric capacity, or display this retained text with a custom column without unit/display_unit. Never parse or relabel formatted text as a numeric measurement.'
                    }, ensure_ascii=False)) from exc
        if not style.get("format") and any(not _scalar_shape(row.get(key), sequences=not field.scalar_only) for row in rows):
            raise QueryError("profile_requires_scalar_projection:" + field_id + ":" + key)
        target.append(column_type(key=key, label=field.labels.get(language, field.labels["en"]), **style))
        if target is selected and field.role == catalog.selection.owner_role:
            if owner is not None:
                raise QueryError("profile_has_multiple_owner_columns")
            owner = key
    if selection.owner is not None:
        if owner is not None and owner != selection.owner:
            raise QueryError("profile_owner_binding_conflict")
        owner = selection.owner
        if all(column.key != owner for column in selected):
            labels = catalog.selection.owner_labels
            selected.insert(0, column_type(key=owner, label=labels.get(language, labels["en"])))
    row_keys = [bindings[key] for key in profile.row_keys if key in bindings] if profile else list(selection.row_keys)
    if profile is not None and len(row_keys) != len(profile.row_keys):
        raise QueryError("profile_requires_row_keys:" + selection.profile + ":" + ",".join(profile.row_keys))
    if set(row_keys) - set(keys):
        raise QueryError("unknown_profile_row_key")
    if row_keys:
        identities = [json.dumps([*(row.get(key) for key in row_keys), row.get(owner) if owner else None],
                                 sort_keys=True, default=str) for row in rows]
        if len(identities) != len(set(identities)):
            raise QueryError("profile_row_identity_not_unique:" + selection.profile + ":" + ",".join(row_keys)
                             + "; keep the owner and project/group the declared row entity; retained rows are unchanged")
    requested = (requested_fields if custom else [bindings[field] for field in requested_fields])
    selected, details = display_columns(selected, details, rows, metadata, catalog,
        requested=requested, purpose=purpose, language=language, apply_labels=custom)
    if not selected:
        raise QueryError("profile_has_no_primary_bindings:" + selection.profile)
    preserve = profile.preserve_columns if profile is not None else None
    return ProfileColumns(selected, details, owner,
        catalog.selection.preserve_columns if preserve is None else preserve,
        bool(profile and profile.owner_heading))


def validate_profile_selections(draft, reader, catalog, column_type, *, scope, require_layout=False):
    """Check selected profile references and structural bindings before delivery."""
    selections = getattr(draft.presentation, "result_profiles", {})
    if require_layout and catalog is not None and catalog.selection.require_profiles and draft.presentation.include_rows:
        missing = set(draft.presentation.result_refs) - set(selections)
        if missing:
            raise QueryError("presentation_profile_required:" + ",".join(sorted(missing)) + "; discover presentation.<id>, or declare the YAML custom profile with columns/details")
    if set(selections) - set(draft.presentation.result_refs):
        raise QueryError("unselected_result_profile")
    for reference, selection in selections.items():
        conflicting_paths = []
        if draft.presentation.columns:
            conflicting_paths.append(["presentation", "columns"])
        if draft.presentation.result_columns.get(reference):
            conflicting_paths.append(["presentation", "result_columns", reference])
        if conflicting_paths:
            raise QueryError("choose_profile_or_explicit_columns:" + json.dumps({
                "result_ref": reference, "profile": selection.profile,
                "profile_path": ["presentation", "result_profiles", reference],
                "conflicting_paths": conflicting_paths,
            }, ensure_ascii=False))
        result = reader.result(reference, scope=scope)
        rows, keys, metadata = profile_record_view(result, selection)
        profile_columns(selection, catalog, rows, keys, purpose=draft.presentation.purpose,
                        language="en", column_type=column_type, metadata=metadata)
        if selection.members is not None:
            source = result.get("group_details", {}).get("source")
            if source is None:
                raise QueryError("profile_members_require_group_details")
            member_rows, member_keys, metadata = profile_record_view(source, selection.members)
            profile_columns(selection.members, catalog, member_rows, member_keys,
                            purpose=draft.presentation.purpose, language="en", column_type=column_type,
                            metadata=metadata)

