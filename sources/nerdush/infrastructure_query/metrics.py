"""Project declared numeric performance metrics through the existing source service."""
from __future__ import annotations

import json

from nerdush.checkmk.perfdata import parse_perf_data
from nerdush.observations.adapters import compose_observations
from nerdush.topology2.query_common import QueryError
from nerdush.presentation.records import projected_semantics, record_view

from nerdush.semantic_catalog import metric_definitions


async def read_metrics(service, names, *, hosts, freshness, scope, result_refs=None):
    """Read exact metrics for every target, retaining gaps, dimensions and check times.

    Service bindings are catalogue data; the implementation has no metric,
    hostname or question-specific branches. Text output is never parsed as a
    measurement. Duplicate observations remain separate rather than choosing
    an arbitrary winner or mixing differently timed checks into one row.
    """
    if not isinstance(names, list) or not names or any(not isinstance(name, str) for name in names):
        raise QueryError("metrics_require_nonempty_declared_metric_list")
    if hosts is not None and (not isinstance(hosts, list) or not hosts or any(not isinstance(host, str)
            or any(ord(char) < 32 for char in host) for host in hosts)):
        raise QueryError("metrics_hosts_require_nonempty_target_list")
    declared = metric_definitions()
    chosen = {}
    for name in names:
        matches = [(key, definition) for key, definition in declared.items()
                   if name in {key, definition.performance.metric}]
        if len(matches) != 1:
            raise QueryError("unknown_or_ambiguous_declared_metric:" + name + "; use CALL infrastructure.metricSchema()")
        key, definition = matches[0]
        chosen[definition.performance.metric] = (key, definition)
    selected_services = sorted({name for _, definition in chosen.values() for name in definition.performance.services})
    rows, inputs, lineage, coverage, issues, trusted_inputs = [], [], [], {}, [], []
    if result_refs is not None and (not isinstance(result_refs, list) or not result_refs
                                   or any(not isinstance(ref, str) for ref in result_refs)):
        raise QueryError("metrics_result_refs_require_nonempty_reference_list")
    acquired = [(None, service.result(ref, scope=scope)) for ref in dict.fromkeys(result_refs or [])]
    for host in ([] if result_refs else dict.fromkeys(hosts or [None])):
        lines = ["GET services", "Columns: host_name, description, last_check, perf_data", "Freshness: " + freshness]
        if host is not None:
            lines.append("Host: " + host)
        if selected_services and all(definition.performance.services for _, definition in chosen.values()):
            lines.extend("Filter: description = " + json.dumps(name) for name in selected_services)
            if len(selected_services) > 1:
                lines.append("Or: " + str(len(selected_services)))
        result = await service._query_legacy("\n".join(lines), scope=scope)
        if result.get("result_ref"):
            result = service.result(result["result_ref"], scope=scope)
        acquired.append((host, result))
    for host, result in acquired:
        source_index = len(inputs)
        inputs.append(result)
        performance = projected_semantics(result).get("perf_data", {})
        trusted = bool(result.get("source_backed", result.get("source_attempts")))
        trusted_inputs.append(bool(performance.get("source_backed", trusted and
            (result.get("query_language") != "cypher" or performance.get("field") == "perf_data"))))
        issues.extend(result.get("issues", []))
        observed = set()
        for offset, row in enumerate(record_view(result.get("rows", []), result.get("column_semantics", {}))[0]):
            target, service_name = row.get("host_name", row.get("host")), row.get("description", row.get("service"))
            if host is not None and target != host:
                continue
            if hosts is not None and target not in hosts:
                continue
            if "perf_data" not in row:
                continue
            eligible = {metric: definition for metric, (_, definition) in chosen.items()
                        if not definition.performance.services or service_name in definition.performance.services}
            if not eligible:
                continue
            observed.add(target)
            projected = {"host": target, "service": service_name, "last_check": row.get("last_check")}
            try:
                parsed = parse_perf_data(row.get("perf_data") or "")
                failure = None
            except ValueError as exc:
                parsed, failure = {}, str(exc)
                issues.append({"source": result.get("source", "checkmk"), "code": "invalid_performance_data",
                               "stage": "project", "host": target, "service": service_name, "message": failure})
            for metric in chosen:
                observation = parsed.get(metric) if metric in eligible else None
                binding = chosen[metric][1].performance
                scale = binding.source_units.get((observation.unit or "") if observation else "")
                projected[metric] = observation.value * scale if observation and observation.value is not None and scale is not None else None
                coverage.setdefault(str(target), {})[metric] = {
                    "status": "present" if projected[metric] is not None else "unknown",
                    "reason": failure or ("metric_not_reported" if observation is None else "undeclared_source_unit" if scale is None else None),
                    "unit": observation.unit if observation else None,
                    "last_check": row.get("last_check")}
            rows.append(projected)
            lineage.append([(source_index, offset)])
        if host is not None and host not in observed:
            rows.append({"host": host, "service": None, "last_check": None, **{metric: None for metric in chosen}})
            lineage.append([])
            coverage[host] = {metric: {"status": "unknown", "reason": "source_failed" if result.get("execution_status") == "failed"
                           else "service_not_reported" if result.get("query_complete") else "incomplete_source",
                           "unit": None, "last_check": None} for metric in chosen}
    if result_refs and hosts:
        # Unqueried targets are not metric gaps: saved inputs must actually
        # contain the requested hosts. Report the technical scope gap to the model.
        unavailable = set(hosts) - {row["host"] for row in rows}
        if unavailable:
            issues.append({"source": "retained", "code": "metric_inputs_missing_targets", "stage": "project",
                           "message": ", ".join(sorted(unavailable))})
    complete = all(result.get("query_complete") for result in inputs) and not issues
    metadata = {metric: {"measurement": {"metric": metric, "semantic_field": key,
                                        "window_seconds": definition.performance.window_seconds, "unit": definition.unit,
                                        "source_backed": all(trusted_inputs)}}
                for metric, (key, definition) in chosen.items()}
    output = {"rows": rows, "columns": ["host", "service", "last_check", *chosen],
              "column_semantics": metadata, "metric_coverage": coverage, "source": "infrastructure",
              "source_backed": all(result.get("source_backed", bool(result.get("source_attempts"))) for result in inputs),
              "query_complete": complete, "execution_status": "complete" if complete else "partial",
              "coverage": {"objects": "complete" if complete else "partial",
                           "fields": "complete" if all(row[metric] is not None for row in rows for metric in chosen) else "partial",
                           "predicates": "complete"},
              "issues": issues, "source_attempts": list(dict.fromkeys(source for result in inputs for source in result.get("source_attempts", [])))}
    if result_refs:
        output["selection_reuse"] = {"kind": "session"}
    return compose_observations(output, inputs, lineage)
