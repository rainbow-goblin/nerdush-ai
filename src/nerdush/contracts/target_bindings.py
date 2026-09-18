"""Pure interpretation of registered identity fields shared by plan and DSL."""

from .understanding import SlotSemantics


def target_value(prop, target):
    """Encode a verified UD identity in its declared action argument form."""
    binding = prop.get("x-nerdush-bind", {}).get("source")
    if binding == "target_id":
        return target.target_id
    if binding == "selector":
        if target.selector is None:
            raise ValueError("target_has_no_declared_selector")
        return target.selector.unpack()
    return target.canonical_name


def bound_targets(prop, value, targets):
    """Return authorized matches, or None when the field is not an identity."""
    binding = prop.get("x-nerdush-bind", {}).get("source")
    slot = prop.get("x-nerdush-slot")
    semantics = None if slot is None else SlotSemantics.model_validate(slot, strict=True)
    identity_binding = binding in {"target_id", "canonical_name", "selector"}
    identity_slot = semantics is not None and semantics.kind != "text"
    if not identity_binding and not identity_slot or value is None:
        return None
    candidates = targets
    if identity_slot:
        kind = "collection" if semantics.kind == "asset_selector" else "entity"
        candidates = tuple(t for t in candidates if t.kind == kind and
            (semantics.entity_type is None or t.entity_type == semantics.entity_type))
    if binding == "target_id":
        return tuple(t for t in candidates if t.target_id == value)
    if binding == "selector":
        return tuple(t for t in candidates if t.selector is not None and t.selector.unpack() == value)
    return tuple(t for t in candidates if t.canonical_name == value)
