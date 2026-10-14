from pathlib import Path

import pytest
from pydantic import SecretStr
from nerdush.config import (
    ContextBrokerSettings,
    DeadlineSettings,
    _resolve_runtime_paths,
    load_settings,
)
from nerdush.models import EmbeddingRegistry
from nerdush.semantic_catalog import SemanticFieldCatalog


# Set up the test scenario for config path.
def _config_path() -> Path:
    root = Path(__file__).parents[1]
    runtime = root / "config.yml"
    return runtime if runtime.exists() else root / "config.example.yml"


# Regression case: output sanitizer has one runtime deadline.
def test_output_sanitizer_has_one_runtime_deadline() -> None:
    timeouts = DeadlineSettings().node_timeout_seconds

    assert timeouts["sanitize_output"] == 30.0
    assert "validate_result" not in timeouts
    assert "repair_final" not in timeouts


# Regression case: evidence source priority accepts reordering but not duplicates.
def test_evidence_source_priority_accepts_reordering_but_not_duplicates() -> None:
    settings = ContextBrokerSettings(
        evidence_source_priority=["redis", "snmp_netconf", "checkmk", "ssh"]
    )
    assert settings.evidence_source_priority[1] == "snmp_netconf"
    with pytest.raises(ValueError, match="unique source identifiers"):
        ContextBrokerSettings(evidence_source_priority=["redis", "redis", "checkmk", "ssh"])


# Regression case: resource field aliases reject ambiguous names.
def test_resource_field_aliases_reject_ambiguous_names() -> None:
    catalog = SemanticFieldCatalog.load_default()
    document = catalog.document.model_copy(deep=True)
    document.fields["host.cpu.logical_count"].aliases.append("capacity")
    document.fields["host.memory.total"].aliases.append("capacity")
    with pytest.raises(ValueError, match="ambiguous semantic alias"):
        SemanticFieldCatalog(document)


# Regression case: load settings uses fireworks chat and embeddings.
def test_load_settings_uses_fireworks_chat_and_embeddings(monkeypatch) -> None:
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    settings = load_settings(_config_path())
    assert settings.agent.context_broker.evidence_source_priority == [
        "redis", "checkmk", "snmp_netconf", "ssh"
    ]
    semantic_settings = settings.agent.context_broker.semantic_catalog
    from hashlib import sha256

    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.query_schema import QuerySchema
    assert semantic_settings.catalog_hash == sha256(QuerySchema(default_catalogue()).description().encode()).hexdigest()
    assert not hasattr(semantic_settings, "redis_scan_count")
    assert settings.checkmk.semantic_census_limit == 100_000
    assert settings.feedback.turn_receipt.enabled is True
    assert settings.feedback.turn_receipt.redis_db == settings.redis.session_db == 2
    assert settings.paths.base_dir == "/opt/nerdush"

    assert settings.bot_token.get_secret_value() == "test-token"
    assert set(settings.llm.connections) == {
        "fireworks_primary",
        "openai_primary",
        "gemini_primary",
    }
    fireworks = settings.llm.connections["fireworks_primary"]
    assert fireworks.driver == "fireworks"
    assert fireworks.api_key is None
    assert fireworks.api_key_env == "FIREWORKS_API_KEY"
    assert fireworks.base_url == "https://api.fireworks.ai/inference/v1"
    assert [item.model for item in settings.llm.defaults.chat_models] == [
        "openai_gpt6_luna",
        "gemini_38_flash",
        "fireworks_deepseek-v4p1-flash",
    ]
    assert not hasattr(settings.llm.defaults, "consultation_models")
    luna_fallback = settings.llm.models["openai_gpt56_luna"]
    assert luna_fallback.model == "gpt-5.6-luna"
    assert luna_fallback.mode == "tool_agent"
    assert luna_fallback.priority == 20
    assert luna_fallback.context_length == 1_000_000
    assert luna_fallback.max_output_tokens == 16_384
    assert luna_fallback.options == {
        "timeout": 180,
        "max_retries": 0,
        "use_responses_api": True,
        "reasoning": {"effort": "low", "summary": "auto"},
        "verbosity": "low",
    }
    deepseek_primary = settings.llm.models["fireworks_deepseek-v4p1-flash"]
    assert deepseek_primary.model == "accounts/fireworks/models/deepseek-v4p1-flash"
    assert deepseek_primary.priority == 10
    assert deepseek_primary.context_length == 1_000_000
    assert deepseek_primary.max_output_tokens == 16_384
    assert deepseek_primary.options["extra_body"] == {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
    }
    embedding = settings.llm.models["embedding_qwen_fireworks"]
    assert embedding.model == "fireworks/qwen3-embedding-8b"
    assert embedding.options["dimensions"] == 1024
    assert embedding.options["embedding_space_id"] == "qwen3-embedding-8b-1024"
    assert embedding.options["index_version"] == 2
    assert settings.llm.embeddings["incidents"].primary == "embedding_qwen_fireworks"
    assert settings.llm.embeddings["knowledge"].primary == "embedding_qwen_fireworks"
    assert settings.llm.embedding_warmup.enabled is False
    assert settings.llm.embedding_warmup.route == "knowledge"
    assert settings.llm.embedding_warmup.interval_seconds == 300
    assert settings.llm.embedding_warmup.first_run_seconds == 15
    assert settings.llm.chat_warmup.enabled is False
    assert "routing" not in settings.llm.embeddings
    assert not hasattr(settings.agent, "enable_model_consultation")
    assert not hasattr(settings.agent, "delegation")
    assert not hasattr(settings.agent, "conversation_memory")
    assert settings.agent.conversation_segments.context_length == 1_000_000
    assert settings.agent.conversation_segments.max_output_tokens == 16_384
    assert (
        settings.agent.conversation_segments.segment_summary.summary_max_tokens == 8192
    )
    assert (
        settings.agent.conversation_segments.segment_summary.summary_retry_max_tokens
        == 16_384
    )
    assert (
        settings.agent.conversation_segments.session_passport.summary_max_tokens
        == 6144
    )
    assert (
        settings.agent.conversation_segments.session_passport.summary_retry_max_tokens
        == 12_288
    )
    assert settings.agent.conversation_segments.hnsw_m == 16
    assert settings.agent.conversation_segments.hnsw_ef_runtime == 50
    assert settings.session_lifecycle.retention_cleanup_enabled is False
    assert settings.redis.vector_db == 0
    assert settings.redis.checkpoint_db == 0
    assert settings.agent.max_model_output_tokens == 4096
    assert settings.agent.max_model_calls == 24
    assert settings.agent.topology2_query.static_ttl_seconds == 86_400
    assert settings.agent.topology2_query.refresh_ahead_ratio == 0.8
    assert settings.agent.topology2_query.refresh_min_delay_seconds == 1
    assert not hasattr(settings.agent, "tool_prefetch")
    assert not hasattr(settings.agent.context_broker, "classifier_enabled")
    assert not hasattr(settings.agent.context_broker, "semantic_cache")
    assert settings.agent.persistence.enabled is True
    assert settings.agent.persistence.worker_interval_seconds == 1.0
    assert settings.agent.persistence.batch_size == 8
    assert settings.agent.persistence.max_attempts == 5
    assert settings.agent.tool_cache.enabled is True
    assert settings.agent.tool_cache.live_freshness_seconds == 120.0
    assert "Role and evidence" in settings.llm.defaults.system_prompt
    assert "AnswerDraftTransport" in settings.agent.persona.answer_prompt
    assert settings.telegram.activity.typing_enabled is True
    assert settings.telegram.activity.progress_enabled is True
    assert settings.telegram.activity.progress_min_interval_seconds == 1.5
    assert settings.telegram.reply_timeout_seconds == 30.0
    assert settings.telegram.reply_pending_ttl_seconds == 900
    assert settings.telegram.reply_pending_max_results == 8
    assert settings.agent.tool_result_encoding == "compact"
    assert settings.network_discovery.enabled is True
    assert settings.topology.service_probes_enabled is True
    assert settings.topology.snmp_probe_enabled is True
    assert "default" in settings.topology.snmp_community
    assert all(isinstance(value, SecretStr) for value in settings.topology.snmp_community.values())
    assert settings.topology.snmp_version == "2c"
    assert settings.topology.snmp_port == 161
    assert settings.topology.checkmk_agent_probe_enabled is True
    assert settings.topology.checkmk_agent_port == 6556
    assert settings.topology.runtime_inventory_path == "/opt/nerdush/ansible-hosts"
    assert settings.topology.inventory_lock_path == "/opt/nerdush/.ansible-hosts.lock"
    assert settings.topology.pfsense_known_hosts_path == (
        "/opt/nerdush/bot/recipes/ssh_keys/pfsense_known_hosts"
    )
    assert settings.profiling.output_dir == "/opt/nerdush/profiles"


# Regression case: runtime base dir expands only deployment paths.
def test_runtime_base_dir_expands_only_deployment_paths() -> None:
    data = {
        "paths": {"base_dir": "/srv/nerdush"},
        "topology": {
            "ansible_config_path": "bot/recipes/ansible.cfg",
            "ansible_vault_vars_path": "/run/secrets/vars.yml",
        },
        "agent": {
            "nlp_routing": {
                "actions_dir": "routing/nlp/actions",
            }
        },
    }

    _resolve_runtime_paths(data)

    assert data["paths"]["base_dir"] == "/srv/nerdush"
    assert data["topology"]["runtime_inventory_path"] == (
        "/srv/nerdush/ansible-hosts"
    )
    assert data["topology"]["ansible_config_path"] == (
        "/srv/nerdush/bot/recipes/ansible.cfg"
    )
    assert data["topology"]["ansible_vault_vars_path"] == (
        "/run/secrets/vars.yml"
    )
    assert data["agent"]["nlp_routing"]["actions_dir"] == (
        "routing/nlp/actions"
    )
    assert data["agent"]["nlp_routing"]["stanza_model_dir"] == (
        "/srv/nerdush/nlp/stanza"
    )
    assert data["profiling"]["output_dir"] == "/srv/nerdush/profiles"


# Regression case: runtime relative path cannot escape base dir.
def test_runtime_relative_path_cannot_escape_base_dir() -> None:
    data = {
        "paths": {"base_dir": "/srv/nerdush"},
        "topology": {"runtime_inventory_path": "../ansible-hosts"},
    }

    with pytest.raises(ValueError, match="escapes paths.base_dir"):
        _resolve_runtime_paths(data)


# Regression case: redis search backed databases must be zero.
def test_redis_search_backed_databases_must_be_zero() -> None:
    from nerdush.config import RedisSettings
    from pydantic import ValidationError

    for field in ("vector_db", "checkpoint_db"):
        try:
            RedisSettings.model_validate({field: 2})
        except ValidationError as exc:
            assert f"redis.{field} must be 0" in str(exc)
        else:
            raise AssertionError(f"{field}=2 was accepted")


# Regression case: inactive chat models are not loaded.
def test_inactive_chat_models_are_not_loaded(monkeypatch) -> None:
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(_config_path())

    assert "openai_primary" in settings.llm.connections
    assert "gemini_primary" in settings.llm.connections
    assert "ollama_local" not in settings.llm.connections
    assert "openai_gpt56_luna" in settings.llm.models
    assert "openai_gpt56_terra" in settings.llm.models
    assert "openai_gpt56_sol" in settings.llm.models
    assert "fireworks_qwen37" not in settings.llm.models
