"""Acquire explicit network diagnostics without manufacturing inventory identities."""
from __future__ import annotations

from nerdush.tool_runtime import collector_source_enabled
from nerdush.topology2.query_common import QueryError

from .engine import issue

REGISTRATION_FIELDS = (
    "address", "registrar", "source_url", "name", "handle", "start_address",
    "end_address", "country", "organization", "observed_at",
)
PROBE_FIELDS = (
    "target", "address", "probe", "source", "source_type", "collected_at",
    "success", "returncode", "output", "truncated", "http_status",
    "certificate_verified", "connect_seconds", "tls_ready_seconds",
    "total_seconds", "ports", "port_states",
)
PROBES = {"ping", "mtr", "tracepath", "http", "nmap"}


class ExternalNetworkDiagnostics:
    def __init__(self, settings, ipv6, rdap, probe_service, *, probe_cache_ttl_seconds):
        self.settings = settings
        self.ipv6 = ipv6
        self.rdap = rdap
        self.probe_service = probe_service
        self.probe_cache_ttl_seconds = probe_cache_ttl_seconds

    @property
    def probes_configured(self) -> bool:
        return self.probe_service is not None and bool(self.settings.targets)

    @property
    def probes_enabled(self) -> bool:
        return self.probes_configured and collector_source_enabled("network_probe")

    async def registration(self, target, *, freshness):
        if not isinstance(target, str):
            raise QueryError("public_ip_required")
        if self.rdap is None:
            return report("rdap", REGISTRATION_FIELDS, {"error": "rdap_disabled"})
        try:
            data = await self.rdap.lookup(target, force_refresh=freshness == "live")
        except ValueError as exc:
            raise QueryError(str(exc)) from exc
        return report("rdap", REGISTRATION_FIELDS, data, self.settings.rdap_cache_ttl_seconds)

    async def probe(self, target, operation, options, *, freshness):
        if not isinstance(target, str) or not isinstance(operation, str) or operation not in PROBES:
            raise QueryError("invalid_external_network_probe")
        if any(type(value) is not int or value < 1 for value in options.values()):
            raise QueryError("invalid_network_probe_options")
        if ("port" in options and operation not in {"http", "nmap"}
                or "count" in options and operation not in {"ping", "mtr"}):
            raise QueryError("network_probe_option_not_applicable")
        if not self.probes_enabled:
            return report("network_probe", PROBE_FIELDS, {"error": "external_network_probes_disabled"})
        try:
            data = await self.probe_service.query_external(
                target, operation, targets=self.settings.targets, ipv6=self.ipv6,
                force_refresh=freshness == "live", **options,
            )
        except ValueError as exc:
            raise QueryError(str(exc)) from exc
        except (OSError, RuntimeError):
            data = {"target": target, "probe": operation, "error": "external_network_probe_execution_failed"}
        return report("network_probe", PROBE_FIELDS, data, self.probe_cache_ttl_seconds)


def report(source, fields, data, cache_ttl_seconds=None):
    error = data.get("error")
    observed_at = data.get("observed_at") or data.get("collected_at")
    fields = (*fields, "error")
    row = {field: data.get(field) for field in fields}
    coverage = "complete" if not error else "unknown"
    return {
        "source": source,
        "source_attempts": [source] if observed_at or not error else [],
        "source_backed": not error,
        "source_observed_at": observed_at,
        "observed_at": observed_at,
        "live_cache": {"ttl_seconds": cache_ttl_seconds} if data.get("cache_hit") else {},
        "rows": [row],
        "columns": list(fields),
        "column_units": {name: "second" for name in ("connect_seconds", "tls_ready_seconds", "total_seconds")
                         if name in fields},
        "query_complete": not error,
        "execution_status": "failed" if error else "complete",
        "availability": "unknown" if error else "present",
        "coverage": dict.fromkeys(("objects", "fields", "predicates"), coverage),
        "issues": [issue(source, error, error)] if error else [],
        **({"error": error} if error else {}),
    }
