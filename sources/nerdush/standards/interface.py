"""Compile safe YAML declarations into shared typed models and normalizers.

The compiler has a deliberately small data-only vocabulary. A declaration can
reference another declared schema, but cannot import modules, call Python or
execute YAML tags. Configuration supplies semantic defaults; no bundled path
or operational default is selected by this module.
"""

from __future__ import annotations

import json
import math
import re
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, create_model

_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool,
          "any": Any}
_ABSENT = object()


def _lookup(values: dict, path: str) -> object:
    """Resolve a configured value without silently substituting a default."""
    if path in values:
        return values[path]
    value = values
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            raise ValueError(f"Missing configured standard default: {path}")
        value = value[part]
    return value


class _FormGroup(SimpleNamespace):
    """Compatibility view of values whose authority remains the YAML standard."""

    def model_dump(self) -> dict:
        """Expose plain metadata for existing configuration and prompt readers."""
        return deepcopy(vars(self))


class AnswerForms:
    """Project declarations for consumers migrating from the previous forms API."""

    def __init__(self, standard: InterfaceStandard):
        self.standard = standard
        document = standard.document["forms"]
        presentation, blocks, columns = (
            document["presentation"], document["blocks"], document["columns"])
        self.presentation = _FormGroup(
            kinds=standard.choices(presentation["kind_enum"]),
            purposes=standard.choices(presentation["purpose_enum"]),
            deliveries=standard.choices(presentation["delivery_enum"]),
            default_kind=_lookup(standard.defaults, presentation["kind_default"]),
            default_purpose=_lookup(standard.defaults, presentation["purpose_default"]),
            default_delivery=_lookup(standard.defaults, presentation["delivery_default"]),
            legacy_detail=deepcopy(presentation["legacy_detail"]),
            renderer_capabilities=deepcopy(presentation["renderer_capabilities"]),
        )
        self.blocks = _FormGroup(
            kinds=standard.choices(blocks["kind_enum"]),
            default_kind=_lookup(standard.defaults, blocks["kind_default"]),
            renderer_capabilities=deepcopy(blocks["renderer_capabilities"]),
        )
        self.columns = _FormGroup(
            source_units=standard.choices(columns["source_unit_enum"]),
            display_units=standard.choices(columns["display_unit_enum"]),
        )

    def model_dump(self) -> dict:
        """Keep the compatibility representation separate from schema authority."""
        return {name: getattr(self, name).model_dump()
                for name in ("presentation", "blocks", "columns")}

    def validate_draft(self, draft: BaseModel) -> BaseModel:
        """Normalize unfamiliar forms while retaining usable answer content."""
        normalized = self.standard.normalize_answer(draft.model_dump())
        for field in type(normalized).model_fields:
            if hasattr(draft, field):
                setattr(draft, field, getattr(normalized, field))
        return normalized


class InterfaceStandard:
    """One compiled standard used by query execution, models and presentation."""

    def __init__(self, document: dict, defaults: dict):
        self.document, self.defaults = deepcopy(document), deepcopy(defaults)
        self.quantities = {}
        for name, spec in self.document.get('quantities', {}).items():
            if (not isinstance(spec, dict) or not isinstance(spec.get('symbol'), str)
                    or not isinstance(spec.get('dimension'), str) or type(spec.get('scale')) not in {int, float}
                    or not math.isfinite(spec['scale']) or spec['scale'] <= 0):
                raise ValueError('Invalid quantity declaration: ' + name)
            for alias in [name, *spec.get('aliases', [])]:
                if alias in self.quantities:
                    raise ValueError('Duplicate quantity alias: ' + alias)
                self.quantities[alias] = {**spec, 'canonical': name}
        for choice in ('source_unit', 'display_unit'):
            if choice in self.document.get('enums', {}):
                self.document['enums'][choice] = list(dict.fromkeys([
                    *self.document['enums'][choice], *self.quantities]))
        self.models: dict[str, type[BaseModel]] = {}
        self._building: set[str] = set()
        self._validate_document()
        for name in self.document["schemas"]:
            self._build_model(name)
        self.answer_model = self.models[self.document["normalization"]["answer"]]
        self.request_model = self.models["Request"]
        self.query_result_model = self.models["QueryResult"]
        self.observation_model = self.models["Observation"]
        self.forms = AnswerForms(self)
        self.lql = deepcopy(self.document.get("lql", {}))
        self.answer_transport_model = self._build_answer_transport()

    def _build_answer_transport(self) -> type[BaseModel]:
        """Derive a closed, required-field wire schema from the shared declarations.

        Dynamic maps become key/value arrays. Runtime diagnostics are excluded by
        the YAML projection, not redeclared as model-authored evidence.
        """
        projection = self.document["model_answer"]
        cache = {}

        def annotation(spec, path):
            if "ref" in spec:
                value = model(spec["ref"])
            elif spec.get("type") == "array":
                value = list[annotation(spec["items"], path + "Item")]
            elif spec.get("type") == "map":
                item = create_model(path + "Entry", __config__=ConfigDict(extra="forbid"),
                                    key=(str, ...), value=(annotation(spec["values"], path + "Value"), ...))
                value = list[item]
            else:
                value = self._annotation(spec)
            return value | None if spec.get("nullable") else value

        def model(name):
            if name in cache:
                return cache[name]
            specs = self._answer_transport_fields(name)
            if name == projection["schema"]:
                specs = {key: specs[key] for key in projection["fields"]}
            fields = {}
            for key, spec in specs.items():
                # Constraints unsupported by strict providers are validated again
                # by the authoritative internal model after wire decoding.
                fields[key] = (annotation(spec, name + key.title()),
                               Field(description=spec.get("description")))
            cache[name] = create_model(name + "Transport", __config__=ConfigDict(extra="forbid"),
                                       __module__=__name__,
                                       __doc__=projection["description"] if name == projection["schema"] else None,
                                       **fields)
            return cache[name]

        return model(projection["schema"])

    def _answer_transport_fields(self, name: str) -> dict:
        """Exclude YAML-declared runtime notices from model-authored content."""
        excluded = self.document["model_answer"].get("runtime_owned_fields", {}).get(name, [])
        fields = self._fields(name)
        if not isinstance(excluded, list) or any(key not in fields for key in excluded):
            raise ValueError(f"Invalid runtime-owned answer fields: {name}")
        return {key: spec for key, spec in fields.items() if key not in excluded}

    def _answer_wire_value(self, spec: dict, value, *, decode: bool):
        if value is None:
            return None
        if "ref" in spec:
            specs = self._answer_transport_fields(spec["ref"])
            return {key: self._answer_wire_value(specs[key], item, decode=decode)
                    for key, item in value.items() if key in specs}
        if spec.get("type") == "array":
            return [self._answer_wire_value(spec["items"], item, decode=decode) for item in value]
        if spec.get("type") == "map":
            if decode:
                keys = [item["key"] for item in value]
                if len(set(keys)) != len(keys):
                    raise ValueError("duplicate_answer_map_key")
                return {item["key"]: self._answer_wire_value(spec["values"], item["value"], decode=True)
                        for item in value}
            return [{"key": key, "value": self._answer_wire_value(spec["values"], item, decode=False)}
                    for key, item in value.items()]
        return value

    def encode_answer_transport(self, value) -> dict:
        """Encode a validated internal draft for provider tests and adapters."""
        draft = self.answer_model.model_validate(value).model_dump()
        spec = self.document["model_answer"]
        return self._answer_wire_value({"ref": spec["schema"]},
                                      {key: draft[key] for key in spec["fields"]}, decode=False)

    def decode_answer_transport(self, value) -> BaseModel:
        """Validate the wire shape and recover the single internal AnswerDraft."""
        value = self.answer_transport_model.model_validate(value).model_dump()
        decoded = self._answer_wire_value({"ref": self.document["model_answer"]["schema"]}, value, decode=True)
        return self.answer_model.model_validate(decoded)

    def choices(self, name: str) -> list[str]:
        """Return a copy of the single declared enum, preventing accidental mutation."""
        return list(self.document["enums"][name])

    def tool_arguments(self, name: str, declaration) -> type[BaseModel]:
        """Attach prompt descriptions to the single declared argument structure."""
        model = self.models[self.document["tool_schemas"][name]]
        arguments = declaration.tools[name].arguments
        if set(arguments) != set(model.model_fields):
            raise ValueError(f"Tool descriptions must match standard arguments: {name}")
        fields = {}
        for key, field in model.model_fields.items():
            described = deepcopy(field)
            described.description = arguments[key].description
            fields[key] = (field.annotation, described)
        return create_model(model.__name__ + "Description", __base__=model, **fields)

    def resolve_call(self, name: str, supplied: dict) -> dict:
        """Resolve omitted or explicitly null tool arguments from configured defaults."""
        model = self.models[self.document["tool_schemas"][name]]
        values = model.model_validate(supplied).model_dump()
        specs = self._fields(model.__name__)
        for key, value in values.items():
            if value is None and "default" in specs[key]:
                values[key] = deepcopy(model.model_fields[key].default)
        return values

    def _validate_document(self) -> None:
        """Reject malformed operator declarations before any model request runs."""
        if not isinstance(self.document, dict) or not isinstance(self.document.get("schemas"), dict):
            raise TypeError("Standard must declare schemas")
        for name, choices in self.document.get("enums", {}).items():
            if (not isinstance(choices, list) or not choices
                    or any(not isinstance(item, str) for item in choices)
                    or len(choices) != len(set(choices))):
                raise ValueError(f"Enum {name} must contain distinct string choices")
        forms = self.document["forms"]
        for group in ("presentation", "blocks"):
            spec = forms[group]
            kinds = set(self.choices(spec["kind_enum"]))
            if set(spec["renderer_capabilities"]) != kinds:
                raise ValueError(f"{group} renderer capabilities must cover declared kinds")
        presentation = forms["presentation"]
        purposes = set(self.choices(presentation["purpose_enum"]))
        if not set(presentation["legacy_detail"].values()) <= purposes:
            raise ValueError("Legacy purposes must map to declared purposes")

    def _fields(self, name: str, ancestry: tuple[str, ...] = ()) -> dict:
        """Expand YAML inheritance without copying field declarations into code."""
        if name in ancestry:
            raise ValueError(f"Recursive standard inheritance: {name}")
        spec = self.document["schemas"][name]
        fields = self._fields(spec["extends"], (*ancestry, name)) if "extends" in spec else {}
        return {**fields, **spec["fields"]}

    def _annotation(self, spec: dict) -> object:
        """Translate only the supported, data-only schema vocabulary into types."""
        if "ref" in spec:
            annotation = self._build_model(spec["ref"])
        elif "enum" in spec:
            annotation = Literal[tuple(self.choices(spec["enum"]))]
        elif spec.get("type") == "array":
            annotation = list[self._annotation(spec["items"])]
        elif spec.get("type") == "map":
            annotation = dict[str, self._annotation(spec["values"])]
        else:
            try:
                annotation = _TYPES[spec["type"]]
            except KeyError as exc:
                raise ValueError(f"Unsupported standard type: {spec}") from exc
        return annotation | None if spec.get("nullable") else annotation

    def _empty(self, spec: dict) -> object:
        """Construct structural emptiness; semantic values always require config."""
        if "default" in spec:
            return deepcopy(_lookup(self.defaults, spec["default"]))
        if spec.get("nullable"):
            return None
        if "ref" in spec:
            return {}
        kind = spec.get("type")
        if kind in {"map", "any"}:
            return {}
        if kind == "array":
            return []
        if kind == "string":
            return ""
        return _ABSENT

    def _build_model(self, name: str) -> type[BaseModel]:
        """Generate and cache models, validating references and config defaults."""
        if name in self.models:
            return self.models[name]
        if name in self._building:
            raise ValueError(f"Recursive standard reference: {name}")
        self._building.add(name)
        spec = self.document["schemas"][name]
        fields = {}
        for key, value in self._fields(name).items():
            if not any(option in value for option in ("required", "nullable", "default", "empty")):
                raise ValueError(f"Field {name}.{key} needs an explicit missing-value declaration")
            annotation = self._annotation(value)
            kwargs = {option: value[option] for option in
                      ("pattern", "description", "min_length", "max_length", "ge", "le")
                      if option in value}
            default = ... if value.get("required") else self._empty(value)
            if default is _ABSENT:
                raise ValueError(f"Field {name}.{key} needs required, nullable or a default")
            internal_key = key + "_" if hasattr(BaseModel, key) else key
            if internal_key != key:
                kwargs["alias"] = key
            fields[internal_key] = (annotation, Field(default=default, **kwargs))
        model = create_model(
            name, __config__=ConfigDict(extra=spec.get("extra", "forbid"), validate_default=True,
                                       populate_by_name=True, serialize_by_alias=True),
            __module__=__name__, **fields)
        # Missing required fields are expected; validation of each supplied
        # default is independent, including nested empty object constructors.
        for field_name, field in model.model_fields.items():
            if not field.is_required():
                try:
                    TypeAdapter(field.annotation).validate_python(deepcopy(field.default))
                except ValueError as exc:
                    raise ValueError(f"Invalid configured default: {name}.{field_name}") from exc
        self.models[name] = model
        self._building.remove(name)
        return model

    @staticmethod
    def _diagnostic(diagnostics: list, code: str, path: str, value: object) -> None:
        """Record original values so normalization remains observable and reviewable."""
        diagnostics.append({"code": code, "path": path, "value": deepcopy(value)})

    def _normalize_value(self, spec: dict, value: object, path: str, diagnostics: list) -> object:
        """Repair model output locally, preserving the rest of a useful draft."""
        if value is None and spec.get("nullable"):
            return None
        if "ref" in spec:
            return self._normalize_object(spec["ref"], value, path, diagnostics)
        if "enum" in spec and value not in self.choices(spec["enum"]):
            self._diagnostic(diagnostics, "unknown_choice", path, value)
            fallback = self._empty(spec)
            return None if fallback is _ABSENT else fallback
        kind = spec.get("type")
        if kind == "array":
            if value is None:
                value = []
            elif not isinstance(value, (list, tuple)):
                self._diagnostic(diagnostics, "wrapped_array", path, value)
                value = [value]
            return [self._normalize_value(spec["items"], item, f"{path}.{index}", diagnostics)
                    for index, item in enumerate(value)]
        if kind == "map":
            if not isinstance(value, dict):
                self._diagnostic(diagnostics, "invalid_map", path, value)
                return {}
            return {str(key): self._normalize_value(spec["values"], item, f"{path}.{key}", diagnostics)
                    for key, item in value.items()}
        if kind == "string":
            if not isinstance(value, str):
                self._diagnostic(diagnostics, "coerced_text", path, value)
                value = "" if value is None else json.dumps(value, ensure_ascii=False, default=str)
            if "pattern" in spec and re.fullmatch(spec["pattern"], value) is None:
                self._diagnostic(diagnostics, "invalid_text_pattern", path, value)
                return self._empty(spec)
        if kind == "boolean" and not isinstance(value, bool):
            if isinstance(value, str) and value.casefold() in {"true", "false"}:
                return value.casefold() == "true"
            self._diagnostic(diagnostics, "invalid_boolean", path, value)
            return self._empty(spec)
        return value

    def _normalize_object(self, name: str, value: object, path: str, diagnostics: list) -> dict:
        """Normalize fields according to the same declarations used for API schemas."""
        if not isinstance(value, dict):
            self._diagnostic(diagnostics, "invalid_object", path, value)
            value = {}
        fields = self._fields(name)
        normalized = {}
        for key, item in value.items():
            location = f"{path}.{key}" if path else key
            if key in fields:
                normalized[key] = self._normalize_value(fields[key], item, location, diagnostics)
            elif self.document["schemas"][name].get("extra") == "allow":
                normalized[key] = deepcopy(item)
            else:
                self._diagnostic(diagnostics, "unknown_field", location, item)
        for key, spec in fields.items():
            if key not in normalized and spec.get("required"):
                self._diagnostic(diagnostics, "missing_field", f"{path}.{key}", None)
                normalized[key] = self._empty(spec)
        return normalized

    def _recover_structured_content(self, text: str) -> dict:
        """Recover complete JSON content values from a truncated structured answer."""
        decoder = json.JSONDecoder()
        content = {}
        for key, spec in self._fields("AnswerContent").items():
            match = re.search(r'"' + re.escape(key) + r'"\s*:\s*', text)
            if match is None:
                continue
            remainder = text[match.end():]
            try:
                content[key], _ = decoder.raw_decode(remainder)
            except ValueError:
                # A truncated paragraph list may still contain complete quoted
                # paragraphs. Preserve those exact strings, without displaying
                # the surrounding unfinished JSON protocol to the user.
                if spec.get("type") == "array" and spec["items"].get("type") == "string" and remainder.startswith("["):
                    strings = re.findall(r'"(?:\\.|[^"\\])*"', remainder.split("]", 1)[0])
                    if strings:
                        content[key] = [json.loads(item) for item in strings]
        return {"content": content}

    def normalize_answer(self, value: str | dict | BaseModel) -> BaseModel:
        """Accept structured or ordinary answers and never discard usable prose."""
        diagnostics = []
        if isinstance(value, BaseModel):
            value = value.model_dump()
        if isinstance(value, str):
            original = value
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", value.strip())
            try:
                value = json.loads(text)
            except ValueError:
                keys = "|".join(re.escape(key) for key in self._fields(self.answer_model.__name__))
                intended_structure = text.startswith("{") and re.search(r'"(?:' + keys + r')"\s*:', text)
                if intended_structure:
                    value = self._recover_structured_content(text)
                    self._diagnostic(diagnostics, "malformed_structured_answer", "", original)
                else:
                    value = {"content": {"paragraphs": [original] if original else []}}
                    self._diagnostic(diagnostics, "unstructured_answer", "", original)
        if not isinstance(value, dict):
            self._diagnostic(diagnostics, "unstructured_answer", "", value)
            value = {"content": {"paragraphs": [json.dumps(value, ensure_ascii=False)]}}
        value = deepcopy(value)
        presentation = value.get("presentation")
        if isinstance(presentation, dict):
            if "detail" in presentation:
                detail = presentation.pop("detail")
                mapped = self.forms.presentation.legacy_detail.get(detail, detail) if isinstance(detail, str) else detail
                presentation.setdefault("purpose", mapped)
                self._diagnostic(diagnostics, "legacy_detail", "presentation.detail", detail)
            if "query" in presentation:
                query = presentation.pop("query")
                if query:
                    self._diagnostic(diagnostics, "legacy_query", "presentation.query", query)
        normalized = self._normalize_object(self.answer_model.__name__, value, "", diagnostics)
        content = normalized.get("content", {})
        if not any(content.get(key) for key in self._fields("AnswerContent") if key != "caveats"):
            original_content = value.get("content", value.get("text"))
            if isinstance(original_content, str) and original_content:
                content["paragraphs"] = [original_content]
                normalized["content"] = content
            elif isinstance(original_content, dict):
                recovered = [item for item in original_content.values() if isinstance(item, str) and item]
                if recovered:
                    content["paragraphs"] = recovered
                    normalized["content"] = content
        normalized["diagnostics"] = [*normalized.get("diagnostics", []), *diagnostics]
        draft = self.answer_model.model_validate(normalized)
        for column in [*draft.presentation.columns, *draft.content.facts,
                       *(item for group in draft.presentation.summary_columns.values() for item in group)]:
            if column.display_unit is not None and column.unit is None:
                draft.diagnostics.append(self.models["Diagnostic"](
                    code="display_unit_without_source_unit", path="presentation.columns", value=column.model_dump()))
                column.display_unit = None
        return draft

    def answer_guide(self) -> str:
        """Project compact field/type declarations; surrounding prose belongs in prompts."""
        lines = []
        for name in ("AnswerDraft", "AnswerContent", "Presentation", "Column", "AnswerBlock", "AnswerFact"):
            fields = []
            for key, spec in self._fields(name).items():
                if "enum" in spec:
                    kind = "|".join(self.choices(spec["enum"]))
                elif "ref" in spec:
                    kind = spec["ref"]
                elif spec.get("type") == "array":
                    item = spec["items"]
                    kind = f"{item.get('ref', item.get('type'))}[]"
                else:
                    kind = spec.get("type", "object")
                fields.append(f"{key}: {kind}")
            lines.append(f"{name}: " + "; ".join(fields))
        return "\n".join(lines)

    def normalize_result(self, original: dict) -> dict:
        """Adapt legacy results while separating execution, coverage and preview.

        A bounded preview says nothing about acquisition completeness. Legacy
        query_complete is used conservatively where independent coverage is not
        available. Compact source/row/cell observations are retained verbatim.
        """
        result = deepcopy(original)
        rows = result.get("rows", [])
        observations = result.get("observations", {})
        coverage = deepcopy(result.get("coverage") or {})
        complete = result.get("query_complete") is True
        failed = bool(result.get("error"))
        unknown_filters = coverage.get("unknown_filters", 0)
        limited = bool(result.get("input_selection_limited") or result.get("selection_limited")
                       or coverage.get("selection") == "limited")
        legacy_fields = coverage.get("fields")
        if isinstance(legacy_fields, dict):
            coverage["field_counts"] = coverage.pop("fields")
        matched_fields = coverage.pop("matched_fields", None)
        if isinstance(matched_fields, dict):
            coverage["matched_field_counts"] = matched_fields
        counts = (coverage.get("statistics") or coverage.get("matched_field_counts")
                  or coverage.get("field_counts"))
        if isinstance(counts, dict) and counts:
            # Statistics and matched-field counters cover the full retained
            # input, including rows outside the model preview. A null aggregate
            # of an empty selection is defined, rather than missing evidence.
            missing_fields = [key for key, count in counts.items()
                              if isinstance(count, dict) and count.get("unknown", 0)]
            field_status = "partial" if missing_fields else "complete"
        else:
            missing_fields = list(dict.fromkeys(key for row in rows if isinstance(row, dict)
                                               for key, value in row.items() if value is None))
            field_status = "partial" if missing_fields else "complete" if complete else "unknown"
        coverage.setdefault("objects", "complete" if complete and not limited else "partial" if rows else "unknown")
        coverage.setdefault("fields", field_status)
        coverage.setdefault("predicates", "partial" if unknown_filters else "complete" if complete else "unknown")
        coverage.setdefault("missing_fields", missing_fields)
        coverage.setdefault("scope", result.get("query_scope", result.get("path")))
        assessments = observations.get("assessments", {}) if isinstance(observations, dict) else {}
        by_evidence = assessments.get("by_evidence", {})
        from nerdush.observations.lineage import selected_evidence
        selected = selected_evidence(observations, len(rows), rows=rows)
        selected_assessments = {reference: by_evidence[reference] for reference in selected
                                if reference in by_evidence and isinstance(by_evidence[reference], dict)}
        states = {item.get('freshness', 'unknown') for item in selected_assessments.values()}
        freshness = "mixed" if len(states) > 1 else next(iter(states), "unknown")
        result.setdefault("freshness", {"status": freshness, "by_evidence": selected_assessments,
                                         "evaluated_at": assessments.get("evaluated_at")})
        total = result.get("total_rows", result.get("row_count", len(rows)))
        offset = result.get("preview_offset", result.get("offset", 0))
        preview_complete = offset == 0 and total == len(rows)
        result.setdefault("preview", {"status": "complete" if preview_complete else "partial",
                                      "returned_rows": len(rows), "total_rows": total,
                                      "offset": offset, "complete": preview_complete})
        result["coverage"] = coverage
        result.setdefault("execution_status", "failed" if failed else "complete" if complete else "partial")
        result.setdefault("availability", "source_failed" if failed and result.get("source") else
                          "unknown" if failed else "present" if rows else "unknown")
        if failed and not result.get("issues"):
            message = str(result.get("detail") or result["error"])
            result["issues"] = [{"source": result.get("source") or "runtime", "stage": "execute",
                                 "code": "execution_failed", "message": message, "error": message}]
        result["schema"] = self.document["version"]
        validated = self.query_result_model.model_validate(result).model_dump(exclude_none=True)
        # Preserve compact origin inheritance and exact per-cell lineage shape.
        if "observations" in original:
            validated["observations"] = deepcopy(original["observations"])
        return validated

    def result_model(self, original: dict) -> BaseModel:
        """Expose the typed equivalent when a consumer needs attribute access."""
        return self.query_result_model.model_validate(self.normalize_result(original))


def load_standard(path: str | Path, defaults: dict) -> InterfaceStandard:
    """Load one explicitly selected YAML standard with configured default values."""
    with Path(path).open(encoding="utf-8") as stream:
        document = yaml.safe_load(stream)
    return InterfaceStandard(document, defaults)
