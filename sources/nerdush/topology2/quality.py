"""Derive coverage diagnostics from final values rather than source fragments."""
from __future__ import annotations

from .merge import read_path
from .records import to_mapping
from .class_factory import default_declaration, factory_for


def missing_fields(path, value, declaration):
    """Use the same complete_fields declaration for acquisition and final quality."""
    target = factory_for(declaration).branch_types.get(path)
    if target is None or path in factory_for(declaration).keyed_branches or not isinstance(value, dict):
        return ()
    return tuple(name for name in declaration.kinds[target.__name__].get("complete_fields", [])
                 if value.get(name) in (None, ""))


def resolved_coverage_reason(path, reason, original_missing, final_missing, declaration=None):
    """Replace the known coverage message without suppressing real source errors."""
    target = factory_for(declaration or default_declaration()).branch_types.get(path)
    if not target or not original_missing:
        return reason
    original = f"{target.__name__}: fields absent: {', '.join(original_missing)}"
    messages = [message for message in reason.split("; ") if message != original]
    if final_missing:
        messages.append(f"{target.__name__}: fields absent: {', '.join(final_missing)}")
    return "; ".join(dict.fromkeys(messages))


def finalize_diagnostics(snapshot, declaration):
    """Recompute coverage after reconciliation, LLDP and component projection.

    Acquisition failures, partial walks, rejected source rows and conflicts stay
    visible even when another source fills the final hardware record.
    """
    for run in snapshot.runs.values():
        if not run.path or run.state == "not_applicable":
            continue
        value = to_mapping(read_path(snapshot, run.asset, run.path), declaration)
        missing = missing_fields(run.path, value, declaration)
        run.reason = resolved_coverage_reason(run.path, run.reason, run.missing_fields, missing, declaration)
        run.missing_fields = missing
        if run.state in {"ok", "partial"}:
            run.state = "partial" if run.reason or run.rejected or missing else "ok"
