"""Typed semantic field catalog and safe bootstrap tooling.

The catalog is a library contract, not another orchestration stage.  It owns
field meaning, source bindings, and payload coverage.  The request-understand
stage remains source-agnostic and CollectorRegistry remains responsible for
ordering and executing collectors.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

SourceTier = Literal["redis", "checkmk", "snmp_netconf", "ssh"]
SOURCE_TIERS: tuple[SourceTier, ...] = (
    "redis",
    "checkmk",
    "snmp_netconf",
    "ssh",
)
_FIELD_ID = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")


def normalize_semantic_name(value: object) -> str:
    """Return the stable comparison form used for model-emitted aliases."""

    return re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_")


class SourceBinding(BaseModel):
    """How one source tier can provide a semantic field."""

    model_config = ConfigDict(extra="forbid")

    collector: str = ""
    arguments: dict[str, Any] = Field(default_factory=dict)
    data_paths: list[str] = Field(default_factory=list)
    result_paths: list[str] = Field(default_factory=list)
    bootstrap_paths: list[str] = Field(default_factory=list)
    target_argument: str = "hosts"
    target_mode: Literal["single", "batch", "global"] = "single"
    batch_size: int = Field(default=1, ge=1, le=10_000)
    merge_arguments: list[str] = Field(default_factory=list)

    # Produce binding is usable for this module's workflow.
    @model_validator(mode="after")
    def binding_is_usable(self) -> SourceBinding:
        self.collector = self.collector.strip()
        self.data_paths = list(dict.fromkeys(_nonempty(self.data_paths)))
        self.result_paths = list(dict.fromkeys(_nonempty(self.result_paths)))
        self.bootstrap_paths = list(dict.fromkeys(_nonempty(self.bootstrap_paths)))
        self.target_argument = self.target_argument.strip()
        self.merge_arguments = list(dict.fromkeys(_nonempty(self.merge_arguments)))
        if not self.collector and not self.data_paths:
            raise ValueError("a source binding needs collector or data_paths")
        if self.collector and self.target_mode != "global" and not self.target_argument:
            raise ValueError(
                "single and batch collector bindings require target_argument"
            )
        if self.target_mode == "batch" and self.batch_size < 2:
            raise ValueError("batch collector bindings require batch_size >= 2")
        if self.target_mode != "batch" and self.batch_size != 1:
            raise ValueError("batch_size is only valid for batch collector bindings")
        return self


class CoverageContract(BaseModel):
    """Proof that a successful collector actually returned the requested field."""

    model_config = ConfigDict(extra="forbid")

    accepted_keys: list[str] = Field(min_length=1)
    reject_values: list[str] = Field(
        default_factory=lambda: ["", "unknown", "unavailable", "none", "null"]
    )

    # Produce coverage is normalized for this module's workflow.
    @model_validator(mode="after")
    def coverage_is_normalized(self) -> CoverageContract:
        self.accepted_keys = list(
            dict.fromkeys(normalize_semantic_name(item) for item in self.accepted_keys)
        )
        if not all(self.accepted_keys):
            raise ValueError("coverage.accepted_keys cannot contain empty names")
        self.reject_values = list(
            dict.fromkeys(str(item).strip().casefold() for item in self.reject_values)
        )
        return self


class SemanticFieldDefinition(BaseModel):
    """One canonical semantic field independent of any collector name."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=512)
    aliases: list[str] = Field(default_factory=list)
    value_type: Literal[
        "string", "integer", "number", "boolean", "object", "array"
    ]
    unit: str = ""
    scope: str = "host"
    dimensions: list[str] = Field(default_factory=list)
    information_kinds: list[str] = Field(default_factory=list)
    bindings: dict[SourceTier, SourceBinding] = Field(min_length=1)
    coverage: CoverageContract

    # Produce field is normalized for this module's workflow.
    @model_validator(mode="after")
    def field_is_normalized(self) -> SemanticFieldDefinition:
        self.aliases = list(dict.fromkeys(_nonempty(self.aliases)))
        self.dimensions = list(dict.fromkeys(_nonempty(self.dimensions)))
        self.information_kinds = list(dict.fromkeys(_nonempty(self.information_kinds)))
        return self


class SemanticCatalogDocument(BaseModel):
    """Validated on-disk semantic field document."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_name: Literal["nerdush-semantic-fields/v1"] = Field(alias="schema")
    catalog_version: int = Field(ge=1)
    fields: dict[str, SemanticFieldDefinition] = Field(min_length=1)

    # Produce field ids are valid for this module's workflow.
    @model_validator(mode="after")
    def field_ids_are_valid(self) -> SemanticCatalogDocument:
        invalid = sorted(field_id for field_id in self.fields if not _FIELD_ID.fullmatch(field_id))
        if invalid:
            raise ValueError("invalid semantic field ids: " + ", ".join(invalid))
        return self


# Produce nonempty for this module's workflow.
def _nonempty(values: Sequence[object]) -> list[str]:
    return [text for value in values if (text := str(value).strip())]


class SemanticFieldCatalog:
    """Compiled, immutable lookup view of ``semantic-fields.yml``."""

    # Initialize SemanticFieldCatalog from the supplied settings and collaborators.
    def __init__(self, document: SemanticCatalogDocument, *, path: Path | None = None):
        self.document = document
        self.path = path
        aliases: dict[str, str] = {}
        for field_id, definition in document.fields.items():
            names = (field_id, normalize_semantic_name(field_id), *definition.aliases)
            for raw_name in names:
                alias = normalize_semantic_name(raw_name)
                if not alias:
                    raise ValueError(f"semantic field {field_id!r} has an empty alias")
                previous = aliases.get(alias)
                if previous is not None and previous != field_id:
                    raise ValueError(
                        f"ambiguous semantic alias {alias!r} for {previous!r} and {field_id!r}"
                    )
                aliases[alias] = field_id
        self._aliases = aliases
        canonical = json.dumps(
            document.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.sha256 = hashlib.sha256(canonical).hexdigest()

    # Produce catalog version for this module's workflow.
    @property
    def catalog_version(self) -> str:
        return f"v{self.document.catalog_version}:{self.sha256[:16]}"

    # Produce default path for this module's workflow.
    @classmethod
    def default_path(cls) -> Path:
        return Path(__file__).resolve().parents[1] / "semantic-fields.yml"

    # Load default.
    @classmethod
    def load_default(cls) -> SemanticFieldCatalog:
        return cls.load(cls.default_path())

    # Load the requested value.
    @classmethod
    def load(cls, path: str | Path) -> SemanticFieldCatalog:
        selected = Path(path).expanduser().resolve()
        with selected.open("r", encoding="utf-8") as stream:
            payload = yaml.safe_load(stream) or {}
        if not isinstance(payload, Mapping):
            raise TypeError(f"Semantic field catalog must be a mapping: {selected}")
        return cls(SemanticCatalogDocument.model_validate(payload), path=selected)

    # Resolve the requested value.
    def resolve(self, name: object) -> tuple[str, SemanticFieldDefinition] | None:
        field_id = self._aliases.get(normalize_semantic_name(name))
        if field_id is None:
            return None
        return field_id, self.document.fields[field_id]

    # Resolve many.
    def resolve_many(self, names: Sequence[object]) -> dict[str, SemanticFieldDefinition]:
        resolved: dict[str, SemanticFieldDefinition] = {}
        for name in names:
            item = self.resolve(name)
            if item is not None:
                resolved[item[0]] = item[1]
        return resolved

    # Produce binding for this module's workflow.
    def binding(self, field_id: str, source: str) -> SourceBinding | None:
        definition = self.document.fields.get(field_id)
        return definition.bindings.get(source) if definition is not None else None

    # Decode payload.
    @staticmethod
    def _decode_payload(
        payload: str | bytes | Mapping[str, Any] | Sequence[Any],
    ) -> Any:
        if isinstance(payload, (Mapping, Sequence)) and not isinstance(
            payload, (str, bytes)
        ):
            decoded: Any = payload
        else:
            try:
                decoded = json.loads(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                return None

        # Expand the requested value.
        def expand(value: Any) -> Any:
            if isinstance(value, list):
                return [expand(item) for item in value]
            if isinstance(value, Mapping):
                if value.get("format") == "table-v1":
                    columns = value.get("columns")
                    rows = value.get("rows")
                    if (
                        isinstance(columns, list)
                        and isinstance(rows, list)
                        and all(isinstance(column, str) for column in columns)
                        and len(set(columns)) == len(columns)
                        and all(
                            isinstance(row, list) and len(row) == len(columns)
                            for row in rows
                        )
                    ):
                        return [
                            {
                                column: expand(cell)
                                for column, cell in zip(columns, row, strict=True)
                            }
                            for row in rows
                        ]
                return {key: expand(item) for key, item in value.items()}
            return value

        return expand(decoded)

    # Produce payload matcher for this module's workflow.
    def _payload_matcher(self, field_id: str):
        definition = self.document.fields.get(field_id)
        if definition is None:
            return None
        aliases = set(definition.coverage.accepted_keys)
        rejected = set(definition.coverage.reject_values)

        # Check meaningful for this module's workflow.
        def meaningful(value: Any) -> bool:
            if value is None or value is False:
                return False
            if isinstance(value, str):
                return value.strip().casefold() not in rejected
            if isinstance(value, (Mapping, Sequence)) and not isinstance(value, (str, bytes)):
                return bool(value)
            return True

        # Check walk for this module's workflow.
        def walk(value: Any) -> bool:
            if isinstance(value, Mapping):
                for key, child in value.items():
                    normalized = normalize_semantic_name(key)
                    if (
                        normalized in aliases
                        or any(normalized.endswith(f"_{alias}") for alias in aliases)
                    ) and meaningful(child):
                        return True
                    if walk(child):
                        return True
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                return any(walk(child) for child in value)
            return False

        return walk

    def covers_payload(
        self,
        field_id: str,
        payload: str | bytes | Mapping[str, Any] | Sequence[Any],
    ) -> bool:
        """Return whether a payload contains at least one meaningful field value."""

        walk = self._payload_matcher(field_id)
        decoded = self._decode_payload(payload)
        return bool(walk is not None and decoded is not None and walk(decoded))

    def covered_targets(
        self,
        field_id: str,
        payload: str | bytes | Mapping[str, Any] | Sequence[Any],
        targets: Sequence[str],
    ) -> set[str]:
        """Return targets for which returned rows prove semantic coverage."""

        requested = {
            str(target).strip().casefold(): str(target).strip()
            for target in targets
            if str(target).strip()
        }
        if not requested:
            return set()
        walk = self._payload_matcher(field_id)
        decoded = self._decode_payload(payload)
        if walk is None or decoded is None:
            return set()

        covered: set[str] = set()

        # Produce identity for this module's workflow.
        def identity(value: Any) -> str:
            if isinstance(value, Mapping):
                for key in ("canonical_host", "hostname", "host_name", "name"):
                    candidate = str(value.get(key) or "").strip()
                    if candidate:
                        return candidate
                return ""
            return str(value or "").strip()

        # Add the requested value.
        def add(raw: Any) -> None:
            candidate = identity(raw)
            canonical = requested.get(candidate.casefold())
            if canonical:
                covered.add(canonical)

        # Produce visit for this module's workflow.
        def visit(value: Any) -> None:
            if isinstance(value, Mapping):
                if walk(value):
                    for key in (
                        "canonical_host", "hostname", "host_name", "host", "name"
                    ):
                        if key in value:
                            add(value[key])
                    grouped = value.get("hosts")
                    if isinstance(grouped, Sequence) and not isinstance(
                        grouped, (str, bytes)
                    ):
                        for item in grouped:
                            if not isinstance(item, Mapping):
                                add(item)
                for child in value.values():
                    visit(child)
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                for child in value:
                    visit(child)

        visit(decoded)
        if len(requested) == 1 and not covered and walk(decoded):
            covered.update(requested.values())
        return covered

    # Produce explain for this module's workflow.
    def explain(self, name: object) -> dict[str, Any] | None:
        resolved = self.resolve(name)
        if resolved is None:
            return None
        field_id, definition = resolved
        return {
            "field_id": field_id,
            **definition.model_dump(mode="json"),
            "catalog_version": self.catalog_version,
            "catalog_sha256": self.sha256,
        }

    def prompt_contract(self) -> list[dict[str, Any]]:
        """Return source-free vocabulary safe for the understand prompt."""

        return [
            {
                "field_id": field_id,
                "description": definition.description,
                "aliases": definition.aliases,
                "value_type": definition.value_type,
                "unit": definition.unit,
                "scope": definition.scope,
            }
            for field_id, definition in sorted(self.document.fields.items())
        ]


_ANSIBLE_NON_INTERFACE_FACTS = {
    "ansible_default_ipv4",
    "ansible_default_ipv6",
}
_ANSIBLE_INTERFACE_MARKERS = {
    "active",
    "device",
    "features",
    "ipv4",
    "ipv4_secondaries",
    "ipv6",
    "macaddress",
    "mtu",
    "pciid",
    "promisc",
    "speed",
    "type",
}


def _is_ansible_interface_fact(name: str, value: Any, prefix: str) -> bool:
    """Recognize per-interface Ansible facts without losing their scope."""

    return (
        prefix == "facts"
        and name.startswith("ansible_")
        and name not in _ANSIBLE_NON_INTERFACE_FACTS
        and isinstance(value, Mapping)
        and bool(_ANSIBLE_INTERFACE_MARKERS.intersection(value))
    )


# Produce flatten paths for this module's workflow.
def _flatten_paths(value: Any, prefix: str = "") -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    if isinstance(value, Mapping):
        if not value and prefix:
            rows.append((prefix, "object"))
        for key, child in value.items():
            name = str(key)
            if prefix.endswith("ansible_devices"):
                name = "*"
            elif _is_ansible_interface_fact(name, child, prefix):
                # Device names are dimensions, not separate semantic fields.
                # Keep one structural pattern for physical NICs, bonds, bridges,
                # VLANs, loopback, veth pairs, and other virtual interfaces.
                name = "ansible_*"
            path = f"{prefix}.{name}" if prefix else name
            rows.extend(_flatten_paths(child, path))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if not value and prefix:
            rows.append((prefix, "array"))
        for child in value:
            path = f"{prefix}.*" if prefix else "*"
            rows.extend(_flatten_paths(child, path))
    elif prefix:
        rows.append((prefix, type(value).__name__))
    return rows


# Produce redis census for this module's workflow.
async def _redis_census(config: Mapping[str, Any]) -> dict[str, Any]:
    import redis.asyncio as redis

    redis_config = dict(config.get("redis") or {})
    topology = dict(config.get("topology") or {})
    semantic = (
        ((config.get("agent") or {}).get("context_broker") or {}).get(
            "semantic_catalog"
        )
        or {}
    )
    client = redis.from_url(
        str(redis_config.get("url") or "redis://localhost:6379"),
        db=int(redis_config.get("runtime_db", 1)),
        decode_responses=True,
    )
    prefix = str(topology.get("redis_prefix") or "nerdush:topology:v1").rstrip(":")
    path_hosts: dict[str, set[str]] = defaultdict(set)
    path_types: dict[str, Counter[str]] = defaultdict(Counter)
    documents = 0
    try:
        async for key in client.scan_iter(
            match=f"{prefix}:hardware:current:*",
            count=int(semantic.get("redis_scan_count", 500)),
        ):
            if str(key).endswith(":index") or str(key).endswith(":field-catalog"):
                continue
            raw = await client.get(key)
            if not raw:
                continue
            try:
                document = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(document, Mapping):
                continue
            documents += 1
            host = str((document.get("host") or {}).get("name") or key)
            for path, type_name in _flatten_paths(document):
                path_hosts[path].add(host)
                path_types[path][type_name] += 1
        return {
            "status": "ok",
            "documents": documents,
            "fields": [
                {
                    "path": path,
                    "host_count": len(path_hosts[path]),
                    "types": dict(sorted(path_types[path].items())),
                }
                for path in sorted(path_hosts)
            ],
        }
    finally:
        await client.aclose()


# Produce checkmk census for this module's workflow.
async def _checkmk_census(config: Mapping[str, Any]) -> dict[str, Any]:
    from nerdush.checkmk import LivestatusClient, parse_perf_data

    checkmk = dict(config.get("checkmk") or {})
    client = LivestatusClient(
        str(checkmk.get("livestatus_socket") or "/var/run/live"),
        timeout_seconds=float(checkmk.get("query_timeout_seconds", 5.0)),
        max_concurrent_queries=int(checkmk.get("max_concurrent_queries", 4)),
    )
    rows = await client.query(
        "services",
        ["host_name", "description", "check_command", "perf_data"],
        limit=int(checkmk.get("semantic_census_limit", 100_000)),
    )
    metrics: dict[tuple[str, str], set[str]] = defaultdict(set)
    malformed = 0
    for row in rows:
        try:
            parsed = parse_perf_data(str(row.get("perf_data") or ""))
        except ValueError:
            malformed += 1
            continue
        for metric in parsed.values():
            metrics[(metric.name, metric.unit or "")].add(str(row.get("description") or ""))
    return {
        "status": "ok",
        "services": len(rows),
        "malformed_perf_data": malformed,
        "fields": [
            {"metric": name, "unit": unit, "service_count": len(services)}
            for (name, unit), services in sorted(metrics.items())
        ],
    }


async def _passport_capability_census(
    config: Mapping[str, Any], source: SourceTier
) -> dict[str, Any]:
    """Enumerate source capabilities actually declared by current passports."""

    import redis.asyncio as redis

    from nerdush.config import TopologySettings
    from nerdush.topology import TopologyRepository

    redis_config = dict(config.get("redis") or {})
    client = redis.from_url(
        str(redis_config.get("url") or "redis://localhost:6379"),
        db=int(redis_config.get("runtime_db", 1)),
        decode_responses=True,
    )
    repository = TopologyRepository(
        client,
        TopologySettings.model_validate(config.get("topology") or {}),
    )
    contracts: dict[tuple[str, str], set[str]] = defaultdict(set)

    # Produce tier for this module's workflow.
    def tier(candidate_source: object) -> str:
        value = str(candidate_source or "").casefold()
        if value in {"redis", "graph"}:
            return "redis"
        if value.startswith("checkmk"):
            return "checkmk"
        if "snmp" in value or "netconf" in value:
            return "snmp_netconf"
        if "ssh" in value:
            return "ssh"
        return ""

    # Produce walk for this module's workflow.
    def walk(node: Any, host: str) -> None:
        if not isinstance(node, Mapping):
            return
        if node.get("state") == "fetch" and node.get("data_path"):
            data_path = str(node["data_path"])
            for candidate in node.get("candidates") or []:
                if isinstance(candidate, Mapping) and tier(candidate.get("source")) == source:
                    contracts[(data_path, str(candidate.get("tool") or ""))].add(host)
            return
        for value in node.values():
            walk(value, host)

    try:
        passports = await repository.fleet_host_passports()
        for passport in passports:
            walk(passport, str(passport.get("host") or ""))
        return {
            "status": "capability_only",
            "note": (
                "Capabilities were read from current host passports; no fleet "
                "SNMP, NETCONF, or SSH probe was executed."
            ),
            "passports": len(passports),
            "fields": [
                {
                    "data_path": data_path,
                    "tool": tool,
                    "host_count": len(hosts),
                }
                for (data_path, tool), hosts in sorted(contracts.items())
            ],
        }
    finally:
        await client.aclose()


# Load raw config.
def _load_raw_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as stream:
        payload = yaml.safe_load(stream) or {}
    if not isinstance(payload, dict):
        raise TypeError(f"Configuration must be a mapping: {path}")
    return payload


# Produce catalog path for this module's workflow.
def _catalog_path(config_path: Path, config: Mapping[str, Any]) -> Path:
    agent = config.get("agent") or {}
    broker = agent.get("context_broker") or {} if isinstance(agent, Mapping) else {}
    semantic = broker.get("semantic_catalog") or {} if isinstance(broker, Mapping) else {}
    configured = str(semantic.get("file") or "semantic-fields.yml")
    path = Path(configured).expanduser()
    return path.resolve() if path.is_absolute() else (config_path.parent / path).resolve()


# Produce source order for this module's workflow.
def _source_order(config: Mapping[str, Any], requested: str) -> list[SourceTier]:
    if requested:
        values = [item.strip() for item in requested.split(",") if item.strip()]
    else:
        agent = config.get("agent") or {}
        broker = agent.get("context_broker") or {} if isinstance(agent, Mapping) else {}
        values = list(broker.get("evidence_source_priority") or SOURCE_TIERS)
    invalid = [item for item in values if item not in SOURCE_TIERS]
    if invalid or len(values) != len(set(values)):
        raise ValueError("sources must be unique members of " + ", ".join(SOURCE_TIERS))
    return values  # type: ignore[return-value]


async def census_environment(
    config_path: Path,
    *,
    sources: str = "",
) -> dict[str, Any]:
    """Inspect cheap sources first; never launch SNMP/NETCONF/SSH fleet probes."""

    config = _load_raw_config(config_path)
    catalog = SemanticFieldCatalog.load(_catalog_path(config_path, config))
    results: dict[str, Any] = {}
    for source in _source_order(config, sources):
        try:
            if source == "redis":
                results[source] = await _redis_census(config)
            elif source == "checkmk":
                results[source] = await _checkmk_census(config)
            else:
                results[source] = await _passport_capability_census(config, source)
        except Exception as exc:  # noqa: BLE001 - one source must not erase the census
            results[source] = {"status": "error", "error": type(exc).__name__, "detail": str(exc)}
    return {
        "schema": "nerdush-semantic-census/v1",
        "created_at": int(time.time()),
        "source_order": list(results),
        "catalog_sha256": catalog.sha256,
        "sources": results,
    }


# Produce observed paths for this module's workflow.
def _observed_paths(census: Mapping[str, Any]) -> list[str]:
    redis_result = (census.get("sources") or {}).get("redis") or {}
    return [
        str(item.get("path"))
        for item in redis_result.get("fields") or []
        if isinstance(item, Mapping) and item.get("path")
    ]


def _bootstrap_matches(
    catalog: SemanticFieldCatalog, census: Mapping[str, Any]
) -> dict[str, list[str]]:
    """Select only catalog-reviewed structural paths observed by the census.

    Matching a final leaf such as ``address``, ``model``, or ``name`` loses the
    semantic scope carried by its parent path.  Bootstrap therefore never
    infers ownership from aliases.  Each field explicitly owns its accepted
    discovery patterns in ``bootstrap_paths``.
    """

    observed = _observed_paths(census)
    matches: dict[str, list[str]] = {}
    for field_id, definition in catalog.document.fields.items():
        binding = definition.bindings.get("redis")
        if binding is None:
            continue
        selected = [
            pattern
            for pattern in binding.bootstrap_paths
            if any(fnmatchcase(path, pattern) for path in observed)
        ]
        if selected:
            matches[field_id] = sorted(set(selected))
    return matches


def _unmapped_candidates(
    catalog: SemanticFieldCatalog,
    census: Mapping[str, Any],
    matches: Mapping[str, Sequence[str]],
) -> list[dict[str, Any]]:
    """Describe unknown raw paths without inventing authoritative semantics."""

    mapped_patterns = [path for paths in matches.values() for path in paths]
    redis_result = (census.get("sources") or {}).get("redis") or {}
    candidates: list[dict[str, Any]] = []
    for item in redis_result.get("fields") or []:
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path") or "")
        if not path or any(fnmatchcase(path, pattern) for pattern in mapped_patterns):
            continue
        leaf = normalize_semantic_name(path.rsplit(".", 1)[-1])
        if not leaf or leaf == "*":
            continue
        candidates.append(
            {
                "raw_path": path,
                "suggested_field_id": f"host.discovered.{leaf}",
                "observed_types": dict(item.get("types") or {}),
                "host_count": int(item.get("host_count") or 0),
                "status": "needs_review",
            }
        )
    return candidates


# Produce atomic yaml write for this module's workflow.
def _atomic_yaml_write(path: Path, document: SemanticCatalogDocument) -> Path | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{time.time_ns()}")
        shutil.copy2(path, backup)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = yaml.dump(
        document.model_dump(
            mode="json",
            exclude_none=True,
            exclude_defaults=True,
            by_alias=True,
        ),
        Dumper=_CatalogYamlDumper,
        allow_unicode=True,
        sort_keys=False,
        width=120,
    )
    try:
        temporary.write_text(payload, encoding="utf-8")
        SemanticFieldCatalog.load(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return backup


class _CatalogYamlDumper(yaml.SafeDumper):
    """Readable YAML dumper that keeps scalar lists compact."""


# Produce represent catalog list for this module's workflow.
def _represent_catalog_list(
    dumper: yaml.SafeDumper, values: list[Any]
) -> yaml.nodes.SequenceNode:
    flow_style = all(
        not isinstance(value, (Mapping, Sequence))
        or isinstance(value, (str, bytes))
        for value in values
    )
    return dumper.represent_sequence(
        "tag:yaml.org,2002:seq",
        values,
        flow_style=flow_style,
    )


_CatalogYamlDumper.add_representer(list, _represent_catalog_list)


# Merge bootstrap paths.
def _merge_bootstrap_paths(
    catalog: SemanticFieldCatalog, matches: Mapping[str, Sequence[str]]
) -> SemanticCatalogDocument:
    document = catalog.document.model_copy(deep=True)
    for field_id, paths in matches.items():
        binding = document.fields[field_id].bindings.get("redis")
        if binding is None:
            continue
        binding.result_paths = list(dict.fromkeys([*binding.result_paths, *paths]))
    return document


# Produce parser for this module's workflow.
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m nerdush.semantic_catalog")
    parser.add_argument(
        "--config",
        default=os.environ.get("NERDUSH_CONFIG") or str(Path(__file__).resolve().parents[1] / "config.yml"),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="copy the shipped default catalog")
    init.add_argument("--output", default="")
    init.add_argument("--force", action="store_true")
    sub.add_parser("validate", help="validate and hash the configured catalog")
    explain = sub.add_parser("explain", help="resolve one alias and print its contract")
    explain.add_argument("field")
    census = sub.add_parser("census", help="inspect available fields without modifying files")
    census.add_argument("--sources", default="")
    bootstrap = sub.add_parser("bootstrap", help="propose or apply high-confidence Redis paths")
    bootstrap.add_argument("--sources", default="")
    bootstrap.add_argument("--write", action="store_true")
    bootstrap.add_argument(
        "--output",
        default="",
        help=(
            "write the generated catalog to this path instead of modifying the "
            "configured catalog; requires --write"
        ),
    )
    bootstrap.add_argument("--write-raw-redis", action="store_true")
    return parser


# Run the requested value.
async def _run(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser().resolve()
    config = _load_raw_config(config_path)
    path = _catalog_path(config_path, config)
    if args.command == "init":
        output = Path(args.output).expanduser().resolve() if args.output else path
        if output.exists() and not args.force:
            raise FileExistsError(f"refusing to overwrite {output}; use --force")
        source = SemanticFieldCatalog.default_path()
        if output == source:
            SemanticFieldCatalog.load(source)
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, output)
            SemanticFieldCatalog.load(output)
        print(json.dumps({"status": "initialized", "path": str(output)}, ensure_ascii=False))
        return 0
    catalog = SemanticFieldCatalog.load(path)
    if args.command == "validate":
        print(json.dumps({
            "status": "valid",
            "path": str(path),
            "fields": len(catalog.document.fields),
            "aliases": len(catalog._aliases),
            "catalog_version": catalog.catalog_version,
            "sha256": catalog.sha256,
        }, ensure_ascii=False, indent=2))
        return 0
    if args.command == "explain":
        explanation = catalog.explain(args.field)
        if explanation is None:
            print(json.dumps({"error": "unknown_semantic_field", "field": args.field}, ensure_ascii=False))
            return 2
        print(json.dumps(explanation, ensure_ascii=False, indent=2))
        return 0
    census = await census_environment(config_path, sources=args.sources)
    if args.command == "census":
        print(json.dumps(census, ensure_ascii=False, indent=2))
        return 0
    matches = _bootstrap_matches(catalog, census)
    candidates = _unmapped_candidates(catalog, census, matches)
    output: dict[str, Any] = {
        "status": "written" if args.write else "dry_run",
        "catalog": str(path),
        "matched_fields": matches,
        "matched_path_count": sum(len(paths) for paths in matches.values()),
        "unmapped_candidates": candidates,
        "unmapped_candidate_count": len(candidates),
        "census": census,
    }
    if args.write_raw_redis and not args.write:
        raise ValueError("--write-raw-redis requires the explicit --write flag")
    if args.output and not args.write:
        raise ValueError("--output requires the explicit --write flag")
    if args.write:
        redis_status = str(
            ((census.get("sources") or {}).get("redis") or {}).get("status") or ""
        )
        if redis_status != "ok":
            raise ValueError(
                "refusing to write because the Redis census did not complete successfully"
            )
        merged_document = _merge_bootstrap_paths(catalog, matches)
        merged_catalog = SemanticFieldCatalog(merged_document)
        write_path = (
            Path(args.output).expanduser().resolve() if args.output else path
        )
        output["output_catalog"] = str(write_path)
        if merged_catalog.sha256 == catalog.sha256 and write_path == path:
            output["status"] = "unchanged"
            output["backup"] = None
            output["catalog_sha256"] = catalog.sha256
        else:
            backup = _atomic_yaml_write(write_path, merged_document)
            output["backup"] = str(backup) if backup else None
            output["catalog_sha256"] = SemanticFieldCatalog.load(write_path).sha256
    if args.write_raw_redis:
        import redis.asyncio as redis

        redis_config = dict(config.get("redis") or {})
        semantic = ((config.get("agent") or {}).get("context_broker") or {}).get("semantic_catalog") or {}
        key = str(semantic.get("raw_catalog_key") or "nerdush:semantic-fields:raw:v1")
        client = redis.from_url(
            str(redis_config.get("url") or "redis://localhost:6379"),
            db=int(redis_config.get("runtime_db", 1)),
            decode_responses=True,
        )
        try:
            await client.set(key, json.dumps(census, ensure_ascii=False, separators=(",", ":")))
        finally:
            await client.aclose()
        output["raw_catalog_redis_key"] = key
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


# Run the command-line entry point for this module.
def main(argv: Sequence[str] | None = None) -> int:
    try:
        return asyncio.run(_run(_parser().parse_args(argv)))
    except (OSError, TypeError, ValueError) as exc:
        print(f"semantic catalog error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
