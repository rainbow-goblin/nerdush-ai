"""Source-attributed inventory and topology projections over complete snapshots."""

from datetime import datetime, timezone
import json

from .hardware import hardware_summary, sanitize_hardware_facts
from .topology_graph import build_canonical_graph


def physical_kind(facts):
    role, kind = facts.get('ansible_virtualization_role'), facts.get('ansible_virtualization_type')
    if role == 'guest':
        return False
    # A hypervisor host can itself be virtualized. Only explicit physical evidence
    # proves bare metal; missing/host-only metadata stays unknown.
    return True if kind == 'physical' else None


def hardware_rows(assets):
    rows, dates = [], []
    for asset in assets:
        if not asset.observed_at:
            raise ValueError('hardware_observation_time_missing')
        observed = datetime.fromisoformat(asset.observed_at)
        if observed.tzinfo is None or observed.utcoffset() is None:
            raise ValueError('hardware_observation_timezone_missing')
        dates.append(observed.astimezone(timezone.utc))
        facts = sanitize_hardware_facts(json.loads(asset.hardware))
        summary = hardware_summary(facts)
        physical = physical_kind(facts)
        rows.append({'host':asset.name,'physical':physical, **summary, 'facts':facts})
    if not dates:
        raise ValueError('hardware_scope_empty')
    return {'source':'inventory_snapshot', 'rows':rows, 'count':len(rows)}, min(dates)


def topology(raw):
    value = build_canonical_graph(checkmk=raw)
    return {'source':'checkmk_topology', 'graph':value, 'coverage':'configured_inventory'}
