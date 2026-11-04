"""Focused Live problem query migrated from topology2.problems.

Keep the existing filtered socket queries while preserving original exceptions
for the model and the human answer. The old module remains for compiled routes.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from nerdush.agent.progress import progress_operation
from nerdush.observations.adapters import assess_groups, compose_observations, normalize_result, resolve_origin
from nerdush.observations.lineage import inherited_evidence, row_evidence
from .results import cell_freshness

REFRESH_METADATA = ('refresh_summary', 'refresh_attempts', 'refresh_previous_result_ref', 'refresh_evidence_result_ref',
                    'refresh_current_evidence_result_ref', 'refresh_history_result_ref', 'refresh_context_only')


def refresh_dependencies(result):
    """Propagate acquisition references through existing retained-source lineage."""
    return [{**{key: item[key] for key in ('source', 'result_ref', *REFRESH_METADATA) if key in item}}
            for item in [result, *(result.get('source_dependencies') or [])]
            if isinstance(item, dict) and any(key in item for key in REFRESH_METADATA)]


def problem_row(item, kind, observed):
    """Translate declared source state enums while preserving measurement time."""
    states = ({0: 'OK', 1: 'WARN', 2: 'CRIT', 3: 'UNKNOWN'} if kind == 'services'
              else {0: 'UP', 1: 'DOWN', 2: 'UNREACHABLE'})
    changed = item.get('last_state_change')
    seconds = (max(0, int(observed.timestamp() - changed))
               if isinstance(changed, (int, float)) and changed > 0 else None)
    return {'host': item.get('host_name', item.get('name')),
            'host_name': item.get('host_name', item.get('name')),
            'service': item.get('description') if kind == 'services' else 'Host',
            'state': states.get(item.get('state'), str(item.get('state'))),
            'age_seconds': seconds, 'output': item.get('plugin_output', ''),
            'last_state_change': changed, 'last_check': item.get('last_check'), 'kind': kind,
            **({'check_command': item['check_command']} if 'check_command' in item else {})}


async def direct_refresh_plans(service, original, pending, *, collection=None, requested_roles=None):
    """Route source check IDs through existing component and collector declarations.

    These are source-protocol capabilities, not classifications of user questions
    or interpretations of check output. Related source data cannot replace a
    Checkmk state, acknowledgement, or measurement timestamp.
    """
    catalogue = getattr(getattr(service.repository, 'reader', None), 'catalogue', None)
    components = getattr(catalogue, 'components', {})
    providers = [(source, adapter.refresh_plans) for source in service.priority
                 if (adapter := service.adapters.get(source)) is not None and hasattr(adapter, 'refresh_plans')]
    if not providers:
        return []
    selectors = list(dict.fromkeys([*(requested_roles or {}), *[
        original['rows'][index].get('host_name', original['rows'][index].get('name')) for index in pending]]))
    names = {}
    for selector in selectors:
        identity = await service.resolve_identity(selector)
        names[selector] = identity['canonical_name'] if identity.get('status') == 'verified' else selector
    roles_by_host = {}
    for host in requested_roles or {}:
        roles_by_host[names[host]] = {}
    requested = {}
    for host, roles in (requested_roles or {}).items():
        requested.setdefault(names[host], set()).update(roles)
    for index in pending:
        row = original['rows'][index]
        roles = {collection or row['kind']}
        command = str(row.get('check_command') or '').split('!', 1)[0]
        roles.update(name for name, spec in components.items() if command in spec['commands'])
        roles.update(name for name, spec in getattr(catalogue, 'collection', {}).items()
                     if command in spec.get('check_commands', []))
        roles_by_host.setdefault(names[row.get('host_name', row.get('name'))], {})[index] = roles
    plans = {}
    for source, discover in providers:
        for host, row_roles in roles_by_host.items():
            roles = set().union(*row_roles.values(), requested.get(host, set()))
            for plan in discover(roles):
                key = (host, source, plan['collection'])
                entry = plans.setdefault(key, {**plan, 'host': host, 'for_rows': []})
                entry['for_rows'] = list(dict.fromkeys([*entry['for_rows'], *[
                    index for index, matched in row_roles.items() if matched.intersection(plan['roles'])]]))
    return list(plans.values())


async def read_refresh_plan(service, plan, *, scope):
    """Run the existing source engine; disabled/uninstalled methods stay explicit."""
    reason = ('source_disabled' if not service.enabled(plan['source']) else
              'collector_backend_unavailable' if not plan['available'] else None)
    if reason:
        return normalize_result({'rows': [], 'source': plan['source'], 'query_complete': False,
            'execution_status': 'failed', 'source_attempts': [],
            'issues': [{'source': plan['source'], 'stage': 'plan', 'code': reason,
                        'message': reason, 'collection': plan['collection'], 'host': plan['host']}]},
            service.graph.observation_policy)
    query = '\n'.join([f"GET {plan['collection']}", 'Columns: ' + ' '.join(plan['columns']),
                       'Freshness: live', 'Host: ' + plan['host']])
    return await service._query_legacy(query, scope=scope, retain_result=False,
        source_names=(plan['source'],), refresh_observations=False)


async def collect_direct_context(service, original, pending, *, scope, collection=None, requested_roles=None):
    """Finish all declared methods and retain source data without semantic verdicts."""
    plans = await direct_refresh_plans(service, original, pending, collection=collection, requested_roles=requested_roles)
    outcomes = await asyncio.gather(*(read_refresh_plan(service, plan, scope=scope) for plan in plans),
                                    return_exceptions=True)
    inputs, attempts, fresh, covered = [], [], {}, set()
    for plan, outcome in zip(plans, outcomes, strict=True):
        if isinstance(outcome, Exception):
            outcome = {'rows': [], 'source': plan['source'], 'query_complete': False,
                       'issues': [{'source': plan['source'], 'code': 'source_failed', 'stage': 'refresh',
                                   'error': str(outcome), 'message': str(outcome)}]}
        outcome = normalize_result(outcome, service.graph.observation_policy)
        positions = [position for position, row in enumerate(outcome['rows'])
                     if all(row.get(column) is not None and cell_freshness(outcome, position, column) == 'fresh'
                            for column in plan['values'])]
        codes = {entry.get('code') for entry in outcome.get('issues', [])}
        states = {cell_freshness(outcome, position, column) for position, row in enumerate(outcome['rows'])
                  for column in plan['values'] if row.get(column) is not None}
        status = ('fresh_context' if positions else next((code for code in (
            'source_disabled', 'collector_backend_unavailable', 'not_applicable', 'source_failed') if code in codes),
            'stale' if 'stale' in states else 'unknown_time' if states else 'missing_values'))
        contract = outcome['observations']
        observed = sorted({value for position, row in enumerate(outcome['rows']) for column in plan['values']
            for reference in inherited_evidence(contract, position, column)
            if (value := resolve_origin(contract['groups'], reference).source_observed_at) is not None})
        source = len(inputs)
        inputs.append(outcome)
        attempts.append({**plan, 'role': 'direct_source_context',
                         'source_attempts': outcome.get('source_attempts', []), 'fresh_rows': positions,
                         'outcome': status, 'observation_times': observed,
                         'issues': outcome.get('issues', []), 'query_complete': outcome.get('query_complete')})
        if positions:
            fresh[source] = positions
            covered.update(plan['for_rows'])
    return inputs, attempts, fresh, covered


def acquisition_summary(pending, covered, updated=()):
    """Describe technical acquisition outcomes, not semantic answer completeness."""
    return {'methods_exhausted': True, 'checkmk_updated_rows': sorted(updated),
            'stale_checkmk_rows': sorted(pending), 'direct_context_rows': sorted(covered),
            'without_current_context_rows': sorted(set(pending) - covered)}


def retain_refresh_evidence(service, inputs, attempts, *, scope, selected=None, metadata=None):
    """Keep complete refresh reads in one ledger entry, independent of host count."""
    rows, lineage, summaries = [], [], []
    for source, (result, attempt) in enumerate(zip(inputs, attempts, strict=True)):
        if selected is not None and source not in selected:
            continue
        positions = range(len(result['rows'])) if selected is None else selected.get(source, [])
        attempt.update(start_row=len(rows), row_count=len(positions))
        summaries.append({**attempt, **{key: result[key] for key in (
            'query_complete', 'execution_status', 'coverage', 'issues', 'source_dependencies', 'source_windows'
        ) if key in result and selected is None}})
        for position in positions:
            row = result['rows'][position]
            rows.append({'host': attempt['host'] or row.get('host_name', row.get('name')),
                         'collection': attempt['collection'], 'record': row,
                         **({'check_rows': attempt['for_rows']} if 'for_rows' in attempt else {})})
            lineage.append([(source, position)])
    report = compose_observations({'rows': rows, 'source': 'infrastructure',
        'query_complete': all(result.get('query_complete') for source, result in enumerate(inputs)
                              if selected is None or source in selected),
        'refresh_attempts': summaries}, inputs, lineage)
    for index, members in enumerate(lineage):
        source, position = members[0]
        contract = inputs[source]['observations']
        override = report['observations']['row_overrides'][str(index)]
        override['evidence_ids'] = row_evidence(contract, position, inputs[source]['rows'][position])
        cells = {'record.' + key: {'evidence_ids': inherited_evidence(contract, position, key)}
                 for key in inputs[source]['rows'][position]}
        cells.update({'record.' + key: dict(cell) for key, cell in
                      contract['row_overrides'].get(str(position), {}).get('cells', {}).items()})
        override['cells'] = cells
        if selected is not None:
            # Earlier failures remain in the full attempt report. This view
            # contains only the directly acquired, actually fresh source data.
            override['evidence_ids'] = list(dict.fromkeys(reference
                for column in attempts[source]['values']
                for reference in inherited_evidence(contract, position, column)))
    if selected is not None:
        contract = report['observations']
        references = {ref for override in contract['row_overrides'].values() for ref in override['evidence_ids']}
        for override in contract['row_overrides'].values():
            override['cells'] = {key: cell for key, cell in override['cells'].items()
                                if any(key == 'record.' + column or key.startswith('record.' + column + '.')
                                       for attempt in attempts for column in attempt.get('values', []))}
        pending = list(references)
        while pending:
            parent = contract['groups'].get(pending.pop(), {}).get('parent_evidence_id')
            if parent and parent not in references:
                references.add(parent)
                pending.append(parent)
        contract['groups'] = {key: value for key, value in contract['groups'].items() if key in references}
        contract['default_evidence_ids'] = list(dict.fromkeys(
            ref for override in contract['row_overrides'].values() for ref in override['evidence_ids']))
        contract['assessments'] = assess_groups(contract['groups'])
        report['refresh_context_only'] = True
    report.update(metadata or {})
    return service.graph.retain_report(report, scope=scope)['result_ref']


async def refresh_native_context(service, result, *, collection, scope, requested_roles=None):
    """Use the same acquisition chain for selected native collections/metrics."""
    original = normalize_result(result, service.graph.observation_policy)
    observed = service.protocol['source_capabilities']['checkmk']['observation_fields'][collection]
    pending = [index for index in range(len(original['rows']))
               if cell_freshness(original, index, observed) != 'fresh']
    if not pending and not requested_roles:
        return {}
    acquired, attempts, fresh, covered = await collect_direct_context(service, original, pending,
        scope=scope, collection=collection, requested_roles=requested_roles)
    previous = service.graph.retain_report(original, scope=scope)['result_ref']
    native = {'host': None, 'collection': collection, 'role': 'checkmk_observation',
              'for_rows': pending, 'source_attempts': original.get('source_attempts', []),
              'issues': original.get('issues', [])}
    inputs, methods = [original, *acquired], [native, *attempts]
    metadata = {'refresh_previous_result_ref': previous,
                'refresh_summary': acquisition_summary(pending, covered)}
    if requested_roles:
        current_hosts = {attempts[source]['host'] for source in fresh}
        metadata['refresh_summary'].update(requested_context_hosts=sorted(requested_roles),
            current_context_hosts=sorted(current_hosts),
            without_current_context_hosts=sorted(set(requested_roles) - current_hosts))
    history = retain_refresh_evidence(service, inputs, methods, scope=scope, metadata=metadata)
    metadata['refresh_evidence_result_ref'] = history
    for attempt in methods:
        attempt['result_ref'] = history
    metadata['refresh_attempts'] = methods
    if fresh:
        metadata['refresh_current_evidence_result_ref'] = retain_refresh_evidence(service, inputs,
            [{**attempt} for attempt in methods], scope=scope,
            selected={source + 1: positions for source, positions in fresh.items()},
            metadata={'refresh_previous_result_ref': previous, 'refresh_history_result_ref': history,
                      'refresh_attempts': methods})
    return metadata


async def refresh_problems(service, result, *, scope):
    """Refresh stale selected measurements through the existing source engine.

    The same declared host/service facts are requested with live cache policy.
    Only an actually fresh, identity-matching observation can replace a row.
    No Checkmk scheduling command or infrastructure mutation is performed.
    """
    original = normalize_result(result, service.graph.observation_policy)
    targets = {}
    for index, row in enumerate(original['rows']):
        if cell_freshness(original, index, 'last_check') != 'fresh':
            targets.setdefault((row['kind'], row['host_name']), []).append(index)
    if not targets:
        return result
    inputs, replacements, attempts, pending = [original], {}, [], []
    issues = list(result.get('issues', []))
    sources = ['checkmk']
    filters = result.get('filters', {})
    for (kind, host), indices in targets.items():
        fields = (['host_name', 'description'] if kind == 'services' else ['name'])
        fields += ['state', 'plugin_output', 'last_state_change', 'last_check']
        required = ['state', 'last_check']
        if filters.get('actionable') or filters.get('severity') == 'critical':
            fields += ['state_type']
            required += ['state_type']
        if filters.get('actionable'):
            fields += ['acknowledged', 'scheduled_downtime_depth']
            required += ['acknowledged', 'scheduled_downtime_depth']
        lines = [f'GET {kind}', 'Columns: ' + ' '.join(fields), 'Freshness: live', f'Host: {host}']
        if kind == 'services':
            checks = list(dict.fromkeys(original['rows'][index]['service'] for index in indices))
            lines += ['Filter: description = ' + json.dumps(check) for check in checks]
            if len(checks) > 1:
                lines += ['Or: ' + str(len(checks))]
        refreshed = await service._query_legacy('\n'.join(lines), scope=scope, retain_result=False,
                                                refresh_observations=False)
        attempts.append({'host': host, 'collection': kind,
                         'role': 'checkmk_observation', 'for_rows': list(indices),
                         'source_attempts': refreshed.get('source_attempts', []), 'issues': refreshed.get('issues', [])})
        sources.extend(refreshed.get('source_attempts', []))
        if refreshed.get('result_ref'):
            refreshed = service.result(refreshed['result_ref'], scope=scope)
        refreshed = normalize_result(refreshed, service.graph.observation_policy)
        source_index = len(inputs)
        inputs.append(refreshed)
        for index in indices:
            old = original['rows'][index]
            coverage_scope = refreshed.get('coverage', {}).get('scope', {})
            names = {host, *(coverage_scope.get('hosts', []) if isinstance(coverage_scope, dict) else [])}
            matches = [(position, row) for position, row in enumerate(refreshed.get('rows', []))
                       if row.get('host_name', row.get('name')) in names
                       and (kind == 'hosts' or row.get('description') == old['service'])]
            if (len(matches) == 1 and all(matches[0][1].get(field) is not None
                    and cell_freshness(refreshed, matches[0][0], field) == 'fresh' for field in required)):
                position, row = matches[0]
                present = row.get('state') != 0
                if filters.get('severity') == 'warning':
                    present = kind == 'services' and row.get('state') == 1
                elif filters.get('severity') == 'critical':
                    present = row.get('state') == 2 if kind == 'services' else row.get('state') != 0
                if filters.get('actionable') or filters.get('severity') == 'critical':
                    present = present and row.get('state_type') == 1
                if filters.get('actionable'):
                    present = present and row.get('acknowledged') == 0 and row.get('scheduled_downtime_depth') == 0
                replacements[index] = (problem_row(row, kind, datetime.now(UTC)), source_index, position, present)
            else:
                pending.append(index)
    direct_inputs, direct_attempts, fresh, covered = await collect_direct_context(service, original, pending, scope=scope)
    fresh_direct = {source + len(inputs) - 1: positions for source, positions in fresh.items()}
    inputs.extend(direct_inputs)
    attempts.extend(direct_attempts)
    sources.extend(source for attempt in direct_attempts for source in attempt['source_attempts'])
    # A user-facing acquisition failure is decided after all declared methods,
    # rather than after the initial native Checkmk re-read.
    for index in pending:
        if index not in covered:
            old = original['rows'][index]
            issues.append({'source': 'monitoring', 'stage': 'refresh',
                'code': 'fresh_measurement_unavailable', 'host': old['host_name'], 'service': old['service'],
                'message': 'The declared acquisition plan obtained no fresh observation or direct source context.',
                'refresh_row': index, 'methods_exhausted': True})
    rows, lineage = [], []
    for index, old in enumerate(original['rows']):
        row, source_index, position, present = replacements.get(index, (old, 0, index, True))
        # A refreshed OK/UP observation is a confirmed recovery, retained in its
        # source result; it no longer belongs in the selected problem population.
        if source_index and not present:
            continue
        rows.append(row)
        lineage.append([(source_index, position)])
    counts = {kind: (sum(row['kind'] == kind for row in rows)
                     if result.get('counts', {}).get(kind) is not None else None)
              for kind in ('services', 'hosts')}
    updated = {**result, 'rows': rows, 'counts': counts, 'issues': issues,
               'source_attempts': list(dict.fromkeys(sources)), 'refresh_attempts': attempts}
    if replacements or direct_attempts:
        updated['refresh_previous_result_ref'] = service.graph.retain_report(original, scope=scope)['result_ref']
    previous = {'refresh_previous_result_ref': updated['refresh_previous_result_ref']} if 'refresh_previous_result_ref' in updated else {}
    reference = retain_refresh_evidence(service, inputs[1:], attempts, scope=scope, metadata=previous)
    updated['refresh_evidence_result_ref'] = reference
    if fresh_direct:
        updated['refresh_current_evidence_result_ref'] = retain_refresh_evidence(service, inputs[1:],
            [{**attempt} for attempt in attempts], scope=scope, selected=fresh_direct,
            metadata={**previous, 'refresh_history_result_ref': reference, 'refresh_attempts': attempts})
    updated['refresh_summary'] = acquisition_summary(pending, covered, replacements)
    for attempt in attempts:
        attempt['result_ref'] = reference
    for entry in issues:
        if entry.get('code') == 'fresh_measurement_unavailable' and 'refresh_row' in entry:
            entry['refresh_result_ref'] = reference
    composed = compose_observations(updated, inputs, lineage)
    if replacements and not rows:
        # An empty problem selection is justified by the new recovery checks,
        # not by an old parent read without a measurement timestamp.
        proof = list(dict.fromkeys(reference for _, source, position, _ in replacements.values()
                     for reference in inherited_evidence(inputs[source]['observations'], position, 'last_check')))
        composed['observations']['default_evidence_ids'] = proof
        composed['observations']['selection']['evidence_ids'] = proof
    return composed


async def read_problems(repository, *, severity, actionable, host):
    arguments, suffix = {}, ""
    if host:
        identity = await repository.resolve_host_identity(host)
        if identity.get("status") != "verified":
            return {"error": f"Host reference is unknown or ambiguous: {host}",
                    "source": "identity", "rows": [], "query_complete": False}
        arguments, suffix = {"name": identity["locators"]["checkmk_host"]}, "_host"
    prefix = ("actionable" if actionable else "critical") if severity == "critical" else (
        "actionable_problems" if actionable else "problems")
    names = [f"{prefix}_{kind}{suffix}" for kind in ("services", "hosts")]
    with progress_operation("collecting_evidence", source="livestatus", operation="monitoring_problems"):
        outcomes = await asyncio.gather(
            *(repository.reader.run(name, fresh=True, **arguments) for name in names),
            return_exceptions=True,
        )
    rows, issues, counts = [], [], {}
    observed = datetime.now(UTC)
    for kind, outcome in zip(("services", "hosts"), outcomes, strict=True):
        if isinstance(outcome, Exception):
            issues.append({"source": f"livestatus:{kind}", "stage": "fetch",
                           "code": "source_failed", "error": str(outcome),
                           "error_type": type(outcome).__name__})
            counts[kind] = None
            continue
        counts[kind] = len(outcome)
        if severity == "warning":
            outcome = [item for item in outcome if kind == "services" and item.get("state") == 1]
            counts[kind] = len(outcome)
        for item in outcome:
            rows.append(problem_row(item, kind, observed))
    order = {"DOWN": 0, "UNREACHABLE": 0, "CRIT": 0, "UNKNOWN": 1, "WARN": 2}
    rows.sort(key=lambda row: (order.get(row["state"], 3), str(row["host"]), str(row["service"])))
    return {
        "rows": rows, "source": "livestatus", "query_complete": not issues,
        "observed_at": observed.isoformat(), "counts": counts, "issues": issues,
        "filters": {"severity": severity, "actionable": actionable},
        "display_columns": ["host", "service", "state", "age_seconds", "output"],
        "summaries": {},
    }
