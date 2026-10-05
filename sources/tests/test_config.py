from pathlib import Path

import pytest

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
    with pytest.raises(ValueError, match="exactly once"):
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
    assert semantic_settings.redis_scan_count == 500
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
        "openai_gpt56_luna",
        "fireworks_deepseek-v4p1-flash",
        "gemini_38_flash_thinking",
    ]
    # Delegation levels are the single source of model policy. The legacy
    # global consultation whitelist is deliberately empty.
    assert settings.llm.defaults.consultation_models == []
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
    assert settings.agent.enable_model_consultation is True
    assert settings.agent.delegation.enabled is True
    assert settings.agent.delegation.max_level == 4
    assert settings.agent.delegation.max_calls_per_request == 1
    assert settings.agent.delegation.primary_max_output_tokens == 16_384
    assert settings.agent.delegation.levels["E2"].models == [
        "openai_gpt56_luna_high",
        "gemini_38_flash_thinking",
        "fireworks_deepseek-v4p1-flash_thinking",
    ]
    assert settings.agent.delegation.levels["E3"].models == [
        "openai_gpt56_terra",
        "gemini_31_pro",
        "fireworks_deepseek_v4_pro_0813",
    ]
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
        == 16_384
    )
    assert (
        settings.agent.conversation_segments.session_passport.summary_retry_max_tokens
        == 32_768
    )
    assert settings.agent.conversation_segments.hnsw_m == 16
    assert settings.agent.conversation_segments.hnsw_ef_runtime == 50
    assert settings.session_lifecycle.retention_cleanup_enabled is False
    assert settings.redis.vector_db == 0
    assert settings.redis.checkpoint_db == 0
    assert settings.agent.max_model_output_tokens == 4096
    assert settings.agent.max_model_calls == 24
    assert settings.agent.topology2_query.static_ttl_seconds == 900
    assert settings.agent.topology2_query.live_ttl_seconds == 45
    assert settings.agent.topology2_query.refresh_ahead_ratio == 0.8
    assert settings.agent.topology2_query.refresh_min_delay_seconds == 1
    assert settings.agent.topology2_query.live_refresh_timeout_seconds == 180
    assert settings.agent.topology2_query.sql_memory_mb == 16_384
    assert settings.agent.topology2_query.sql_ingest_batch_rows == 16_384
    assert settings.agent.topology2_query.sql_ingest_batch_bytes == 33_554_432
    assert not hasattr(settings.agent, "tool_prefetch")
    semantic_cache = settings.agent.context_broker.semantic_cache
    assert settings.agent.context_broker.classifier_enabled is False
    assert semantic_cache.enabled is False
    assert semantic_cache.embedding_route == "knowledge"
    assert semantic_cache.similarity_threshold == 0.94
    assert semantic_cache.ambiguity_margin == 0.02
    assert semantic_cache.hnsw_m == 16
    assert semantic_cache.hnsw_ef_construction == 200
    assert semantic_cache.hnsw_ef_runtime == 50
    assert semantic_cache.context_entries == 4
    assert semantic_cache.prompt_version == "topology2-e0-intent-v7"
    assert semantic_cache.catalog_version == "topology2-duckdb-v7"
    assert semantic_cache.background_validation_enabled is False
    assert semantic_cache.validation_interval_seconds == 60
    assert semantic_cache.validation_first_run_seconds == 5
    assert semantic_cache.validation_batch_size == 64
    assert semantic_cache.validation_scan_count == 100
    assert semantic_cache.validation_ttl_seconds == 86_400
    assert semantic_cache.schema_version == "v2"
    assert settings.agent.context_broker.classifier_history_messages == 0
    assert settings.agent.persistence.enabled is True
    assert settings.agent.persistence.worker_interval_seconds == 1.0
    assert settings.agent.persistence.batch_size == 8
    assert settings.agent.persistence.max_attempts == 5
    assert settings.agent.tool_cache.enabled is True
    assert settings.agent.tool_cache.live_freshness_seconds == 120.0
    assert "Scope and truth" in settings.llm.defaults.system_prompt
    assert "Output contract" in settings.llm.defaults.system_prompt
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
    assert settings.topology.snmp_community == "public"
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
    from pydantic import ValidationError

    from nerdush.config import RedisSettings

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
    assert "gemini_31_pro" in settings.llm.models
    assert "ollama_qwen3_14b" not in settings.llm.models
    assert settings.llm.connections["fireworks_primary"].driver == "fireworks"
    assert "fireworks_nemotron_lightning_3p5_30b_a3b" not in settings.llm.models
    assert settings.llm.models["fireworks_deepseek-v4p1-flash"].capability == "chat"
    assert settings.llm.models["embedding_qwen_fireworks"].capability == "embedding"
    assert all(
        model.capability == "embedding" or name.startswith(("openai_", "gemini_", "fireworks_deepseek"))
        for name, model in settings.llm.models.items()
    )


# Regression case: active llm config uses fireworks key environment reference.
def test_active_llm_config_uses_fireworks_key_environment_reference(
    monkeypatch,
) -> None:
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(_config_path())

    fireworks = settings.llm.connections["fireworks_primary"]
    assert fireworks.api_key is None
    assert fireworks.api_key_env == "FIREWORKS_API_KEY"
    registry = EmbeddingRegistry(
        settings.llm.connections,
        settings.llm.models,
        settings.llm.embeddings,
    )
    descriptor = registry.descriptor(route_name="knowledge")
    assert descriptor.provider == "fireworks"
    assert descriptor.model == "fireworks/qwen3-embedding-8b"


# Regression case: config requires telegram token environment when inline token is
# absent.
def test_config_requires_telegram_token_environment_when_inline_token_is_absent(
    monkeypatch,
) -> None:
    monkeypatch.delenv("NERDUSH_TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="Telegram bot token is missing"):
        load_settings(_config_path())


# The previous version of this test compared __version__ against a
# hardcoded string and went stale on every bump. A stricter replacement --
# require a docs/releases/{version}.md for the current version -- was tried
# and reverted: work on this project alternates between Claude and ChatGPT
# across sessions, and ChatGPT bumping the version has no way to know this
# convention exists. A test that predictably fails for a collaborator who
# was never told the rule doesn't enforce discipline, it just adds friction
# nobody can act on. Writing a release note for a substantial change is
# still worthwhile; it is just not mechanically gated here.


# Regression case: nlp routing uses the versioned compiled rule catalog.
def test_nlp_routing_uses_the_versioned_compiled_rule_catalog(monkeypatch) -> None:
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")

    settings = load_settings(_config_path())

    assert settings.agent.nlp_routing.enabled is True
    assert settings.agent.nlp_routing.rules_version == "v2"
    assert settings.agent.nlp_routing.compile_on_startup is True
    assert settings.agent.nlp_routing.matcher_mode == "grammar_v5"
    assert settings.agent.nlp_routing.actions_dir == "routing/nlp/actions"
    assert settings.agent.nlp_routing.datasets_dir == "routing/nlp/datasets"
    assert (
        settings.agent.nlp_routing.tool_catalog_file
        == "routing/nlp/tool-catalog.v1.yml"
    )
    assert settings.agent.nlp_routing.selected_compiled_rules_file == (
        "/opt/nerdush/nlp/compiled/actions.v5.yml"
    )
    assert settings.agent.nlp_routing.selected_compilation_report_file == (
        "/opt/nerdush/nlp/compiled/compilation-report.v5.json"
    )
    assert settings.agent.nlp_routing.selected_compilation_manifest_file == (
        "/opt/nerdush/nlp/compiled/compilation-manifest.v5.json"
    )
    assert settings.agent.nlp_routing.supported_languages == {
        "ru",
        "en",
        "he",
        "es",
        "pt",
    }
    assert settings.agent.nlp_routing.stanza_model_packages == {
        "en": "default",
        "es": "default",
        "he": "default",
        "pt": "default",
        "ru": "default",
    }
    assert settings.agent.nlp_routing.stanza_model_dir == "/opt/nerdush/nlp/stanza"
    assert settings.agent.nlp_routing.stanza_resources_version == "1.14.0"
    assert settings.agent.nlp_routing.stanza_use_gpu is False
    assert settings.agent.nlp_routing.stanza_torch_num_threads == 4
    assert settings.agent.nlp_routing.stanza_torch_num_interop_threads == 1
    assert settings.agent.nlp_routing.source_priorities["manual"] > max(
        priority
        for source, priority in settings.agent.nlp_routing.source_priorities.items()
        if source != "manual"
    )
    assert settings.agent.nlp_routing.require_linguistic_backend is True


# Regression case: grammar v5 uses isolated artifacts and selector allowlist.
def test_grammar_v5_uses_isolated_artifacts_and_selector_allowlist() -> None:
    from nerdush.config import NlpRoutingSettings

    settings = NlpRoutingSettings(matcher_mode="grammar_v5")

    assert settings.selected_compiled_rules_file.endswith("actions.v5.yml")
    assert settings.selected_compilation_report_file.endswith(
        "compilation-report.v5.json"
    )
    assert settings.selected_compilation_manifest_file.endswith(
        "compilation-manifest.v5.json"
    )
    assert settings.stanza_preload_on_startup is True
    assert settings.identity_index_startup_policy == "warn"
    assert settings.asset_selector_allowlist == {
        "monitoring.host_state",
        "monitoring.service_state",
        "monitoring.problem_service",
        "monitoring.acknowledged",
        "monitoring.downtime",
    }


# Regression case: asset selector allowlist accepts only canonical namespaces.
def test_asset_selector_allowlist_accepts_only_canonical_namespaces() -> None:
    from nerdush.config import NlpRoutingSettings

    with pytest.raises(ValueError, match="canonical selectors"):
        NlpRoutingSettings(asset_selector_allowlist={"Linux", "monitoring.host_state"})


# Regression case: discovery data defaults to two week retention and weekly refresh.
def test_source_collector_ttl_and_schedule_settings_are_preserved() -> None:
    from nerdush.config import TopologySettings

    settings = TopologySettings()
    assert settings.generation_ttl_seconds == 1_209_600
    assert settings.discovery_schedule_enabled is True
    assert settings.discovery_schedule_timezone == "Asia/Jerusalem"
    assert settings.discovery_schedule_hour == 2
    assert settings.discovery_schedule_minute == 0


# Regression case: agent model tool budget defaults are bounded.
def test_agent_model_tool_budget_defaults_are_bounded() -> None:
    from nerdush.config import AgentSettings

    settings = AgentSettings()
    assert settings.max_model_tool_calls == 6
    assert settings.max_identical_model_tool_calls == 1


# Regression case: container build uses authoritative application requirements.
def test_container_build_uses_authoritative_application_requirements() -> None:
    dockerfile = Path(__file__).parents[2] / "Dockerfile"

    assert (
        "COPY sources/requirements.txt /config/requirements.txt"
        in dockerfile.read_text(encoding="utf-8")
    )



# Regression case: zfs inventory settings are explicit in config.
def test_zfs_inventory_settings_are_explicit_in_config(monkeypatch) -> None:
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    settings = load_settings(_config_path())
    assert settings.topology.zfs_tool_dynamic_cache_ttl_seconds == 300
    assert settings.topology.zfs_tool_stable_cache_ttl_seconds == 21_600
    assert settings.topology.zfs_tool_max_dataset_records == 100
    assert settings.topology.zfs_tool_max_snapshot_records == 200
    assert settings.topology.zfs_tool_max_property_datasets == 50

# Regression case: semantic cache embedding route must exist.
def test_semantic_cache_embedding_route_must_exist(monkeypatch) -> None:
    from nerdush.config import Settings

    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    payload = load_settings(_config_path()).model_dump()
    payload["agent"]["context_broker"]["semantic_cache"]["enabled"] = True
    payload["agent"]["context_broker"]["semantic_cache"]["embedding_route"] = "missing"

    with pytest.raises(
        ValueError,
        match="agent.context_broker.semantic_cache.embedding_route",
    ):
        Settings.model_validate(payload)


# Regression case: turn receipt database must match session database.
def test_turn_receipt_database_must_match_session_database(monkeypatch) -> None:
    from nerdush.config import Settings

    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-fireworks-key")
    payload = load_settings(_config_path()).model_dump()
    payload["feedback"]["turn_receipt"]["redis_db"] = 1

    with pytest.raises(
        ValueError,
        match="feedback.turn_receipt.redis_db must equal redis.session_db",
    ):
        Settings.model_validate(payload)
