#!/usr/bin/env python3
"""Plan, probe, or explicitly export one sanitized Kubernetes snapshot.

Offline/probe modes do not import Nerdush. Explicit --collect-once reuses its
registered safe collector without starting the bot or enabling source polling.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

try:
    import yaml
except ImportError:
    yaml = None

METADATA_ACCEPT = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"


class DiagnosticError(RuntimeError):
    """A fixed, payload-free failure code suitable for the operator report."""


class _SignalInterrupt(KeyboardInterrupt):
    def __init__(self, signum):
        self.signum = signum


def _positive_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected positive seconds") from None
    if not math.isfinite(seconds) or not 0 < seconds <= 3600:
        raise argparse.ArgumentTypeError("expected seconds in (0, 3600]")
    return seconds


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--kubeconfig", required=True, help="Explicit kubeconfig file; ambient KUBECONFIG is ignored")
    result.add_argument("--context", help="Exact context; omitted selects current-context from this file")
    result.add_argument("--namespace", action="append", default=[], help="Repeat for exact namespaces; omitted probes all-namespace list access")
    result.add_argument("--catalog", help="Existing YAML/enrichment.yml; defaults to the copy beside this repository script")
    operation = result.add_mutually_exclusive_group()
    operation.add_argument("--probe", action="store_true", help="Run GET-only connectivity/discovery/metadata access probes")
    operation.add_argument("--collect-once", action="store_true", help="Explicitly collect all pages of declared safe resources once")
    result.add_argument("--output", help="New absolute JSON snapshot path outside the repository; required for --collect-once")
    result.add_argument("--organization-id", help="Explicit existing organization identity; required for --collect-once")
    result.add_argument("--organization-name", help="Explicit organization display name; required for --collect-once")
    result.add_argument("--cluster-id", help="Explicit immutable cluster identity; required for --collect-once")
    result.add_argument("--allow-credential-plugin", action="store_true", help="Explicitly permit selected kubeconfig exec/auth-provider authentication")
    result.add_argument("--timeout", type=_positive_seconds, default=60.0, help="Whole probe-process deadline including credential helpers (default: 60s)")
    result.add_argument("--request-timeout", type=_positive_seconds, default=5.0, help="Per HTTP request timeout (default: 5s)")
    result.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    result.add_argument("--_stage-directory", help=argparse.SUPPRESS)
    return result


def _document(path, missing_code):
    if yaml is None:
        raise DiagnosticError("dependency_missing_pyyaml")
    try:
        value = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        raise DiagnosticError(missing_code) from None
    if not isinstance(value, dict):
        raise DiagnosticError(missing_code)
    return value


def _named(rows, name, field):
    if not isinstance(rows, list):
        raise DiagnosticError("invalid_kubeconfig")
    candidates = [row.get(field) for row in rows if isinstance(row, dict) and row.get("name") == name]
    if len(candidates) != 1 or not isinstance(candidates[0], dict):
        raise DiagnosticError("kubeconfig_selection_not_unique")
    return candidates[0]


def _selection(args):
    document = _document(args.kubeconfig, "kubeconfig_unreadable_or_invalid")
    context = args.context if args.context is not None else document.get("current-context")
    if not isinstance(context, str) or not context:
        raise DiagnosticError("kubeconfig_context_required")
    selected = _named(document.get("contexts"), context, "context")
    cluster = _named(document.get("clusters"), selected.get("cluster"), "cluster")
    insecure = cluster.get("insecure-skip-tls-verify", False)
    if type(insecure) is not bool or insecure:
        raise DiagnosticError("tls_verification_required")
    server = cluster.get("server")
    try:
        endpoint = urlsplit(server) if isinstance(server, str) else None
        valid_server = endpoint is not None and endpoint.scheme == "https" and bool(endpoint.hostname)
    except ValueError:
        valid_server = False
    if not valid_server:
        raise DiagnosticError("https_api_endpoint_required")
    user_name = selected.get("user")
    user = _named(document.get("users", []), user_name, "user") if user_name else {}
    plugin = "exec" in user or "auth-provider" in user
    return context, plugin


def _catalog_path(args):
    return Path(args.catalog).expanduser().resolve() if args.catalog else Path(__file__).resolve().parents[1] / "YAML/enrichment.yml"


def _source_root(args):
    for root in (Path(__file__).resolve().parents[1], _catalog_path(args).parent.parent):
        if (root / "nerdush/topology2/kubernetes.py").is_file():
            return root
    raise DiagnosticError("collection_runtime_unavailable")


def _catalog(args):
    path = _catalog_path(args)
    document = _document(path, "resource_catalog_unreadable_or_invalid")
    try:
        resources = document["sources"]["kubernetes"]["resources"]
    except (KeyError, TypeError):
        raise DiagnosticError("resource_catalog_unreadable_or_invalid") from None
    if not isinstance(resources, dict) or not resources:
        raise DiagnosticError("resource_catalog_unreadable_or_invalid")
    result = []
    for kind, spec in resources.items():
        if not isinstance(kind, str) or not isinstance(spec, dict):
            raise DiagnosticError("invalid_resource_descriptor")
        version, resource = spec.get("api_version"), spec.get("resource")
        if (not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9.-]+(?:/[A-Za-z0-9.-]+)?", version)
                or any(part in {".", ".."} for part in version.split("/"))
                or version.split("/")[0] in {"metrics.k8s.io", "custom.metrics.k8s.io", "external.metrics.k8s.io"}
                or not isinstance(resource, str) or not re.fullmatch(r"[a-z][a-z0-9]*", resource)
                or resource in {"secrets", "configmaps", "logs", "exec", "proxy"}
                or type(spec.get("namespaced")) is not bool
                or not isinstance(spec.get("fields"), dict)
                or any(not isinstance(field, str) or not field.isidentifier() for field in spec["fields"])):
            raise DiagnosticError("invalid_resource_descriptor")
        prefix = "/apis/" + version if "/" in version else "/api/" + version
        namespaces = args.namespace if spec["namespaced"] and args.namespace else [None]
        for namespace in namespaces:
            scoped = prefix + "/namespaces/" + quote(namespace, safe="") if namespace is not None else prefix
            result.append({"kind": kind, "api_version": version, "resource": resource,
                "scope": namespace if namespace is not None else "all_namespaces" if spec["namespaced"] else "cluster",
                "discovery_path": prefix, "list_path": scoped + "/" + resource,
                "planned_safe_fields": sorted(spec["fields"])})
    return result


def _output_path(args):
    if not args.output:
        raise DiagnosticError("collection_output_required")
    candidate = Path(args.output).expanduser()
    if not candidate.is_absolute():
        raise DiagnosticError("collection_output_must_be_absolute")
    if any(path.is_symlink() for path in (candidate, *candidate.parents)):
        raise DiagnosticError("collection_output_symlink_forbidden")
    destination = candidate.resolve()
    if destination.is_relative_to(_source_root(args).parent):
        raise DiagnosticError("collection_output_inside_repository")
    if destination == Path(args.kubeconfig).resolve() or os.path.lexists(destination):
        raise DiagnosticError("collection_output_already_exists")
    return destination


def plan(args):
    """Inspect local declarations and selected context without invoking authentication."""
    args.kubeconfig = str(Path(args.kubeconfig).expanduser().resolve())
    if len(args.namespace) != len(set(args.namespace)) or any(
            len(name) > 63 or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", name) for name in args.namespace):
        raise DiagnosticError("invalid_namespace_scope")
    context, plugin = _selection(args)
    mode = "collect_once" if args.collect_once else "probe" if args.probe else "offline_plan"
    if args.collect_once:
        if not args.organization_id or not args.cluster_id:
            raise DiagnosticError("collection_identity_required")
        if not args.organization_name or not args.organization_name.strip():
            raise DiagnosticError("collection_organization_name_required")
        args.organization_name = args.organization_name.strip()
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier) for identifier in (args.organization_id, args.cluster_id)):
            raise DiagnosticError("invalid_collection_identity")
        args.output = str(_output_path(args))
    elif args.output:
        raise DiagnosticError("collection_output_requires_collect_once")
    return {"mode": mode, "kubeconfig": args.kubeconfig,
        "context": context, "context_selection": "explicit" if args.context is not None else "current_context",
        "tls_verification": "required", "credential_plugin_configured": plugin,
        "credential_plugin_allowed": bool(args.allow_credential_plugin), "probe_requested": bool(args.probe),
        "api_requests_attempted": 0,
        "full_inventory_collected": False, "resources": _catalog(args)}


def _sdk_client(args):
    try:
        from kubernetes import client, config
    except ImportError:
        raise DiagnosticError("dependency_missing_kubernetes") from None
    configuration = client.Configuration()
    configuration.debug = False
    configuration.retries = 0
    try:
        config.load_kube_config(config_file=args.kubeconfig, context=args.context,
                               client_configuration=configuration, persist_config=False)
        if configuration.verify_ssl is not True:
            raise DiagnosticError("tls_verification_required")
        return client.ApiClient(configuration=configuration)
    except DiagnosticError:
        raise
    except Exception:  # noqa: BLE001 - SDK auth errors can contain plugin output or credentials
        raise DiagnosticError("kubeconfig_authentication_failed") from None


def _get(api, path, *, timeout, metadata=False, emit=None):
    """Use the installed v37 SDK request/auth serializer; never enable HTTP debug."""
    request = api.param_serialize("GET", path, query_params=[("limit", 1)] if metadata else [],
        header_params={"Accept": METADATA_ACCEPT if metadata else "application/json"}, auth_settings=["BearerToken"])
    if emit:
        emit({"event": "request_started", "path": path})
    response = api.call_api(*request, _request_timeout=timeout)
    response.read()
    return api.response_deserialize(response, {"200": "object"}).data


def _outcome(exc):
    status = getattr(exc, "status", None)
    statuses = {401: "unauthorized", 403: "forbidden", 404: "not_found", 406: "metadata_only_unavailable", 429: "rate_limited"}
    if status in statuses:
        return statuses[status]
    if isinstance(exc, DiagnosticError):
        return str(exc)
    return "request_failed"


def probe(args, report, emit):
    """Probe server support separately from actual list authorization, without paging."""
    if report["credential_plugin_configured"] and not args.allow_credential_plugin:
        raise DiagnosticError("credential_plugin_requires_explicit_flag")
    emit({"event": "stage", "stage": "authentication"})
    api = _sdk_client(args)
    try:
        timeout = min(args.request_timeout, args.timeout)
        try:
            version = _get(api, "/version", timeout=timeout, emit=emit)
            selected = version.get("gitVersion") if isinstance(version, dict) else None
            value = {"event": "version", "outcome": "ok"}
            match = re.fullmatch(r"(v[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,6})(?:[-+].*)?", selected) if isinstance(selected, str) else None
            if match:
                value["git_version_core"] = match[1]
            emit(value)
        except Exception as exc:  # noqa: BLE001 - never print response/exception text
            outcome = _outcome(exc)
            emit({"event": "version", "outcome": outcome})
            if outcome in {"request_failed", "unauthorized", "rate_limited"}:
                return
        discovery = {}
        for path in dict.fromkeys(row["discovery_path"] for row in report["resources"]):
            try:
                payload = _get(api, path, timeout=timeout, emit=emit)
                if not isinstance(payload, dict) or not isinstance(payload.get("resources"), list):
                    raise DiagnosticError("invalid_discovery_response")
                discovery[path] = {row["name"]: row.get("verbs", []) for row in payload["resources"]
                                   if isinstance(row, dict) and isinstance(row.get("name"), str)}
                emit({"event": "discovery", "path": path, "outcome": "ok"})
            except Exception as exc:  # noqa: BLE001 - discovery denial does not prove a resource denial
                discovery[path] = None
                emit({"event": "discovery", "path": path, "outcome": _outcome(exc)})
        for ordinal, row in enumerate(report["resources"]):
            served = discovery[row["discovery_path"]]
            advertised = None if served is None else row["resource"] in served
            verbs = served.get(row["resource"], []) if advertised else []
            result = {"event": "resource", "ordinal": ordinal, "server_served": advertised,
                      "server_advertises_list": "list" in verbs if advertised and isinstance(verbs, list) else None}
            try:
                payload = _get(api, row["list_path"], timeout=timeout, metadata=True, emit=emit)
                # Only a valid collection response proves list access. Its item
                # contents are never reported; the probe does not count inventory.
                if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                    result.update(outcome="invalid_list_response", list_access="unconfirmed")
                elif payload.get("kind") != "PartialObjectMetadataList":
                    result["list_access"] = "confirmed"
                    result["outcome"] = "unexpected_metadata_response"
                else:
                    metadata = payload.get("metadata")
                    result.update(outcome="ok", list_access="confirmed", sample_nonempty=bool(payload["items"]),
                                  continuation_ignored=bool(metadata.get("continue")) if isinstance(metadata, dict) else False)
            except Exception as exc:  # noqa: BLE001 - scope-specific outcomes only
                result.update(outcome=_outcome(exc), list_access="unconfirmed")
            emit(result)
    finally:
        api.close()


def _identity(args, report):
    return {"organization_id": args.organization_id, "cluster_id": args.cluster_id,
            "organization_name": args.organization_name, "context": report["context"], "namespaces": args.namespace}


class _ObservedCollectionClient:
    """Observe the existing collector's SDK boundary without changing its flow."""

    def __init__(self, api, paths, emit):
        self.api, self.paths, self.emit, self.pending = api, paths, emit, None

    def param_serialize(self, method, path, **kwargs):
        if method != "GET" or path not in self.paths:
            raise DiagnosticError("undeclared_collection_request")
        request = self.api.param_serialize(method, path, **kwargs)
        self.pending = path
        return request

    def call_api(self, *args, **kwargs):
        if not args or args[0] != "GET" or self.pending not in self.paths:
            raise DiagnosticError("undeclared_collection_request")
        self.emit({"event": "request_started", "path": self.pending})
        return self.api.call_api(*args, **kwargs)

    def response_deserialize(self, *args, **kwargs):
        return self.api.response_deserialize(*args, **kwargs)

    def close(self):
        return self.api.close()


def _collection_summary(cluster, report):
    objects = cluster["objects"]
    evidence = cluster["sources"]["kubernetes"]
    coverage = evidence["coverage"]
    kinds = dict.fromkeys(row["kind"] for row in report["resources"])
    by_kind = {}
    for kind in kinds:
        scopes = {key: value for key, value in coverage.items() if key == kind or key.startswith(kind + "/")}
        by_kind[kind] = {"objects_saved": sum(value["kind"] == kind for value in objects.values()),
                         "coverage_complete": bool(scopes) and all(value["complete"] for value in scopes.values())}
    complete = bool(coverage) and all(value["complete"] for value in coverage.values())
    return {"state": evidence["metadata"]["state"], "objects_saved": len(objects), "counts_by_kind": by_kind,
            "coverage": coverage, "full_inventory_collected": complete}


def _private_json(path, document):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            json.dump(document, handle, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if descriptor is not None:
            os.close(descriptor)


def collect_once(args, report, emit):
    """Reuse the native collector and canonical checker inside the bounded child."""
    if report["credential_plugin_configured"] and not args.allow_credential_plugin:
        raise DiagnosticError("credential_plugin_requires_explicit_flag")
    if not args._stage_directory:
        raise DiagnosticError("collection_stage_required")
    source = _source_root(args)
    sys.path.insert(0, str(source))
    from nerdush import __version__
    from nerdush.topology2 import kubernetes as collector
    from nerdush.topology2.records import Snapshot, default_declaration, from_mapping

    standard = _document(_catalog_path(args), "resource_catalog_unreadable_or_invalid")
    spec = standard["sources"]["kubernetes"]
    collector.validate(spec)
    started_at = datetime.now(UTC).isoformat()
    cluster_options = SimpleNamespace(kubeconfig_file=args.kubeconfig, context=report["context"],
                                      name=None, namespaces=args.namespace)
    options = SimpleNamespace(request_timeout_seconds=min(args.request_timeout, args.timeout), page_size=500)
    paths = {row["list_path"] for row in report["resources"]}

    def client_factory(_cluster):
        emit({"event": "stage", "stage": "authentication"})
        auth = SimpleNamespace(kubeconfig=args.kubeconfig, context=report["context"])
        return _ObservedCollectionClient(_sdk_client(auth), paths, emit)

    cluster = collector._collect_cluster(args.cluster_id, cluster_options, options, spec, None,
                                         args.organization_id, client_factory=client_factory)
    metadata = cluster["sources"]["kubernetes"]["metadata"]
    canonical = {"organization": {"id": args.organization_id, "name": args.organization_name},
                 "kubernetes": {"clusters": {args.cluster_id: cluster}, "acquisition": dict(metadata)}}
    declaration = default_declaration()
    violations = declaration.check_record("Snapshot", canonical)
    if violations:
        raise DiagnosticError("canonical_schema_validation_failed")
    from_mapping(Snapshot, canonical)
    summary = _collection_summary(cluster, report)
    producer = {"nerdush_version": __version__,
                # These fingerprint the declarations actually loaded into this
                # worker, rather than rereading mutable repository files later.
                "collector_declaration_sha256": hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest(),
                "schema_kinds_sha256": hashlib.sha256(json.dumps(declaration.kinds, sort_keys=True).encode()).hexdigest()}
    payload = {"format": "nerdush-kubernetes-snapshot/v1",
               "collection": {**_identity(args, report), "started_at": started_at,
                              "finished_at": datetime.now(UTC).isoformat(), "producer": producer, **summary},
               "snapshot": canonical}
    stage = Path(args._stage_directory)
    snapshot_file = stage / "snapshot.json"
    _private_json(snapshot_file, payload)
    digest = hashlib.sha256(snapshot_file.read_bytes()).hexdigest()
    _private_json(stage / "validation.json", {"format": "nerdush-kubernetes-validation/v1", "validated": True,
        "identity": _identity(args, report), "sha256": digest})
    emit({"event": "collection_ready"})


def _output_parents(destination):
    missing, current = [], destination.parent
    while not current.exists():
        missing.append(current)
        current = current.parent
    if not current.is_dir():
        raise DiagnosticError("collection_output_parent_invalid")
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            if not directory.is_dir() or directory.is_symlink():
                raise DiagnosticError("collection_output_parent_invalid") from None
        else:
            # Only newly created parents are changed; existing operator-owned
            # directories retain their permissions.
            directory.chmod(0o700)


def _publish_collection(args, report, stage):
    """Verify canonical-validation proof and publish exclusively without overwrite."""
    snapshot_file, validation_file = Path(stage) / "snapshot.json", Path(stage) / "validation.json"
    for path in (snapshot_file, validation_file):
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o777 != 0o600:
            raise DiagnosticError("collection_stage_invalid")
    try:
        content = snapshot_file.read_bytes()
        payload = json.loads(content)
        validation = json.loads(validation_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise DiagnosticError("collection_stage_invalid") from None
    identity = _identity(args, report)
    if (not isinstance(validation, dict) or set(validation) != {"format", "validated", "identity", "sha256"}
            or validation["format"] != "nerdush-kubernetes-validation/v1" or validation["validated"] is not True
            or validation["identity"] != identity or validation["sha256"] != hashlib.sha256(content).hexdigest()
            or not isinstance(payload, dict) or set(payload) != {"format", "collection", "snapshot"}
            or payload["format"] != "nerdush-kubernetes-snapshot/v1"
            or not isinstance(payload["collection"], dict)
            or any(payload["collection"].get(key) != value for key, value in identity.items())):
        raise DiagnosticError("collection_stage_invalid")
    try:
        snapshot = payload["snapshot"]
        if (snapshot["organization"]["id"] != args.organization_id or snapshot["organization"]["name"] != args.organization_name
                or set(snapshot["kubernetes"]["clusters"]) != {args.cluster_id}):
            raise DiagnosticError("collection_stage_invalid")
        summary = _collection_summary(snapshot["kubernetes"]["clusters"][args.cluster_id], report)
        if any(payload["collection"].get(key) != value for key, value in summary.items()):
            raise DiagnosticError("collection_stage_invalid")
    except (KeyError, TypeError):
        raise DiagnosticError("collection_stage_invalid") from None
    if summary["state"] not in {"ok", "partial", "failed"}:
        raise DiagnosticError("collection_stage_invalid")
    destination = _output_path(args)
    directory = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    directory_sync_failed = False
    try:
        try:
            # Same-directory staging guarantees one filesystem. link() is an
            # atomic exclusive publication: an existing output is never replaced.
            os.link(snapshot_file, destination.name, dst_dir_fd=directory, follow_symlinks=False)
        except FileExistsError:
            raise DiagnosticError("collection_output_already_exists") from None
        try:
            os.fsync(directory)
        except OSError:
            # The complete validated file is already published. Retain it and
            # report the durability uncertainty instead of claiming no file or
            # deleting an operator-visible path after publication.
            directory_sync_failed = True
    finally:
        os.close(directory)
    report.update(output=str(destination), saved=True, collection_state=summary["state"], **{
        key: value for key, value in summary.items() if key != "state"})
    if directory_sync_failed:
        report["publication_warning"] = "output_directory_fsync_failed"
        return 2
    return 0 if summary["state"] == "ok" and summary["full_inventory_collected"] else 2


def _emit(value):
    print(json.dumps(value, separators=(",", ":")), flush=True)


def _worker(args):
    # Only this disposable diagnostic worker is silenced. The parent never
    # forwards raw stdout/stderr from credential plugins or dependencies.
    logging.disable(logging.CRITICAL)
    try:
        report = plan(args)
        if args.collect_once:
            collect_once(args, report, _emit)
        else:
            probe(args, report, _emit)
        _emit({"event": "complete"})
        return 0
    except Exception as exc:  # noqa: BLE001 - controlled worker protocol excludes payloads
        _emit({"event": "failure", "outcome": _outcome(exc)})
        return 1


def _kill_group(process):
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


def _events(stdout, report):
    """Discard arbitrary dependency/plugin output rather than forwarding it."""
    outcomes = {"ok", "unauthorized", "forbidden", "not_found", "metadata_only_unavailable", "rate_limited",
                "request_failed", "invalid_discovery_response", "invalid_list_response", "unexpected_metadata_response",
                "dependency_missing_pyyaml", "dependency_missing_kubernetes", "kubeconfig_unreadable_or_invalid",
                "invalid_kubeconfig", "kubeconfig_selection_not_unique", "kubeconfig_context_required",
                "tls_verification_required", "https_api_endpoint_required", "resource_catalog_unreadable_or_invalid",
                "invalid_resource_descriptor", "invalid_namespace_scope", "credential_plugin_requires_explicit_flag",
                "kubeconfig_authentication_failed", "collection_runtime_unavailable", "collection_output_required",
                "collection_output_must_be_absolute", "collection_output_symlink_forbidden", "collection_output_inside_repository",
                "collection_output_already_exists", "collection_identity_required", "invalid_collection_identity",
                "collection_organization_name_required",
                "collection_output_requires_collect_once", "collection_stage_required", "undeclared_collection_request",
                "canonical_schema_validation_failed", "collection_output_parent_invalid", "collection_stage_invalid"}
    discovery_paths = {row["discovery_path"] for row in report["resources"]}
    request_paths = {"/version", *discovery_paths, *(row["list_path"] for row in report["resources"])}
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            continue
        kind = event["event"]
        if kind == "complete":
            valid = set(event) == {"event"}
        elif kind == "collection_ready":
            valid = report["mode"] == "collect_once" and set(event) == {"event"}
        elif kind == "stage":
            valid = set(event) == {"event", "stage"} and event["stage"] == "authentication"
        elif kind == "request_started":
            valid = (set(event) == {"event", "path"} and isinstance(event["path"], str)
                     and event["path"] in request_paths)
        elif kind in {"version", "discovery", "failure"}:
            optional = {"git_version_core"} if kind == "version" else set()
            required = {"event", "outcome"} | ({"path"} if kind == "discovery" else set())
            valid = (required <= set(event) <= required | optional
                     and isinstance(event.get("outcome"), str) and event["outcome"] in outcomes
                     and (kind != "discovery" or isinstance(event.get("path"), str) and event["path"] in discovery_paths)
                     and ("git_version_core" not in event or isinstance(event["git_version_core"], str)
                          and re.fullmatch(r"v[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,6}", event["git_version_core"])))
        elif kind == "resource":
            required = {"event", "ordinal", "server_served", "server_advertises_list", "outcome", "list_access"}
            optional = {"sample_nonempty", "continuation_ignored"}
            valid = (required <= set(event) <= required | optional
                     and type(event["ordinal"]) is int and 0 <= event["ordinal"] < len(report["resources"])
                     and isinstance(event["outcome"], str) and event["outcome"] in outcomes
                     and isinstance(event["list_access"], str) and event["list_access"] in {"confirmed", "unconfirmed"}
                     and all(event[field] is None or type(event[field]) is bool for field in ("server_served", "server_advertises_list"))
                     and all(type(event[field]) is bool for field in optional if field in event))
        else:
            valid = False
        if valid:
            events.append(event)
    return events


def supervise(args, report):
    """Bound SDK/helper execution in a separate process group, including interrupts."""
    command = [sys.executable, str(Path(__file__).resolve()), "--_worker", "--collect-once" if args.collect_once else "--probe", "--kubeconfig", args.kubeconfig,
               "--timeout", str(args.timeout), "--request-timeout", str(args.request_timeout)]
    # Pin the locally inspected selection even if current-context changes while
    # the child starts. Never let the SDK choose a different context implicitly.
    command.extend(["--context", report["context"]])
    if args.catalog:
        command.extend(["--catalog", str(Path(args.catalog).expanduser().resolve())])
    for namespace in args.namespace:
        command.extend(["--namespace", namespace])
    if args.allow_credential_plugin:
        command.append("--allow-credential-plugin")
    if args.collect_once:
        command.extend(["--output", args.output, "--organization-id", args.organization_id,
                        "--organization-name", args.organization_name, "--cluster-id", args.cluster_id,
                        "--_stage-directory", args._stage_directory])
    previous_term = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, _frame):
        raise _SignalInterrupt(signum)

    process, stdout, outcome, code = None, "", "completed", 0
    signal.signal(signal.SIGTERM, interrupted)
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", start_new_session=os.name == "posix")
        try:
            stdout, _ = process.communicate(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            outcome, code = "deadline_exceeded", 124
        except KeyboardInterrupt as exc:
            outcome, code = "interrupted", 128 + getattr(exc, "signum", signal.SIGINT)
        finally:
            if code in {124, 130, 143} or process.poll() is None:
                _kill_group(process)
                try:
                    stdout, _ = process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    stdout = ""
    finally:
        signal.signal(signal.SIGTERM, previous_term)
    events = _events(stdout, report)
    state_field = "collection_state" if args.collect_once else "probe_state"
    report.update(api_requests_attempted=sum(row["event"] == "request_started" for row in events), probe_events=events)
    report[state_field] = outcome
    if code == 0:
        completed = any(row["event"] == "complete" for row in events)
        resources = {row["ordinal"] for row in events if row["event"] == "resource"}
        if process.returncode != 0 or not completed or any(row["event"] == "failure" for row in events):
            report[state_field], code = "failed", 1
        elif args.collect_once:
            if not any(row["event"] == "collection_ready" for row in events):
                report[state_field], code = "failed", 1
        elif resources != set(range(len(report["resources"]))) or any(
                row.get("outcome") != "ok" for row in events if "outcome" in row):
            report[state_field], code = "partial", 2
    return code


def main(argv=None):
    args = parser().parse_args(argv)
    if args._worker:
        if not args.probe and not args.collect_once:
            return 2
        return _worker(args)
    try:
        report = plan(args)
        if (args.probe or args.collect_once) and report["credential_plugin_configured"] and not args.allow_credential_plugin:
            raise DiagnosticError("credential_plugin_requires_explicit_flag")
        if args.collect_once:
            destination = _output_path(args)
            _output_parents(destination)
            report["saved"] = False
            with tempfile.TemporaryDirectory(prefix=".nerdush-kubernetes-export-", dir=destination.parent) as stage:
                args._stage_directory = stage
                code = supervise(args, report)
                if code == 0:
                    code = _publish_collection(args, report, stage)
            report.pop("resources", None)
            report["failures"] = [row["outcome"] for row in report.pop("probe_events", []) if row["event"] == "failure"]
        else:
            code = supervise(args, report) if args.probe else 0
        print(json.dumps(report, indent=2))
        return code
    except Exception as exc:  # noqa: BLE001 - no raw kubeconfig/SDK payloads in operator output
        print(json.dumps({"mode": "collect_once" if args.collect_once else "probe" if args.probe else "offline_plan",
                          "state": "failed", "reason": _outcome(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
