"""Focused Live problem query migrated from topology2.problems.

Keep the existing filtered socket queries while preserving original exceptions
for the model and the human answer. The old module remains for compiled routes.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from nerdush.agent.progress import progress_operation
from nerdush.observations.adapters import compose_observations, normalize_result
from nerdush.observations.lineage import inherited_evidence, row_evidence
from .results import cell_freshness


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
            'last_state_change': changed, 'last_check': item.get('last_check'), 'kind': kind}


def retain_refresh_evidence(service, inputs, attempts, *, scope):
    """Keep complete refresh reads in one ledger entry, independent of host count."""
    rows, lineage, summaries = [], [], []
    for source, (result, attempt) in enumerate(zip(inputs, attempts, strict=True)):
        attempt.update(start_row=len(rows), row_count=len(result['rows']))
        summaries.append({**attempt, **{key: result[key] for key in (
            'query_complete', 'execution_status', 'coverage', 'issues', 'source_dependencies', 'source_windows'
        ) if key in result}})
        for position, row in enumerate(result['rows']):
            rows.append({'host': attempt['host'], 'collection': attempt['collection'], 'record': row})
            lineage.append([(source, position)])
    report = compose_observations({'rows': rows, 'source': 'infrastructure',
        'query_complete': all(result.get('query_complete') for result in inputs),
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
    return service.graph.retain_report(report, scope=scope)['result_ref']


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
    inputs, replacements, attempts = [original], {}, []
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
        refreshed = await service._query_legacy('\n'.join(lines), scope=scope, retain_result=False)
        attempts.append({'host': host, 'collection': kind,
                         'source_attempts': refreshed.get('source_attempts', [])})
        sources.extend(refreshed.get('source_attempts', []))
        issues.extend(refreshed.get('issues', []))
        if refreshed.get('result_ref'):
            refreshed = service.result(refreshed['result_ref'], scope=scope)
        refreshed = normalize_result(refreshed, service.graph.observation_policy)
        source_index = len(inputs)
        inputs.append(refreshed)
        for index in indices:
            old = original['rows'][index]
            matches = [(position, row) for position, row in enumerate(refreshed.get('rows', []))
                       if row.get('host_name', row.get('name')) == host
                       and (kind == 'hosts' or row.get('description') == old['service'])]
            if (len(matches) == 1 and cell_freshness(refreshed, matches[0][0], 'last_check') == 'fresh'
                    and all(matches[0][1].get(field) is not None for field in required)):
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
                issues.append({'source': 'monitoring', 'stage': 'refresh',
                               'code': 'fresh_measurement_unavailable', 'host': host,
                               'service': old['service'],
                               'message': 'The live source plan did not obtain a fresh unique measurement.',
                               'refresh_attempt': len(attempts) - 1,
                               'source_attempts': attempts[-1]['source_attempts']})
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
    if replacements:
        updated['refresh_previous_result_ref'] = service.graph.retain_report(original, scope=scope)['result_ref']
    reference = retain_refresh_evidence(service, inputs[1:], attempts, scope=scope)
    updated['refresh_evidence_result_ref'] = reference
    for attempt in attempts:
        attempt['result_ref'] = reference
    for entry in issues:
        if entry.get('code') == 'fresh_measurement_unavailable' and 'refresh_attempt' in entry:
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
