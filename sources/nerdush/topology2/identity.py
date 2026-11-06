"""Allocate graph-local asset keys and resolve observed LLDP identity evidence.

UUID and serial priority belongs to host registration. This module only chooses
which physical MAC may be used when those anchors are unavailable. Selection is
independent of source row order, link state and the numerical value of a MAC.
"""

from __future__ import annotations

import re
import hashlib
import secrets
import base64
import binascii
import json
import ipaddress
from dataclasses import dataclass, field
from typing import Any

from .normalization import normalize, normalize_mac
from .schema import Declaration


def _scalar_key(value):
    """Keep text, integer and boolean identifiers in distinct namespaces."""
    if type(value) not in {str, int, bool} or value == "":
        raise ValueError("identity components require nonempty text, integers or booleans")
    return type(value).__name__, value


def host_identity_evidence(host):
    """Read the existing Host history anchors from this exact observation."""
    from .query_common import member
    server = member(member(host, "hardware"), "server")
    return {"product_uuid": member(server, "product_uuid") or "", "serial": member(server, "serial") or ""}


@dataclass(frozen=True, slots=True, eq=False)
class EntityReference:
    """An exact typed reference, independent of names and transport locators.

    Native references omit generation. Weak references are explicitly bounded
    to the graph generation that observed them. Encoding preserves component
    names, types and boundaries; equal native evidence never merges records.
    """

    kind: str
    scope: tuple
    key: tuple
    generation: str | None = None
    token: str = field(init=False)

    def __post_init__(self):
        if not isinstance(self.kind, str) or not self.kind or not self.key:
            raise ValueError("entity reference requires kind and key")
        if self.generation is not None and (not isinstance(self.generation, str) or not self.generation):
            raise ValueError("invalid entity reference generation")
        for name in ("scope", "key"):
            pairs = getattr(self, name)
            if (not isinstance(pairs, tuple) or any(not isinstance(p, tuple) or len(p) != 2 for p in pairs)
                    or any(not isinstance(k, str) or not k for k, _ in pairs)
                    or len({k for k, _ in pairs}) != len(pairs)):
                raise ValueError("identity components require unique named parts")
            for _, value in pairs:
                _scalar_key(value)
            object.__setattr__(self, name, tuple(sorted(pairs)))
        raw = json.dumps(self.as_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        object.__setattr__(self, "token", "entity:v1:" + base64.urlsafe_b64encode(raw).decode().rstrip("="))

    def as_dict(self):
        """Return the versioned wire contract without copying a graph payload."""
        result = {"version": 1, "kind": self.kind, "scope": dict(self.scope), "key": dict(self.key)}
        if self.generation is not None:
            result["generation"] = self.generation
        return result

    @classmethod
    def from_dict(cls, value):
        """Reject unknown fields, unsupported versions and incomplete keys."""
        if (not isinstance(value, dict) or set(value) - {"version", "kind", "scope", "key", "generation"}
                or type(value.get("version")) is not int or value["version"] != 1
                or not isinstance(value.get("scope"), dict) or not isinstance(value.get("key"), dict)):
            raise ValueError("invalid entity reference")
        return cls(value.get("kind"), tuple(value["scope"].items()), tuple(value["key"].items()), value.get("generation"))

    @classmethod
    def parse(cls, token):
        """Decode only the explicit versioned reference format."""
        if not isinstance(token, str) or not token.startswith("entity:v1:"):
            raise ValueError("invalid entity reference prefix")
        encoded = token[len("entity:v1:"):]
        try:
            raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
            result = cls.from_dict(json.loads(raw))
        except (ValueError, TypeError, KeyError, UnicodeDecodeError, binascii.Error, RecursionError) as exc:
            raise ValueError("invalid entity reference encoding") from exc
        if result.token != token:
            raise ValueError("noncanonical entity reference")
        return result

    def __hash__(self):
        return hash(self.token)

    def __eq__(self, other):
        return isinstance(other, EntityReference) and self.token == other.token


def _locator_value(value, mode):
    if mode == "exact":
        return value
    if not isinstance(value, str):
        return None
    if mode in {"dns", "legacy"}:
        return value.strip().casefold().rstrip(".")
    if mode == "casefold":
        return value.casefold()
    if mode == "mac":
        return normalize_mac(value)
    if mode == "ip":
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return None
    raise ValueError("unknown identity locator normalization")


def _identity_operand(record, owner, path):
    """Read validated static fields and enclosing keys without virtual Live."""
    from .query_common import member

    parts = path.split(".")
    if parts[0] == "host" and not hasattr(type(record), "host"):
        record, parts = owner.host, parts[1:]
    elif parts[0] == "parent":
        while parts and parts[0] == "parent":
            owner, parts = owner.parent, parts[1:]
        record = owner.record if owner else None
    elif len(parts) > 1 and (ancestor := owner.ancestor(parts[0])) is not None:
        owner, record, parts = ancestor, ancestor.record, parts[1:]
    if parts == ["key"] and not hasattr(type(record), "key"):
        return owner.key if owner else None
    for part in parts:
        record = member(record, part)
    return record


@dataclass(slots=True)
class EntityIndex:
    """Derived postings inside GraphIndexes, pointing at its canonical row slots."""

    references: dict = field(default_factory=dict)  # token -> set[(scope path, row)]
    by_address: dict = field(default_factory=dict)  # row slot -> EntityReference
    by_record: dict = field(default_factory=dict)   # id(canonical record) -> row slots
    locators: dict = field(default_factory=dict)
    normalizers: dict = field(default_factory=dict)
    scopes: dict = field(default_factory=dict)

    def add_locator(self, kind, namespace, mode, value, address, *, normalized=False):
        value = value if normalized else _locator_value(value, mode)
        if value is None or value == "":
            return
        tagged = _scalar_key(value)
        self.normalizers.setdefault((kind, namespace), set()).add(mode)
        self.locators.setdefault((kind, namespace, mode, tagged), set()).add(address)

    def lookup(self, selector, *, kind=None, namespace=None, scope=None):
        """Intersect typed locator/scope postings; never fall back to a scan."""
        if isinstance(selector, EntityReference) or isinstance(selector, str) and selector.startswith("entity:v1:"):
            reference = selector if isinstance(selector, EntityReference) else EntityReference.parse(selector)
            if kind is not None and kind != reference.kind:
                return []
            kind = reference.kind
            candidates = set(self.references.get(reference.token, ()))
        else:
            if not isinstance(kind, str) or not kind:
                raise ValueError("locator lookup requires an entity kind")
            if namespace is None:
                namespace = "reference" if kind == "Host" else "name"
            selectors = selector if isinstance(selector, dict) else {namespace: selector}
            if not selectors:
                raise ValueError("empty identity selector")
            candidates = None
            for name, value in selectors.items():
                if not isinstance(name, str):
                    raise ValueError("invalid locator namespace")
                _scalar_key(value)
                matches = set()
                for mode in self.normalizers.get((kind, name), ()):
                    normalized = _locator_value(value, mode)
                    if normalized is not None and normalized != "":
                        matches.update(self.locators.get((kind, name, mode, _scalar_key(normalized)), ()))
                candidates = matches if candidates is None else candidates & matches
        if scope is not None:
            if not isinstance(scope, dict):
                raise ValueError("identity scope must be a mapping")
            for label, value in scope.items():
                candidates.intersection_update(self.scopes.get((kind, label, _scalar_key(value)), ()))
        return sorted(candidates or ())

    def tokens_for(self, record):
        """Expose exact refs without treating equal records as the same object."""
        return sorted({self.by_address[address].token for address in self.by_record.get(id(record), ())})

    def report(self):
        return {"records": len(self.by_address), "references": len(self.references),
                "locator_postings": len(self.locators), "scope_postings": len(self.scopes)}


def build_entity_index(bundle, declaration, host_references, *, cancel=None, snapshot=None):
    """Stage exact references and scoped locators from the already indexed rows."""
    from .indexes import check_cancel

    policies = declaration.identity.get("entities", {})
    if not policies:
        return None
    result, hosts = EntityIndex(), {}
    from .indexes import read_field
    context = {label: read_field(snapshot, path) for label, path in declaration.identity.get("context", {}).items()}
    context_complete = all(value is not None and value != "" for value in context.values())
    context = {label: value for label, value in context.items() if value is not None and value != ""}
    for path, policy in policies.items():
        indexed = bundle.scopes[path]
        for row, (record, owner) in enumerate(indexed.rows):
            check_cancel(cancel)
            address = (path, row)
            scope = {**context, **{label: _identity_operand(record, owner, field) for label, field in policy["scope"].items()}}
            key = {field: _identity_operand(record, owner, field) for field in policy["key"]}
            complete = all(v is not None and v != "" for v in [*scope.values(), *key.values()])
            complete = complete and (policy["stability"] == "generation" or context_complete)
            if not complete:
                # Missing native evidence keeps the object addressable in this
                # generation; collection keys retain typed component boundaries.
                key = {"$path": path}
                current, depth = owner, 0
                while current is not None:
                    if current.key is not None:
                        key[f"$owner.{depth}"] = current.key
                    current, depth = current.parent, depth + 1
            scope = {k: v for k, v in scope.items() if v is not None and v != ""}
            generation = None if complete and policy["stability"] == "native" else bundle.identity_generation
            reference = EntityReference(indexed.kind, tuple(scope.items()), tuple(key.items()), generation)
            result.by_address[address] = reference
            result.references.setdefault(reference.token, set()).add(address)
            result.by_record.setdefault(id(record), set()).add(address)
            for label, value in scope.items():
                result.scopes.setdefault((indexed.kind, label, _scalar_key(value)), set()).add(address)
            if indexed.kind == "Host":
                hosts.setdefault(record.asset, set()).add(address)
            for namespace, locator in policy["locators"].items():
                for field_path in locator["fields"]:
                    value = _identity_operand(record, owner, field_path)
                    values = value if isinstance(value, (list, tuple, set, frozenset)) else (value,)
                    for item in values:
                        if item is not None:
                            result.add_locator(indexed.kind, namespace, locator["normalize"], item, address)
    # Host compatibility views and typed Host lookup consume exactly the same
    # evidence, including DNS freshness and confirmed transport addresses.
    for value, assets in host_references.items():
        check_cancel(cancel)
        for asset in assets:
            for address in hosts.get(asset, ()):
                result.add_locator("Host", "reference", "legacy", value, address, normalized=True)
    return result


def build_reference_links(bundle, declaration, *, cancel=None):
    """Index exact cross-domain links once alongside the canonical identity index."""
    from .indexes import check_cancel
    from .query_common import member
    if bundle.entities is None:
        return
    for link in declaration.reference_links:
        path, relation, field = link["path"], link["relationship"], link["field"]
        for row, (record, _) in enumerate(bundle.scopes[path].rows):
            check_cancel(cancel)
            source = (path, row)
            values = member(record, field)
            for ordinal, token in enumerate(values if isinstance(values, (list, tuple)) else [values] if values else []):
                try:
                    reference = EntityReference.parse(token)
                    targets = bundle.entities.lookup(reference, kind=link["target"])
                    code = "ambiguous_entity_reference" if len(targets) > 1 else "unresolved_entity_reference"
                    source_scope = dict(bundle.entities.by_address[source].scope)
                    if len(targets) == 1 and any(source_scope.get(label) is None
                            or source_scope[label] != dict(reference.scope).get(label) for label in link.get("same_scope", ())):
                        targets, code = [], "entity_reference_scope_mismatch"
                except (ValueError, TypeError):
                    targets, code = [], "invalid_entity_reference"
                if len(targets) != 1:
                    issue = {"source": "topology", "stage": "resolve", "code": code,
                             "field": field, "relationship": relation, "candidate_count": len(targets)}
                    bundle.reference_link_issues.setdefault((source, relation, "out"), []).append(issue)
                    for target in targets:
                        bundle.reference_link_issues.setdefault((target, relation, "in"), []).append(issue)
                    continue
                target = targets[0]
                edge = (source, target, field, ordinal)
                bundle.reference_links.setdefault((source, relation, "out"), []).append(edge)
                bundle.reference_links.setdefault((target, relation, "in"), []).append(edge)


def unique_asset(candidate: str, occupied) -> str:
    """Reserve no external state: salt a colliding key until this graph is unique.

    Two source hosts can report the same UUID, serial or MAC. Keep both records
    rather than interpreting equal hardware evidence as proof they are one host.
    Random material exists only during allocation; no salt/checkpoint is saved.
    """
    asset = candidate
    while asset in occupied:
        material = candidate + ":salt=" + secrets.token_hex(32)
        asset = "asset:sha256:" + hashlib.sha256(material.encode()).hexdigest()
    return asset


def check_assets(snapshot) -> None:
    """Verify every graph key matches its host and no host ID is duplicated."""
    seen = set()
    for key, host in snapshot.hosts.items():
        if key != host.asset or host.asset in seen:
            raise ValueError("topology2 asset keys must be unique and match their hosts")
        seen.add(host.asset)


def hardware_asset_references(host, declaration):
    """Resolve earlier hardware-derived keys after stronger evidence becomes available.

    These are derived lookup postings, never a name-based identity merge or a
    persisted asset store. Shared evidence deliberately yields ambiguous refs.
    """
    from uuid import UUID
    from .collectors import _digest, usable
    from .records import to_mapping

    hardware = getattr(host, "hardware", None)
    if hardware is None:
        return set()
    server = to_mapping(getattr(hardware, "server", None)) or {}
    chassis = to_mapping(getattr(hardware, "chassis", None)) or {}
    references = set()
    if usable(server.get("product_uuid")):
        try:
            value = UUID(server["product_uuid"])
            if value.int not in {0, (1 << 128) - 1}:
                references.add(_digest(f"uuid={value}"))
        except ValueError:
            pass
    for serial in (server.get("serial"), chassis.get("serial")):
        if usable(serial):
            references.add(_digest(f"serial={serial.strip()}"))
    selected = select_identity_port(to_mapping(getattr(hardware, "ports", None)) or {},
        platform=getattr(host, "platform", ""), declaration=declaration)
    if selected:
        references.add(_digest(f"base_mac={selected.mac}"))
    return references


@dataclass(frozen=True, slots=True)
class IdentityPort:
    """The selected physical observation, kept so registration can explain its ID."""

    name: str
    mac: str
    index: int | None


def _natural_name(name: str) -> tuple:
    """Order numbered names numerically, so nic2 precedes nic10."""

    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
                 for part in re.split(r"(\d+)", name))


def select_identity_port(
    ports: dict[str, Any], *, platform: str = "", declaration: Declaration | None = None,
) -> IdentityPort | None:
    """Choose the first usable physical card, preferring Junos management NICs.

    Recheck schema classification instead of trusting a caller's physical label:
    VLANs, bridges, aggregates and internal interfaces cannot identify a host.
    Missing/malformed indexes sort after positive indexes. Names break ties and
    provide a deterministic fallback; MAC values never decide which card wins.
    A link being down does not change its eligibility.
    """

    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    policy = declaration.identity.get("mac_anchor", {})
    preferred = policy.get("preferred_interfaces", {}).get(platform, [])
    order = policy.get("order", ["snmp_index", "natural_name"])
    candidates: list[IdentityPort] = []
    for name, port in ports.items():
        if not isinstance(name, str) or not isinstance(port, dict):
            continue
        if port.get("kind") not in {None, "physical"}:
            continue
        classification = normalize({"name": name}, "Interface", declaration,
                                   source="checkmk.interface", platform=platform)
        if classification.key != name or classification.value.get("kind") != "physical":
            continue
        mac = normalize_mac(port.get("mac"))
        if mac is None:
            continue
        index = port.get("snmp_index")
        candidates.append(IdentityPort(name, mac, index if type(index) is int and index > 0 else None))

    def rank(port: IdentityPort) -> tuple:
        """Apply platform preference before the declared physical-card ordering."""

        preference = next((i for i, pattern in enumerate(preferred)
                           if re.fullmatch(pattern, port.name)), len(preferred))
        fields = {
            "snmp_index": (port.index is None, port.index or 0),
            "natural_name": _natural_name(port.name),
        }
        return (preference, *(fields[field] for field in order), port.name)

    return min(candidates, key=rank) if candidates else None


def lldp_assets(observation, references, snapshot):
    """Intersect known LLDP locators in the existing generation identity index.

    Unknown advertised names (including NIC product names) supply no identity.
    A port MAC is also a host locator, but only a complete unicast MAC qualifies;
    interface names and bare numbers never enter the host-name namespace.
    Known conflicting locators deliberately produce no candidate.
    """
    from .query_common import member
    from .dns_enrichment import reference_is_current

    evidence = []
    for field_name, namespace in (("system", "by_name"), ("management_address", "by_ip"),
                             ("chassis_id", "by_mac"), ("port", "by_mac")):
        value = member(observation, field_name)
        if namespace == "by_mac":
            value = normalize_mac(value)
        if not value:
            continue
        key = str(value).strip().casefold().rstrip(".")
        registry = references.get(namespace, {})
        matches = set(registry.get(key, ()))
        # The canonical reverse index includes every case variant. An exact
        # namespace hit must not hide another host posted as e.g. SWITCH/ switch.
        canonical = snapshot.by_reference.get(key, set())
        if snapshot.indexes is None or not canonical.issubset(matches):
            for reference, assets in registry.items():
                if str(reference).casefold().rstrip(".") == key:
                    matches.update(assets)
        if matches:
            # Expired DNS/discovery-only locators cannot override retained IDs.
            matches = {asset for asset in matches if asset in snapshot.hosts and
                reference_is_current(snapshot.hosts[asset], key,
                    snapshot.connection_targets.get(asset, {}).get("address"))}
            if matches:
                evidence.append(matches)
    return set.intersection(*evidence) if evidence else set()

