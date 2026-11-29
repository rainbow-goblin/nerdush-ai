"""Adapt retained read-only collectors to the universal query source interface.

Field names, response bindings and collections are declared in YAML. This
module owns acquisition and provenance only: the query engine applies filters,
ordering and arithmetic after joining these rows with other sources. Collector
APIs still enforce their existing allow-lists, cache policies and cooldowns.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from copy import copy
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from nerdush.observations.adapters import SCHEMA, assess_groups
from nerdush.observations.records import Origin, timestamp
from .windows import time_window


def _get(document: Any, path: str) -> Any:
    """Follow a declared mapping path without evaluating expressions or code."""
    for part in path.split("."):
        if not isinstance(document, Mapping):
            return None
        document = document.get(part)
    return document


def _issue(source: str, code: str, message: str, **details: Any) -> dict:
    """Keep a failed collector outcome visible when another source succeeds."""
    return {"source": source, "stage": "fetch", "code": code,
            "message": message, **details}


class FixedCollectorAdapter:
    """Read YAML-bound fields for an explicitly resolved, finite target set."""

    requires_target = True

    def __init__(
        self, name: str, declaration: Mapping[str, Any], services: Mapping[str, Any],
        *, topology_settings: Any, query_settings: Any, observations: Any,
        ipv6: bool = True,
    ) -> None:
        """Bind installed services; YAML cannot register an executable backend."""
        self.name = name
        self.ipv6 = ipv6
        self.declaration = declaration
        self.services = dict(services)
        self.topology_settings = topology_settings
        self.query_settings = query_settings
        self.observation_settings = observations
        self.collections = dict(declaration["collections"])
        self.operations = dict(declaration["operations"])
        self.aliases = {
            alias: name for name, spec in self.collections.items()
            for alias in spec.get("aliases", [])
        }
        for spec in self.collections.values():
            refresh = spec.get('refresh')
            if refresh is not None:
                if (not isinstance(refresh, dict) or set(refresh) != {'roles', 'columns', 'values'}
                        or any(not isinstance(refresh[key], list) or not refresh[key]
                               or any(not isinstance(value, str) for value in refresh[key])
                               for key in refresh)
                        or set(refresh['columns']) - set(spec['fields'])
                        or set(refresh['values']) - set(refresh['columns'])):
                    raise ValueError('invalid_collector_refresh_binding')
            for binding in spec["fields"].values():
                operation = binding.get("operation", spec.get("operation"))
                if operation and operation not in self.operations:
                    raise ValueError(f"collector operation is not declared: {operation}")

    def _collection(self, collection: str) -> dict | None:
        """Resolve only explicitly declared collection aliases."""
        return self.collections.get(self.aliases.get(collection, collection))

    def _installed(self, operation: str | None) -> bool:
        """A missing Python service removes its advertised field capabilities."""
        return bool(operation and self.operations[operation]["backend"] in self.services
                    and (self.ipv6 or self.operations[operation].get("address_family") != 6))

    def supports(self, collection: str) -> bool:
        """Advertise a collection only when an acquisition backend is installed."""
        spec = self._collection(collection)
        return bool(spec and any(
            self._installed(binding.get("operation", spec.get("operation")))
            for binding in spec["fields"].values()
        ))

    def refresh_plans(self, roles: set[str]) -> list[dict]:
        """Expose declared source capabilities without interpreting check prose."""
        return [{'source': self.name, 'collection': name, **spec['refresh'],
                 'available': self.supports(name) and all(
                     'identity' in (binding := spec['fields'][column])
                     or self._installed(binding.get('operation', spec.get('operation')))
                     for column in spec['refresh']['values'])}
                for name, spec in self.collections.items()
                if roles.intersection(spec.get('refresh', {}).get('roles', []))]

    async def describe(self, collection: str) -> dict:
        """Return the logical field catalogue for executable bindings only."""
        spec = self._collection(collection)
        if spec is None or not self.supports(collection):
            return {}
        return {
            field: {key: value for key, value in binding.items()
                    if key in {"type", "description", "unit"}}
            for field, binding in spec["fields"].items()
            if "identity" in binding or self._installed(
                binding.get("operation", spec.get("operation")))
        }

    async def read(
        self, collection: str, fields: tuple[str, ...], *,
        filters: tuple[str, ...] = (), identities: list[dict] | None = None,
        time_range: str | None = None, freshness: str | None = None, scope: str | None = None,
        options: dict | None = None,
    ) -> dict:
        """Acquire target data; LQL filters remain the engine's responsibility.

        Filters never become command arguments. Identities must already have
        been resolved by the authoritative repository; no network inventory
        sweep is performed to turn an unconstrained request into targets.
        """
        spec = self._collection(collection)
        options = options or {}
        if set(options) - {'Selector', 'Table'}:
            return self._failure('unsupported_collector_options', ', '.join(options))
        if spec is None or not self.supports(collection):
            return self._failure("unsupported_collection", collection)
        if not identities:
            return self._failure("target_required", "An explicitly resolved host is required")
        available = await self.describe(collection)
        requested = tuple(dict.fromkeys(fields or tuple(available)))
        unsupported = [field for field in requested if field not in available]
        if unsupported:
            return self._failure("unsupported_fields", ", ".join(unsupported))
        operations = self._requested_operations(spec, requested)
        window = None
        if time_range is not None:
            if not operations or any(not self.operations[operation].get("time_window")
                                     for operation in operations):
                return self._failure("unsupported_time_range", "These fields do not support TimeRange")
            try:
                window = self._time_window(time_range)
            except ValueError as exc:
                return self._failure("invalid_time_range", str(exc))
        outcomes = await asyncio.gather(*(
            self._read_identity(spec, requested, identity, time_range, freshness, window, options)
            for identity in identities
        ))
        rows, groups, overrides, issues = [], {}, {}, []
        complete = True
        for outcome in outcomes:
            offset = len(rows)
            rows.extend(outcome["rows"])
            groups.update(outcome["groups"])
            overrides.update({str(offset + int(index)): value
                              for index, value in outcome["overrides"].items()})
            issues.extend(outcome["issues"])
            complete = complete and outcome["complete"]
        return {
            "rows": rows, "source": self.name, "columns": list(requested),
            "column_paths": {field: field for field in requested},
            "column_units": {field: available[field].get("unit") for field in requested},
            "query_complete": complete, "issues": issues,
            "selection_limited": bool(spec.get("bounded")) or any(
                entry["code"] == "collector_limit_reached" for entry in issues),
            "observations": {
                "schema": SCHEMA, "groups": groups, "default_evidence_ids": [],
                "row_overrides": overrides, "assessments": assess_groups(groups),
                "columns": {field: {"path": field, "unit": available[field].get("unit")}
                            for field in requested},
                "selection": {"selected_rows": len(rows), "query_complete": complete,
                              "predicate_coverage_complete": not filters},
            },
        }

    def _failure(self, code: str, message: str) -> dict:
        """Return an acquisition gap without declaring infrastructure absent."""
        return {"rows": [], "source": self.name, "columns": [],
                "query_complete": False, "issues": [_issue(self.name, code, message)]}

    def _requested_operations(self, spec: dict, fields: tuple[str, ...]) -> tuple[str, ...]:
        """A child collection requires its read even when only owner names are selected."""
        operations = [spec["operation"]] if spec["identity"] == "child" else []
        operations.extend(binding.get("operation", spec.get("operation"))
                          for field in fields if "identity" not in (binding := spec["fields"][field]))
        return tuple(dict.fromkeys(operations))

    async def _read_identity(
        self, spec: dict, fields: tuple[str, ...], identity: dict,
        time_range: str | None, freshness: str | None,
        window: tuple[int, datetime, datetime] | None,
        options: dict,
    ) -> dict:
        """Join a host's fixed-operation replies while retaining per-cell origins."""
        empty = {"rows": [], "groups": {}, "overrides": {}, "issues": [], "complete": False}
        canonical = str(identity.get("canonical_name") or "")
        if identity.get("status") != "verified" or not canonical:
            empty["issues"] = [_issue(self.name, "host_identity_unverified", canonical)]
            return empty
        operation_ids = self._requested_operations(spec, fields)
        attempted_at = datetime.now(UTC).isoformat()
        # Concurrent calls allow LinuxProcService to coalesce hardware, memory
        # and kernel reads into its existing single SSH execution batch.
        replies = await asyncio.gather(*(
            self._collect(operation, identity, time_range, freshness, window, options)
            for operation in operation_ids
        ))
        results = dict(zip(operation_ids, replies, strict=True))
        groups, evidence, issues = {}, {}, []
        complete = True
        for operation, result in results.items():
            error = result.get("error")
            observed = timestamp(result.get("collected_at") or result.get("collected_epoch") or result.get('observed_at'))
            origin = Origin(
                evidence_id="obs:" + uuid4().hex, source=self.name,
                attempted_at=attempted_at,
                collected_at=None if error else observed,
                source_observed_at=None if error else observed,
                acquisition="cache" if result.get("cache_hit") else "direct",
                freshness_max_age_seconds=self.observation_settings.freshness_max_age_seconds.get(self.name),
                availability="not_applicable" if result.get("not_applicable") else
                             "source_failed" if error else "present",
                reason=str(error) if error else None,
            )
            groups[origin.evidence_id] = origin.as_dict()
            evidence[operation] = origin.evidence_id
            if error:
                complete = False
                issues.append(_issue(self.name, "not_applicable" if result.get("not_applicable")
                                     else "source_failed", str(error), host=canonical,
                                     operation=operation, error=str(error),
                                     detail=result.get("detail")))
            if result.get("identity_warning"):
                complete = False
                issues.append(_issue(self.name, "identity_mismatch", result["identity_warning"],
                                     host=canonical, operation=operation))
            coverage = result.get("coverage", {})
            if coverage.get("complete") is False or coverage.get("truncated"):
                complete = False
                issues.append(_issue(self.name, "collector_partial", "Source coverage is incomplete",
                                     host=canonical, operation=operation, coverage=coverage))
            data = result.get("data", {})
            if result.get('truncated') or isinstance(data, Mapping) and data.get("truncated"):
                complete = False
                issues.append(_issue(self.name, "collector_limit_reached", "Source output is bounded",
                                     host=canonical, operation=operation))
        if spec["identity"] == "host":
            source_rows = [None]
        else:
            response = results.get(spec["operation"], {})
            selected = _get(response, spec["rows_from"])
            source_rows = selected if isinstance(selected, list) else []
            if window is not None:
                retained = []
                for source_row in source_rows:
                    event_time = timestamp(source_row.get("timestamp")) if isinstance(source_row, Mapping) else None
                    if event_time is None:
                        complete = False
                        issues.append(_issue(self.name, "unknown_event_time",
                                             "An event cannot be placed within the requested TimeRange",
                                             host=canonical))
                        continue
                    if window[1] <= datetime.fromisoformat(event_time) <= window[2]:
                        retained.append(source_row)
                source_rows = retained
            if not isinstance(selected, list) and not response.get("error"):
                data = response.get("data", {})
                not_installed = isinstance(data, Mapping) and data.get("installed") is False
                if not_installed:
                    issues.append(_issue(self.name, "not_applicable", str(data.get("unavailable_reason")),
                                         host=canonical))
                else:
                    complete = False
                    issues.append(_issue(self.name, "missing_collection", spec["rows_from"], host=canonical))
            limit_setting = spec.get("limit_setting")
            if limit_setting and len(source_rows) >= getattr(self.topology_settings, limit_setting):
                complete = False
                issues.append(_issue(self.name, "collector_limit_reached",
                                     "More records may exist beyond the collector bound", host=canonical))
        if spec.get("bounded"):
            complete = False
            issues.append(_issue(self.name, "bounded_log_collection",
                                 "Fixed log collector scans a bounded window and deduplicates events",
                                 host=canonical))
        rows, overrides = [], {}
        for source_row in source_rows:
            if source_row is not None and not isinstance(source_row, Mapping):
                complete = False
                continue
            row = {"name": canonical} if spec["identity"] == "host" else {"host.name": canonical}
            if identity.get("asset_id"):
                row["asset" if spec["identity"] == "host" else "host.asset"] = identity["asset_id"]
            cells, row_evidence = {}, []
            for field in fields:
                binding = spec["fields"][field]
                if "identity" in binding:
                    row[field] = identity.get(binding["identity"])
                    if row[field] is None:
                        complete = False
                        cells[field] = {"availability": "unknown", "reason": "identity_field_unavailable"}
                    continue
                operation = binding.get("operation", spec.get("operation"))
                result = results.get(operation, {})
                value = _get(result if source_row is None else source_row, binding["from"])
                # A UUID mismatch makes the response unusable for this logical
                # asset. Keep the source evidence and its warning as a gap.
                if result.get("identity_warning"):
                    value = None
                row[field] = value
                availability = ("source_failed" if result.get("error") or result.get("identity_warning")
                                else "present" if value is not None else "unknown")
                if result.get("not_applicable"):
                    availability = "not_applicable"
                cells[field] = {"evidence_ids": [evidence[operation]], "availability": availability}
                if value is None:
                    complete = False
                    cells[field]["reason"] = str(result.get("error") or result.get("identity_warning")
                                                 or "field_not_reported")
                row_evidence.append(evidence[operation])
            index = str(len(rows))
            overrides[index] = {"evidence_ids": list(dict.fromkeys(row_evidence)), "cells": cells}
            rows.append(row)
        return {"rows": rows, "groups": groups, "overrides": overrides,
                "issues": issues, "complete": complete}

    async def _collect(
        self, operation_id: str, identity: dict, time_range: str | None, freshness: str | None,
        window: tuple[int, datetime, datetime] | None,
        options: dict | None = None,
    ) -> dict:
        """Dispatch fixed operations to retained services without exposing commands."""
        options = options or {}
        spec = self.operations[operation_id]
        platform = identity.get("platform_family")
        if spec.get("platforms") and platform not in spec["platforms"]:
            return {"error": "collector_platform_not_applicable", "not_applicable": True}
        backend = spec["backend"]
        service = self.services.get(backend)
        if service is None:
            return {"error": "collector_backend_unavailable"}
        locators = identity.get("locators") or {}
        canonical = identity["canonical_name"]
        if backend in {"linux", "netconf", "pfsense", 'probe'} and locators.get("inventory_path"):
            # Keep the retained service's Redis state and concurrency controls,
            # while resolving connections against this graph's immutable file.
            service = copy(service)
            settings = service.settings
            if hasattr(settings, "model_copy"):
                service.settings = settings.model_copy(update={"runtime_inventory_path": locators["inventory_path"]})
            else:
                service.settings = copy(settings)
                service.settings.runtime_inventory_path = locators["inventory_path"]
        try:
            if backend == "linux":
                if 'Table' in options:
                    return {'error': 'table_option_requires_netconf'}
                inventory = locators.get("inventory_host")
                if not inventory:
                    return {"error": "inventory_locator_unavailable"}
                selector = dict(spec.get("selector", {}))
                if options.get('Selector'):
                    supplied = json.loads(options['Selector'])
                    if not isinstance(supplied, dict):
                        return {'error': 'linux_selector_requires_json_object'}
                    selector.update(supplied)
                if spec.get("time_window"):
                    selector["since_minutes"] = window[0] if window else self.query_settings.log_window_minutes
                    selector["max_events"] = self.query_settings.log_max_events
                identifiers = identity.get("identity") or {}
                aliases = tuple(dict.fromkeys(
                    str(value) for value in (canonical, inventory, locators.get("address"),
                                             *identifiers.get("aliases", []),
                                             *identifiers.get("ipv4", [])) if value
                ))
                return await service.query(
                    str(inventory), spec["operation"],
                    selector=json.dumps(selector, sort_keys=True) if selector else "",
                    force_refresh=freshness == "live", aliases=aliases,
                    expected_uuid=str(identifiers.get("product_uuid") or ""),
                )
            if backend == "netconf":
                inventory = locators.get("inventory_host")
                if not inventory:
                    return {"error": "inventory_locator_unavailable"}
                return await service.query(str(inventory), spec["operation"],
                                           **({'selector': options['Selector']} if 'Selector' in options else {}),
                                           **({'table': options['Table']} if 'Table' in options else {}),
                                           force_refresh=freshness == "live")
            if backend == 'pfsense':
                if 'Table' in options:
                    return {'error': 'table_option_requires_netconf'}
                return await service.query(str(locators.get('inventory_host') or canonical), spec['operation'],
                    selector=options.get('Selector', ''), force_refresh=freshness == 'live')
            if backend == 'probe':
                if 'Table' in options:
                    return {'error':'table_option_requires_netconf'}
                arguments = json.loads(options.get('Selector') or '{}')
                if not isinstance(arguments,dict) or set(arguments)-{'source','port','path','scheme','count'}:
                    return {'error':'unsupported_probe_options'}
                return await service.query(str(locators.get('address') or canonical), spec['operation'],
                    **arguments, force_refresh=freshness=='live')
            if options:
                return {'error': 'unsupported_collector_options'}
            address = locators.get("address")
            if not address:
                return {"error": "snmp_address_unavailable"}
            if backend == "snmp_standard":
                return await service.query_standard(host=canonical, address=str(address),
                                                    operation=spec["operation"])
            if backend == "snmp_inventory":
                return await service.query_inventory(host=canonical, address=str(address))
            if backend == "snmp_interfaces":
                return await service.query_interfaces(host=canonical, address=str(address))
            return {"error": "collector_backend_not_registered"}
        except Exception as exc:  # noqa: BLE001 - isolate one target/backend failure
            return {"error": "collector_failed", "detail": str(exc)}

    def _time_window(self, time_range: str) -> tuple[int, datetime, datetime]:
        """Capture exact bounds once; minute rounding applies only to source scanning."""
        return time_window(time_range, self.query_settings.timezone, now=datetime.now(UTC))


def build_collectors(settings: Any, repository: Any, redis_client: Any, catalogue: Mapping[str, Any],
                     *, network_probe=None) -> list:
    """Connect configured old collector implementations to new YAML declarations.

    The repository resolves identities in the engine before acquisition; it is
    accepted here as part of the common dependency builder interface. No old
    topology repository, extra inventory store or new Redis client is created.
    """
    topology = settings.topology
    adapters = []
    services: dict[str, Any] = {}
    if topology.linux_proc_tools_enabled:
        from nerdush.discovery.linux_proc_tools import LinuxProcService

        services["linux"] = LinuxProcService(redis_client, topology)
    if topology.pfsense_config_enabled:
        from nerdush.discovery.pfsense_config import PfSenseConfigService
        services['pfsense'] = PfSenseConfigService(redis_client, topology)
    if topology.network_probe_tools_enabled:
        if network_probe is None:
            from nerdush.discovery.network_probe_tools import NetworkProbeService

            network_probe = NetworkProbeService(redis_client, topology, settings.network_discovery)
        services['probe'] = network_probe
    if "ssh" in catalogue["sources"] and services:
        adapters.append(FixedCollectorAdapter(
            "ssh", catalogue["sources"]["ssh"], services, topology_settings=topology,
            query_settings=settings.agent.infrastructure_query, observations=settings.agent.observations,
            ipv6=settings.ipv6,
        ))
    services = {}
    if topology.snmp_tools_enabled:
        from nerdush.discovery.snmp_tools import SnmpInterfaceService

        snmp = SnmpInterfaceService(topology)
        services.update({"snmp_standard": snmp, "snmp_inventory": snmp, "snmp_interfaces": snmp})
    if topology.juniper_netconf_enabled and topology.juniper_netconf_tools_enabled:
        from nerdush.discovery.netconf_tools import JuniperNetconfService

        services["netconf"] = JuniperNetconfService(redis_client, topology)
    if "snmp_netconf" in catalogue["sources"] and services:
        adapters.append(FixedCollectorAdapter(
            "snmp_netconf", catalogue["sources"]["snmp_netconf"], services,
            topology_settings=topology, query_settings=settings.agent.infrastructure_query,
            observations=settings.agent.observations,
            ipv6=settings.ipv6,
        ))
    return adapters
