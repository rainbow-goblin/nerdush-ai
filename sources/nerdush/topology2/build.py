"""Build an independent in-memory topology from named Livestatus queries.

queries.yml chooses the collector for each branch. Only allow-listed inventory
fields and monitoring descriptors enter the graph. Identity is derived from
current evidence; an in-process refresh may reuse its previous generation.
No graph or identity state is restored between process lifetimes. A missing
branch is reported without losing its host.
"""

from __future__ import annotations

import ipaddress
import logging
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

from .catalogue import Catalogue, compile_catalogue, default_catalogue
from .collectors import asset_of, clean, host_lldp, host_ports, ipairs
from .components import project_components
from .diagnostics import observation
from .identity import check_assets, select_identity_port, unique_asset
from .class_factory import factory_for
from .inventory import EXTRACTORS
from .livestatus import LivestatusReader
from .merge import MergeRejected, default_declaration, merge, reindex
from .model import Fragment, Run, Snapshot
from .records import from_mapping, to_mapping
from .schema import Declaration
from .sources import RawData, read_all
from .normalization import unspecified_address

logger = logging.getLogger(__name__)


def _now() -> str:
    """Timestamp this collection/build attempt, not the age of stored inventory."""

    return f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"


def _skip_category(reason: str) -> str:
    """Group registration gaps for the INFO summary without repeating every host."""

    for prefix, category in (
        ("inventory source read failed", "inventory_source_failed"),
        ("inventory parse failed", "inventory_invalid"),
        ("Check_MK inventory is absent", "inventory_absent"),
        ("no hardware identity", "identity_absent"),
    ):
        if reason.startswith(prefix):
            return category
    return "registration_rejected"


def classify(inventory: Any, labels: Any, declaration: Declaration | None = None) -> tuple[str, str | None, str]:
    """Use inventory and labels for platform/role; preserve unknown classifications."""

    declaration = declaration or default_declaration()
    policy = declaration.host_classification
    system = ipairs(inventory, "hardware/system")
    product = str(system.get("product") or "")
    labels = labels if isinstance(labels, dict) else {}
    platform, device = "unknown", None
    for rule in policy["product_rules"]:
        if rule["contains"] in product:
            platform, device = rule["platform"], rule.get("device_type")
            break
    if platform == "unknown":
        family = clean(labels.get("cmk/os_family")) or clean(ipairs(inventory, "software/os").get("type"))
        family = family.lower()
        if family in policy["platform_values"]:
            platform = family
    if labels.get("cmk/device_type") in policy["device_values"]:
        device = labels["cmk/device_type"]
    manufacturer = system.get("manufacturer")
    from .classification import _hardware_evidence
    hardware_machine, hardware_role = _hardware_evidence("hardware.server", {"vendor": manufacturer, "model": product}, declaration)
    rack_server = bool(
        manufacturer and system.get("family") == policy["rack_family"]
        and ipairs(inventory, "hardware/chassis").get("type") == policy["rack_chassis"]
    )
    if hardware_machine == "virtual" or manufacturer in policy["virtual_manufacturers"] or device in policy["virtual_device_values"]:
        machine = "virtual"
    elif hardware_machine == "physical" or rack_server:
        machine = "physical"
    else:
        machine = "unknown"
    if device is None and machine == "physical":
        device = hardware_role or ("server" if rack_server else None)
    return platform, device, machine


async def collect(reader: LivestatusReader) -> RawData:
    """Collect directly from this package's Livestatus reader, without Redis."""

    return await read_all(reader)


def _default_paths() -> dict[str, Any]:
    """Read the shipped branch catalogue for standalone builders and tests."""

    return default_catalogue().document["paths"]


def build(
    raw: RawData, declaration: Declaration | None = None,
    *, paths: dict[str, Any] | None = None, catalogue: Catalogue | None = None,
    enrichment=None, rebuild_indexes: bool = True,
) -> Snapshot:
    """Log both completed passes and fatal failures, preserving the traceback."""

    started = perf_counter()
    catalogue = catalogue or default_catalogue()
    declaration = declaration or catalogue.declaration
    if catalogue.declaration is not declaration:
        catalogue = compile_catalogue(catalogue.document, declaration)
    paths = catalogue.document["paths"] if paths is None else paths
    logger.info("TOPOLOGY2 build started source_hosts=%s inventories=%s source_failures=%s",
                len(raw.hosts), len(raw.inventory), len(raw.failures))
    if enrichment is None:
        from pathlib import Path
        from types import SimpleNamespace
        from .enrichment import EnrichmentPass
        from .enrichment_collectors import load_standard
        standard = load_standard(str(Path(__file__).resolve().parents[2] / "YAML/enrichment.yml"), declaration)
        policy = SimpleNamespace(source_priority=[name for name, spec in standard["sources"].items() if spec["phase"] == "static"])
        enrichment = EnrichmentPass(standard, policy, declaration=declaration)
    try:
        snapshot = _build(raw, declaration, paths=paths, enrichment=enrichment)
        if enrichment is not None:
            enrichment.finish(snapshot)
        from .classification import finalize_host_classification
        finalize_host_classification(snapshot, declaration)
        snapshot.component_report = project_components(snapshot, catalogue)
        from .quality import finalize_diagnostics
        finalize_diagnostics(snapshot, declaration)
        check_assets(snapshot)
        from .source_views import seal
        seal(snapshot, declaration, enrichment.standard)
        reindex(snapshot, declaration, references_only=not rebuild_indexes)
    except Exception:
        logger.exception("TOPOLOGY2 build failed elapsed_s=%.3f", perf_counter() - started)
        raise
    states = Counter(run.state for run in snapshot.runs.values())
    outcome = ("failed" if any(name in snapshot.source_failures for name in raw.required_queries)
               else "degraded" if snapshot.source_failures or snapshot.skipped_hosts
               or states["partial"] or states["failed"] or snapshot.component_report.gaps else "ok")
    logger.log(
        logging.ERROR if outcome == "failed" else logging.WARNING if outcome == "degraded" else logging.INFO,
        "TOPOLOGY2 build completed outcome=%s elapsed_s=%.3f hosts=%s monitoring_targets=%s "
        "skipped=%s source_failures=%s ok=%s partial=%s failed=%s absent=%s "
        "not_applicable=%s component_unmatched=%s skipped_by_reason=%s",
        outcome, perf_counter() - started, len(snapshot.hosts), len(snapshot.monitoring_targets),
        len(snapshot.skipped_hosts), len(snapshot.source_failures),
        states["ok"], states["partial"], states["failed"],
        states["absent"], states["not_applicable"], len(snapshot.component_report.gaps),
        dict(Counter(_skip_category(reason) for reason in snapshot.skipped_hosts.values())),
    )
    return snapshot


def _build(
    raw: RawData, declaration: Declaration | None = None,
    *, paths: dict[str, Any] | None = None, enrichment=None,
) -> Snapshot:
    """Project one collection pass into nested typed objects and build indexes once."""

    declaration = declaration or default_declaration()
    paths = _default_paths() if paths is None else paths
    snapshot = factory_for(declaration).classes["Snapshot"](source_failures=dict(raw.failures))
    attempted_at = _now()
    candidate_rows = enrichment.candidate_rows(raw) if enrichment is not None else raw.hosts
    for name, row in sorted(candidate_rows.items()):
        labels = row.get("labels") if isinstance(row.get("labels"), dict) else {}
        inventory = raw.inventory.get(name)
        if unspecified_address(row.get("address")) and not row.get("_inventory_only"):
            _monitoring_target(snapshot, name, row, raw.services.get(name, []),
                               clean(labels.get("cmk/criticality")) or "unknown", declaration)
            continue
        criticality = clean(labels.get("cmk/criticality")) or "unknown"
        platform, device, machine = classify(inventory, labels, declaration)
        if enrichment is not None:
            extra_platform, extra_machine = enrichment.classifications.get(name, ("unknown", "unknown"))
            target = enrichment.selected.get(name)
            if platform == "unknown":
                platform = extra_platform if extra_platform != "unknown" else target.platform if target else "unknown"
            if machine == "unknown":
                machine = extra_machine
            if row.get("_inventory_only"):
                criticality = target.criticality if target else "unmonitored"
        with observation(host=name, path="hardware.ports"):
            ports_fragment = host_ports(inventory, attempted_at, declaration=declaration, platform=platform)
        previous_host = None
        retained_header_fields = set()
        if enrichment is not None:
            anchor, ports_fragment, previous_host = enrichment.registration(
                name, inventory, ports_fragment, platform, declaration, attempted_at)
            # Registration can quarantine a conflicting acquisition source.
            platform, device, machine = classify(inventory, labels, declaration)
            extra_platform, extra_machine = enrichment.classifications.get(name, ("unknown", "unknown"))
            if platform == "unknown":
                platform = extra_platform if extra_platform != "unknown" else target.platform if target else "unknown"
            if machine == "unknown":
                machine = extra_machine
            if previous_host is not None and name not in enrichment.replaced_hosts:
                if platform == "unknown":
                    platform = previous_host.platform
                if machine == "unknown":
                    machine = previous_host.machine_type
                    retained_header_fields.add("machine_type")
                if not device and previous_host.device_type:
                    device = previous_host.device_type
                    retained_header_fields.add("device_type")
                if criticality == "unknown":
                    criticality = previous_host.criticality
        else:
            anchor = asset_of(inventory, ports_fragment.value or {}, platform=platform, declaration=declaration)
        logger.debug("TOPOLOGY2 host classified host=%s platform=%s machine_type=%s "
                     "inventory_present=%s physical_ports=%s ports_state=%s rejected=%s",
                     name, platform, machine, inventory is not None,
                     len(ports_fragment.value or {}), ports_fragment.state, ports_fragment.rejected)
        if anchor is None:
            inventory_query = raw.source_queries["inventory"]
            if inventory_query in raw.failures:
                reason = f"inventory source read failed ({inventory_query}); hardware identity not evaluated"
            elif f"inventory:{name}" in raw.failures:
                reason = "inventory parse failed; hardware identity not evaluated"
            elif inventory is None:
                reason = "Check_MK inventory is absent; hardware identity unavailable"
            else:
                reason = "no hardware identity in Check_MK inventory"
            snapshot.skipped_hosts[name] = reason
            logger.debug("TOPOLOGY2 host skipped host=%s reason=%s", name, reason)
            if not row.get("_inventory_only"):
                _monitoring_target(snapshot, name, row, raw.services.get(name, []), criticality, declaration)
            continue
        anchor_kind, asset = anchor
        candidate = asset
        asset = unique_asset(candidate, snapshot.hosts)
        if asset != candidate:
            logger.warning("TOPOLOGY2 asset collision host=%s candidate=%s allocated=%s",
                           name, candidate, asset)
        header: dict[str, Any] = {
            "name": name, "identity_anchor": anchor_kind, "platform": platform,
            "machine_type": machine, "criticality": criticality,
            **_metadata(row),
        }
        if anchor_kind == "base_mac":
            selected = select_identity_port(ports_fragment.value or {}, platform=platform, declaration=declaration)
            if selected is not None:
                header.update(identity_interface=selected.name, identity_mac=selected.mac)
                logger.info("TOPOLOGY2 MAC identity host=%s asset=%s interface=%s mac=%s index=%s",
                            name, asset, selected.name, selected.mac, selected.index)
            if previous_host is not None and previous_host.asset == asset:
                header.update(identity_interface=previous_host.identity_interface, identity_mac=previous_host.identity_mac)
        if device:
            header["device_type"] = device
        address = clean(row.get("address")) if not row.get("_inventory_only") else ""
        if address:
            try:
                ip = ipaddress.IPv4Address(address)
                if not ip.is_unspecified:
                    header["checkmk_address"] = str(ip)
            except ValueError:
                pass
        groups = row.get("groups") or []
        if groups:
            header["checkmk_group"] = str(groups[0])
        aliases = {
            clean(ipairs(inventory, subtree).get(field))
            for subtree, field in (("networking", "hostname"), ("software/configuration/snmp_info", "name"))
        } - {"", name}
        if enrichment is not None:
            aliases.update(enrichment.aliases.get(name, ()))
            target = enrichment.selected.get(name)
            if target and target.inventory_name != name:
                aliases.add(target.inventory_name)
            if previous_host is not None:
                aliases.update(previous_host.aliases)
                if previous_host.name != name:
                    aliases.add(previous_host.name)
        if aliases:
            header["aliases"] = sorted(aliases)
        try:
            merge(snapshot, Fragment(
                asset=asset, path="", state="ok", function="host_registration",
                observed_at=attempted_at, value=header), declaration, rebuild_indexes=False)
        except MergeRejected as exc:
            snapshot.skipped_hosts[name] = str(exc)
            logger.warning("TOPOLOGY2 host registration rejected host=%s reason=%s", name, exc)
            if not row.get("_inventory_only"):
                _monitoring_target(snapshot, name, row, raw.services.get(name, []), criticality, declaration)
            continue

        if retained_header_fields:
            snapshot.inventory_origins.setdefault((name, ""), {}).update({field: {
                "source": "previous_classification", "observed_at": None,
                "attempted_at": attempted_at, "state": "partial"} for field in retained_header_fields})
        if enrichment.backbone_source is not None and not row.get("_inventory_only"):
            from copy import deepcopy
            from .enrichment import stamp
            from .enrichment_projection import BranchObservation
            source_header = {"name": name, **_metadata(row)}
            captured = BranchObservation(enrichment.backbone_source, "", source_header, None,
                attempted_at, True)
            stamp(captured)
            enrichment.observations[(name, enrichment.backbone_source, "")] = captured
            snapshot.inventory_origins.setdefault((name, ""), {}).update(deepcopy(captured.origins))
            enrichment.source_states[(name, enrichment.backbone_source)] = {
                "state": "ok" if inventory is not None else "partial", "attempted_at": attempted_at,
                "observed_at": None}
        logger.debug("TOPOLOGY2 host registered host=%s anchor=%s asset=%s", name, anchor_kind, asset)

        for path, spec in paths.items():
            if not path or spec.get("extract") == "lldp":
                continue
            function = str(spec.get("extract") or "")
            if not declaration.path_applies(path, platform):
                enrichment.not_applicable(name, enrichment.backbone_source, path, attempted_at)
                _merge_branch(snapshot, Fragment(
                    asset=asset, path=path, state="not_applicable", function=function or path,
                    observed_at=attempted_at, reason=f"{path} is not applicable to {platform}",
                ), declaration)
                continue
            if path == "hardware.ports" and function == "ports":
                value = dict(ports_fragment.value or {})
                fragment = replace(ports_fragment, asset=asset, value=value)
            elif function == "services" and spec.get("query") == raw.source_queries["services"]:
                services = _services(name, raw.services.get(name, []))
                failed = raw.failures.get(raw.source_queries["services"])
                fragment = Fragment(
                    asset=asset, path=path, state="failed" if failed else "ok",
                    function=function, observed_at=attempted_at, value=services, reason=failed or "",
                )
            elif function in EXTRACTORS and spec.get("query") == raw.source_queries["inventory"]:
                with observation(host=name, asset=asset, path=path):
                    options = {"description_spec": spec.get("description", {})} if function in {"os", "chassis"} else {}
                    result = EXTRACTORS[function](inventory, str(spec.get("subtree") or ""),
                                                  declaration, platform, **options)
                fragment = Fragment(
                    asset=asset, path=path, state=result.state, function=function,
                    observed_at=attempted_at, value=result.value,
                    reason=result.reason, rejected=result.rejected, missing_fields=result.missing_fields,
                )
            else:
                fragment = Fragment(
                    asset=asset, path=path, state="failed", function=function or path,
                    observed_at=attempted_at, reason="unsupported query or collector in queries.yml",
                )
            if enrichment is not None and path != "hardware.ports":
                fragment = enrichment.compose(name, fragment)
            _merge_branch(snapshot, fragment, declaration)
        from .extensions import capture as capture_extensions
        from .extensions import retain as retain_extensions
        extension = capture_extensions(enrichment.backbone_source, inventory, declaration, attempted_at,
            complete=inventory is not None, standard=enrichment.standard) if inventory is not None else None
        old_extension = to_mapping(previous_host.extensions.get("checkmk"), declaration) if previous_host and "checkmk" in previous_host.extensions else None
        extension = retain_extensions(extension, old_extension, declaration)
        if extension and enrichment.backbone_source is not None:
            snapshot.hosts[asset].extensions[enrichment.backbone_source] = from_mapping(factory_for(declaration).classes["ExtensionSource"], extension)
        if enrichment is not None:
            for path in enrichment.extra_paths(name, paths):
                if not declaration.path_applies(path, platform):
                    continue
                fragment = enrichment.compose(name, Fragment(asset=asset, path=path, state="absent",
                    function="enrichment:" + path, observed_at=attempted_at))
                _merge_branch(snapshot, fragment, declaration)
            from .classification import reconcile_host
            reconcile_host(snapshot, asset, declaration, previous_host, enrichment.origins)
            enrichment.apply_lldp(snapshot, name, asset, inventory, attempted_at, declaration, platform)
        elif any(spec.get("extract") == "lldp" for spec in paths.values()):
            host = snapshot.hosts[asset]
            interfaces = {key: to_mapping(value, declaration) for key, value in host.network.interfaces.items()}
            physical = {key: to_mapping(value, declaration) for key, value in host.hardware.ports.items()}
            with observation(host=name, asset=asset, path="network.interfaces.*.lldp_neighbors"):
                lldp = host_lldp(inventory, physical, attempted_at, asset, declaration=declaration,
                                 platform=platform, interfaces=interfaces)
            if lldp.value is not None:
                lldp = replace(lldp, value={**to_mapping(host.network, declaration), **lldp.value})
            _merge_branch(snapshot, lldp, declaration)
            if snapshot.runs[(asset, lldp.function)].state in {"ok", "partial"}:
                # Validated network neighbors are shared with the physical-port
                # view. The legacy singular field is populated only for one.
                for key, port in list(host.hardware.ports.items()):
                    interface = host.network.interfaces.get(key)
                    neighbors = interface.lldp_neighbors if interface else ()
                    host.hardware.ports[key] = replace(port, lldp_neighbors=neighbors,
                                                       lldp_neighbor=neighbors[0] if len(neighbors) == 1 else None)
        if enrichment is None:
            from .classification import reconcile_host
            reconcile_host(snapshot, asset, declaration)
        _subnets(snapshot, asset, declaration)

    return snapshot


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    """Keep all declared Checkmk groups, labels, parent names and the display alias."""
    result: dict[str, Any] = {}
    for source, target in (("groups", "checkmk_groups"), ("parents", "checkmk_parents")):
        values = row.get(source)
        if values:
            result[target] = list(values)
    if row.get("labels"):
        result["checkmk_labels"] = dict(row["labels"])
    if clean(row.get("address")):
        result["reported_checkmk_address"] = clean(row["address"])
    if clean(row.get("alias")):
        result["checkmk_alias"] = clean(row["alias"])
    return result


def _services(name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Retain static descriptors and explicit bindings for lazy live properties."""
    result = {}
    for row in rows:
        if not row.get("description"):
            continue
        description = str(row["description"])
        detail = {
            "kind": clean(row.get("check_command")) or "checkmk_check",
            "source": f"livestatus:services:{name}:{description}",
            "checkmk_host_name": name,
            "checkmk_description": description,
            **{key: value for key, value in _metadata(row).items()
               if key in {"checkmk_groups", "checkmk_labels"}},
        }
        for key in ("display_name", "check_command"):
            if clean(row.get(key)):
                detail[key] = clean(row[key])
        result[description] = detail
    return result


def _monitoring_target(
    snapshot: Snapshot, name: str, row: dict[str, Any], services: list[dict[str, Any]],
    criticality: str, declaration: Declaration,
) -> None:
    """Preserve metadata and live bindings even when no hardware identity is known."""
    groups = row.get("groups") or []
    snapshot.monitoring_targets[name] = from_mapping(factory_for(declaration).classes["MonitoringTarget"], {
        "name": name, "criticality": criticality, **_metadata(row),
        "object_role": "synthetic" if unspecified_address(row.get("address")) else "unresolved_asset",
        **({"checkmk_group": str(groups[0])} if groups else {}),
        "checks": {description: {**detail, "kind": "checkmk_check"}
                   for description, detail in _services(name, services).items()},
    })


def _subnets(snapshot: Snapshot, asset: str, declaration: Declaration) -> None:
    """Derive canonical subnets from observed prefixes, without guessing NET labels."""

    host = snapshot.hosts[asset]
    for name, interface in list(host.network.interfaces.items()):
        networks = {
            str(ipaddress.ip_network(f"{address}/{record.prefix}", strict=False))
            for address, record in interface.addresses.items()
        }
        for cidr in networks:
            snapshot.subnets.setdefault(cidr, factory_for(declaration).classes["Subnet"](cidr=cidr, declaration="discovered"))
        if len(networks) == 1:
            host.network.interfaces[name] = replace(interface, network_id=next(iter(networks)))


def _log_incomplete(snapshot: Snapshot, run: Run) -> None:
    """Include LLDP's independently recorded run in the same branch diagnostics."""

    if run.state in {"partial", "failed"}:
        host = snapshot.hosts.get(run.asset)
        logger.log(logging.WARNING if run.state == "failed" or run.rejected else logging.INFO,
                   "TOPOLOGY2 branch incomplete host=%s asset=%s path=%s function=%s "
                   "state=%s rejected=%s reason=%s",
                   host.name if host else "unknown", run.asset, run.path, run.function,
                   run.state, run.rejected, run.reason)


def _merge_branch(snapshot: Snapshot, fragment: Fragment, declaration: Declaration) -> None:
    """Isolate a rejected branch so the rest of the same host still gets collected."""

    started = perf_counter()
    try:
        run = merge(snapshot, fragment, declaration, rebuild_indexes=False)
        _log_incomplete(snapshot, run)
        logger.debug("TOPOLOGY2 branch completed asset=%s path=%s function=%s state=%s "
                     "elapsed_s=%.3f rejected=%s reason=%s",
                     fragment.asset, fragment.path, fragment.function, run.state,
                     perf_counter() - started, run.rejected, run.reason)
    except MergeRejected as exc:
        host = snapshot.hosts.get(fragment.asset)
        logger.warning("TOPOLOGY2 fragment rejected host=%s asset=%s path=%s reason=%s",
                       host.name if host else "unknown", fragment.asset, fragment.path, exc)
