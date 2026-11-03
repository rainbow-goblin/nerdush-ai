"""Build generation-local semantic projections from the canonical graph.

The canonical records remain the only source of truth.  This module derives
small, queryable domain records and secondary lookup maps after normalization
has completed.  Every fact retains the evidence that produced it and is rebuilt
atomically with the ordinary graph indexes for each resident generation.
"""
from __future__ import annotations

import ipaddress
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .configuration_relations import ConfiguredRelation as ConfiguredRelation
from .field_references import bind_fields, same_value
from .records import (SemanticHost, SemanticGpu, SemanticNfsMount, SemanticStorageFact,
                      SemanticNfsExport, SemanticPlacement, SemanticDependency, SemanticLink,
                      SemanticSubnetAttachment, SemanticView)


def _get(value: Any, name: str, default=None):
    """Read generated records and dump dictionaries through one safe boundary."""
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _items(value: Any):
    return value.items() if isinstance(value, dict) else ()


def _values(value: Any):
    if isinstance(value, dict):
        return value.values()
    if isinstance(value, (list, tuple, set, frozenset)):
        return value
    return ()


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def canonical_vendor(value: Any) -> str:
    """Collapse known corporate spellings without altering unrecognised vendors."""
    text = re.sub(r"\s+", " ", _text(value))
    folded = text.casefold()
    aliases = {
        "giga computing": "GIGABYTE",
        "gigabyte technology": "GIGABYTE",
        "gigabyte technology co., ltd.": "GIGABYTE",
        "gigabyte": "GIGABYTE",
        "dell inc.": "Dell",
        "dell computer corporation": "Dell",
        "supermicro": "Supermicro",
        "super micro computer, inc.": "Supermicro",
    }
    return aliases.get(folded, text)


def canonical_os(record: Any) -> tuple[str, str]:
    """Return stable distribution/product and release dimensions."""
    product = _text(_get(record, "product"))
    base = _text(_get(record, "base"))
    description = _text(_get(record, "description"))
    version = _text(_get(record, "version") or _get(record, "base_version"))
    combined = " ".join((product, base, description)).casefold()
    families = (
        ("Debian", r"\bdebian\b"),
        ("Ubuntu", r"\bubuntu\b"),
        ("FreeBSD", r"\bfreebsd\b"),
        ("TrueNAS", r"\btruenas\b"),
        ("CentOS", r"\bcentos\b"),
        ("Red Hat Enterprise Linux", r"\b(?:red hat|rhel)\b"),
        ("Windows", r"\bwindows\b"),
        ("JUNOS", r"\bjunos\b"),
    )
    canonical = next((name for name, pattern in families if re.search(pattern, combined)), product or base)
    release_source = version or product or description
    match = re.search(r"(?<!\d)(\d+(?:\.\d+){0,2})(?!\d)", release_source)
    return canonical, match.group(1) if match else version


def canonical_cpu(value: Any) -> tuple[str, str]:
    """Normalize product spelling; family never implies core/socket quantities."""
    model = re.sub(r"\((?:R|TM)\)", "", _text(value), flags=re.I)
    model = re.sub(r"\s*@\s*[\d.]+\s*[GM]Hz.*$", "", model, flags=re.I)
    model = re.sub(r"\s+", " ", model).strip()
    match = re.search(r"\b(Xeon(?:\s+(?:CPU|Processor))?\s+(?:Gold|Silver|Bronze|Platinum|[EW][357](?=-|\s))|Xeon|EPYC|Ryzen|Core\s+i[3579])\b", model, re.I)
    family = re.sub(r"\s+(?:CPU|Processor)\b", "", match[0], flags=re.I) if match else ""
    return model, family.casefold()


def parse_nfs_source(source: Any, source_path: Any = None) -> tuple[str, str, str]:
    """Split an NFS source exactly; never confuse ``stor`` with ``store``."""
    text = _text(source)
    authority, path = "", _text(source_path)
    if text.startswith("[") and "]:" in text:
        authority, suffix = text[1:].split("]:", 1)
        path = path or suffix
    elif ":" in text:
        authority, suffix = text.split(":", 1)
        path = path or suffix
    elif text:
        authority = text
    authority = authority.rstrip(".").casefold()
    try:
        family = "ipv4" if ipaddress.ip_address(authority).version == 4 else "ipv6"
    except ValueError:
        family = "hostname" if "." in authority else "short_name"
    return authority, path, family


def classify_gpu(record: Any) -> str:
    """Separate compute devices from BMC and virtual display controllers."""
    vendor_id = _text(_get(record, "vendor_id")).casefold().removeprefix("0x")
    class_id = _text(_get(record, "class_id")).casefold().removeprefix("0x")
    vendor = _text(_get(record, "vendor"))
    model = _text(_get(record, "model"))
    class_name = _text(_get(record, "class_name"))
    combined = " ".join((vendor, model, class_name)).casefold()
    if vendor_id == "1a03" or "aspeed" in combined or "bmc" in combined:
        return "bmc_display"
    if vendor_id in {"1b36", "1234"} or any(token in combined for token in ("qxl", "virtio", "virtual display")):
        return "virtual_display"
    if vendor_id == "8086" or "intel" in combined:
        return "integrated_gpu"
    if vendor_id == "10de" or "nvidia" in combined or class_id == "0302":
        return "compute_gpu"
    return "unknown_display"


@dataclass(frozen=True, slots=True)
class SemanticIndexes:
    """Secondary maps paired atomically with the public semantic records."""
    view: SemanticView
    hosts_by_vendor: dict[str, tuple[str, ...]] = field(default_factory=dict)
    hosts_by_os: dict[str, tuple[str, ...]] = field(default_factory=dict)
    nfs_clients_by_authority: dict[str, tuple[str, ...]] = field(default_factory=dict)
    nfs_exporters_by_path: dict[str, tuple[str, ...]] = field(default_factory=dict)
    zfs_hosts: tuple[str, ...] = ()
    md_raid_hosts: tuple[str, ...] = ()
    children_by_parent: dict[str, tuple[str, ...]] = field(default_factory=dict)
    descendants_by_parent: dict[str, tuple[str, ...]] = field(default_factory=dict)
    placements_by_guest: dict[str, tuple[str, ...]] = field(default_factory=dict)
    links_by_host: dict[str, tuple[str, ...]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    # Query-local dependencies into canonical inventory_origins, rebuilt with
    # this generation. These references contain no copied values or new store.
    origins: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    # Canonical owner pointers, not a second identity registry or copied rows.
    owners: dict[str, Any] = field(default_factory=dict)

    def report(self) -> dict[str, int]:
        return {
            "hosts": len(self.view.hosts),
            "storage_facts": len(self.view.storage),
            "nfs_mounts": len(self.view.nfs_mounts),
            "nfs_exports": len(self.view.nfs_exports),
            "gpus": len(self.view.gpus),
            "placements": len(self.view.placements),
            "dependencies": len(self.view.dependencies),
            "links": len(self.view.links),
            "subnets": len(self.view.subnets),
        }


def _host_names(snapshot: Any):
    from .dns_enrichment import fresh_names
    hosts = {str(asset): host for asset, host in _items(_get(snapshot, "hosts", {}))}
    populations: dict[str, set[str]] = {}
    for asset, host in hosts.items():
        populations.setdefault(_text(_get(host, "name")).casefold(), set()).add(asset)
    # Keep established view keys for unique names. A colliding display name
    # cannot become a primary key or erase another canonical owner.
    keys = {asset: name if name and len(populations[name.casefold()]) == 1
            and "|" not in name and name not in hosts else asset
            for asset, host in hosts.items() for name in [_text(_get(host, "name"))]}
    candidates: dict[str, set[str]] = {}
    for asset, host in hosts.items():
        canonical = _text(_get(host, "name"))
        for value in (asset, canonical, *_values(_get(host, "aliases", ())), *fresh_names(host)):
            if _text(value):
                candidates.setdefault(_text(value).casefold(), set()).add(keys[asset])
    return (hosts, {key: next(iter(values)) for key, values in candidates.items() if len(values) == 1},
            keys, {key for key, values in candidates.items() if len(values) > 1})


def _service_name(key: Any, service: Any) -> str:
    return (_text(_get(service, "checkmk_description")) or _text(_get(service, "display_name"))
            or _text(key))


def _add_storage(target: dict[str, SemanticStorageFact], host: str, kind: str, name: str,
                 evidence: str, confidence: str = "confirmed", *, record_type=SemanticStorageFact,
                 owner_key=None) -> None:
    key = f"{owner_key if owner_key is not None else host}|{kind}|{name}"
    previous = target.get(key)
    proofs = tuple(dict.fromkeys((*previous.evidence, evidence))) if previous else (evidence,)
    target[key] = record_type(host, kind, name, confidence, proofs)


def _unique_texts(value):
    """Reuse an unchanged immutable tuple without following a mutable Host."""
    result = tuple(dict.fromkeys(_text(item) for item in _values(value) if _text(item)))
    return value if type(value) is tuple and same_value(result, value) else result


def _is_hypervisor(host: Any) -> bool:
    groups = {_text(value).casefold() for value in _values(_get(host, "checkmk_groups", ())) }
    virtualization = _get(host, "virtualization")
    role = _text(_get(virtualization, "role")).casefold()
    return "kvm_servers" in groups or role == "host"


def _neighbors(port: Any):
    rows = list(_values(_get(port, "lldp_neighbors", ())))
    singular = _get(port, "lldp_neighbor")
    if singular is not None:
        rows.append(singular)
    return rows


def _placement_rank(confidence: str) -> int:
    return {"recorded": 3, "strong_indirect": 2, "indirect": 1}.get(confidence, 0)


def build_semantic_indexes(snapshot: Any, *, references=None, cancel=None) -> SemanticIndexes:
    """Derive domain facts once from one complete normalized snapshot."""
    from .indexes import check_cancel

    factory = getattr(type(snapshot), "_FACTORY", None)
    profile_type = factory.classes.get("SemanticHost", SemanticHost) if factory else SemanticHost
    gpu_type = factory.classes.get("SemanticGpu", SemanticGpu) if factory else SemanticGpu
    mount_type = factory.classes.get("SemanticNfsMount", SemanticNfsMount) if factory else SemanticNfsMount
    def record_type(default):
        return factory.classes.get(default.__name__, default) if factory else default
    storage_type, export_type = record_type(SemanticStorageFact), record_type(SemanticNfsExport)
    placement_type, dependency_type = record_type(SemanticPlacement), record_type(SemanticDependency)
    link_type, subnet_type, view_type = record_type(SemanticLink), record_type(SemanticSubnetAttachment), record_type(SemanticView)
    hosts, canonical_names, owner_keys, ambiguous_names = _host_names(snapshot)
    hosts_by_name = {owner_keys[asset]: host for asset, host in hosts.items()}
    owners = {}

    def display(key):
        return _text(_get(hosts_by_name.get(key), "name")) or key

    if references is None:
        from .class_factory import default_declaration
        from .indexes import build_reference_indexes
        references = build_reference_indexes(snapshot, default_declaration())
    from .identity import lldp_assets

    def peer(neighbor):
        assets = lldp_assets(neighbor, references or {}, snapshot)
        return owner_keys[next(iter(assets))] if len(assets) == 1 else ''
    profiles: dict[str, SemanticHost] = {}
    storage_facts: dict[str, SemanticStorageFact] = {}
    mounts: dict[str, SemanticNfsMount] = {}
    exports: dict[str, SemanticNfsExport] = {}
    gpus: dict[str, SemanticGpu] = {}
    placements: dict[str, SemanticPlacement] = {}
    direct_children: dict[str, set[str]] = {}
    vendor_index: dict[str, set[str]] = {}
    os_index: dict[str, set[str]] = {}
    clients_by_authority: dict[str, set[str]] = {}
    exporters_by_path: dict[str, set[str]] = {}
    links: dict[str, SemanticLink] = {}
    subnet_attachments: dict[str, SemanticSubnetAttachment] = {}
    origins: dict[str, tuple[tuple[str, str], ...]] = {}

    def retain(collection, key, references, field_paths=None):
        """Keep the actual construction operands beside their derived record."""
        path = f"semantic.{collection}.{key}"
        origins[path] = tuple(dict.fromkeys((*origins.get(path, ()), *references)))
        if references and references[0][0] in hosts_by_name:
            owners[path] = hosts_by_name[references[0][0]]
        for name, paths in (field_paths or {}).items():
            origins[path + "." + name] = tuple(dict.fromkeys(paths))

    def local_paths(host, *paths):
        return tuple((host, path) for path in paths)

    def add_storage(host, kind, name, evidence, source_path):
        _add_storage(storage_facts, display(host), kind, name, evidence, record_type=storage_type, owner_key=host)
        retain("storage", f"{host}|{kind}|{name}", local_paths(host, source_path))
    from .subnets import scoped_subnets, network_domain

    def add_link(local_host: str, local_port: str, neighbor: Any, evidence: str, source_paths):
        reported = _text(_get(neighbor, "reported_system") or _get(neighbor, "system"))
        remote = peer(neighbor)
        remote_port = _text(_get(neighbor, "port"))
        management = _text(_get(neighbor, "management_address") or _get(neighbor, "reported_management_address"))
        key = "|".join((local_host, local_port, reported, remote_port, management))
        previous = links.get(key)
        proofs = tuple(dict.fromkeys((*previous.evidence, evidence))) if previous else (evidence,)
        links[key] = link_type(display(local_host), local_port, display(remote), reported, remote_port,
                                  management, bool(remote), proofs)
        retain("links", key, source_paths)
        if remote in hosts_by_name:
            owners[f"semantic.links.{key}.remote_host"] = hosts_by_name[remote]

    def add_placement(guest: str, hypervisor: str, provider: str, confidence: str, evidence: str, source_paths):
        if not guest or not hypervisor or guest == hypervisor:
            return
        key = f"{guest}|{hypervisor}"
        previous = placements.get(key)
        proofs = tuple(dict.fromkeys((*previous.evidence, evidence))) if previous else (evidence,)
        selected_confidence = confidence if previous is None or _placement_rank(confidence) > _placement_rank(previous.confidence) else previous.confidence
        selected_provider = provider or (previous.provider if previous else "")
        placements[key] = placement_type(display(guest), display(hypervisor), selected_provider, selected_confidence, proofs)
        retain("placements", key, source_paths)
        if guest in hosts_by_name:
            owners[f"semantic.placements.{key}"] = hosts_by_name[guest]
        if hypervisor in hosts_by_name:
            owners[f"semantic.placements.{key}.hypervisor"] = hosts_by_name[hypervisor]

    for asset, host in hosts.items():
        check_cancel(cancel)
        name = owner_keys[asset]
        hardware = _get(host, "hardware")
        server = _get(hardware, "server")
        chassis = _get(hardware, "chassis")
        cpu = _get(hardware, "cpu")
        cpu_model, cpu_family = canonical_cpu(_get(cpu, "model"))
        vendor = canonical_vendor(_get(server, "vendor") or _get(chassis, "vendor"))
        os_name, os_release = canonical_os(_get(host, "os"))
        memory = _get(hardware, "memory")
        modules = list(_values(_get(memory, "modules", {})))
        module_sizes = [_get(module, "size_bytes") for module in modules]
        installed = _get(memory, "installed_bytes")
        if installed is None and modules and all(type(value) is int and value >= 0 for value in module_sizes):
            installed = sum(module_sizes)

        counts = {kind: 0 for kind in ("compute_gpu", "integrated_gpu", "bmc_display", "virtual_display")}
        for key, gpu in _items(_get(hardware, "gpus", {})):
            component_class = classify_gpu(gpu)
            if component_class in counts:
                counts[component_class] += 1
            pci = _text(_get(gpu, "pci_address")) or _text(key)
            gpus[f"{name}|{pci}"] = bind_fields(gpu_type(
                host=display(name), pci_address=pci, vendor=_text(_get(gpu, "vendor")),
                model=_text(_get(gpu, "model")), component_class=component_class,
                memory_bytes=_get(gpu, "memory_bytes"), driver_version=_text(_get(gpu, "driver_version")),
                cuda_version=_text(_get(gpu, "cuda_version"))), gpu)
            base = f"hardware.gpus.{key}"
            retain("gpus", f"{name}|{pci}", local_paths(name, base), {
                "vendor": local_paths(name, base + ".vendor"),
                "model": local_paths(name, base + ".model"),
                "pci_address": local_paths(name, base + ".pci_address"),
                "memory_bytes": local_paths(name, base + ".memory_bytes"),
                "driver_version": local_paths(name, base + ".driver_version"),
                "cuda_version": local_paths(name, base + ".cuda_version"),
            })
        aliases = _unique_texts(_get(host, 'aliases', ()))
        groups = _unique_texts(_get(host, 'checkmk_groups', ()))
        parents = _unique_texts(_get(host, 'checkmk_parents', ()))
        profiles[name] = bind_fields(profile_type(
            asset=asset, host=display(name), aliases=aliases, platform=_text(_get(host, "platform")),
            machine_type=_text(_get(host, "machine_type")), device_type=_text(_get(host, "device_type")),
            checkmk_address=_text(_get(host, "checkmk_address")), checkmk_groups=groups,
            checkmk_parents=parents, criticality=_text(_get(host, "criticality")),
            canonical_vendor=vendor, canonical_os=os_name, os_release=os_release,
            os_major=int(os_release.split(".")[0]) if os_release.split(".")[0].isdigit() else None,
            hardware_model=_text(_get(server, "model") or _get(chassis, "model")),
            hardware_serial=_text(_get(server, "serial") or _get(chassis, "serial")),
            cpu_model=_text(_get(cpu, "model")), reported_logical_cpus=_get(cpu, "vcpus"),
            canonical_cpu_model=cpu_model, cpu_family=cpu_family,
            physical_cores=_get(cpu, "physical_cores"), logical_threads=_get(cpu, "logical_threads"),
            hypervisor=_is_hypervisor(host),
            installed_memory_bytes=installed, usable_memory_bytes=_get(memory, "usable_bytes"),
            compute_gpus=counts["compute_gpu"], integrated_gpus=counts["integrated_gpu"],
            bmc_displays=counts["bmc_display"], virtual_displays=counts["virtual_display"],
        ), host)
        dimensions = {key: local_paths(name, key) for key in (
            "asset", "aliases", "platform", "machine_type", "device_type", "checkmk_address",
            "checkmk_groups", "checkmk_parents", "criticality")}
        dimensions["host"] = local_paths(name, "name")
        dimensions.update({
            "canonical_vendor": local_paths(name, "hardware.server.vendor" if _get(server, "vendor") else "hardware.chassis.vendor"),
            "hardware_model": local_paths(name, "hardware.server.model" if _get(server, "model") else "hardware.chassis.model"),
            "hardware_serial": local_paths(name, "hardware.server.serial" if _get(server, "serial") else "hardware.chassis.serial"),
            "installed_memory_bytes": local_paths(name, "hardware.memory.installed_bytes") if _get(memory, "installed_bytes") is not None
                else local_paths(name, *(f"hardware.memory.modules.{key}.size_bytes" for key, _ in _items(_get(memory, "modules", {})))),
            "usable_memory_bytes": local_paths(name, "hardware.memory.usable_bytes"),
            "reported_logical_cpus": local_paths(name, "hardware.cpu.vcpus"),
            "physical_cores": local_paths(name, "hardware.cpu.sockets", "hardware.cpu.cores_per_socket"),
            "logical_threads": local_paths(name, "hardware.cpu.sockets", "hardware.cpu.cores_per_socket", "hardware.cpu.threads_per_core"),
            "hypervisor": local_paths(name, "checkmk_groups", "virtualization.role"),
        })
        for dimension in ("canonical_os", "os_release", "os_major"):
            dimensions[dimension] = local_paths(name, "os")
        for dimension in ("cpu_model", "canonical_cpu_model", "cpu_family"):
            dimensions[dimension] = local_paths(name, "hardware.cpu.model")
        for dimension in ("compute_gpus", "integrated_gpus", "bmc_displays", "virtual_displays"):
            dimensions[dimension] = local_paths(name, "hardware.gpus")
        retain("hosts", name, tuple(ref for refs in dimensions.values() for ref in refs), dimensions)
        if vendor:
            vendor_index.setdefault(vendor.casefold(), set()).add(name)
        if os_name:
            os_index.setdefault(os_name.casefold(), set()).add(name)

        for parent in _values(_get(host, "checkmk_parents", ())):
            if _text(parent).casefold() in ambiguous_names:
                continue
            parent_name = canonical_names.get(_text(parent).casefold(), _text(parent))
            if parent_name:
                direct_children.setdefault(parent_name, set()).add(name)

        # Only declared subnet roots belong in this projection. Arbitrary
        # interface prefixes remain available on Interface and SourcePatch.
        network = _get(host, "network")
        for interface_key, interface in _items(_get(network, "interfaces", {})):
            interface_name = _text(_get(interface, "name")) or _text(interface_key)
            for address, properties in _items(_get(interface, "addresses", {})):
                prefix = _get(properties, "prefix")
                if type(prefix) is not int:
                    continue
                try:
                    cidr = str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))
                except ValueError:
                    continue
                matches = [(key, subnet) for key, subnet in scoped_subnets(snapshot, host, interface)
                           if _get(subnet, "cidr") == cidr]
                explicit = _get(interface, "network_id")
                matches = [match for match in matches if match[0] == explicit] or matches
                if len(matches) != 1:
                    continue
                key = f"{name}|{interface_name}|{address}"
                subnet_attachments[key] = subnet_type(display(name), _text(address), cidr,
                    "interface_address_prefix", interface_name,
                    network_domain_id=_get(matches[0][1], "network_domain_id"), network_id=matches[0][0])
                retain("subnets", key, local_paths(name, f"network.interfaces.{interface_key}.addresses.{address}.prefix"))

        hosted = _get(host, "hosted_on")
        if hosted is not None and _text(_get(hosted, "host")).casefold() not in ambiguous_names:
            hypervisor = canonical_names.get(_text(_get(hosted, "host")).casefold(), _text(_get(hosted, "host")))
            add_placement(name, hypervisor, _text(_get(hosted, "provider")), "recorded", "hosted_on", local_paths(name, "hosted_on"))
        for parent in _values(_get(host, "checkmk_parents", ())):
            parent_name = canonical_names.get(_text(parent).casefold())
            parent_host = hosts_by_name.get(parent_name)
            if parent_host is not None and _is_hypervisor(parent_host):
                add_placement(name, parent_name, "check_mk", "indirect", f"check_mk_parent:{parent}",
                    (*local_paths(name, "checkmk_parents"), *local_paths(parent_name, "checkmk_groups", "virtualization.role")))

        storage = _get(host, "storage")
        structured_zfs = set()
        for pool_name, _pool in _items(_get(storage, "zfs", {})):
            structured_zfs.add(_text(pool_name))
            add_storage(name, "zfs", _text(pool_name), f"storage.zfs:{pool_name}", f"storage.zfs.{pool_name}")
        for array_name, array in _items(_get(storage, "raid", {})):
            if _text(_get(array, "kind")).casefold() == "mdraid":
                add_storage(name, "mdraid", _text(array_name), f"storage.raid:{array_name}", f"storage.raid.{array_name}")
        for mount_name, mount in _items(_get(storage, "mounts", {})):
            if _text(_get(mount, "kind")).casefold() != "nfs":
                continue
            source = _text(_get(mount, "source"))
            authority, source_path, authority_type = parse_nfs_source(source, _get(mount, "source_path"))
            fact = bind_fields(mount_type(display(name), _text(mount_name), source, authority, authority_type,
                                          source_path, _text(_get(mount, "source_host"))), mount)
            mounts[f"{name}|{mount_name}"] = fact
            base = f"storage.mounts.{mount_name}"
            retain("nfs_mounts", f"{name}|{mount_name}", local_paths(name, base), {
                "mount": local_paths(name, base), "source": local_paths(name, base + ".source"),
                "authority": local_paths(name, base + ".source"), "authority_type": local_paths(name, base + ".source"),
                "source_path": local_paths(name, base + ".source", base + ".source_path"),
                "source_host": local_paths(name, base + ".source_host"),
            })
            if authority:
                clients_by_authority.setdefault(authority, set()).add(name)

        for export_key, export in _items(_get(storage, "exports", {})):
            path = _text(_get(export, "path"))
            if not path:
                continue
            key = f"{name}|{path}"
            clients = _unique_texts([_get(client, "client") for client in _values(_get(export, "clients", []))])
            method = _get(export, "read_method")
            proof = "advertised:showmount" if method == "showmount" else "configuration:exportfs"
            exports[key] = export_type(display(name), path, (proof,), allowed_clients=clients or None, read_method=method)
            retain("nfs_exports", key, local_paths(name, f"storage.exports.{export_key}"), {
                "allowed_clients": local_paths(name, f"storage.exports.{export_key}.clients"),
                "path": local_paths(name, f"storage.exports.{export_key}.path"),
                "read_method": local_paths(name, f"storage.exports.{export_key}.read_method"),
            })
            exporters_by_path.setdefault(path, set()).add(name)
        service_zfs = False
        for service_key, service in _items(_get(host, "services", {})):
            description = _service_name(service_key, service)
            folded = description.casefold()
            if folded.startswith("nfs export "):
                path = description[len("NFS export "):].strip()
                key = f"{name}|{path}"
                previous = exports.get(key)
                evidence = f"service:{description}"
                proofs = tuple(dict.fromkeys((*previous.evidence, evidence))) if previous else (evidence,)
                exports[key] = export_type(display(name), path, proofs, allowed_clients=previous.allowed_clients if previous else None,
                                          read_method=previous.read_method if previous else None)
                retain("nfs_exports", key, local_paths(name, f"services.{service_key}"))
                exporters_by_path.setdefault(path, set()).add(name)
            if folded.startswith("md softraid "):
                add_storage(name, "mdraid", description[len("MD Softraid "):].strip(),
                            f"service:{description}", f"services.{service_key}")
            if folded.startswith("storage pool "):
                pool = description[len("Storage Pool "):].strip()
                add_storage(name, "zfs", pool, f"service:{description}", f"services.{service_key}")
                service_zfs = True
            elif folded.startswith("zpool status"):
                pool = description[len("zpool status"):].strip() or (next(iter(structured_zfs)) if len(structured_zfs) == 1 else "unknown")
                add_storage(name, "zfs", pool, f"service:{description}", f"services.{service_key}")
                service_zfs = True
        if service_zfs and not any(owners.get(f"semantic.storage.{key}") is host and row.kind == "zfs"
                                   for key, row in storage_facts.items()):
            add_storage(name, "zfs", "unknown", "service:zfs", "services")

        for branch_name in ("ports",):
            for local_port, port in _items(_get(hardware, branch_name, {})):
                for neighbor in _neighbors(port):
                    source_paths = local_paths(name, f"hardware.{branch_name}.{local_port}.lldp_neighbors",
                                               f"hardware.{branch_name}.{local_port}.lldp_neighbor")
                    add_link(name, _text(local_port), neighbor, f"hardware.{branch_name}:{local_port}", source_paths)
                    peer_name = peer(neighbor)
                    remote_port = _text(_get(neighbor, "port"))
                    if re.fullmatch(r"(?:tap\d+i\d+|vnet\d+)", _text(local_port), re.IGNORECASE) and peer_name:
                        add_placement(peer_name, name, "lldp", "strong_indirect", f"lldp:{name}/{local_port}", source_paths)
                    elif re.fullmatch(r"(?:tap\d+i\d+|vnet\d+)", remote_port, re.IGNORECASE) and peer_name:
                        add_placement(name, peer_name, "lldp", "strong_indirect", f"lldp:{peer_name}/{remote_port}", source_paths)
        network = _get(host, "network")
        for local_port, interface in _items(_get(network, "interfaces", {})):
            for neighbor in _neighbors(interface):
                source_paths = local_paths(name, f"network.interfaces.{local_port}.lldp_neighbors",
                                           f"network.interfaces.{local_port}.lldp_neighbor")
                add_link(name, _text(local_port), neighbor, f"network.interfaces:{local_port}", source_paths)
                peer_name = peer(neighbor)
                remote_port = _text(_get(neighbor, "port"))
                if re.fullmatch(r"(?:tap\d+i\d+|vnet\d+)", _text(local_port), re.IGNORECASE) and peer_name:
                    add_placement(peer_name, name, "lldp", "strong_indirect", f"lldp:{name}/{local_port}", source_paths)
                elif re.fullmatch(r"(?:tap\d+i\d+|vnet\d+)", remote_port, re.IGNORECASE) and peer_name:
                    add_placement(name, peer_name, "lldp", "strong_indirect", f"lldp:{peer_name}/{remote_port}", source_paths)

        address = _text(_get(host, "checkmk_address"))
        try:
            parsed_address = ipaddress.ip_address(address)
        except ValueError:
            parsed_address = None
        if parsed_address is not None:
            matches = []
            for key, subnet in scoped_subnets(snapshot, host):
                try:
                    network = ipaddress.ip_network(_text(_get(subnet, "cidr")))
                except ValueError:
                    continue
                if parsed_address in network:
                    matches.append((key, subnet, network))
            if matches:
                prefix = max(row[2].prefixlen for row in matches)
                matches = [row for row in matches if row[2].prefixlen == prefix]
                if len(matches) == 1:
                    key, subnet, selected = matches[0]
                    subnet_attachments[name] = subnet_type(display(name), address, str(selected), "checkmk_address",
                        network_domain_id=network_domain(snapshot, host), network_id=key)
                    retain("subnets", name, local_paths(name, "checkmk_address"))

    dependencies: dict[str, SemanticDependency] = {}
    descendants: dict[str, tuple[str, ...]] = {}
    for root in sorted(direct_children):
        queue = deque((child, (root, child)) for child in sorted(direct_children[root]))
        best: dict[str, tuple[str, ...]] = {}
        while queue:
            dependent, path = queue.popleft()
            if dependent == root or dependent in path[:-1]:
                continue
            if dependent in best and len(best[dependent]) <= len(path):
                continue
            best[dependent] = path
            for child in sorted(direct_children.get(dependent, ())):
                queue.append((child, (*path, child)))
        descendants[root] = tuple(sorted(best))
        for dependent, path in best.items():
            dependencies[f"{root}|{dependent}"] = dependency_type(display(root), display(dependent), len(path) - 1,
                                                                  tuple(display(item) for item in path))
            retain("dependencies", f"{root}|{dependent}", tuple((child, "checkmk_parents") for child in path[1:]))
            if root in hosts_by_name:
                owners[f"semantic.dependencies.{root}|{dependent}"] = hosts_by_name[root]
            if dependent in hosts_by_name:
                owners[f"semantic.dependencies.{root}|{dependent}.dependent"] = hosts_by_name[dependent]

    def owner_key(path, fallback):
        record = owners.get(path)
        return owner_keys.get(_get(record, "asset"), fallback)

    placements_by_guest: dict[str, set[str]] = {}
    for key, placement in placements.items():
        path = f"semantic.placements.{key}"
        placements_by_guest.setdefault(owner_key(path, placement.guest), set()).add(
            owner_key(path + ".hypervisor", placement.hypervisor))
    links_by_host: dict[str, set[str]] = {}
    for key, link in links.items():
        path = f"semantic.links.{key}"
        links_by_host.setdefault(owner_key(path, link.local_host), set()).add(key)
        if link.remote_host:
            links_by_host.setdefault(owner_key(path + ".remote_host", link.remote_host), set()).add(key)
    zfs_hosts = {owner_key(f"semantic.storage.{key}", fact.host) for key, fact in storage_facts.items() if fact.kind == "zfs"}
    md_hosts = {owner_key(f"semantic.storage.{key}", fact.host) for key, fact in storage_facts.items() if fact.kind == "mdraid"}
    from .configuration_relations import build_relations
    configured_relations, configured_origins = build_relations(snapshot, owners=owners)
    origins.update(configured_origins)
    view = view_type(profiles, storage_facts, mounts, exports, gpus, placements, dependencies,
                        links, subnet_attachments, configured_relations=configured_relations)
    return SemanticIndexes(
        view=view,
        origins=origins,
        owners=owners,
        hosts_by_vendor={key: tuple(sorted(value)) for key, value in vendor_index.items()},
        hosts_by_os={key: tuple(sorted(value)) for key, value in os_index.items()},
        nfs_clients_by_authority={key: tuple(sorted(value)) for key, value in clients_by_authority.items()},
        nfs_exporters_by_path={key: tuple(sorted(value)) for key, value in exporters_by_path.items()},
        zfs_hosts=tuple(sorted(zfs_hosts)),
        md_raid_hosts=tuple(sorted(md_hosts)),
        children_by_parent={key: tuple(sorted(value)) for key, value in direct_children.items()},
        descendants_by_parent=descendants,
        placements_by_guest={key: tuple(sorted(value)) for key, value in placements_by_guest.items()},
        links_by_host={key: tuple(sorted(value)) for key, value in links_by_host.items()},
        aliases=dict(sorted(canonical_names.items())),
    )
