"""Explicit typed DSL bindings; no eval, templates, NLP or field-name guesses."""

from nerdush.contracts.base import JsonObject, strict_json
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.target_bindings import bound_targets


def select_path(value, path):
    for part in path:
        if type(part) is int:
            if not isinstance(value, list) or part >= len(value):
                raise EngineViolation("action_array_path_missing")
        elif not isinstance(value, dict) or part not in value:
            raise EngineViolation("action_object_path_missing")
        value = value[part]
    return value


def arguments(step, slots, values, schema_ref, catalog):
    supplied = {}
    for binding in step.arguments:
        if binding.source == "literal":
            value = strict_json(binding.literal_json)
        elif binding.source == "slot":
            value = select_path(slots, (binding.slot, *binding.path))
        else:
            if binding.step_id not in values:
                raise EngineViolation("action_dependency_has_no_value")
            value = select_path(values[binding.step_id].unpack(), binding.path)
        supplied[binding.argument] = value
    payload = JsonObject.from_value(schema_ref, supplied)
    normalized = catalog.validate_payload(payload)
    return JsonObject.from_value(schema_ref, normalized.model_dump(mode="json"))


def scoped_targets(catalog, payload, targets):
    """Resolve only registered identity annotations inside already authorized scope."""
    properties = catalog.lookup("schemas", payload.schema_ref).document.unpack().get("properties", {})
    values, selected = payload.unpack(), set()
    for field, spec in properties.items():
        if field not in values:
            continue
        matches = bound_targets(spec, values[field], targets)
        if matches is None:
            continue
        if len(matches) != 1:
            raise EngineViolation("action_argument_target_not_authorized")
        selected.add(matches[0].target_id)
    return tuple(t for t in targets if not selected or t.target_id in selected)
