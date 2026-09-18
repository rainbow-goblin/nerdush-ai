"""Typed acquisition arguments from explicit schema metadata, never name guesses."""

from nerdush.contracts.base import JsonObject
from nerdush.contracts.planning import ArgumentBinding


def acquisition_arguments(metadata, validate, schema_ref, turn, intent, target=None, window=None):
    schema = metadata.schema(schema_ref)
    values, sources = {}, set()
    for name, prop in schema.get("properties", {}).items():
        annotation = prop.get("x-nerdush-bind")
        if annotation is None:
            continue  # The concrete schema supplies defaults; required fields fail validation.
        binding = ArgumentBinding.model_validate(annotation, strict=True)
        sources.add(binding.source)
        choices = {
            "target_id": target.target_id if target else None,
            "canonical_name": target.canonical_name if target else None,
            "entity_type": target.entity_type if target else None,
            "selector": target.selector.unpack() if target and target.selector else None,
            "window": window.model_dump(mode="json") if window else None,
            "window_start": window.model_dump(mode="json")["start"] if window else None,
            "window_end": window.model_dump(mode="json")["end"] if window else None,
            "language": intent.output.language,
            "objective": intent.objective,
            "scope": turn.scope.model_dump(mode="json"),
        }
        value = choices[binding.source]
        if value is not None or not binding.omit_if_missing:
            values[name] = value
    if target is not None and not sources & {"target_id", "canonical_name", "selector"}:
        raise ValueError("collector lacks an explicit target binding")
    if target is not None and target.kind == "collection" and not sources & {"target_id", "selector"}:
        raise ValueError("collection scope requires a canonical collection ID or typed selector")
    if window is not None and "window" not in sources and not {"window_start", "window_end"} <= sources:
        raise ValueError("collector cannot represent the requested time window")
    payload = JsonObject.from_value(schema_ref, values)
    validated = validate(payload)
    return JsonObject.from_value(schema_ref, validated.model_dump(mode="json"))
