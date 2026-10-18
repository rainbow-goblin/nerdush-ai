"""Derive coverage diagnostics from final values rather than source fragments."""
from __future__ import annotations

from .merge import read_path
from .records import to_mapping
from .class_factory import default_declaration, factory_for


def field_issue_resolved(issue, value, declaration):
    """Resolve a schema-labelled gap on the same record; source issues stay intact."""
    label, separator, _ = issue.partition(":")
    kind, dot, location = label.partition(".")
    if not separator or not dot or kind not in declaration.kinds:
        return False
    key, _, field = location.rpartition(".")
    field = field or location
    if field not in declaration.kinds[kind]["fields"]:
        return False
    matches = []

    def visit(node, item_key=None):
        if isinstance(node, dict):
            if (key and (node.get("name") == key or item_key == key)) or (not key and field in node):
                matches.append(node)
            for name, child in node.items():
                if name != "issues":
                    visit(child, name)
        elif isinstance(node, (list, tuple)):
            for child in node:
                visit(child)

    visit(value)
    return bool(matches) and all(field in row and row[field] is not None
        and not declaration.check_field(kind, field, row[field]) for row in matches)


def unresolved_issues(issues, value, declaration):
    """Keep transport/coverage diagnoses and fields still missing after merging."""
    return [issue for message in issues for issue in message.split("; ")
            if issue and not field_issue_resolved(issue, value, declaration)]


def reconcile_record_issues(value, declaration):
    """Remove repaired field gaps from final records, retaining source evidence."""
    if isinstance(value, dict):
        if isinstance(value.get("issues"), list):
            value["issues"] = unresolved_issues(value["issues"], value, declaration)
        for key, child in value.items():
            if key != "issues":
                reconcile_record_issues(child, declaration)
    elif isinstance(value, list):
        for child in value:
            reconcile_record_issues(child, declaration)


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
