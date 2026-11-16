"""Read native Kubernetes objects through the registered topology2 domain owner.

Kubeconfig is only used by the official client. Only the YAML-selected public
object fields enter canonical inventory; credential/config payloads never do.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from threading import get_ident
from urllib.parse import quote

from .identity import EntityReference
from .query_common import member
from .records import to_mapping

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(UTC).isoformat()


class AcquisitionError(RuntimeError):
    """A payload-free transport/schema outcome safe for acquisition metadata."""


class _AuthLogFilter(logging.Filter):
    """Exclude credential-provider diagnostics from the calling loader thread."""

    def __init__(self):
        super().__init__()
        self.thread_id = get_ident()

    def filter(self, record):
        return record.thread != self.thread_id


@contextmanager
def _quiet_authentication():
    """Official auth plugins can put stderr into diagnostic exception messages."""
    root = logging.getLogger()
    guard = _AuthLogFilter()
    # The client currently logs loader failures through the root logger. Handler
    # filters also cover libraries using a child logger without altering levels
    # or suppressing other threads' diagnostics.
    targets = [root, *root.handlers]
    for target in targets:
        target.addFilter(guard)
    try:
        yield
    finally:
        for target in targets:
            target.removeFilter(guard)


def _client(cluster):
    """Load one isolated credential context; never update operator kubeconfig."""
    try:
        from kubernetes import client, config
    except ImportError:
        raise AcquisitionError("client_dependency_unavailable") from None
    configuration = client.Configuration()
    configuration.debug = False
    configuration.retries = 0
    try:
        with _quiet_authentication():
            config.load_kube_config(config_file=cluster.kubeconfig_file,
                                    context=cluster.context,
                                    client_configuration=configuration,
                                    persist_config=False)
        return client.ApiClient(configuration=configuration)
    except Exception:  # noqa: BLE001 - errors may contain credentials or exec stderr
        raise AcquisitionError("kubeconfig_authentication_failed") from None


def _reason(exc):
    """Classify HTTP outcomes by status only, excluding server response bodies."""
    status = getattr(exc, "status", None)
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "unsupported"
    if status == 410:
        return "resource_version_expired"
    if status == 429:
        return "rate_limited"
    if isinstance(exc, AcquisitionError):
        return str(exc)
    return "transport_failed"


def validate(spec):
    """Validate fixed GET resources and their typed projection declaration."""
    from .class_factory import default_declaration
    declared = default_declaration().kinds["KubernetesObject"]["fields"]
    resources = spec.get("resources")
    if not isinstance(resources, dict) or not resources:
        raise ValueError("Kubernetes collector requires resource declarations")
    if type(spec.get("pagination_restarts")) is not int or spec["pagination_restarts"] < 0:
        raise ValueError("Kubernetes pagination_restarts must be a nonnegative integer")
    for kind, resource in resources.items():
        if (not isinstance(kind, str) or not kind.isidentifier()
                or not isinstance(resource, dict)
                or set(resource) != {"api_version", "resource", "namespaced", "fields"}
                or not isinstance(resource["api_version"], str)
                or not isinstance(resource["resource"], str)
                or not resource["resource"].isidentifier()
                or resource["resource"] in {"secrets", "configmaps"}
                or type(resource["namespaced"]) is not bool
                or not isinstance(resource["fields"], dict)):
            raise ValueError("invalid read-only Kubernetes resource declaration")
        segments = resource["api_version"].split("/")
        if (len(segments) not in {1, 2} or any(not part or part in {".", ".."}
                or any(not (character.isalnum() or character in {".", "-"}) for character in part)
                for part in segments)):
            raise ValueError("invalid Kubernetes API version")
        for destination, selector in resource["fields"].items():
            if (destination not in declared or destination in {"sources", "resolution", "host_reference", "owner_references", "node_reference"}
                    or not isinstance(selector, dict) or set(selector) != {"path", "mode"}
                    or selector["mode"] not in {"scalar", "list", "sum", "map", "conditions", "containers", "volumes", "mounts",
                                                "service_ports", "ingress_routes", "ingress_backend"}
                    or not isinstance(selector["path"], str)
                    or any(not part.isidentifier() for part in selector["path"].split("."))
                    or set(selector["path"].split(".")) & {"env", "envFrom", "command", "args", "data", "stringData", "annotations"}):
                raise ValueError("invalid safe Kubernetes field projection")
            expected = {"list": "list[str]", "sum": "int", "map": {"map[str -> str]", "map[str -> text]"},
                        "conditions": "list[KubernetesCondition]",
                        "containers": "list[KubernetesContainerResources]",
                        "volumes": "list[KubernetesVolume]", "mounts": "list[KubernetesVolumeMount]",
                        "service_ports": "list[KubernetesServicePort]", "ingress_routes": "list[KubernetesIngressRoute]",
                        "ingress_backend": "KubernetesIngressBackend"}
            field_type = declared[destination]["type"]
            allowed = expected.get(selector["mode"])
            if (allowed is not None and field_type not in (allowed if isinstance(allowed, set) else {allowed})
                    or selector["mode"] == "scalar" and field_type not in {"str", "text", "int", "bool", "iso8601"}):
                raise ValueError("Kubernetes projection mode does not match its declared field type")


def _values(value, path):
    """Read a declared JSON path, flattening only encountered source lists."""
    current = [value]
    for part in path.split("."):
        following = []
        for item in current:
            if isinstance(item, list):
                following.extend(child.get(part) for child in item if isinstance(child, dict) and part in child)
            elif isinstance(item, dict) and part in item:
                following.append(item[part])
        current = following
    return current


def _containers(specification):
    """Keep each regular/init/ephemeral container associated with its own facts."""
    if not isinstance(specification, dict):
        raise AcquisitionError("invalid_container_specification")
    for native, container_type in (("containers", "regular"), ("initContainers", "init"),
                                   ("ephemeralContainers", "ephemeral")):
        rows = specification.get(native, [])
        if not isinstance(rows, list):
            raise AcquisitionError("invalid_container_specification")
        for container in rows:
            if (not isinstance(container, dict) or not isinstance(container.get("name"), str)
                    or not container["name"]):
                raise AcquisitionError("invalid_container_identity")
            yield container_type, container


def _container_resources(specification):
    """Preserve reported quantities without aggregating unlike container roles."""
    result = []
    for container_type, container in _containers(specification):
        value = {"container_name": container["name"], "container_type": container_type}
        resources = container.get("resources", {})
        if not isinstance(resources, dict):
            raise AcquisitionError("invalid_container_resources")
        for field in ("requests", "limits"):
            if field not in resources:
                continue
            quantities = resources[field]
            if (not isinstance(quantities, dict)
                    or any(not isinstance(name, str) or not name or type(quantity) not in {str, int}
                           or quantity == "" for name, quantity in quantities.items())):
                raise AcquisitionError("invalid_resource_quantity")
            value[field] = {name: str(quantity) for name, quantity in quantities.items()}
        result.append(value)
    return result


def _volumes(rows):
    """Retain volume names and native PVC locators, excluding credential volumes."""
    if not isinstance(rows, list):
        raise AcquisitionError("invalid_volume_specification")
    result = []
    for volume in rows:
        if not isinstance(volume, dict) or not isinstance(volume.get("name"), str) or not volume["name"]:
            raise AcquisitionError("invalid_volume_identity")
        value = {"name": volume["name"]}
        if "persistentVolumeClaim" in volume:
            claim = volume["persistentVolumeClaim"]
            if not isinstance(claim, dict) or not isinstance(claim.get("claimName"), str) or not claim["claimName"]:
                raise AcquisitionError("invalid_volume_claim_locator")
            value["pvc_name"] = claim["claimName"]
        result.append(value)
    return result


def _volume_mounts(specification):
    """Retain mount associations per container without command/env/subpath values."""
    result = []
    for container_type, container in _containers(specification):
        mounts = container.get("volumeMounts", [])
        if not isinstance(mounts, list):
            raise AcquisitionError("invalid_volume_mounts")
        for mount in mounts:
            if (not isinstance(mount, dict)
                    or any(not isinstance(mount.get(field), str) or not mount[field] for field in ("name", "mountPath"))
                    or "readOnly" in mount and type(mount["readOnly"]) is not bool):
                raise AcquisitionError("invalid_volume_mount")
            value = {"container_name": container["name"], "container_type": container_type,
                     "volume_name": mount["name"], "mount_path": mount["mountPath"]}
            if "readOnly" in mount:
                value["read_only"] = mount["readOnly"]
            result.append(value)
    return result


def _typed_fields(record, fields, *, required=(), empty=()):
    """Read the fixed public fields of one nested native API structure."""
    if not isinstance(record, dict):
        raise AcquisitionError("invalid_selected_field")
    result = {}
    for destination, (native, expected) in fields.items():
        value = record.get(native)
        if value is None:
            if destination in required:
                raise AcquisitionError("invalid_selected_field")
            continue
        if type(value) is not expected or expected is str and not value and destination not in empty:
            raise AcquisitionError("invalid_selected_field")
        result[destination] = value
    return result


def _service_ports(rows):
    """Preserve named/numeric target ports and each native Service port."""
    if not isinstance(rows, list):
        raise AcquisitionError("invalid_service_ports")
    result = []
    for row in rows:
        value = _typed_fields(row, {
            "name": ("name", str), "port": ("port", int), "protocol": ("protocol", str),
            "node_port": ("nodePort", int), "app_protocol": ("appProtocol", str),
        }, required=("port",), empty=("name",))
        target = row.get("targetPort")
        if target is not None:
            if type(target) not in {str, int} or target == "":
                raise AcquisitionError("invalid_service_target_port")
            value["target_port_name" if type(target) is str else "target_port_number"] = target
        result.append(value)
    return result


def _ingress_backend(record):
    """Retain only native backend identities; never dereference their payloads."""
    if not isinstance(record, dict):
        raise AcquisitionError("invalid_ingress_backend")
    service, resource = record.get("service"), record.get("resource")
    if (service is None) == (resource is None):
        raise AcquisitionError("invalid_ingress_backend")
    if service is not None:
        value = _typed_fields(service, {"service_name": ("name", str)}, required=("service_name",))
        port = _typed_fields(service.get("port"), {
            "service_port_name": ("name", str), "service_port_number": ("number", int),
        })
        if len(port) != 1:
            raise AcquisitionError("invalid_ingress_backend_port")
        return {**value, **port}
    return _typed_fields(resource, {
        "resource_api_group": ("apiGroup", str), "resource_kind": ("kind", str), "resource_name": ("name", str),
    }, required=("resource_kind", "resource_name"), empty=("resource_api_group",))


def _ingress_routes(rows):
    """Keep each host/path associated with its own exact native backend."""
    if not isinstance(rows, list):
        raise AcquisitionError("invalid_ingress_routes")
    result = []
    for rule in rows:
        host = _typed_fields(rule, {"host": ("host", str)}, empty=("host",))
        http = rule.get("http")
        if http is None:
            continue
        if not isinstance(http, dict) or not isinstance(http.get("paths"), list):
            raise AcquisitionError("invalid_ingress_routes")
        for route in http["paths"]:
            value = _typed_fields(route, {"path": ("path", str), "path_type": ("pathType", str)}, empty=("path",))
            value["backend"] = _ingress_backend(route.get("backend"))
            result.append({**host, **value})
    return result


def _without_null_fields(value):
    """Serialize absent optional source fields without losing empty/zero/false."""
    if isinstance(value, dict):
        return {key: _without_null_fields(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_null_fields(item) for item in value]
    return value


def _project(item, kind, resource, observed_at):
    """Project selected source fields before any retention or serialization."""
    metadata = item.get("metadata") if isinstance(item, dict) else None
    if (not isinstance(metadata, dict)
            or not isinstance(metadata.get("uid"), str) or not metadata["uid"]
            or not isinstance(metadata.get("name"), str) or not metadata["name"]
            or item.get("kind", kind) != kind
            or resource["namespaced"] and (not isinstance(metadata.get("namespace"), str) or not metadata["namespace"])
            or item.get("apiVersion") is not None and not isinstance(item["apiVersion"], str)):
        raise AcquisitionError("invalid_object_identity")
    value = {"uid": metadata["uid"], "name": metadata["name"], "kind": kind,
             "api_version": item.get("apiVersion") or resource["api_version"]}
    for field, native in (("namespace", "namespace"), ("resource_version", "resourceVersion")):
        if isinstance(metadata.get(native), str) and metadata[native]:
            value[field] = metadata[native]
    labels = metadata.get("labels")
    if isinstance(labels, dict):
        value["labels"] = {name: content for name, content in labels.items()
                           if isinstance(name, str) and isinstance(content, str)}
    owners = metadata.get("ownerReferences", [])
    value["owner_uids"] = list(dict.fromkeys(owner["uid"] for owner in owners
        if isinstance(owner, dict) and isinstance(owner.get("uid"), str) and owner["uid"]))
    for destination, selector in resource["fields"].items():
        selected = [value for value in _values(item, selector["path"]) if value is not None]
        mode = selector["mode"]
        if not selected:
            continue
        if mode == "scalar":
            if len(selected) != 1 or type(selected[0]) not in {str, int, bool}:
                raise AcquisitionError("invalid_selected_field")
            if selected[0] != "":
                value[destination] = selected[0]
        elif mode == "list":
            values = [leaf for selected_item in selected
                      for leaf in (selected_item if isinstance(selected_item, list) else [selected_item])]
            if any(not isinstance(leaf, str) or not leaf for leaf in values):
                raise AcquisitionError("invalid_selected_field")
            value[destination] = list(dict.fromkeys(values))
        elif mode == "sum":
            if any(type(leaf) is not int or leaf < 0 for leaf in selected):
                raise AcquisitionError("invalid_selected_field")
            value[destination] = sum(selected)
        elif mode == "map":
            if len(selected) != 1 or not isinstance(selected[0], dict):
                raise AcquisitionError("invalid_selected_field")
            value[destination] = {name: str(content) for name, content in selected[0].items()
                                  if isinstance(name, str) and type(content) in {str, int}}
        elif mode == "conditions":
            conditions = selected[0] if len(selected) == 1 else []
            if not isinstance(conditions, list):
                raise AcquisitionError("invalid_selected_field")
            value[destination] = [{field: condition[native]
                for field, native in (("type", "type"), ("status", "status"), ("reason", "reason"),
                                      ("last_transition_time", "lastTransitionTime"))
                if isinstance(condition.get(native), str) and condition[native]}
                for condition in conditions if isinstance(condition, dict)]
        elif mode in {"containers", "volumes", "mounts", "service_ports", "ingress_routes", "ingress_backend"}:
            if len(selected) != 1:
                raise AcquisitionError("invalid_selected_field")
            project = {"containers": _container_resources, "volumes": _volumes, "mounts": _volume_mounts,
                       "service_ports": _service_ports, "ingress_routes": _ingress_routes,
                       "ingress_backend": _ingress_backend}[mode]
            value[destination] = project(selected[0])
    value["sources"] = {"kubernetes": {"metadata": {
        "state": "ok", "observed_at": observed_at, "attempted_at": observed_at,
        "adapter": "kubernetes"}}}
    value["resolution"] = {"branches": {"$record": {"origins": {
        field: {"source": "kubernetes", "state": "ok", "observed_at": observed_at,
                "attempted_at": observed_at}
        for field in value if field not in {"sources", "resolution"}}}}}
    return value


def _path(resource, namespace):
    version = resource["api_version"]
    prefix = "/apis/" + version if "/" in version else "/api/" + version
    if namespace is not None:
        prefix += "/namespaces/" + quote(namespace, safe="")
    return prefix + "/" + resource["resource"]


def _list(api, kind, resource, namespace, settings, restarts):
    """Finish all pages of one consistent resource list before publishing it."""
    for attempt in range(restarts + 1):
        objects, tokens, continuation, resource_version = {}, set(), None, None
        try:
            while True:
                parameters = [("limit", settings.page_size)]
                if continuation:
                    parameters.append(("continue", continuation))
                # Credential refresh can execute the same plugin as initial
                # authentication; its stderr is not safe application logging.
                with _quiet_authentication():
                    request = api.param_serialize("GET", _path(resource, namespace), query_params=parameters,
                                                  header_params={"Accept": "application/json"},
                                                  auth_settings=["BearerToken"])
                    response = api.call_api(*request, _request_timeout=settings.request_timeout_seconds)
                response.read()
                page = api.response_deserialize(response, {"200": "object"}).data
                if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                    raise AcquisitionError("invalid_list_response")
                metadata = page.get("metadata")
                if not isinstance(metadata, dict):
                    raise AcquisitionError("invalid_list_metadata")
                version = metadata.get("resourceVersion")
                if not isinstance(version, str) or not version:
                    raise AcquisitionError("invalid_list_resource_version")
                if resource_version is not None and version != resource_version:
                    raise AcquisitionError("inconsistent_list_resource_version")
                resource_version = version
                observed_at = _now()
                for item in page["items"]:
                    projected = _project(item, kind, resource, observed_at)
                    if namespace is not None and projected.get("namespace") != namespace:
                        raise AcquisitionError("unexpected_object_namespace")
                    if projected["uid"] in objects:
                        raise AcquisitionError("duplicate_object_uid")
                    objects[projected["uid"]] = projected
                continuation = metadata.get("continue")
                if not continuation:
                    return objects, observed_at
                if not isinstance(continuation, str) or continuation in tokens:
                    raise AcquisitionError("invalid_list_continuation")
                tokens.add(continuation)
        except Exception as exc:  # noqa: BLE001 - do not leak API response bodies
            if getattr(exc, "status", None) == 410 and attempt < restarts:
                continue
            raise AcquisitionError(_reason(exc)) from None
    raise AcquisitionError("resource_version_expired")


def _reference(organization_id, cluster_id, uid):
    return EntityReference("KubernetesObject",
        (("organization_id", organization_id), ("cluster_id", cluster_id)), (("uid", uid),)).token


def _derived_origin(value, field, targets):
    """Keep source observations of both locators and exact linked native IDs."""
    origins = value["resolution"]["branches"]["$record"]["origins"]
    origin = deepcopy(origins.get(field) or origins["uid"])
    contributions = [deepcopy(origin)]
    for target in targets:
        selected = target.get("resolution", {}).get("branches", {}).get("$record", {}).get("origins", {})
        if selected.get("uid"):
            contributions.append(deepcopy(selected["uid"]))
    if len(contributions) > 1:
        origin["contributors"] = contributions
    return origin


def _links(objects, organization_id, cluster_id):
    """Resolve native UIDs and unique Node names within this exact cluster."""
    nodes, claims = defaultdict(list), defaultdict(list)
    for uid, value in objects.items():
        if value["kind"] == "Node":
            nodes[value["name"]].append(uid)
        elif value["kind"] == "PersistentVolumeClaim":
            claims[(value.get("namespace"), value["name"])].append(uid)
    for value in objects.values():
        value.pop("owner_references", None)
        value.pop("node_reference", None)
        value.pop("event_reference", None)
        for volume in value.get("volumes", []):
            volume.pop("pvc_reference", None)
        origins = value.get("resolution", {}).get("branches", {}).get("$record", {}).get("origins", {})
        origins.pop("owner_references", None)
        origins.pop("node_reference", None)
        origins.pop("event_reference", None)
        origins.pop("volumes.pvc_reference", None)
        for path in list(origins):
            parts = path.split(".")
            if len(parts) == 3 and parts[0] == "volumes" and parts[1].isdigit() and parts[2] == "pvc_reference":
                origins.pop(path)
        if not organization_id:
            continue
        owners = [_reference(organization_id, cluster_id, uid)
                  for uid in value.get("owner_uids", []) if uid in objects]
        if owners:
            value["owner_references"] = owners
            origins = value["resolution"]["branches"]["$record"]["origins"]
            origins["owner_references"] = _derived_origin(value, "owner_uids",
                [objects[uid] for uid in value.get("owner_uids", []) if uid in objects])
        candidates = nodes.get(value.get("node_name"), [])
        if len(candidates) == 1:
            value["node_reference"] = _reference(organization_id, cluster_id, candidates[0])
            origins = value["resolution"]["branches"]["$record"]["origins"]
            origins["node_reference"] = _derived_origin(value, "node_name", [objects[candidates[0]]])
        involved_uid = value.get("event_object_uid")
        if involved_uid in objects:
            value["event_reference"] = _reference(organization_id, cluster_id, involved_uid)
            origins["event_reference"] = _derived_origin(value, "event_object_uid", [objects[involved_uid]])
        for ordinal, volume in enumerate(value.get("volumes", [])):
            candidates = claims.get((value.get("namespace"), volume.get("pvc_name")), [])
            if len(candidates) == 1:
                volume["pvc_reference"] = _reference(organization_id, cluster_id, candidates[0])
                origins[f"volumes.{ordinal}.pvc_reference"] = _derived_origin(value, "volumes", [objects[candidates[0]]])


def _retained(value, attempted_at, reason):
    retained = deepcopy(value)
    metadata = retained.setdefault("sources", {}).setdefault("kubernetes", {}).setdefault("metadata", {})
    metadata.update(state="partial", attempted_at=attempted_at, reason=reason)
    origins = retained.setdefault("resolution", {}).setdefault("branches", {}).setdefault("$record", {}).setdefault("origins", {})
    for field in retained:
        if field not in {"sources", "resolution"} and field not in origins:
            origins[field] = {"source": "kubernetes", "state": "partial",
                              "observed_at": metadata.get("observed_at"), "attempted_at": attempted_at}
    for origin in origins.values():
        origin.update(state="partial", attempted_at=attempted_at)
        for contributor in origin.get("contributors", []):
            contributor.update(state="partial", attempted_at=attempted_at)
    return retained


def _collect_cluster(cluster_id, cluster, settings, spec, previous, organization_id, *, client_factory=None):
    attempted_at = _now()
    objects, coverage, issues, succeeded = {}, {}, [], 0
    previous = previous or {}
    previous_objects = previous.get("objects", {})
    api = None
    authentication_error = None
    connection_error = None
    try:
        api = (_client if client_factory is None else client_factory)(cluster)
    except Exception as exc:  # noqa: BLE001 - isolate a cluster's auth failure
        authentication_error = _reason(exc)
    try:
        for kind, resource in spec["resources"].items():
            namespaces = cluster.namespaces if resource["namespaced"] and cluster.namespaces else [None]
            for namespace in namespaces:
                scope = kind + ("/" + namespace if namespace is not None else "")
                try:
                    if authentication_error:
                        raise AcquisitionError(authentication_error)
                    if connection_error:
                        raise AcquisitionError(connection_error)
                    selected, captured = _list(api, kind, resource, namespace, settings, spec["pagination_restarts"])
                    if kind == "Namespace" and cluster.namespaces:
                        selected = {uid: value for uid, value in selected.items() if value["name"] in cluster.namespaces}
                    collision = objects.keys() & selected.keys()
                    if collision:
                        raise AcquisitionError("duplicate_object_uid")
                    objects.update(selected)
                    coverage[scope] = {"state": "ok", "complete": True, "issues": [], "origins": {},
                                       "attempted_at": attempted_at, "observed_at": captured}
                    succeeded += 1
                except Exception as exc:  # noqa: BLE001 - retain only this failed collection scope
                    reason = _reason(exc)
                    if reason in {"unauthorized", "transport_failed", "rate_limited"}:
                        connection_error = reason
                    issues.append(scope + ":" + reason)
                    kept = {uid: _retained(value, attempted_at, reason) for uid, value in previous_objects.items()
                            if value.get("kind") == kind
                            and (namespace is None or value.get("namespace") == namespace)
                            and (kind != "Namespace" or not cluster.namespaces
                                 or value.get("name") in cluster.namespaces)
                            and (not resource["namespaced"] or not cluster.namespaces
                                 or value.get("namespace") in cluster.namespaces)}
                    objects.update(kept)
                    observed = [item["sources"]["kubernetes"]["metadata"].get("observed_at") for item in kept.values()]
                    coverage[scope] = {"state": reason, "complete": False, "issues": [reason], "origins": {},
                                       "attempted_at": attempted_at,
                                       "observed_at": min((value for value in observed if value), default=None)}
    finally:
        if api is not None:
            api.close()
    _links(objects, organization_id, cluster_id)
    state = "ok" if not issues else "partial" if succeeded else "failed"
    observed = [value.get("observed_at") for value in coverage.values()]
    metadata = {"state": state, "attempted_at": attempted_at, "adapter": "kubernetes",
                "observed_at": min((value for value in observed if value), default=None),
                "reason": "; ".join(issues)}
    result = {"id": cluster_id, "name": cluster.name or cluster_id, "objects": objects,
              "sources": {"kubernetes": {"metadata": metadata, "coverage": coverage}}}
    logger.info("TOPOLOGY2 Kubernetes acquired cluster=%s state=%s objects=%s failed_scopes=%s",
                cluster_id, state, len(objects), len(issues))
    return _without_null_fields(result)


async def acquire(snapshot, settings, standard, *, previous=None, client_factory=None):
    """Populate the existing Kubernetes domain without collecting host copies."""
    spec = standard["sources"]["kubernetes"]
    validate(spec)
    options = settings.kubernetes
    old = to_mapping(member(previous, "kubernetes")) if previous is not None else {}
    # The phase owner supplies the prior Snapshot; retain only this domain.
    old = old or {}
    organization = member(snapshot, "organization")
    organization_id = member(organization, "id") if organization is not None else None
    semaphore = asyncio.Semaphore(options.concurrency)

    async def collect(cluster_id, cluster):
        async with semaphore:
            return cluster_id, await asyncio.to_thread(_collect_cluster, cluster_id, cluster,
                options, spec, old.get("clusters", {}).get(cluster_id), organization_id, client_factory=client_factory)

    pairs = await asyncio.gather(*(collect(cluster_id, cluster) for cluster_id, cluster in options.clusters.items()))
    clusters = dict(pairs)
    metadata = [value["sources"]["kubernetes"]["metadata"] for value in clusters.values()]
    states = {value["state"] for value in metadata}
    state = "not_configured" if not metadata else "ok" if states == {"ok"} else "failed" if states == {"failed"} else "partial"
    return _without_null_fields({"clusters": clusters, "acquisition": {
        "state": state, "attempted_at": _now(), "adapter": "kubernetes",
        "observed_at": min((value["observed_at"] for value in metadata if value.get("observed_at")), default=None),
        "reason": "; ".join(cluster_id + ":" + value["sources"]["kubernetes"]["metadata"]["reason"]
                            for cluster_id, value in clusters.items() if value["sources"]["kubernetes"]["metadata"]["reason"])}})
