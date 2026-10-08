"""Typed records of the topology graph.

Leaf records are frozen and use ``__slots__``: there are thousands of them and
they never change in place. Containers are mutable, because a merge replaces a
whole branch by one assignment and a reader that holds the previous object
keeps seeing a consistent branch.

``topology_spec/schema.yml`` stays the source of applicability, units and
collection-key shapes; ``tests/test_topology2.py`` checks that the two agree.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from functools import cache
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

if TYPE_CHECKING:
    from .schema import Declaration

from .live import ComponentLiveProperties, HostLiveProperties, ServiceLiveProperties

record = dataclass(frozen=True, slots=True, kw_only=True)
container = dataclass(slots=True, kw_only=True)


class RecordError(ValueError):
    """A mapping did not fit the record it was meant to become."""


# ---------------------------------------------------------------- host header


@record
class Os:
    description: str | None = None
    product: str | None = None
    version: str | None = None
    codename: str | None = None
    kernel: str | None = None
    base: str | None = None
    base_version: str | None = None


@record
class Timezone:
    name: str
    utc_offset: str


@record
class ExtensionValue:
    value_type: str
    observed_at: str | None = None
    text: str | None = None
    integer: int | None = None
    number: float | None = None
    boolean: bool | None = None
    size: int | None = None


@record
class ExtensionObject:
    source_path: str
    fields: dict[str, ExtensionValue] = field(default_factory=dict)
    complete: bool = True
    issues: tuple[str, ...] = ()


@record
class ExtensionSource:
    source: str
    capture_complete: bool
    observed_at: str | None = None
    attempted_at: str
    state: str
    complete: bool
    objects: dict[str, ExtensionObject] = field(default_factory=dict)
    issues: tuple[str, ...] = ()


@record
class Virtualization:
    role: str | None = None
    type: str | None = None
    guest_technologies: tuple[str, ...] = ()
    host_technologies: tuple[str, ...] = ()


@record
class HostedOn:
    host: str
    provider: str


# -------------------------------------------------------------------- hardware


@record
class Board:
    vendor: str | None = None
    model: str | None = None
    serial: str | None = None


@record
class Bios:
    version: str | None = None
    vendor: str | None = None
    date: str | None = None


@record
class Server:
    family: str | None = None
    vendor: str | None = None
    model: str | None = None
    serial: str | None = None
    version: str | None = None
    form_factor: str | None = None
    product_uuid: str | None = None
    board: Board | None = None
    bios: Bios | None = None


@record
class Chassis:
    type: str | None = None
    vendor: str | None = None
    model: str | None = None
    serial: str | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        if not (self.vendor or self.model or self.serial or self.type):
            raise RecordError("a chassis needs identity or reported type")


@record
class Module:
    model: str
    model_number: str | None = None
    clei: str | None = None
    version: str | None = None
    part_number: str | None = None
    serial: str | None = None


@record
class Cpu(ComponentLiveProperties):
    architecture: str | None = None
    checkmk_descriptions: tuple[str, ...] = ()
    model: str | None = None
    sockets: int | None = None
    cores_per_socket: int | None = None
    threads_per_core: int | None = None
    vcpus: int | None = None


@record
class MemoryModule:
    size_bytes: int | None = None
    type: str | None = None
    form_factor: str | None = None
    manufacturer: str | None = None
    part_number: str | None = None
    serial: str | None = None
    bank: str | None = None
    locator: str | None = None
    source_index: int | None = None
    issues: tuple[str, ...] = ()


@record
class MemoryDevice(MemoryModule):
    """A non-RAM memory observation with its explicit source identity."""


@record
class Memory(ComponentLiveProperties):
    usable_bytes: int | None = None
    installed_bytes: int | None = None
    error_correction: str | None = None
    modules: dict[str, MemoryModule] = field(default_factory=dict)
    flash_devices: dict[str, MemoryDevice] = field(default_factory=dict)


@record
class Controller:
    cls: str
    model: str
    _ALIASES: ClassVar[dict[str, str]] = {"class": "cls"}


@record
class Disk(ComponentLiveProperties):
    kind: str | None = None
    type: str | None = None
    size_bytes: int | None = None
    bus: str | None = None
    vendor: str | None = None
    model: str | None = None
    serial: str | None = None
    wwn: str | None = None
    sas_address: str | None = None
    partitions: dict[str, int] = field(default_factory=dict)


@record
class Transceiver:
    model: str
    serial: str | None = None
    vendor: str | None = None


@record
class ManagementAddress:
    """A typed LLDP address; family describes the value, not an invented TLV subtype."""

    family: str
    value: str

    def __post_init__(self) -> None:
        from .merge import default_declaration
        violations = default_declaration().check_record("ManagementAddress", {
            "family": self.family, "value": self.value,
        })
        if violations:
            raise RecordError("; ".join(f"{v.path}: {v.reason}" for v in violations))


@record
class LldpNeighbor:
    local_port_id: str | None = None
    local_port_id_subtype: int | None = None
    local_port_number: int | None = None
    system: str | None = None
    chassis_id: str | None = None
    port: str | None = None
    port_label: str | None = None
    management_address: str | None = None
    management_addresses: tuple[ManagementAddress, ...] = ()
    reported_system: str | None = None
    reported_chassis_id: str | None = None
    reported_management_address: str | None = None
    source_row: int | None = None
    issues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not (self.system or self.chassis_id or self.reported_chassis_id or self.port or self.reported_system):
            raise RecordError("an LLDP neighbour needs a remote identity or port observation")


@record
class Port(ComponentLiveProperties):
    snmp_type: int | None = None
    mac: str | None = None
    name: str | None = None
    reported_mac: str | None = None
    issues: tuple[str, ...] = ()
    snmp_index: int | None = None
    snmp_description: str | None = None
    description: str | None = None
    vendor: str | None = None
    model: str | None = None
    kind: str | None = None
    parent: str | None = None
    members: tuple[str, ...] = ()
    admin_status: str | None = None
    oper_status: str | None = None
    speed_mbps: int | None = None
    mtu: int | None = None
    driver: str | None = None
    pci_address: str | None = None
    promiscuous: bool | None = None
    transceiver: Transceiver | None = None
    lldp_neighbor: LldpNeighbor | None = None
    lldp_neighbors: tuple[LldpNeighbor, ...] = ()


@record
class Gpu(ComponentLiveProperties):
    pci_address: str
    model: str | None = None
    vendor: str | None = None
    serial: str | None = None


@record
class Sensor(ComponentLiveProperties):
    name: str
    kind: str


@record
class Filesystem(ComponentLiveProperties):
    name: str


@record
class DiskActivity(ComponentLiveProperties):
    name: str


@record
class NetworkEndpoint(ComponentLiveProperties):
    name: str


@record
class StorageCheck(ComponentLiveProperties):
    name: str


@record
class SensorGroup(ComponentLiveProperties):
    name: str


@container
class Hardware:
    server: Server | None = None
    chassis: Chassis | None = None
    modules: dict[str, Module] = field(default_factory=dict)
    cpu: Cpu | None = None
    memory: Memory | None = None
    controllers: dict[str, Controller] = field(default_factory=dict)
    disks: dict[str, Disk] = field(default_factory=dict)
    ports: dict[str, Port] = field(default_factory=dict)
    gpus: dict[str, Gpu] = field(default_factory=dict)
    sensors: dict[str, Sensor] = field(default_factory=dict)
    sensor_groups: dict[str, SensorGroup] = field(default_factory=dict)
    power_supplies: tuple[str, ...] = ()
    fans: tuple[str, ...] = ()
    temperature_sensors: tuple[str, ...] = ()


# --------------------------------------------------------------------- storage


@record
class RaidArray:
    kind: str
    level: str | None = None
    members: tuple[str, ...] = ()


@record
class RaidPhysicalDisk:
    model: str | None = None
    serial: str | None = None
    role: str | None = None


@record
class Dataset:
    nfs_export: bool | None = None
    filesystems: dict[str, Dataset] = field(default_factory=dict)


@record
class ZfsPool:
    filesystems: dict[str, Dataset] = field(default_factory=dict)


@record
class SystemDisk:
    mount: str
    device: str
    filesystem: str
    size_bytes: int | None = None


@record
class Mount:
    kind: str
    source_path: str
    source: str | None = None
    source_host: str | None = None

    def __post_init__(self) -> None:
        if not (self.source or self.source_host):
            raise RecordError("a mount needs the source as reported or as resolved")


@container
class Storage:
    filesystems: dict[str, Filesystem] = field(default_factory=dict)
    disk_activity: dict[str, DiskActivity] = field(default_factory=dict)
    checks: dict[str, StorageCheck] = field(default_factory=dict)
    system_disk: SystemDisk | None = None
    raid: dict[str, RaidArray] = field(default_factory=dict)
    raid_disks: dict[str, RaidPhysicalDisk] = field(default_factory=dict)
    zfs: dict[str, ZfsPool] = field(default_factory=dict)
    mounts: dict[str, Mount] = field(default_factory=dict)


# --------------------------------------------------------------------- network


@record
class Address:
    prefix: int
    dns_names: tuple[str, ...] = ()


@record
class Interface(ComponentLiveProperties):
    snmp_type: int | None = None
    name: str | None = None
    reported_mac: str | None = None
    issues: tuple[str, ...] = ()
    lldp_neighbors: tuple[LldpNeighbor, ...] = ()
    mac: str | None = None
    kind: str | None = None
    snmp_index: int | None = None
    snmp_description: str | None = None
    description: str | None = None
    speed_mbps: int | None = None
    admin_status: str | None = None
    oper_status: str | None = None
    addresses: dict[str, Address] = field(default_factory=dict)
    network_id: str | None = None


@record
class Route:
    destination: str | None = None
    interface: str
    type: str
    gateway: str | None = None
    reported_target: str | None = None
    reported_gateway: str | None = None
    reported_type: str | None = None
    source_row: int | None = None
    issues: tuple[str, ...] = ()


@record
class Vlan:
    name: str
    members: tuple[str, ...] = ()
    l3_interface: str | None = None


@record
class Aggregate(ComponentLiveProperties):
    members: tuple[str, ...]
    lacp: str | None = None
    description: str | None = None
    snmp_index: int | None = None
    speed_mbps: int | None = None
    mtu: int | None = None
    mac: str | None = None


@record
class RoutingInstance:
    protocols: tuple[str, ...]


@record
class LldpObservation:
    """Keep a neighbor whose local interface is missing or ambiguous."""

    neighbor: LldpNeighbor
    source_row: int
    local_port: str | None = None
    matches: tuple[str, ...] = ()


@container
class NetworkSection:
    monitored_interfaces: dict[str, NetworkEndpoint] = field(default_factory=dict)
    interfaces: dict[str, Interface] = field(default_factory=dict)
    routes: tuple[Route, ...] = ()
    lldp_unresolved: tuple[LldpObservation, ...] = ()
    dns_servers: tuple[str, ...] = ()
    dns_search: tuple[str, ...] = ()
    vlans: dict[str, Vlan] = field(default_factory=dict)
    aggregates: dict[str, Aggregate] = field(default_factory=dict)
    routing: dict[str, RoutingInstance] = field(default_factory=dict)


# -------------------------------------------------------------------- services


@record
class Listen:
    protocol: str
    port: int


@record
class Service(ServiceLiveProperties):
    kind: str
    source: str
    checkmk_host_name: str | None = None
    checkmk_description: str | None = None
    checkmk_groups: tuple[str, ...] = ()
    checkmk_labels: dict[str, str] = field(default_factory=dict)
    display_name: str | None = None
    check_command: str | None = None
    listen: tuple[Listen, ...] = ()
    provides: tuple[str, ...] = ()


# ------------------------------------------------------------ root containers


@container
class Host(HostLiveProperties):
    asset: str
    name: str
    identity_anchor: str
    platform: str
    machine_type: str
    criticality: str
    identity_interface: str | None = None
    identity_mac: str | None = None
    aliases: tuple[str, ...] = ()
    device_type: str | None = None
    checkmk_address: str | None = None
    checkmk_group: str | None = None
    checkmk_groups: tuple[str, ...] = ()
    checkmk_labels: dict[str, str] = field(default_factory=dict)
    checkmk_parents: tuple[str, ...] = ()
    checkmk_alias: str | None = None
    reported_checkmk_address: str | None = None
    os: Os | None = None
    timezone: Timezone | None = None
    hosted_on: HostedOn | None = None
    virtualization: Virtualization | None = None
    extensions: dict[str, ExtensionSource] = field(default_factory=dict)
    hardware: Hardware = field(default_factory=Hardware)
    storage: Storage = field(default_factory=Storage)
    network: NetworkSection = field(default_factory=NetworkSection)
    services: dict[str, Service] = field(default_factory=dict)


@record
class Check(ServiceLiveProperties):
    kind: str
    source: str
    checkmk_host_name: str | None = None
    checkmk_description: str | None = None
    checkmk_groups: tuple[str, ...] = ()
    checkmk_labels: dict[str, str] = field(default_factory=dict)
    display_name: str | None = None
    check_command: str | None = None
    url: str | None = None
    scheme: str | None = None
    hostname: str | None = None
    port: int | None = None
    path: str | None = None


@container
class MonitoringTarget(HostLiveProperties):
    name: str
    criticality: str
    checkmk_group: str | None = None
    checkmk_groups: tuple[str, ...] = ()
    checkmk_labels: dict[str, str] = field(default_factory=dict)
    checkmk_parents: tuple[str, ...] = ()
    checkmk_alias: str | None = None
    reported_checkmk_address: str | None = None
    checks: dict[str, Check] = field(default_factory=dict)
    hardware: Hardware = field(default_factory=Hardware)
    storage: Storage = field(default_factory=Storage)
    network: NetworkSection = field(default_factory=NetworkSection)


@record
class Subnet:
    cidr: str
    declaration: str
    dns_servers: tuple[str, ...] = ()


BRANCH_TYPES: dict[str, type] = {
    "os": Os, "timezone": Timezone, "hosted_on": HostedOn, "virtualization": Virtualization, "extensions": ExtensionSource,
    "hardware": Hardware, "hardware.server": Server, "hardware.chassis": Chassis,
    "hardware.cpu": Cpu, "hardware.memory": Memory,
    "hardware.modules": Module, "hardware.controllers": Controller,
    "hardware.disks": Disk, "hardware.ports": Port,
    "hardware.gpus": Gpu, "hardware.sensors": Sensor, "hardware.sensor_groups": SensorGroup,
    "storage.filesystems": Filesystem, "storage.disk_activity": DiskActivity, "storage.checks": StorageCheck,
    "network.monitored_interfaces": NetworkEndpoint,
    "storage": Storage, "storage.system_disk": SystemDisk, "storage.raid": RaidArray,
    "storage.raid_disks": RaidPhysicalDisk, "storage.zfs": ZfsPool, "storage.mounts": Mount,
    "network": NetworkSection, "network.interfaces": Interface, "network.vlans": Vlan,
    "network.aggregates": Aggregate, "network.routing": RoutingInstance,
    "services": Service,
}
# Branches whose value is a mapping of records keyed by an identifier.
KEYED_BRANCHES = {
    "extensions",
    "hardware.modules", "hardware.controllers", "hardware.disks", "hardware.ports",
    "storage.raid", "storage.raid_disks", "storage.zfs", "storage.mounts",
    "network.interfaces", "network.vlans", "network.aggregates", "network.routing",
    "services", "hardware.gpus", "hardware.sensors", "hardware.sensor_groups",
    "storage.filesystems", "storage.disk_activity", "storage.checks", "network.monitored_interfaces",
}


@cache
def _field_names(cls: type) -> dict[str, Any]:
    """Resolve annotations once, including recursive and optional records."""

    hints = get_type_hints(cls)
    return {item.name: hints[item.name] for item in fields(cls)}


# Produce a record from a mapping, refusing anything the record does not declare.
def from_mapping(cls: type, value: Any) -> Any:
    if isinstance(value, cls):
        return value
    if not isinstance(value, dict):
        raise RecordError(f"{cls.__name__}: expected a mapping, got {type(value).__name__}")
    aliases: dict[str, str] = getattr(cls, "_ALIASES", {})
    declared = _field_names(cls)
    arguments: dict[str, Any] = {}
    for key, item in value.items():
        name = aliases.get(key, key)
        annotation = declared.get(name)
        if annotation is None:
            raise RecordError(f"{cls.__name__}: field {key!r} is not declared")
        arguments[name] = _convert(annotation, item, cls.__name__, name)
    try:
        return cls(**arguments)
    except TypeError as exc:
        raise RecordError(f"{cls.__name__}: {exc}") from exc


def _convert(annotation: Any, value: Any, owner: str, name: str) -> Any:
    """Convert the exact annotated type; never guess a class from its name."""

    origin, arguments = get_origin(annotation), get_args(annotation)
    if origin in (Union, UnionType):
        for candidate in arguments:
            try:
                return _convert(candidate, value, owner, name)
            except RecordError:
                pass
        raise RecordError(f"{owner}.{name}: value does not fit {annotation}")
    if annotation is type(None):
        if value is None:
            return None
    elif is_dataclass(annotation):
        return from_mapping(annotation, value)
    elif origin is dict:
        if isinstance(value, dict):
            key_type, item_type = arguments
            return {
                _convert(key_type, key, owner, name): _convert(item_type, item, owner, name)
                for key, item in value.items()
            }
    elif origin is tuple:
        if isinstance(value, (list, tuple)):
            return tuple(_convert(arguments[0], item, owner, name) for item in value)
    elif annotation is Any or annotation in (str, int, bool, float, Decimal) and type(value) is annotation:
        return value
    raise RecordError(f"{owner}.{name}: expected {annotation}, got {type(value).__name__}")


# Produce a plain mapping of a record tree, dropping what was never filled.
def to_mapping(value: Any, declaration: Declaration | None = None) -> Any:
    """Omit unfilled optional fields, preserving schema-required empty collections."""

    if is_dataclass(value) and not isinstance(value, type):
        if declaration is None:
            from .merge import default_declaration
            declaration = default_declaration()
        aliases = {v: k for k, v in getattr(type(value), "_ALIASES", {}).items()}
        specs = declaration.kinds.get(type(value).__name__, {}).get("fields", {})
        out: dict[str, Any] = {}
        for item in fields(value):
            content = getattr(value, item.name)
            name = aliases.get(item.name, item.name)
            if content is None:
                continue
            if content in ((), {}, []) and not specs.get(name, {}).get("required"):
                continue
            out[name] = to_mapping(content, declaration)
        return out
    if isinstance(value, dict):
        return {str(key): to_mapping(item, declaration) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_mapping(item, declaration) for item in value]
    return value
