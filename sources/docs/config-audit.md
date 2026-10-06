# Configuration usage and model policy audit

Audit date: 2026-10-05. Runtime baseline: 1.0.53.

This is the historical 1.0.53 audit. [1.0.54](releases/1.0.54.md) applies the
operator's model assignments and removes the retired delegation configuration/code;
its changes supersede the corresponding recommendations and usage findings below.
[1.0.65](releases/1.0.65.md) subsequently removes the separate classifier,
interpretation semantic cache, validation worker, classifier logging and automatic
level-routing setting. Understanding now runs within the main execution call.
The tables below describe the historical baseline, not current configuration.

This audit follows `bot.py -> bootstrap.build_container -> Telegram application`
and the registered agent graph, tools, background jobs and memory workers. A
reference in a Pydantic declaration, validation, test or an unregistered adapter
does not establish operational use. Dynamic readers, provider option forwarding
and supported disabled branches were inspected separately.

Only comments and documentation change in this audit. Parsed configuration values,
model profiles, candidate order, feature switches and resource limits are unchanged.

## Meaning of the configuration annotations

| Annotation/status | Meaning |
|---|---|
| `UNUSED_RUNTIME` | The current bot has no operational consumer. Some retained adapters or manual CLIs still read the setting. |
| `UNUSED_CODE` | No production consumer was found beyond configuration declaration/validation. |
| Disabled, implemented | A real branch reads the setting and can run when enabled; this is not unused configuration. |
| Available profile | An unassigned model profile is retained as a valid future choice; lack of a current assignment is not a reason to delete it. |

Group annotations apply to the following block where stated. They describe current
wiring, not a guarantee that every retained implementation should be deleted.

## Settings outside the active runtime

| Configuration path | Finding and evidence |
|---|---|
| `web_search`, `network_discovery`, `topology` | `bootstrap.py` constructs no Tavily, Discovery, SSH, SNMP, NETCONF or pfSense services. Old adapters and manual scripts remain. The active repository uses `checkmk` and `agent.topology2_query`. |
| `checkmk.semantic_census_limit` | Consumed by the manual semantic-catalog census, not by current bot startup or requests. |
| `agent.context_broker.enabled` | No active branch checks the flag. Setting it false would not disable routing or the SQL tool. |
| `agent.context_broker.collector_sources` except `cache` and `checkmk` | `agent/service.py` and the registered topology2 tool read only these two active source switches. Redis, SNMP/NETCONF, SSH, Discovery, probe and web-search flags have no active source consumer. |
| `agent.context_broker.evidence_source_priority` | Retained for the manual semantic-catalog CLI. It does not order current SQL evidence collection. |
| `agent.context_broker.semantic_catalog.file`, `.raw_catalog_key` | Manual CLI configuration. Current config loading derives the active catalog contract/hash from topology2 SQL schema. |
| `agent.context_broker.semantic_catalog.redis_scan_count` | No production scan reads it. |
| `agent.context_broker.min_expensive_host_interval_seconds`, `.max_concurrent_collectors` | Former throttling/fan-out settings; no operational reader. Active Live timeout/concurrency settings are separate. |
| `agent.context_broker.investigation_model_tool_calls`, `.deep_model_tool_calls`, `.investigation_min_context_tokens`, `.deep_min_context_tokens` | No execution-level selection. The current executor uses the common model/tool/context budgets. Some relationships are validated, which does not make them execution policy. |
| `agent.context_broker.workspace_ttl_seconds`, `.auto_select_larger_context`, `.notify_on_partial_context` | No active workspace/escalation reader. |
| `agent.nlp_routing.identity_index_startup_policy` | Compatibility value validated by config; no startup warn/fail policy consumes it. |
| `agent.enable_model_consultation`, `agent.delegation` | `consult_model` is not registered. Old E2/E3/E4 delegation is unrelated to the new usual/advanced/expert E0/E1/E2 prompt assets. |
| `llm.models.<chat profile>.mode`, `llm.defaults.mode` | Validated metadata; these values do not choose the executor or available tools. All answer candidates use the registered tool executor. |
| `llm.embeddings.incidents` | No incident-memory service is constructed. Active segment/passport/profile stores select the knowledge route explicitly. The generic embedding registry still supports its legacy default route. |
| `agent.conversation_segments.enabled` | Manager, stores and checkpointer are constructed unconditionally. This flag does not disable them. |
| `agent.conversation_segments.prefetch_model_budget_tokens`, `.cross_session_retrieval_enabled` | No active reader. Automatic archived-segment retrieval is scoped to the current session. |
| `agent.conversation_segments.session_passport.search_limit`, `.score_weights` | Used inside `SessionPassportStore.search`, but that method has no active caller. Enabling passport creation does not wire retrieval into the agent. |
| `agent.tool_cache.enabled` | The only registered tool, `query_topology2`, explicitly disables generic tool-result caching. The neighboring freshness setting still participates in evidence metadata/TTL. |
| `agent.resilience.deadlines.node_timeout_seconds` for `understand_request`, `resolve_target`, `collect_evidence`, `plan_context`, `plan_response`, `delegate`, `sanitize_output`, `report_provenance` | These graph nodes do not exist in the current graph. Current-node and default deadlines remain active. |
| `agent.resilience.retries.tool_max_attempts`, `.retryable_tools` | Active tool execution does not read this retry policy. Provider failover and graph-node retries remain implemented. |
| `agent.resilience.retries.retryable_nodes`: `resolve_target`, `collect_evidence` | Stale node names. Other configured current nodes still use node retries. |
| `agent.hitl` | No HITL service or approval handlers are registered in the current application. |

For exact YAML locations see the annotations in [config.yml](../config.yml).

## Supported settings that must not be marked unused

The classifier (`classifier_enabled: false`), understanding semantic cache,
background cache validation, model warmup and full-session passport creation have
implemented conditional paths. Their current false values mean disabled.

Model priority is used when the explicit default candidate list is empty. The
current nonempty list overrides priority; this remains a supported fallback
mechanism. Connection priority is also implemented. Provider `options` are
forwarded to client constructors and do not require individual local field reads.

Telegram paging settings and topology2 logging component maps have dynamic
readers. Redis clients/health checks, config path resolution, default node timeout,
evidence-part budgets and turn-receipt database validation also have real uses.
The 16GB DuckDB limit, Live freshness/refresh settings and insert batch size remain
active configuration.

## Where LLM calls currently happen

| Stage | Current call/policy |
|---|---|
| Deterministic command, SQL action, retained table page | No chat-model call needed. `/live_crit` uses the separate direct socat/Livestatus path. |
| Understand fallback | Optional classifier with its separate prompt/candidate list. Disabled now; deterministic routing remains active. |
| Ordinary agent response | Ordered candidates: `openai_gpt56_luna`, `fireworks_deepseek-v4p1-flash`, `gemini_38_flash_thinking`. Failure triggers failover, not automatic complexity escalation. |
| Tool planning and final answer | The answer executor can call the model to select SQL and again to produce the structured answer from evidence. Invalid answer JSON can trigger the configured repair. |
| Segment archive | `SegmentSummarizer` performs the summary call. `segment_summary.models: []` inherits the main answer candidates. |
| Full-session passport | Separate summary candidates: Luna high, then Gemini Flash thinking. Creation is disabled. |
| Embedding/retrieval | Embedding API calls through the knowledge route; these are separate from chat-model calls. |

`prepare_prompt` resolves candidates to budget context; resolving a client is not
itself an LLM request. E1/E2 files do not currently select models, prompts, tools or
budgets at runtime.

## Session passport lifecycle

The full passport is still implemented in `memory/segment_manager.py`,
`memory/conversation_segments.py` and `bootstrap.py`. Its switch is
`agent.conversation_segments.session_passport.enabled: false`.

When enabled, creation happens on closing the conversation: `/chat_end`,
`/chat_new` closing the previous session, or inactivity closure. It reads the raw
records for that session, rather than chaining intermediate summaries, and stores
the result in Redis with an embedding when the embedding backend succeeds. Input
above `max_input_tokens` produces an explicitly marked deterministic placeholder.
The inactivity timeout is 3600 seconds; the janitor checks periodically, so closure
does not occur at the exact timeout instant.

Segment passports are different and remain active: they archive parts of a
conversation on context rollover and archive the open segment on closure. This
can incur a summary call even with full-session passports disabled. Full-session
passport search is not connected to automatic context retrieval today.

## Proposed model assignments, not applied

The point of separate roles is to avoid inheriting an expensive answer policy for
every classification or archive operation. The following is a starting policy,
not a measured ranking of models on Nerdush tasks.

| Role | Primary profile | Ordered reserve profiles | Reason |
|---|---|---|---|
| Understand | `fireworks_deepseek-v4p1-flash` | `gemini_38_flash`, `openai_gpt56_luna` | Short structured intent/tone/language/level decision, without high-effort reasoning. Keep deterministic routing first. |
| E0 — usual | `openai_gpt56_luna` | `fireworks_deepseek-v4p1-flash`, `gemini_38_flash` | Fast routine orchestration and SQL answers. Replace the current high-thinking Gemini reserve with its low-effort profile. |
| E1 — advanced | `openai_gpt56_terra` | `gemini_38_flash_thinking`, `fireworks_deepseek-v4p1-flash_thinking` | More demanding analysis with explicit analytical policy. Luna high is an economical alternative to compare before assigning Terra broadly. |
| E2 — expert | `openai_gpt56_sol` | `gemini_31_pro`, `fireworks_deepseek_v4_pro_0813` | Difficult reasoning/RCA. Higher effort does not justify extra evidence calls without a concrete need. |
| Segment summary | `fireworks_deepseek-v4p1-flash` | `gemini_38_flash` | Factual compression has a different budget and success criterion from investigation. Make this list explicit instead of inheriting chat defaults. |
| Full-session passport, if enabled | `openai_gpt56_luna_high` | `gemini_38_flash_thinking` | Preserve corrections and final understanding across the complete transcript. Keep the existing dedicated list initially. |
| Embeddings | Existing Qwen knowledge route | Existing compatible route policy | Preserve space, dimensions and index version; do not substitute an incompatible model silently. |

OpenAI positions Luna as the fastest/cost-efficient 5.6 tier, Terra as the balanced
tier, and Sol as the flagship. Google describes low thinking as latency-oriented
and high as intended for harder reasoning. These statements support role
separation, but do not prove relative accuracy or latency on this application.

Sources checked on the audit date:

- [OpenAI GPT-5.6](https://openai.com/index/gpt-5-6/)
- [Google Gemini model documentation](https://ai.google.dev/gemini-api/docs/latest-model)
- [Fireworks DeepSeek V4.1 Flash model](https://fireworks.ai/models/deepseek-ai/deepseek-v4p1-flash)

### Required implementation before E1/E2 policy can work

1. Define role-to-candidate lists and role-specific prompt/tool/budget policy in
   YAML. Reuse the model profile catalog; do not revive the old delegation levels.
2. Pass the understood conversation level into executor selection. Deterministic
   actions still bypass the model. Enabling the classifier alone would add a call
   without activating level-specific execution.
3. Select the matching E0/E1/E2 prompt and role candidates. Keep the base prefix,
   tools and stable prompt order independent of per-message mood or wording to
   preserve cache reuse within each role. Different role prefixes have separate
   caches; a shared base does not guarantee whole-prompt cache hits.
4. Record selected role/profile, provider retries, SQL errors, latency and usage
   separately for understand, answer and memory calls.
5. Compare a small shared set of routine SQL, aggregation, unknown/absent data and
   RCA tasks in English, Russian, Hebrew, Spanish and Portuguese before promoting
   alternatives to primary. Check evidence correctness, retries, latency and tokens.

No paid comparative model calls, automatic routing changes or feature activation
were performed by this audit. All existing model profiles remain available.

## Verification and deployment

YAML before/after must parse to equal values. Run focused configuration and prompt
checks; a full-suite run is unnecessary for comments/documentation. This audit
requires no image rebuild or service restart and does not bump runtime 1.0.53.
