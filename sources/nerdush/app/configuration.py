"""Strict, single-file operator configuration for Nerdush AI V2.

``sources/config.yml`` is the only source of runtime-configurable values.  This
module performs no network I/O and never substitutes Python defaults for values
that an operator can change.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import yaml

from nerdush.capabilities.infrastructure.discovery import DiscoveryPolicy, Network
from nerdush.capabilities.infrastructure.protocols import Asset
from nerdush.contracts.acquisition import AcquisitionPolicy
from nerdush.contracts.base import canonical_json
from nerdush.contracts.composition import CompositionPolicy
from nerdush.contracts.engines import EnginePolicy
from nerdush.contracts.knowledge import KnowledgeRuntimePolicy
from nerdush.contracts.lifecycle import LifecyclePolicy
from nerdush.contracts.memory_runtime import MemoryPolicy
from nerdush.contracts.planning import PlanningPolicy
from nerdush.contracts.transport import TelegramPolicy
from nerdush.contracts.understanding import LinguisticSettings

if TYPE_CHECKING:
    from nerdush.knowledge.web import WebSearchPolicy


_ROOT_FIELDS = {
    "schema_version", "runtime", "telegram", "redis", "checkmk",
    "web_search", "network_discovery", "topology", "profiling", "llm",
    "agent", "logging",
}
_AGENT_FIELDS = {
    "acquisition", "engines", "lifecycle", "planning", "composition",
    "knowledge", "memory", "linguistics",
}


class _UniqueLoader(yaml.SafeLoader):
    """Reject duplicate YAML keys instead of silently accepting the last one."""


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError("duplicate_configuration_key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping
)


@dataclass(frozen=True, slots=True)
class ApplicationConfiguration:
    values: dict
    telegram: dict
    acquisition: AcquisitionPolicy
    composition: CompositionPolicy
    engines: EnginePolicy
    knowledge: KnowledgeRuntimePolicy
    lifecycle: LifecyclePolicy
    memory: MemoryPolicy
    planning: PlanningPolicy
    linguistics: LinguisticSettings
    discovery: DiscoveryPolicy
    web_search: WebSearchPolicy


def _object(value, path):
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("configuration_object_required:" + path)
    return value


def _exact(value, expected, path):
    value = _object(value, path)
    if set(value) != set(expected):
        raise ValueError("configuration_fields_mismatch:" + path)
    return value


def _model(model, value, path):
    try:
        return model.model_validate_json(canonical_json(value), strict=True)
    except Exception:
        raise ValueError("configuration_policy_invalid:" + path) from None


def _positive(value, path, *, integer=False):
    allowed = (int,) if integer else (int, float)
    if type(value) not in allowed or value <= 0:
        raise ValueError("configuration_positive_value_required:" + path)


def _absolute(value, path):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("configuration_absolute_path_required:" + path)


def _read_yaml(path: Path):
    try:
        value = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueLoader)
    except (OSError, UnicodeError, yaml.YAMLError):
        raise ValueError("configuration_yaml_invalid") from None
    return _object(value, "root")


def _read_root_configuration(path: Path):
    config = _exact(_read_yaml(Path(path)), _ROOT_FIELDS, "root")
    if config["schema_version"] != 2:
        raise ValueError("unsupported_configuration_schema")
    return config


def read_linguistic_settings(path: Path) -> LinguisticSettings:
    """Read the NLP policy without importing network or persistence drivers."""
    config = _read_root_configuration(path)
    agent = _exact(config["agent"], _AGENT_FIELDS, "agent")
    return _model(LinguisticSettings, agent["linguistics"], "agent.linguistics")


def read_configuration(path: Path) -> ApplicationConfiguration:
    """Read and validate the complete operator configuration without live I/O."""
    path = Path(path)
    config = _read_root_configuration(path)

    runtime = _exact(config["runtime"], {
        "state_directory", "model_directory", "nlp_actions_directory",
        "nlp_datasets_directory", "nlp_evidence_directory",
        "nlp_tool_catalog_file", "nlp_compiled_catalog_file",
    }, "runtime")
    for name, value in runtime.items():
        _absolute(value, "runtime." + name)
    state = Path(runtime["state_directory"]).resolve()
    protected = [path.resolve(), *(Path(v).resolve() for k, v in runtime.items()
        if k != "state_directory")]
    if any(state == item or state in item.parents or item in state.parents
           for item in protected):
        raise ValueError("application_state_overlaps_readonly_input")
    compiled = Path(runtime["nlp_compiled_catalog_file"]).resolve()
    compiled_directory = compiled.parent
    others = [path.resolve(), state, Path(runtime["model_directory"]).resolve(),
              *(Path(runtime[name]).resolve() for name in (
                  "nlp_actions_directory", "nlp_datasets_directory",
                  "nlp_evidence_directory", "nlp_tool_catalog_file"))]
    if any(compiled_directory == item or compiled_directory in item.parents
           or item in compiled_directory.parents
           for item in others):
        raise ValueError("compiled_directory_overlaps_application_input_or_state")

    telegram = _exact(config["telegram"], {
        "tenant_id", "token_env", "allowed_user_ids", "allowed_chat_ids",
        "allow_any_group", "default_language", "request_timeout_seconds",
        "poll_timeout_seconds", "poll_lease_seconds", "progress_interval_seconds",
        "approval_ttl_seconds", "worker_concurrency",
    }, "telegram")
    if (not isinstance(telegram["tenant_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,255}", telegram["tenant_id"])):
        raise ValueError("invalid_tenant_id")
    if (not isinstance(telegram["token_env"], str)
            or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", telegram["token_env"])):
        raise ValueError("invalid_telegram_token_environment_name")
    if (not isinstance(telegram["allowed_user_ids"], list)
            or not telegram["allowed_user_ids"]
            or any(type(value) is not int or value <= 0 for value in telegram["allowed_user_ids"])):
        raise ValueError("explicit_telegram_authorization_required")
    if (not isinstance(telegram["allowed_chat_ids"], list)
            or any(type(value) is not int or value == 0 for value in telegram["allowed_chat_ids"])):
        raise ValueError("invalid_telegram_chat_authorization")
    if type(telegram["allow_any_group"]) is not bool:
        raise ValueError("invalid_telegram_group_policy")
    if telegram["default_language"] not in {"ru", "en", "he", "es", "pt"}:
        raise ValueError("invalid_default_language")
    for name in ("request_timeout_seconds", "poll_timeout_seconds",
                 "poll_lease_seconds", "progress_interval_seconds",
                 "approval_ttl_seconds", "worker_concurrency"):
        _positive(telegram[name], "telegram." + name, integer=True)
    if telegram["poll_timeout_seconds"] >= telegram["request_timeout_seconds"]:
        raise ValueError("telegram_request_timeout_must_exceed_poll_timeout")
    if telegram["poll_lease_seconds"] <= telegram["request_timeout_seconds"]:
        raise ValueError("telegram_poll_lease_must_exceed_request_timeout")

    redis = _exact(config["redis"], {
        "url", "namespace", "runtime_db", "session_db", "memory_db",
        "vector_db", "checkpoint_db", "socket_timeout_seconds",
        "connect_timeout_seconds", "transaction_attempts",
    }, "redis")
    url = urlsplit(redis["url"] if isinstance(redis["url"], str) else "")
    if (url.scheme not in {"redis", "rediss"} or not url.hostname
            or url.path not in {"", "/"} or url.query or url.fragment):
        raise ValueError("invalid_redis_url")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_-]{2,255}", str(redis["namespace"])):
        raise ValueError("invalid_redis_namespace")
    for name in ("runtime_db", "session_db", "memory_db", "vector_db", "checkpoint_db"):
        if type(redis[name]) is not int or not 0 <= redis[name] <= 15:
            raise ValueError("invalid_redis_database:" + name)
    if redis["vector_db"] != 0 or redis["checkpoint_db"] != 0:
        raise ValueError("redis_search_databases_must_be_zero")
    for name in ("socket_timeout_seconds", "connect_timeout_seconds"):
        _positive(redis[name], "redis." + name)
    _positive(redis["transaction_attempts"], "redis.transaction_attempts", integer=True)

    checkmk = _exact(config["checkmk"], {
        "livestatus_socket", "query_timeout_seconds", "max_concurrent_queries",
    }, "checkmk")
    _absolute(checkmk["livestatus_socket"], "checkmk.livestatus_socket")
    _positive(checkmk["query_timeout_seconds"], "checkmk.query_timeout_seconds")
    _positive(checkmk["max_concurrent_queries"], "checkmk.max_concurrent_queries", integer=True)

    web = _exact(config["web_search"], {
        "enabled", "base_url", "api_key_env", "timeout_seconds",
        "default_max_results", "default_search_depth", "include_domains",
        "exclude_domains",
    }, "web_search")
    from nerdush.knowledge.web import WebSearchPolicy
    web_search = WebSearchPolicy(enabled=web["enabled"], base_url=web["base_url"],
        api_key_env=web["api_key_env"], timeout_seconds=web["timeout_seconds"],
        max_results=web["default_max_results"], search_depth=web["default_search_depth"],
        include_domains=tuple(web["include_domains"]), exclude_domains=tuple(web["exclude_domains"]))

    raw_discovery = _exact(config["network_discovery"], {
        "enabled", "fping_binary", "timeout_ms", "cache_ttl_seconds",
        "process_timeout_seconds", "nmap_enabled", "nmap_binary",
        "nmap_fast_cache_ttl_seconds", "nmap_fast_top_ports",
        "nmap_cache_ttl_seconds", "nmap_process_timeout_seconds",
        "nmap_scan_batch_size", "nmap_reverse_dns", "nmap_dns_servers",
        "nmap_udp_enabled", "nmap_udp_top_ports", "networks", "refresh_seconds",
        "concurrency", "collect_hardware", "service_probes",
        "retired_dns_zones", "nvdct_path",
    }, "network_discovery")
    if not isinstance(raw_discovery["networks"], list):
        raise ValueError("discovery_networks_must_be_a_list")
    networks = []
    for item in raw_discovery["networks"]:
        item = _exact(item, {"id", "cidr", "dns_servers"}, "network_discovery.networks[]")
        networks.append(Network(item["id"], item["cidr"], tuple(item["dns_servers"])))
    discovery = DiscoveryPolicy(enabled=raw_discovery["enabled"], networks=tuple(networks),
        fping_binary=raw_discovery["fping_binary"],
        nmap_enabled=raw_discovery["nmap_enabled"],
        nmap_binary=raw_discovery["nmap_binary"],
        nmap_reverse_dns=raw_discovery["nmap_reverse_dns"],
        nmap_dns_servers=tuple(raw_discovery["nmap_dns_servers"]),
        refresh_seconds=raw_discovery["refresh_seconds"],
        fping_ttl=raw_discovery["cache_ttl_seconds"],
        fast_ttl=raw_discovery["nmap_fast_cache_ttl_seconds"],
        deep_ttl=raw_discovery["nmap_cache_ttl_seconds"],
        fping_timeout_ms=raw_discovery["timeout_ms"],
        fping_process_seconds=raw_discovery["process_timeout_seconds"],
        nmap_process_seconds=raw_discovery["nmap_process_timeout_seconds"],
        fast_ports=raw_discovery["nmap_fast_top_ports"],
        udp_ports=(raw_discovery["nmap_udp_top_ports"]
                   if raw_discovery["nmap_udp_enabled"] else 0),
        batch_size=raw_discovery["nmap_scan_batch_size"],
        concurrency=raw_discovery["concurrency"],
        collect_hardware=raw_discovery["collect_hardware"],
        service_probes=raw_discovery["service_probes"],
        retired_dns_zones=tuple(raw_discovery["retired_dns_zones"]),
        nvdct_path=raw_discovery["nvdct_path"])
    if discovery.enabled and not discovery.networks:
        raise ValueError("enabled_discovery_requires_networks")

    topology = _exact(config["topology"], {
        "runtime_inventory_path", "ansible_inventory_binary",
        "ansible_config_path", "ansible_vault_vars_path",
        "ansible_vault_password_file", "ansible_ssh_password_mechanism",
        "linux_inventory_resolve_timeout_seconds", "linux_ssh_binary",
        "linux_ssh_default_user", "linux_ssh_common_args",
        "linux_ssh_connect_timeout_seconds", "linux_ssh_max_output_bytes",
        "linux_proc_tool_timeout_seconds", "pfsense_known_hosts_path",
        "pfsense_config_timeout_seconds", "pfsense_config_max_bytes",
        "juniper_netconf_user", "juniper_netconf_port",
        "juniper_netconf_private_key_file", "juniper_netconf_ssh_common_args",
        "juniper_netconf_timeout_seconds", "ansible_facts_timeout_seconds",
        "ansible_forks", "ansible_gather_subset", "network_probe_timeout_seconds",
        "network_probe_max_count", "network_probe_max_hops",
        "network_probe_allowed_ports", "snmp_community", "snmp_version",
        "snmp_port", "snmp_tool_timeout_seconds", "snmp_tool_retries",
        "snmp_tool_global_concurrency", "snmp_tool_batch_size",
    }, "topology")
    for name in ("runtime_inventory_path", "ansible_config_path",
                 "ansible_vault_vars_path", "ansible_vault_password_file",
                 "pfsense_known_hosts_path", "juniper_netconf_private_key_file"):
        _absolute(topology[name], "topology." + name)
    if (not topology["ansible_inventory_binary"] or not topology["linux_ssh_binary"]
            or not topology["linux_ssh_default_user"]
            or topology["ansible_ssh_password_mechanism"] != "ssh_askpass"):
        raise ValueError("invalid_ssh_configuration")
    for name in ("linux_ssh_common_args", "juniper_netconf_ssh_common_args"):
        try:
            shlex.split(topology[name])
        except ValueError:
            raise ValueError("invalid_ssh_arguments:" + name) from None
    if (not isinstance(topology["ansible_gather_subset"], list)
            or not topology["ansible_gather_subset"]
            or any(not isinstance(item, str) or not item for item in topology["ansible_gather_subset"])):
        raise ValueError("invalid_ansible_gather_subset")
    ports = topology["network_probe_allowed_ports"]
    if (not isinstance(ports, list) or not ports or len(set(ports)) != len(ports)
            or any(type(port) is not int or not 1 <= port <= 65535 for port in ports)):
        raise ValueError("invalid_network_probe_ports")
    if (not topology["snmp_community"] or topology["snmp_version"] not in {"1", "2c"}
            or type(topology["snmp_tool_retries"]) is not int
            or topology["snmp_tool_retries"] < 0):
        raise ValueError("invalid_snmp_configuration")
    for name in ("juniper_netconf_port", "snmp_port", "snmp_tool_global_concurrency",
                 "snmp_tool_batch_size", "linux_inventory_resolve_timeout_seconds",
                 "linux_ssh_connect_timeout_seconds", "linux_ssh_max_output_bytes",
                 "linux_proc_tool_timeout_seconds", "pfsense_config_timeout_seconds",
                 "pfsense_config_max_bytes", "juniper_netconf_timeout_seconds",
                 "ansible_facts_timeout_seconds", "ansible_forks",
                 "network_probe_timeout_seconds", "network_probe_max_count",
                 "network_probe_max_hops"):
        _positive(topology[name], "topology." + name, integer=True)
    _positive(topology["snmp_tool_timeout_seconds"], "topology.snmp_tool_timeout_seconds")

    profiling = _exact(config["profiling"], {
        "enabled", "output_dir", "default_clock", "default_top",
    }, "profiling")
    if type(profiling["enabled"]) is not bool or profiling["default_clock"] not in {"wall", "cpu"}:
        raise ValueError("invalid_profiling_configuration")
    _absolute(profiling["output_dir"], "profiling.output_dir")
    _positive(profiling["default_top"], "profiling.default_top", integer=True)

    _validate_llm(config["llm"])
    logging = _exact(config["logging"], {"level", "format", "components", "diagnostics"}, "logging")
    levels = {"OFF", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    if logging["level"] not in levels - {"OFF"}:
        raise ValueError("invalid_log_level")
    if logging["format"] not in {"text", "json"}:
        raise ValueError("invalid_log_format")
    components = _exact(logging["components"], {
        "telegram", "lifecycle", "memory", "nlp", "understanding",
        "planning", "execution", "tools", "llm", "cache", "validation", "delivery",
    }, "logging.components")
    if any(value not in levels for value in components.values()):
        raise ValueError("invalid_component_log_level")
    diagnostics = _exact(logging["diagnostics"], {
        "stage_events", "timings", "request_ids", "model_usage", "cache_usage",
        "tool_calls", "tool_arguments", "tool_results", "exception_tracebacks",
        "user_text", "model_payloads", "understanding_details", "payload_limit_chars",
    }, "logging.diagnostics")
    if any(type(value) is not bool for name, value in diagnostics.items()
           if name != "payload_limit_chars"):
        raise ValueError("invalid_logging_diagnostic_switch")
    _positive(diagnostics["payload_limit_chars"],
              "logging.diagnostics.payload_limit_chars", integer=True)

    agent = _exact(config["agent"], _AGENT_FIELDS, "agent")
    acquisition = _model(AcquisitionPolicy, agent["acquisition"], "agent.acquisition")
    composition = _model(CompositionPolicy, agent["composition"], "agent.composition")
    engines = _model(EnginePolicy, agent["engines"], "agent.engines")
    knowledge = _model(KnowledgeRuntimePolicy, agent["knowledge"], "agent.knowledge")
    lifecycle = _model(LifecyclePolicy, agent["lifecycle"], "agent.lifecycle")
    memory = _model(MemoryPolicy, agent["memory"], "agent.memory")
    planning = _model(PlanningPolicy, agent["planning"], "agent.planning")
    linguistics = _model(LinguisticSettings, agent["linguistics"], "agent.linguistics")

    return ApplicationConfiguration(config, telegram, acquisition, composition,
        engines, knowledge, lifecycle, memory, planning, linguistics, discovery,
        web_search)


def _validate_llm(value):
    value = _exact(value, {
        "connections", "models", "profiles", "classifier", "embedding_route",
    }, "llm")
    connections = _object(value["connections"], "llm.connections")
    if not connections:
        raise ValueError("llm_connections_required")
    for name, item in connections.items():
        item = _exact(item, {"driver", "api_key_env", "base_url"}, "llm.connections." + name)
        if item["driver"] not in {"openai", "fireworks", "google", "ollama"}:
            raise ValueError("unsupported_llm_driver")
        if (item["api_key_env"] is not None
                and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", item["api_key_env"])):
            raise ValueError("invalid_llm_api_key_environment")
        endpoint = urlsplit(item["base_url"])
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
            raise ValueError("invalid_llm_endpoint")
    models = _object(value["models"], "llm.models")
    for name, item in models.items():
        if item.get("capability") == "chat":
            item = _exact(item, {"capability", "model", "connection", "context_length",
                "max_output_tokens", "timeout_seconds", "attempts", "provider_options"},
                "llm.models." + name)
            for field in ("context_length", "max_output_tokens", "timeout_seconds", "attempts"):
                _positive(item[field], "llm.models." + name + "." + field,
                          integer=field != "timeout_seconds")
            if item["max_output_tokens"] >= item["context_length"]:
                raise ValueError("llm_model_budget_invalid")
            _object(item["provider_options"], "llm.models." + name + ".provider_options")
        elif item.get("capability") == "embedding":
            item = _exact(item, {"capability", "model", "connection", "dimensions",
                "embedding_space_id", "index_version", "timeout_seconds"},
                "llm.models." + name)
            for field in ("dimensions", "index_version"):
                _positive(item[field], "llm.models." + name + "." + field, integer=True)
            _positive(item["timeout_seconds"], "llm.models." + name + ".timeout_seconds")
        else:
            raise ValueError("invalid_llm_model_capability")
        if item["connection"] not in connections or not isinstance(item["model"], str) or not item["model"]:
            raise ValueError("invalid_llm_model_binding")
    if not isinstance(value["profiles"], list) or not value["profiles"]:
        raise ValueError("llm_profiles_required")
    seen = set()
    for item in value["profiles"]:
        item = _exact(item, {"profile_class", "consultation_level", "candidates"}, "llm.profiles[]")
        key = (item["profile_class"], item["consultation_level"])
        if key in seen or not item["candidates"] or any(name not in models or models[name]["capability"] != "chat"
                                                        for name in item["candidates"]):
            raise ValueError("invalid_llm_profile")
        seen.add(key)
    classifier = _exact(value["classifier"], {
        "candidates", "comparison", "context", "semantic_cache",
    }, "llm.classifier")
    comparison = _exact(classifier["comparison"], {"enabled", "candidates", "max_pending_requests"},
                        "llm.classifier.comparison")
    context = _exact(classifier["context"], {"history_turns", "assistant_text_limit_chars"},
                     "llm.classifier.context")
    cache = _exact(classifier["semantic_cache"], {
        "enabled", "minimum_similarity", "minimum_confidence", "candidates",
        "max_entries_per_signature", "verification",
    }, "llm.classifier.semantic_cache")
    verification = _exact(cache["verification"], {"enabled", "max_pending_requests"},
                          "llm.classifier.semantic_cache.verification")
    primary = classifier["candidates"]
    compared = comparison["candidates"]
    if (not isinstance(primary, list) or not primary
            or any(name not in models or models[name]["capability"] != "chat" for name in primary)
            or not isinstance(comparison["enabled"], bool)
            or not isinstance(compared, list)
            or any(name not in models or models[name]["capability"] != "chat" for name in compared)
            or len(set(primary)) != len(primary) or len(set(compared)) != len(compared)
            or set(primary) & set(compared)):
        raise ValueError("invalid_llm_classifier")
    _positive(comparison["max_pending_requests"], "llm.classifier.comparison.max_pending_requests",
              integer=True)
    if (type(context["history_turns"]) is not int or not 0 <= context["history_turns"] <= 10
            or type(context["assistant_text_limit_chars"]) is not int
            or not 128 <= context["assistant_text_limit_chars"] <= 4096):
        raise ValueError("invalid_llm_classifier_context")
    if (type(cache["enabled"]) is not bool
            or type(cache["minimum_similarity"]) not in (int, float)
            or not 0 < cache["minimum_similarity"] <= 1
            or type(cache["minimum_confidence"]) not in (int, float)
            or not 0 < cache["minimum_confidence"] <= 1
            or type(cache["candidates"]) is not int or cache["candidates"] < 1
            or type(cache["max_entries_per_signature"]) is not int
            or cache["max_entries_per_signature"] < 1
            or type(verification["enabled"]) is not bool):
        raise ValueError("invalid_llm_classifier_semantic_cache")
    _positive(verification["max_pending_requests"],
              "llm.classifier.semantic_cache.verification.max_pending_requests", integer=True)
    if value["embedding_route"] not in models or models[value["embedding_route"]]["capability"] != "embedding":
        raise ValueError("invalid_embedding_route")


def telegram_policy(settings, token, username):
    """Bind configured ACL/timeouts to the identity carried by the bot token/API."""
    match = re.fullmatch(r"([1-9][0-9]*):[A-Za-z0-9_-]+", token or "")
    if match is None:
        raise ValueError("telegram_token_missing_or_invalid")
    return TelegramPolicy(revision="telegram-v2", tenant_id=settings["tenant_id"],
        bot_id=int(match.group(1)), bot_username=username,
        allowed_user_ids=tuple(settings["allowed_user_ids"]),
        allowed_chat_ids=tuple(settings["allowed_chat_ids"]),
        allow_any_group=settings["allow_any_group"],
        default_language=settings["default_language"],
        request_timeout_seconds=settings["request_timeout_seconds"],
        poll_timeout_seconds=settings["poll_timeout_seconds"],
        poll_lease_seconds=settings["poll_lease_seconds"],
        progress_interval_seconds=settings["progress_interval_seconds"],
        approval_ttl_seconds=settings["approval_ttl_seconds"],
        worker_concurrency=settings["worker_concurrency"])


def read_inventory(path: Path, topology: dict, *, run=subprocess.run,
                   environment=None) -> tuple[Asset, ...]:
    """Resolve the existing generated Ansible inventory and its vault variables."""
    path = Path(path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise ValueError("runtime_inventory_unavailable") from None
    hosts, memberships, group = {}, {}, ""
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            group = stripped[1:-1].strip()
            continue
        if group.endswith(":vars") or group.endswith(":children"):
            continue
        try:
            tokens = shlex.split(stripped, comments=True)
        except ValueError:
            raise ValueError("runtime_inventory_invalid") from None
        if not tokens or "=" in tokens[0]:
            continue
        name = tokens[0]
        variables = hosts.setdefault(name, {})
        memberships.setdefault(name, set()).add(group)
        for token in tokens[1:]:
            if "=" in token:
                key, item = token.split("=", 1)
                if key in {"ansible_host", "ansible_port", "ansible_user",
                           "ansible_private_key_file", "ansible_ssh_common_args",
                           "nerdush_platform"}:
                    variables[key] = item
    resolved = _resolved_inventory(path, topology, run=run,
                                   environment=environment)
    assets = []
    for name, declared in hosts.items():
        variables = {**declared, **resolved.get(name, {})}
        groups = memberships[name]
        platform = str(variables.get("nerdush_platform", "")).lower()
        if not platform:
            platform = ("junos" if "juniper_netconf" in groups else
                        "pfsense" if "pfsense" in groups else "linux")
        address = variables.get("ansible_host", "")
        try:
            address = str(ipaddress.ip_address(address))
        except ValueError:
            address = ""
        user = variables.get("ansible_user") or variables.get("ansible_ssh_user") or (
            topology["juniper_netconf_user"] if platform == "junos"
            else topology["linux_ssh_default_user"])
        try:
            port = int(variables.get("ansible_port") or (
                topology["juniper_netconf_port"] if platform == "junos" else 22))
        except (TypeError, ValueError):
            raise ValueError("runtime_inventory_invalid_port") from None
        key = (variables.get("ansible_private_key_file")
               or variables.get("ansible_ssh_private_key_file") or (
            topology["juniper_netconf_private_key_file"] if platform == "junos" else "")
        )
        common = " ".join(item for item in (
            topology["juniper_netconf_ssh_common_args"] if platform == "junos"
                else topology["linux_ssh_common_args"],
            str(variables.get("ansible_ssh_common_args") or ""),
        ) if item)
        known_hosts = _known_hosts(common)
        if platform == "pfsense" and not known_hosts:
            known_hosts = topology["pfsense_known_hosts_path"]
        password = str(variables.get("ansible_password")
                       or variables.get("ansible_ssh_pass") or "")
        assets.append(Asset(name=name, address=address, platform=platform,
            ssh_user=str(user), ssh_port=port, private_key=str(key),
            password=password, known_hosts=known_hosts, ssh_common_args=common,
            groups=tuple(sorted(group for group in groups if group))))
    if not assets:
        raise ValueError("runtime_inventory_empty")
    return tuple(sorted(assets, key=lambda item: item.name))


def _resolved_inventory(path, topology, *, run, environment):
    command = [topology["ansible_inventory_binary"], "-i", str(path), "--list",
               "--extra-vars", "@" + topology["ansible_vault_vars_path"],
               "--vault-password-file", topology["ansible_vault_password_file"]]
    child_environment = {**os.environ, **({} if environment is None else environment)}
    child_environment["ANSIBLE_CONFIG"] = topology["ansible_config_path"]
    child_environment["ANSIBLE_NOCOLOR"] = "1"
    try:
        completed = run(command, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="strict", check=False,
            timeout=topology["linux_inventory_resolve_timeout_seconds"],
            env=child_environment)
        if completed.returncode != 0:
            raise ValueError("runtime_inventory_resolution_failed")
        value = json.loads(completed.stdout)
        hostvars = value.get("_meta", {}).get("hostvars", {})
        if not isinstance(hostvars, dict) or any(not isinstance(item, dict)
                                                for item in hostvars.values()):
            raise ValueError("runtime_inventory_resolution_invalid")
        return hostvars
    except (OSError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError):
        raise ValueError("runtime_inventory_resolution_failed") from None


def _known_hosts(arguments):
    try:
        tokens = shlex.split(arguments)
    except ValueError:
        return ""
    for index, token in enumerate(tokens):
        if token.startswith("UserKnownHostsFile="):
            return token.partition("=")[2]
        if token == "-o" and index + 1 < len(tokens) and tokens[index + 1].startswith("UserKnownHostsFile="):
            return tokens[index + 1].partition("=")[2]
    return ""


def merge_monitored_assets(configured, hosts):
    """Overlay Checkmk names/aliases on the existing connection inventory."""
    assets = {asset.name: asset for asset in configured}
    for row in hosts:
        name = row.get("name")
        if not isinstance(name, str):
            raise ValueError("monitoring_inventory_invalid")
        aliases = tuple(sorted({str(value) for value in (row.get("alias"), row.get("display_name"))
                                if value and value != name}))
        groups = tuple(sorted(str(value) for value in (row.get("groups") or ())))
        address = row.get("address") or ""
        try:
            address = str(ipaddress.ip_address(address)) if address else ""
        except ValueError:
            address = ""
        prior = assets.get(name)
        if prior is None:
            assets[name] = Asset(name=name, aliases=aliases, address=address,
                                 platform="checkmk", groups=groups)
        else:
            from dataclasses import replace
            assets[name] = replace(prior,
                aliases=tuple(sorted(set(prior.aliases) | set(aliases))),
                address=prior.address or address,
                groups=tuple(sorted(set(prior.groups) | set(groups))))
    return tuple(sorted(assets.values(), key=lambda item: item.name))
