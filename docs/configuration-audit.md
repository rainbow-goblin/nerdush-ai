# Configuration consolidation audit

## Result

`sources/config.yml` is the only runtime application configuration. It contains
the operator values and explicit defaults consumed by V2. The loader rejects
duplicate keys, unknown keys, missing keys, invalid types, invalid paths and
inconsistent Redis/Telegram settings. A container restart creates a new process
and reloads this file from disk.

The audit used the former `sources/config.yml`, all 15 files under `config/v2`,
and the separate operator application files as inputs. Fourteen V2 policy/config
files were folded into the YAML file. The temporary monolithic NLP migration
artifact was removed. The restored human-editable NLP source tree lives under
`resources/nlp/`; every source and compiled path is explicit in `config.yml`.
The application and Telegram operator JSON files and all
`deploy/v2` configuration scaffolding were removed.

Secrets are not duplicated into files. `telegram.token_env`,
`web_search.api_key_env`, and each `llm.connections.*.api_key_env` name the
environment variables supplied by Compose. The pre-existing SNMP community remains
in `config.yml` to preserve the prior deployment contract; this report does not
reproduce its value.

The existing Ansible inventory contract is also preserved. At startup V2 runs the
configured `ansible-inventory` command against `/opt/nerdush/ansible-hosts`, the
existing vault variables and vault password file. Resolved SSH passwords remain
in process memory and temporary askpass environments; they are not copied into
the generated inventory, Redis topology snapshots, logs, reports or `config.yml`.

## Preserved and mapped settings

| Previous setting | Current setting or behavior |
| --- | --- |
| Telegram token environment name and user/chat ACLs | Same fields under `telegram` |
| Redis URL and five DB numbers | Same field names under `redis` |
| Checkmk socket, timeout and concurrency | Same field names under `checkmk` |
| Web endpoint, timeout, result count and depth | Same field names under `web_search` |
| All fping/nmap binaries, limits, TTLs, DNS and network definitions | Same field names under `network_discovery` |
| `topology.retired_dns_zones` | `network_discovery.retired_dns_zones` |
| `topology.nvdct_path` | `network_discovery.nvdct_path` |
| `topology.service_probes_enabled` | `network_discovery.service_probes` |
| Hardware/Ansible collection switch | `network_discovery.collect_hardware` |
| Runtime inventory and Ansible/vault resolver paths | Same field names under `topology` |
| Linux/Juniper SSH arguments, timeouts and output bounds | Same field names under `topology` and enforced by V2 readers |
| pfSense known-hosts path, timeout and byte bound | Same field names under `topology` |
| Ansible facts timeout, forks and gather subset | Same field names under `topology` |
| Network probe timeout/count/hops/allowed ports | Same field names under `topology` |
| Inventory, SSH, Juniper identity, SNMP identity and SNMP limits | Retained under `topology` |
| Profiling fields | Same field names under `profiling` |
| Provider connections and referenced model definitions | Retained under `llm` with the shape V2 consumes |
| LLM routing order | Explicit `llm.profiles` and `llm.classifier` lists |
| Embedding selection | `llm.embedding_route` |
| Response languages | `telegram.default_language` and `agent.planning.supported_output_languages` |
| NLP source/model/compiled paths | Explicit `runtime.nlp_*` fields and `runtime.model_directory` |
| NLP processors/languages | `agent.linguistics`; actions and five-language datasets live under `resources/nlp` |
| HITL ACL and timeout | Telegram ACLs and `telegram.approval_ttl_seconds` |
| Context, execution and memory policies | Typed `agent.*` V2 policies |

Model fields were normalized without hiding defaults: a model has one
`connection`, `timeout_seconds`, `attempts`, and `provider_options`. Ordered
profiles replace per-model and per-connection priority fields.

## Removed settings

The following fields had no V2 reader or executable behavior. Keeping them would
make `config.yml` claim that an operator could control behavior that the process
did not use.

### Telegram and session lifecycle

Removed Telegram fields:

- `telegram.bot_token`: removed to prevent a second, file-based secret source;
- `reply_chunk_size`, `reply_timeout_seconds`, `reply_file_threshold_chars`,
  and `reply_table_page_rows`;
- `concurrent_updates` and `update_dedup_ttl_seconds`;
- the complete `telegram.activity.*` group.

The V2 transport exposes the values it actually consumes:
`request_timeout_seconds`, `poll_timeout_seconds`, `poll_lease_seconds`,
`progress_interval_seconds`, group admission and approval TTL.

`redis.session_ttl_seconds` and the entire `session_lifecycle` section were
removed: `janitor_enabled`, `janitor_interval_seconds`,
`janitor_first_run_seconds`, `janitor_lock_seconds`, `janitor_scan_count`,
`empty_ttl_seconds`, `short_ttl_seconds`, `regular_ttl_seconds`,
`short_max_turns`, `inactivity_timeout_seconds`, `session_lock_seconds`, and
`retention_cleanup_enabled`. V2 stores durable session/delivery state and uses
its typed memory rollover/archive policy instead of the V1 TTL janitor.

### Web and topology

`web_search.cache_freshness_seconds` was removed because the V2 web adapter has
no configurable V1 result-cache lifecycle.

The following obsolete topology storage and orchestration fields were removed:
`enabled`, `redis_prefix`, `durable_ttl_seconds`,
`generation_ttl_seconds`, `observation_ttl_seconds`,
`retained_generations`, `ansible_inventory_baseline`,
`inventory_lock_path`, and `ansible_ssh_common_args`.

The following V1 adapter-control fields were removed because V2 does not read
them:

- Juniper enable/tool switches, discovery concurrency and all
  `juniper_netconf_tool_*` cache/lock/result limits;
- `snmp_tools_enabled`, `snmp_tool_max_interfaces`, and the duplicate
  `snmp_probe_retries`;
- every `linux_proc_tool_*` field except the retained command timeout, and every
  `zfs_tool_*` field;
- `pfsense_config_enabled`, `pfsense_config_tools_enabled`, and every
  `pfsense_config_*` limit other than the retained timeout, byte bound and
  known-hosts path;
- `network_probe_tools_enabled`, `network_probe_cache_ttl_seconds`,
  `network_probe_min_interval_seconds`, `network_probe_global_concurrency`,
  `network_probe_lock_ttl_seconds`, `network_probe_singleflight_wait_seconds`,
  `network_probe_max_result_chars`, and
  `network_probe_allowed_dns_suffixes`;
- discovery lock/heartbeat/log fields and the four
  `discovery_schedule_*` fields;
- `service_probe_concurrency`, `service_probe_timeout_seconds`,
  `snmp_probe_enabled`, `checkmk_agent_probe_enabled`,
  `checkmk_agent_port`, and `checkmk_agent_max_bytes`;
- `ansible_facts_enabled` (mapped to `network_discovery.collect_hardware`);
- `max_query_nodes`, `max_query_edges`, and `max_query_depth`.

V2 adds only settings used by its discovery runtime:
`network_discovery.refresh_seconds`, `concurrency`, `collect_hardware`, and
`service_probes`.

### LLM settings

Literal `llm.connections.*.api_key` values and connection `priority` were
removed. Secrets come only from the named environment variables, and profile
order defines routing.

For each model, the old `connections[]`, `priority`, `mode`,
`options.timeout`, and `options.max_retries` shape was removed and mapped to
the single consumed connection, ordered profiles, `timeout_seconds`, `attempts`
and `provider_options`.

The old `llm.defaults`, `llm.embeddings`, `llm.embedding_warmup`, and
`llm.chat_warmup` groups were removed. V2 uses explicit profiles, classifier
routes and one embedding route and has no background warmup process.

Three unreferenced model definitions were removed:
`fireworks_deepseek-v4p1-flash_thinking`,
`fireworks_nemotron_3_ultra_nvfp4`, and `gemini_31_pro`.

### Agent and logging

The following V1 agent groups were removed as configuration names:
`max_tool_iterations`, `max_model_calls`, `max_model_tool_calls`,
`max_identical_model_tool_calls`, `max_model_output_tokens`,
`context_broker`, `response_language`, `nlp_routing`, `persistence`,
`enable_model_consultation`, `delegation`, `max_concurrent_requests`,
`tool_result_encoding`, `conversation_segments`, `tool_prefetch`,
`tool_cache`, `resilience`, and `hitl`.

Their still-relevant behavior is represented by the typed V2 policy sections:
`agent.acquisition`, `engines`, `lifecycle`, `planning`, `composition`,
`knowledge`, `memory`, and `linguistics`. The large V1 routing grammar and
language tables are versioned resource/catalogue data instead of an operator
settings surface.

`logging.llm.*` and `logging.tools.*` body-content switches were removed. V2 now
uses `logging.level`, per-component levels, and explicit diagnostic switches for
stage events, timings, request identifiers, model/cache usage and exception
tracebacks. User text and model payload logging are disabled independently and
remain disabled in the checked-in configuration.

## New explicit settings

The consolidated file adds only values consumed by V2:

- `schema_version` and the seven explicit `runtime` source/model/cache paths;
- Redis namespace, socket/connect timeouts and optimistic-transaction attempts;
- Telegram tenant, group policy, language and polling/delivery timings;
- the web API-key environment name and domain filters;
- the four discovery runtime controls described above;
- typed V2 acquisition, engine, lifecycle, planning, composition, knowledge,
  memory and linguistic policies.
- per-component log levels and diagnostic switches under `logging`.

There are no runtime JSON overlays. Editing a removed JSON file cannot affect the
application, and an unknown key in `sources/config.yml` stops startup with a
configuration error.
