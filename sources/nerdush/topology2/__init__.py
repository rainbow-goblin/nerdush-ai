"""Second-generation topology graph: typed records, fragment merge, one read entry.

This package is additive. Nothing in ``nerdush.topology`` or ``nerdush.checkmk``
is imported from here, so the first-generation packages can be removed without
touching anything in it.
"""

from .catalogue import Catalogue, compile_catalogue, load_catalogue
from .live import HostLive, LiveContextRequired, LiveUnavailable, ServiceLive
from .livestatus import LivestatusError, LivestatusReader, build_reader
from .merge import MergeRejected, merge, read_path
from .metrics import LiveSource, Metric, MetricSet, SensorReading, Threshold
from .model import Fragment, Run, Snapshot
from .records import (
    DiskActivity,
    Filesystem,
    Gpu,
    Host,
    ManagementAddress,
    NetworkEndpoint,
    RecordError,
    Sensor,
    SensorGroup,
    StorageCheck,
    from_mapping,
    to_mapping,
)
from .repository import ResidentGraph, Topology2Repository, Topology2Unavailable
from .semantic import (
    SemanticDependency,
    SemanticGpu,
    SemanticHost,
    SemanticLink,
    SemanticIndexes,
    SemanticNfsExport,
    SemanticNfsMount,
    SemanticPlacement,
    SemanticStorageFact,
    SemanticSubnetAttachment,
    SemanticView,
)
from .schema import Declaration, SchemaError, load_declaration

__all__ = [
    "Catalogue",
    "Declaration",
    "DiskActivity",
    "Filesystem",
    "Fragment",
    "Gpu",
    "Host",
    "HostLive",
    "LiveContextRequired",
    "LiveSource",
    "LiveUnavailable",
    "LivestatusError",
    "LivestatusReader",
    "ManagementAddress",
    "MergeRejected",
    "Metric",
    "MetricSet",
    "NetworkEndpoint",
    "RecordError",
    "ResidentGraph",
    "Run",
    "SchemaError",
    "Sensor",
    "SensorGroup",
    "SensorReading",
    "SemanticDependency",
    "SemanticGpu",
    "SemanticHost",
    "SemanticLink",
    "SemanticIndexes",
    "SemanticNfsExport",
    "SemanticNfsMount",
    "SemanticPlacement",
    "SemanticStorageFact",
    "SemanticSubnetAttachment",
    "SemanticView",
    "ServiceLive",
    "Snapshot",
    "StorageCheck",
    "Threshold",
    "Topology2Repository",
    "Topology2Unavailable",
    "build_reader",
    "compile_catalogue",
    "from_mapping",
    "load_catalogue",
    "load_declaration",
    "merge",
    "read_path",
    "to_mapping",
]

