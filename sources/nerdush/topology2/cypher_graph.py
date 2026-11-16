"""Expose a pinned topology generation as typed Cypher nodes and relationships.

No second database or copied inventory is introduced. Nodes hold references to
resident records, containment relationships come from the authoritative schema,
and label/equality lookups consume the generation's existing scope indexes.
Source patches are reachable explicitly but do not inflate canonical inventory
label scans. Resolved LLDP edges require unique host AND port evidence.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from copy import deepcopy
from difflib import get_close_matches

from .query_common import QueryError, member, plain
from .query_schema import collection_type


@dataclass(frozen=True, eq=False)
class Node:
    """Stable query-local identity plus a reference to one declared record."""
    uid: tuple
    kind: str
    value: object
    key: object = None
    path: str = ""
    host: object = None
    origin: tuple | None = None
    projection: bool = False
    external_identity: tuple[str, str] | None = None
    reference_path: tuple = ()
    reference_bindings: dict | None = None
    address: tuple | None = None

    def __hash__(self):
        """Distinct/grouping compares graph identities rather than mutable records."""
        return hash(self.uid)

    def __eq__(self, other):
        """Two wrappers of the same graph location denote the same node."""
        return isinstance(other, Node) and self.uid == other.uid


@dataclass(frozen=True, eq=False)
class Relationship:
    """One directed edge with optional retained evidence properties."""
    start: Node
    end: Node
    type: str
    key: object = None
    value: object = field(default_factory=dict)

    @property
    def uid(self):
        """Separate parallel observations without relying on source values as IDs."""
        return self.start.uid, self.type, self.end.uid, self.key

    def __hash__(self):
        """Allow relationship identity in paths and DISTINCT results."""
        return hash(self.uid)

    def __eq__(self, other):
        """Preserve relationship uniqueness independently from node uniqueness."""
        return isinstance(other, Relationship) and self.uid == other.uid


@dataclass(frozen=True)
class GraphPath:
    """A complete path value, including every traversed node and edge."""
    nodes: tuple[Node, ...]
    relationships: tuple[Relationship, ...]


ALIASES = {
    "HAS_PORT": ("Host", ("hardware", "ports"), "Port"),
    "HAS_INTERFACE": ("Host", ("network", "interfaces"), "Interface"),
    "HAS_DISK": ("Host", ("hardware", "disks"), "Disk"),
    "HAS_GPU": ("Host", ("hardware", "gpus"), "Gpu"),
    "HAS_ZFS_POOL": ("Host", ("storage", "zfs"), "ZfsPool"),
    "HAS_SOURCE": ("Host", ("sources",), "SourceEvidence"),
    "HAS_SERVICE": ("Host", ("services",), "Service"),
}

SEMANTIC_LABEL_FIELDS = {
    "ConfiguredRelation": "configured_relations",
    "SemanticHost": "hosts",
    "SemanticStorageFact": "storage",
    "SemanticNfsMount": "nfs_mounts",
    "SemanticNfsExport": "nfs_exports",
    "SemanticGpu": "gpus",
    "SemanticPlacement": "placements",
    "SemanticDependency": "dependencies",
    "SemanticLink": "links",
    "SemanticSubnetAttachment": "subnets",
}


class GraphSchema:
    """Derive label and relationship contracts from the same typed graph schema."""

    def __init__(self, schema):
        """Build schema-only descriptors, including explicitly documented shortcuts."""
        if not hasattr(schema, "declaration"):
            from types import SimpleNamespace
            from .query_schema import QuerySchema
            schema = QuerySchema(SimpleNamespace(declaration=schema))
        self.schema, self.kinds = schema, deepcopy(schema.kinds)
        self.relationships = {}
        self.entry_keys = {}
        for owner, definition in self.kinds.items():
            for name, spec in definition.get("fields", {}).items():
                declared = spec["type"].removesuffix("?")
                coll = collection_type(declared)
                child = coll[1] if coll else declared
                if coll and child in self.kinds:
                    self.entry_keys.setdefault(child, set()).add("str" if coll[0] == "map" else "int")
                if child in self.kinds and child != "AssetSet":
                    self.relationships.setdefault("HAS_" + name.upper(), []).append((owner, (name,), child))
        for name, (owner, path, child) in ALIASES.items():
            if owner in self.kinds and child in self.kinds:
                self.relationships.setdefault(name, []).append((owner, path, child))
        self.relationships["LLDP"] = [("Port", (), "Port"), ("Interface", (), "Interface")]
        self.relationships["IN_SUBNET"] = [("Interface", (), "Subnet")]
        self.reference_links = getattr(schema.declaration, "reference_links", ())
        self.reference_types = {link["relationship"] for link in self.reference_links}
        for link in self.reference_links:
            owner = schema.root_kind(link["path"].split("."))
            self.relationships.setdefault(link["relationship"], []).append((owner, (), link["target"]))
        if "ConfiguredRelation" in self.kinds:
            self.relationships["CONFIGURED_FOR"] = [("ConfiguredRelation", (), "Host")]
            self.relationships["PROVIDES_CONFIG"] = [("Host", (), "ConfiguredRelation")]

    def label(self, name):
        """Reject an unknown label before an empty graph could hide the error."""
        if name not in self.kinds:
            suggestions = get_close_matches(name, self.kinds, n=3)
            raise QueryError(f"unknown_label: {name}; suggestions={suggestions}")
        return name

    def field(self, kind, name):
        """Check a declared field, keeping absent values separate from invalid names."""
        if name.startswith("_"):
            raise QueryError("private_fields_unavailable")
        fields = self.kinds.get(kind, {}).get("fields", {})
        if name == "key" and name not in fields:
            types = self.entry_keys.get(kind, set())
            return next(iter(types)) if len(types) == 1 else "unknown"
        if name not in fields:
            suggestions = get_close_matches(name, fields, n=4)
            available = sorted({*fields, "key"})
            hint = ("use the listed saved-projection fields; this query-local row type is not a topology label"
                    if self.kinds.get(kind, {}).get("projection_record")
                    else f"use CALL topology.schema('{kind}')")
            raise QueryError(f"unknown_field: {kind}.{name}; suggestions={suggestions}; available={available}; {hint}")
        declared = fields[name]["type"].removesuffix("?")
        collection = collection_type(declared)
        # Typed maps are exposed as entry lists with a stable .key property.
        return f"list[{collection[1]}]" if collection and collection[1] in self.kinds else declared

    def catalogue(self):
        """Publish complete generated label, field and relationship information."""
        from .query_schema import QuerySchema
        exposed = object.__new__(QuerySchema)
        exposed.kinds, exposed.scalars = self.document()["kinds"], self.schema.scalars
        exposed.declaration = self.schema.declaration
        lines = [exposed.model_catalogue(), "CYPHER RELATIONSHIPS (start -[:TYPE]-> end; field path):"]
        for name in sorted(self.relationships):
            for owner, path, child in self.relationships[name]:
                lines.append(f"{owner} -[:{name}]-> {child}" + (" via " + ".".join(path) if path else " (resolved reference)"))
        return "\n".join(lines)

    def document(self, kinds=None):
        """Publish Cypher types, keeping native storage declarations separately."""
        result = self.schema.document(kinds)
        result = deepcopy(result)
        for kind, definition in result["kinds"].items():
            if "key" not in definition["fields"]:
                definition["fields"]["key"] = {"type": self.field(kind, "key"), "virtual": True,
                    "description": "Owner-local collection key (string map key or integer list index); not a global identity. A single nested record has no collection key."}
            for name, spec in definition["fields"].items():
                if spec.get("virtual"):
                    continue
                native = spec["type"]
                exposed = self.field(kind, name)
                if exposed != native.removesuffix("?"):
                    spec["storage_type"] = native
                    spec["type"] = exposed + ("?" if native.endswith("?") else "")
                    spec["entry_key"] = "key"
        result["roots"] = result["kinds"].get("Snapshot", {}).get("fields", result["roots"])
        return result


class GraphView:
    """Lazily wrap resident records and reuse their generation-local indexes."""

    def __init__(self, snapshot, schema, budget):
        """Pin records, schema and work deadline for the complete query pipeline."""
        self.snapshot, self.schema, self.budget = snapshot, schema, budget
        self.nodes, self.labels, self.outgoing, self.incoming = {}, {}, {}, {}
        self.issues, self.metrics, self._lldp_ready = [], {"indexed_fields": [], "label_access": {}}, False
        self._reference_issues = {}
        self._reference_peers = {}
        self.root = self.node("Snapshot", snapshot, (), None, "", None, address=())

    def node(self, kind, value, uid, key=None, path="", host=None, origin=None, external_identity=None,
             reference_path=(), reference_bindings=None, address=None):
        """Reuse wrappers by location, never by possibly shared MAC/IP/name values."""
        if value is None:
            return None
        if origin is None and address is not None:
            uid = ("resident", id(host) if host is not None else id(self.snapshot), kind, address)
        elif origin is None and host is not None:
            uid = ("resident", id(host), kind, path)
        elif origin is None:
            uid = ("resident", kind, id(value), key)
        if uid not in self.nodes:
            self.nodes[uid] = Node(uid, kind, value, key, path, host, origin,
                                   bool(self.schema.kinds.get(kind, {}).get("projection_record")), external_identity,
                                   reference_path, reference_bindings, address)
        return self.nodes[uid]

    def property(self, value, name):
        """Read schema-declared properties and expand typed child collections."""
        self.budget.check()
        if name.startswith("_"):
            raise QueryError("private_fields_unavailable")
        if isinstance(value, Node):
            if name == "key" and name not in self.schema.kinds.get(value.kind, {}).get("fields", {}):
                return value.key
            spec = self.schema.kinds.get(value.kind, {}).get("fields", {}).get(name)
            if spec is None:
                self.schema.field(value.kind, name)
            if spec.get("alias_of"):
                return self.property(value, spec["alias_of"])
            raw = member(value.value, name)
            declared = spec["type"].removesuffix("?")
            collection = collection_type(declared)
            child_kind = collection[1] if collection else declared
            if child_kind not in self.schema.kinds or child_kind == "AssetSet":
                return raw
            if raw is None:
                return None
            values = raw.items() if collection and isinstance(raw, dict) else enumerate(raw) if collection else [(None, raw)]
            result = []
            for key, item in values:
                self.budget.check()
                if item is None:
                    continue
                if isinstance(item, Node) and item.kind == child_kind:
                    result.append(item)
                    continue
                host = item if child_kind in {"Host", "MonitoringTarget"} else value.host
                address = (*(value.address or ()), name, key) if collection else (*(value.address or ()), name)
                if child_kind in {"Host", "MonitoringTarget"}:
                    address = ()
                path = ".".join(x for x in (value.path, name, str(key) if collection else "") if x)
                if value.kind == "Snapshot" and child_kind in {"Host", "MonitoringTarget"}:
                    path = ""
                bundle = getattr(self.snapshot, "indexes", None)
                if value.origin is None and bundle is not None and bundle.semantic is not None:
                    host = bundle.semantic.owners.get(path, host)
                uid = (*value.uid, name, key) if collection else (*value.uid, name)
                reference_path = (*value.reference_path, name, key) if collection else (*value.reference_path, name)
                identity = None
                if value.reference_bindings is not None:
                    from .retained_values import validated_identity
                    identity = validated_identity(child_kind, value.reference_bindings.get(reference_path))
                result.append(self.node(child_kind, item, uid, key, path, host, value.origin,
                                        identity, reference_path, value.reference_bindings, address))
            return result if collection else result[0] if result else None
        if isinstance(value, Relationship):
            return member(value.value, name)
        if isinstance(value, dict):
            return value.get(name)
        if value is None:
            return None
        raise QueryError(f"property_requires_record: {name}")

    def canonical_origins(self, node, field):
        """Resolve derived operands through this generation's construction lineage."""
        field = self.schema.kinds.get(node.kind, {}).get("fields", {}).get(field, {}).get("alias_of", field)
        bundle = getattr(self.snapshot, "indexes", None)
        semantic = getattr(bundle, "semantic", None)
        origins = getattr(semantic, "origins", {})
        if node.path in origins:
            return origins.get(node.path + "." + field, origins[node.path])
        path = ".".join(part for part in (node.path, field) if part)
        if node.host is None:
            return ()
        from .source_views import owner_key
        return ((owner_key(self.snapshot, node.host), path),)

    def selected_record_origins(self, node, field):
        """Resolve native child fields through their exact canonical ancestors.

        Native domains have no Host ancestor. Their selected-field Resolution
        can belong to an enclosing resource rather than every nested record.
        Addresses preserve collection keys exactly, including dots in map keys;
        display paths and similarly named sibling records cannot supply origins.
        """
        from .source_views import record_origins

        field = self.schema.kinds.get(node.kind, {}).get("fields", {}).get(field, {}).get("alias_of", field)
        direct = tuple(record_origins(node.value, field))
        if (direct or node.address is None
                or field and (field not in self.schema.kinds.get(node.kind, {}).get("fields", {})
                              or member(node.value, field) is None)):
            return direct
        record, ancestors = self.snapshot, [(self.snapshot, 0)]
        for offset, key in enumerate(node.address, 1):
            self.budget.check()
            if isinstance(record, dict):
                record = record.get(key)
            elif isinstance(record, (list, tuple)) and type(key) is int and 0 <= key < len(record):
                record = record[key]
            else:
                record = member(record, key) if isinstance(key, str) else None
            if record is None:
                return ()
            ancestors.append((record, offset))
        if record is not node.value:
            return ()
        for ancestor, offset in reversed(ancestors[:-1]):
            path = ".".join(str(part) for part in (*node.address[offset:], field) if part != "")
            selected = tuple(record_origins(ancestor, path))
            if selected:
                return selected
        return ()

    def descendants(self, node, path):
        """Follow a declared shortcut while preserving individual child identities."""
        values = [node]
        for name in path:
            children = []
            for value in values:
                selected = self.property(value, name)
                children.extend(selected if isinstance(selected, list) else [selected] if selected is not None else [])
            values = children
        return values

    @staticmethod
    def canonical(path):
        """Exclude source copies from unbound canonical inventory label scans."""
        return not any(part in {"sources", "extensions", "resolution"} for part in path.split("."))

    def label_paths(self, label, canonical_only):
        """Prove whole-label index coverage from declared paths, not observed rows."""
        def children(kind):
            for name, spec in self.schema.kinds.get(kind, {}).get("fields", {}).items():
                if canonical_only and not self.canonical(name):
                    continue
                declared = spec["type"].removesuffix("?")
                collection = collection_type(declared)
                child = collection[1] if collection else declared
                if child in self.schema.kinds and child != "AssetSet":
                    yield name, child

        def reachable(kind, parents=frozenset()):
            if kind == label:
                return True
            return kind not in parents and any(reachable(child, parents | {kind}) for _, child in children(kind))

        paths, recursive = set(), False
        def visit(kind, path="", parents=frozenset()):
            nonlocal recursive
            self.budget.check()
            if not reachable(kind):
                return
            if kind in parents:
                recursive = True
                return
            if kind == label:
                paths.add(path)
            for name, child in children(kind):
                visit(child, ".".join(part for part in (path, name) if part), parents | {kind})
        visit("Snapshot")
        return None if recursive else paths, reachable

    def scan(self, label=None):
        """Consume ready scope indexes; fallback traverses only declared typed records."""
        key = label or "*"
        if key in self.labels:
            return self.labels[key]
        if label is not None:
            self.schema.label(label)
        if label == "Snapshot":
            return [self.root]
        bundle = getattr(self.snapshot, "indexes", None)
        if bundle is not None and label in SEMANTIC_LABEL_FIELDS and bundle.semantic is not None:
            field = SEMANTIC_LABEL_FIELDS[label]
            records = getattr(bundle.semantic.view, field)
            nodes = [self.node(label, record,
                               ("semantic", bundle.build_id, field, str(key)), key,
                               f"semantic.{field}.{key}", host=bundle.semantic.owners.get(f"semantic.{field}.{key}"),
                               address=("semantic", field, key))
                     for key, record in records.items()]
            self.metrics["label_access"][label] = "semantic_index"
            self.labels[label] = nodes
            return nodes
        nodes = []
        canonical_only = label not in {"SourceEvidence", "SourcePatch", "SourceMetadata", "SourceCoverage", "ExtensionSource", "ExtensionObject", "ExtensionValue", "Resolution", "ResolutionBranch", "SourceOrigin", "SourceConflict"}
        paths, reachable = self.label_paths(label, canonical_only) if label else (None, lambda _: True)
        indexed_paths = {path for path, scope in bundle.scopes.items()
                         if scope.kind == label and (not canonical_only or self.canonical(path))} if bundle else set()
        if bundle is not None and paths is not None and paths <= indexed_paths:
            for path, scope in bundle.scopes.items():
                if path not in indexed_paths:
                    continue
                for record, owner in scope.rows:
                    self.budget.check()
                    host = owner.host
                    location = bundle.context_paths.get(id(owner), path)
                    uid = ("resident", id(host), path, location, str(owner.key))
                    nodes.append(self.node(label, record, uid, owner.key, location, host,
                                           address=bundle.context_addresses.get(id(owner))))
            self.metrics["label_access"][key] = "scope_index"
        else:
            seen = set()
            def visit(node, depth=0):
                """Walk finite record values; raw strings and maps are never code."""
                self.budget.check()
                if node.uid in seen:
                    return
                if depth > self.budget.limits.max_depth:
                    raise QueryError("graph_depth_limit")
                seen.add(node.uid)
                if label is None or node.kind == label:
                    nodes.append(node)
                for name, spec in self.schema.kinds.get(node.kind, {}).get("fields", {}).items():
                    if canonical_only and name in {"sources", "extensions", "resolution"}:
                        continue
                    declared = spec["type"].removesuffix("?")
                    collection = collection_type(declared)
                    child = collection[1] if collection else declared
                    if child in self.schema.kinds and child != "AssetSet" and reachable(child):
                        for item in self.descendants(node, (name,)):
                            visit(item, depth + 1)
            visit(self.root)
            self.metrics["label_access"][key] = "declared_traversal"
        self.labels[key] = list(dict.fromkeys(nodes))
        return self.labels[key]

    def edge(self, start, end, kind, key=None, value=None):
        """Register adjacency for one explicit or uniquely resolved relationship."""
        rel = Relationship(start, end, kind, key, value or {})
        outgoing = self.outgoing.setdefault((start.uid, kind), [])
        if rel not in outgoing:
            outgoing.append(rel)
            self.incoming.setdefault((end.uid, kind), []).append(rel)
        return rel

    def containment(self, node, kind):
        """Derive forward adjacency directly from schema-owned record fields."""
        marker = node.uid, kind
        if marker not in self.outgoing:
            self.outgoing[marker] = []
            for owner, path, _ in self.schema.relationships.get(kind, ()):
                if owner == node.kind and path:
                    for child in self.descendants(node, path):
                        self.edge(node, child, kind, child.key)
        return self.outgoing[marker]

    def _references(self, kind, label=None):
        """Resolve declared reference edges without inventing a missing peer."""
        marker = ("references", kind, label)
        if marker in self.outgoing:
            return
        self.outgoing[marker] = []
        if kind in {"CONFIGURED_FOR", "PROVIDES_CONFIG"}:
            hosts = {member(n.value, "asset"): n for n in self.scan("Host")}
            providers = {id(n.value): n for n in hosts.values()}
            for relation in self.scan("ConfiguredRelation"):
                if kind == "CONFIGURED_FOR":
                    for asset in member(relation.value, "target_assets") or ():
                        if asset in hosts:
                            self.edge(relation, hosts[asset], kind)
                elif id(relation.host) in providers:
                    self.edge(providers[id(relation.host)], relation, kind)
            return
        if kind == "IN_SUBNET":
            from .subnets import interface_subnets, scoped_subnets, network_domain
            subnets = {str(node.key): node for node in self.scan("Subnet")}
            by_cidr = {}
            for subnet in subnets.values():
                by_cidr.setdefault(member(subnet.value, "cidr"), []).append(subnet)
            for node in self.scan("Interface"):
                attachments = {}
                allowed = {key for key, _ in scoped_subnets(self.snapshot, node.host, node.value)}
                reference = member(node.value, "network_id")
                if (member(self.snapshot, "organization") is not None
                        and network_domain(self.snapshot, node.host, node.value) is None and reference not in subnets):
                    issue = {"source": "topology", "code": "network_scope_unknown", "stage": "resolve"}
                    self._reference_issues.setdefault((node.uid, kind, "out"), []).append(issue)
                    for _, _, cidr in interface_subnets(node.value):
                        for candidate in by_cidr.get(cidr, ()):
                            self._reference_issues.setdefault((candidate.uid, kind, "in"), []).append(issue)
                if reference in subnets and reference in allowed:
                    attachments[subnets[reference]] = {"observation_paths": ["network_id"], "addresses": []}
                # Every explicitly observed address/prefix is an independent
                # network attachment. A legacy single network_id cannot hide it.
                for address, prefix, cidr in interface_subnets(node.value):
                    candidates = [candidate for candidate in by_cidr.get(cidr, []) if candidate.key in allowed]
                    explicit = subnets.get(reference)
                    if explicit in candidates:
                        subnet = explicit
                    elif len(candidates) == 1:
                        subnet = candidates[0]
                    elif candidates:
                        issue = {"source": "topology", "code": "ambiguous_subnet", "stage": "resolve",
                                 "message": "Observed prefix matches several declared networks without an exact network_id",
                                 "cidr": cidr, "candidate_keys": [item.key for item in candidates]}
                        self._reference_issues.setdefault((node.uid, kind, "out"), []).append(issue)
                        for candidate in candidates:
                            self._reference_issues.setdefault((candidate.uid, kind, "in"), []).append(issue)
                        continue
                    else:
                        # An observed prefix is evidence on its Interface. It
                        # does not declare another subnet root in this graph.
                        continue
                    evidence = attachments.setdefault(subnet, {"observation_paths": [], "addresses": []})
                    evidence["observation_paths"].append(f"addresses.{address}.prefix")
                    evidence["addresses"].append({"address": address, "prefix": prefix})
                for subnet, evidence in attachments.items():
                    self.edge(node, subnet, kind, value=evidence)
            return
        if kind != "LLDP":
            return
        if label == "Port":
            self._lldp(("hardware", "ports"), "Port")
        elif label == "Interface":
            self._lldp(("network", "interfaces"), "Interface")

    def _lldp(self, path, label):
        """Resolve like-typed endpoints from explicit IDs or unique reciprocal evidence."""
        from .identity import lldp_assets
        from .indexes import build_reference_indexes
        from .normalization import normalize_mac
        kind = "LLDP"
        hosts = self.scan("Host")
        owners = {member(host.value, "asset"): host for host in hosts}
        bundle = getattr(self.snapshot, "indexes", None)
        references = ({namespace: getattr(self.snapshot, namespace) for namespace in bundle.references} if bundle is not None else
                      build_reference_indexes(self.snapshot, self.schema.schema.declaration)) or {}
        ports = {host: list(self.descendants(host, path)) for host in hosts}

        peer_cache = {}

        def peer_hosts(observed):
            """Use canonical host postings, retaining duplicate/conflicting evidence."""
            key = id(observed)
            if key not in peer_cache:
                peer_cache[key] = {owners[asset] for asset in lldp_assets(observed, references, self.snapshot) if asset in owners}
            return peer_cache[key]

        numeric_ids = {}
        for host, local_ports in ports.items():
            interfaces = list(self.descendants(host, ("network", "interfaces")))
            for port in local_ports:
                indices = {str(member(port.value, "snmp_index"))} if member(port.value, "snmp_index") is not None else set()
                if label == "Port":
                    indices.update(str(member(item.value, "snmp_index")) for item in interfaces
                                   if member(item.value, "parent") == member(port.value, "name")
                                   and member(item.value, "snmp_index") is not None)
                numeric_ids[port] = indices

        def endpoints(host, token, *, numeric=False):
            """Resolve a host-local token; collapse MAC aliases only by declared parent."""
            if token is None:
                return []
            token = str(token)
            mac = normalize_mac(token)
            matches = [item for item in ports.get(host, ()) if
                       member(item.value, "name") == token or str(item.key) == token or
                       (mac and normalize_mac(member(item.value, "mac")) == mac) or
                       (numeric and token in numeric_ids.get(item, ()))]
            if label == "Interface" and mac and len(matches) > 1:
                # A physical interface and its explicit logical children may share
                # one MAC. Missing parents, cycles and multiple roots stay ambiguous.
                roots = set()
                for item in matches:
                    seen = set()
                    while member(item.value, "parent"):
                        if item in seen:
                            return matches
                        seen.add(item)
                        parents = [parent for parent in ports[host]
                                   if member(parent.value, "name") == member(item.value, "parent")]
                        if len(parents) != 1:
                            return matches
                        item = parents[0]
                    if member(item.value, "kind") != "physical":
                        return matches
                    roots.add(item)
                if len(roots) == 1:
                    return list(roots)
            return matches

        def reciprocal(candidate, host, port):
            """Require unique host AND endpoint identity in the reverse observation."""
            for reverse in member(candidate.value, "lldp_neighbors") or ():
                self.budget.check()
                if peer_hosts(reverse) == {host} and endpoints(host, member(reverse, "port"), numeric=True) == [port]:
                    return True
            return False

        for host, local_ports in ports.items():
            for port in local_ports:
                observations = member(port.value, "lldp_neighbors") or ()
                if not observations and "lldp_neighbor" in self.schema.kinds[label]["fields"]:
                    single = member(port.value, "lldp_neighbor")
                    observations = [single] if single else []
                for index, observed in enumerate(observations):
                    self.budget.check()
                    peers = peer_hosts(observed)
                    remote_name = member(observed, "port")
                    remote_label = member(observed, "port_label")
                    peers_ports = [candidate for peer in peers for candidate in endpoints(peer, remote_name)]
                    if not peers_ports and remote_label:
                        peers_ports = [candidate for peer in peers for candidate in ports.get(peer, ())
                                       if member(candidate.value, "name") == remote_label]
                    numeric = str(remote_name or "").isdecimal()
                    if not peers_ports and numeric:
                        # A number is only an index candidate, never proof. Its
                        # declared physical parent and reciprocal endpoint must agree.
                        peers_ports = [candidate for peer in peers for candidate in endpoints(peer, remote_name, numeric=True)
                                       if reciprocal(candidate, host, port)]
                    if not peers_ports and not numeric and len(peers) == 1:
                        peers_ports = [candidate for candidate in ports.get(next(iter(peers)), ())
                                       if reciprocal(candidate, host, port)]
                    if len(peers) == 1 and len(peers_ports) == 1:
                        self.edge(port, peers_ports[0], kind, index, plain(observed))
                    else:
                        issue = {"source": "topology", "code": "unresolved_lldp_peer", "stage": "resolve",
                                            "message": "LLDP observation has no unique registered host and port",
                                            "host": member(host.value, "name"), "port": member(port.value, "name"), "label": label,
                                             "observation": plain(observed)}
                        self._reference_issues.setdefault((port.uid, "out"), []).append(issue)
                        self._reference_peers[id(issue)] = (host, peers)
                        # An unresolved incoming observation can affect a query
                        # starting at its possible destination as well.
                        possible = peers_ports or [candidate for peer in peers for candidate in ports.get(peer, ())]
                        for candidate in possible:
                            self.budget.check()
                            self._reference_issues.setdefault((candidate.uid, "in"), []).append(issue)

    def _indexed_reference_neighbors(self, node, kind, direction):
        """Wrap only the requested generation-local adjacency; no inventory scan."""
        bundle = self.snapshot.indexes
        if bundle is None or bundle.entities is None:
            raise QueryError("entity_reference_index_unavailable")
        def wrap(address):
            path, row = address
            scope = bundle.scopes[path]
            record, owner = scope.rows[row]
            location = bundle.context_paths.get(id(owner), path)
            uid = ("resident", id(owner.host), path, location, str(owner.key))
            return self.node(scope.kind, record, uid, owner.key, location, owner.host,
                             address=bundle.context_addresses.get(id(owner)))
        result = []
        for address in bundle.entities.by_record.get(id(node.value), ()):
            if wrap(address) != node:
                continue
            for side in ("out", "in"):
                if direction == ("in" if side == "out" else "out"):
                    continue
                for issue in bundle.reference_link_issues.get((address, kind, side), ()):
                    if issue not in self.issues:
                        self.issues.append(issue)
                for source, target, field_name, ordinal in bundle.reference_links.get((address, kind, side), ()):
                    edge = Relationship(wrap(source), wrap(target), kind, (field_name, ordinal),
                                        {"observation_paths": [field_name]})
                    result.append((edge, edge.end if side == "out" else edge.start))
        return result

    def neighbors(self, node, kinds, direction, *, peer_hosts=None):
        """Return directed adjacency; reverse containment is built once per type."""
        kinds = kinds or tuple(self.schema.relationships)
        result = []
        for kind in kinds:
            if kind not in self.schema.relationships:
                raise QueryError(f"unknown_relationship_type: {kind}")
            if kind in self.schema.reference_types:
                result.extend(self._indexed_reference_neighbors(node, kind, direction))
                continue
            if kind in {"LLDP", "IN_SUBNET", "CONFIGURED_FOR", "PROVIDES_CONFIG"}:
                self._references(kind, node.kind)
            if kind == "LLDP":
                for side in ("out", "in"):
                    if direction != ("in" if side == "out" else "out"):
                        for issue in self._reference_issues.get((node.uid, side), ()):
                            local, possible = self._reference_peers[id(issue)]
                            candidates = possible if side == "out" else {local}
                            if peer_hosts is not None and candidates and not candidates.intersection(peer_hosts):
                                continue
                            if issue not in self.issues:
                                self.issues.append(issue)
            elif kind == "IN_SUBNET":
                for side in ("out", "in"):
                    if direction != ("in" if side == "out" else "out"):
                        for issue in self._reference_issues.get((node.uid, kind, side), ()):
                            if issue not in self.issues:
                                self.issues.append(issue)
            if direction != "in":
                result.extend((rel, rel.end) for rel in self.containment(node, kind))
            if direction != "out":
                marker = ("reverse", kind)
                if marker not in self.outgoing:
                    self.outgoing[marker] = []
                    for owner, path, _ in self.schema.relationships[kind]:
                        if path:
                            for parent in self.scan(owner):
                                self.containment(parent, kind)
                result.extend((rel, rel.start) for rel in self.incoming.get((node.uid, kind), ()))
        return result


def serialize(value, budget):
    """Convert graph values to portable result rows while retaining exact decimals."""
    budget.check()
    if isinstance(value, Node):
        if value.projection:
            return serialize(value.value, budget)
        return {"label": value.kind, "key": value.key, "properties": declared_plain(value.value, budget)}
    if isinstance(value, Relationship):
        return {"type": value.type, "start": list(value.start.uid), "end": list(value.end.uid), "properties": plain(value.value)}
    if isinstance(value, GraphPath):
        return {"nodes": [serialize(node, budget) for node in value.nodes],
                "relationships": [serialize(rel, budget) for rel in value.relationships]}
    if isinstance(value, dict):
        return {str(key): serialize(item, budget) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [serialize(item, budget) for item in value]
    return plain(value, guard=budget.check, max_depth=budget.limits.max_depth)


def declared_plain(value, budget, depth=0):
    """Serialize only declared record fields; never expose runtime side tables."""
    budget.check()
    if depth > budget.limits.max_depth:
        raise QueryError("result_depth_limit")
    if is_dataclass(value):
        factory = getattr(type(value), "_FACTORY", None)
        names = factory.kinds[type(value).__name__]["fields"] if factory else {f.name: None for f in fields(value) if not f.name.startswith("_")}
        return {name: declared_plain(member(value, name), budget, depth+1) for name in names}
    if isinstance(value, dict):
        return {str(key): declared_plain(item, budget, depth+1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [declared_plain(item, budget, depth+1) for item in value]
    return plain(value)

