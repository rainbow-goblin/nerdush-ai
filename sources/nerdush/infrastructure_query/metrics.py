"""Project declared numeric performance metrics through the existing source service."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

from nerdush.checkmk.perfdata import parse_perf_data
from nerdush.observations.adapters import compose_observations, normalize_result
from nerdush.topology2.query_common import QueryError
from nerdush.presentation.records import projected_semantics, record_view
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.components import observe_component, _identity
from nerdush.topology2.metrics import LiveSource, parse_metrics

from .metric_catalog import definitions
from .monitoring import refresh_dependencies, refresh_native_context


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
    declared = definitions()
    catalogue = default_catalogue()
    chosen = {}
    for name in names:
        matches = [(key, definition) for key, definition in declared.items()
                   if name in {key, definition.performance.metric}]
        if len(matches) != 1:
            raise QueryError("unknown_or_ambiguous_declared_metric:" + name + "; use CALL infrastructure.metricSchema()")
        key, definition = matches[0]
        chosen[getattr(definition.performance, 'output_key', definition.performance.metric)] = (key, definition)
    requested_hosts = list(dict.fromkeys(hosts or []))
    identity_issues = []
    target_resolutions = {}
    canonical = []
    for selector in requested_hosts:
        identity = await service.resolve_identity(selector)
        target_resolutions[selector] = {'status':identity.get('status','unknown'),
                                     'canonical_name':identity.get('canonical_name')}
        if identity.get('status') != 'verified':
            identity_issues.append({'source': 'identity', 'code': 'unresolved_identity', 'stage': 'resolve',
                                    'message': selector, 'resolution': identity})
        else:
            canonical.append(identity['canonical_name'])
    hosts = list(dict.fromkeys(canonical)) if hosts is not None else None
    components = any(hasattr(definition.performance, 'component') for _, definition in chosen.values())
    selected_services = sorted({name for _, definition in chosen.values() for name in definition.performance.services})
    rows, inputs, lineage, coverage, issues, trusted_inputs = [], [], [], {}, identity_issues, []
    if result_refs is not None and (not isinstance(result_refs, list) or not result_refs
                                   or any(not isinstance(ref, str) for ref in result_refs)):
        raise QueryError("metrics_result_refs_require_nonempty_reference_list")
    acquired = [(None, service.result(ref, scope=scope)) for ref in dict.fromkeys(result_refs or [])]
    refresh_fields = []
    native_adapter = service.adapters.get('checkmk')
    if (not result_refs and not components and native_adapter is not None and service.enabled('checkmk')
            and freshness != 'snapshot' and (hosts is None or hosts)):
        try:
            description = await native_adapter.describe('services')
        except (ValueError, OSError, QueryError):
            description = {}
        refresh_fields = [field for field in service.protocol['source_capabilities']['checkmk'].get(
            'refresh_fields', {}).get('services', []) if field in description]
    for host in ([] if result_refs or requested_hosts and not hosts else dict.fromkeys(hosts or [None])):
        columns = 'host_name, description, last_check, perf_data' + (', check_command, state, plugin_output' if components else '')
        if refresh_fields:
            columns += ', ' + ', '.join(refresh_fields)
        lines = ["GET services", "Columns: " + columns, "Freshness: " + freshness]
        if host is not None:
            lines.append("Host: " + host)
        if selected_services and all(definition.performance.services for _, definition in chosen.values()):
            lines.extend("Filter: description = " + json.dumps(name) for name in selected_services)
            if len(selected_services) > 1:
                lines.append("Or: " + str(len(selected_services)))
        result = await service._query_legacy("\n".join(lines), scope=scope, retain_result=False,
                                             refresh_observations=False)
        if result.get("result_ref"):
            result = service.result(result["result_ref"], scope=scope)
        acquired.append((host, result))
    dependencies = [dependency for _, result in acquired for dependency in refresh_dependencies(result)]
    native = None
    if acquired and not result_refs:
        # Retain the complete native metric inputs once for this acquisition,
        # rather than spending a result slot (plus refresh reports) per host.
        native_inputs = [normalize_result(result, service.graph.observation_policy) for _, result in acquired]
        native = {key: native_inputs[0][key] for key in ('columns', 'column_paths', 'column_semantics', 'column_units')
                  if key in native_inputs[0]}
        native.update(rows=[row for result in native_inputs for row in result['rows']], source='infrastructure',
            query_complete=all(result.get('query_complete') for result in native_inputs),
            source_attempts=list(dict.fromkeys(source for result in native_inputs
                                              for source in result.get('source_attempts', []))),
            source_scopes=[{'host': host, **{key: result[key] for key in ('coverage', 'issues', 'query_complete')
                                           if key in result}} for host, result in acquired])
        native = compose_observations(native, native_inputs,
            [[(source, position)] for source, result in enumerate(native_inputs) for position in range(len(result['rows']))])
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
            eligible = {}
            identities = {}
            for metric, (_, definition) in chosen.items():
                binding = definition.performance
                if binding.services and service_name not in binding.services:
                    continue
                if hasattr(binding, 'component'):
                    command = str(row.get('check_command') or '').split('!', 1)[0]
                    match = re.fullmatch(binding.item_pattern, str(service_name or ''))
                    if command not in binding.commands or not match:
                        continue
                    target_spec = catalogue.components[binding.component]['targets'][0]
                    identities[metric] = _identity(match['item'], target_spec, catalogue)[0] or match['item']
                eligible[metric] = definition
            if not eligible:
                continue
            observed.add(target)
            projected = {"host": target, "service": service_name, "last_check": row.get("last_check")}
            if components:
                projected['component'] = next(iter(identities.values()), None)
                projected['component_kind'] = next((v.performance.component for v in eligible.values()
                                                     if hasattr(v.performance, 'component')), None)
            try:
                parsed = parse_perf_data(row.get("perf_data") or "")
                failure = None
            except ValueError as exc:
                parsed, failure = {}, str(exc)
                issues.append({"source": result.get("source", "checkmk"), "code": "invalid_performance_data",
                               "stage": "project", "host": target, "service": service_name, "message": failure})
            component_values = {}
            if identities:
                source = LiveSource(host_name=target, description=service_name,
                    check_command=str(row.get('check_command') or ''), observation=SimpleNamespace(
                        metrics=parse_metrics(row.get('perf_data') or ''),
                        state=row.get('state'), plugin_output=row.get('plugin_output') or ''))
                for definition in eligible.values():
                    if hasattr(definition.performance, 'component'):
                        family = definition.performance.component
                        if family not in component_values:
                            component_values[family] = observe_component(catalogue, family, (source,))
            for metric in chosen:
                observation = parsed.get(chosen[metric][1].performance.metric) if metric in eligible else None
                binding = chosen[metric][1].performance
                scale = binding.source_units.get((observation.unit or "") if observation else "")
                projected[metric] = observation.value * scale if observation and observation.value is not None and scale is not None else None
                if metric in eligible and hasattr(binding, 'component'):
                    component = component_values[binding.component]
                    projected[metric] = getattr(component, binding.property)
                    selected_issues = [reason for reason in component.issues if reason.startswith(binding.property+':')]
                    for reason in selected_issues:
                        issues.append({'source': result.get('source','checkmk'), 'code':'component_metric_quality',
                            'stage':'project', 'host':target, 'service':service_name, 'metric':metric, 'message':reason})
                else:
                    selected_issues = []
                detail = {
                    "status": "present" if projected[metric] is not None else "unknown",
                    "reason": '; '.join(selected_issues) or failure or ("metric_not_reported" if observation is None else "undeclared_source_unit" if scale is None else None),
                    "unit": chosen[metric][1].unit, 'source_unit': observation.unit if observation else None,
                    "last_check": row.get("last_check"), 'service': service_name,
                    'component': identities.get(metric)}
                if metric in eligible:
                    prior = coverage.setdefault(str(target), {}).setdefault(metric, {**detail, 'observations': []})
                    prior['observations'].append(detail)
                    states = {x['status'] for x in prior['observations']}
                    prior['status'] = 'present' if states=={'present'} else 'partial' if 'present' in states else 'unknown'
            rows.append(projected)
            lineage.append([(source_index, offset)])
        if host is not None and host not in observed:
            rows.append({"host": host, "service": None, "last_check": None,
                         **({'component': None, 'component_kind': None} if components else {}),
                         **{metric: None for metric in chosen}})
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
    if native is not None:
        if freshness != 'snapshot' and getattr(service.graph.observation_policy, 'refresh_stale_live', False):
            requested_roles = {}
            for target, metric_coverage in coverage.items():
                roles = set()
                for metric, detail in metric_coverage.items():
                    if detail['status'] == 'present':
                        continue
                    binding = chosen[metric][1].performance
                    if hasattr(binding, 'component'):
                        roles.add(binding.component)
                    else:
                        roles.update(name for name, spec in catalogue.components.items()
                                     if any(rule.get('metric') == binding.metric for rule in spec['fields'].values()))
                if roles:
                    requested_roles[target] = roles
            native.update(await refresh_native_context(service, native, collection='services', scope=scope,
                                                       requested_roles=requested_roles))
        retained = service._retain(native, scope)
        dependencies.extend(refresh_dependencies(retained) or [{'result_ref': retained['result_ref']}])
    complete = bool(inputs) and all(result.get("query_complete") for result in inputs) and not issues
    metadata = {metric: {'unit': definition.unit, 'source_backed': bool(trusted_inputs) and all(trusted_inputs),
                        "measurement": {"metric": definition.performance.metric, "semantic_field": key,
                                        "window_seconds": definition.performance.window_seconds, "unit": definition.unit,
                                        "source_backed": bool(trusted_inputs) and all(trusted_inputs)}}
                for metric, (key, definition) in chosen.items()}
    output = {"rows": rows, "columns": ["host", "service", "last_check",
                                        *(['component_kind', 'component'] if components else []), *chosen],
              "column_semantics": metadata, "metric_coverage": coverage, 'target_resolutions': target_resolutions, "source": "infrastructure",
              "source_backed": bool(inputs) and all(result.get("source_backed", bool(result.get("source_attempts"))) for result in inputs),
              "query_complete": complete, "execution_status": "complete" if complete else "partial",
              "coverage": {"objects": "complete" if complete else "partial",
                           "fields": "complete" if all(row[metric] is not None for row in rows for metric in chosen) else "partial",
                           "predicates": "complete"},
              "issues": issues, 'source_dependencies': dependencies,
              "source_attempts": list(dict.fromkeys(source for result in inputs for source in result.get("source_attempts", [])))}
    if result_refs:
        output["selection_reuse"] = {"kind": "session"}
    return compose_observations(output, inputs, lineage)
