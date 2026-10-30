# Runtime cleanup boundary — 1.1.53

## Maintained execution

`bootstrap.build_container` constructs one `AgentService` conversation graph.
Its model-visible infrastructure boundary remains `query_infrastructure`, with
DNS, web and conversation-history tools registered through their current
builders. `infrastructure_query.engine` owns execution; its registered adapters
reuse existing collector services. `presentation/` renders retained results
using schemas compiled from the interface standard. No replacement executor,
identity registry, evidence database or memory store is introduced.

The configured topology2 registry, including disabled but supported adapters,
remains maintained. So do operator CLIs and `topology2.probe_live`. Runtime
`ContextBrokerSettings` remains active policy despite removal of the unrelated
retired `agent/context_broker.py` implementation.

## Removed code

The previous `agent/tools.py` factory was not invoked by bootstrap. Its Checkmk,
Junos, Linux, pfSense, SNMP, discovery/probe, evidence and old search wrappers
were removed with the disconnected context/semantic/presentation/action layers.
The old `infrastructure_query/service.py` and `problems.py`, the legacy evidence
package, `discovery/service.py` and `topology/hardware.py` were also removed.
The maintained query engine, low-level collectors and `presentation/` package
are distinct implementations and remain in place.

The remaining legacy graph-inventory builders and `topology/access.py` had no
consumer after this removal. They were removed as a dependent chain, including
the unused `discovery` package exports. `discovery/inventory.py` retains the
shared lock imported by the current `topology2/connection_inventory.py`.
That generation-bound implementation and its YAML access/connection policy
remain authoritative. Active probe transports stay in `discovery/probes.py`;
only the retired graph-wide target/probe wrappers were removed.

The HITL gateway had no container owner and no registered Telegram commands.
It and its settings/tests were removed; this release adds no state-changing
infrastructure workflow. Historical Redis records are not touched.

Fourteen unregistered public handlers were removed: `start_command`,
`sessions_command`, `resume_command`, `live_summary_command`,
`live_problems_command`, `live_recent_command`, `live_downtime_command`,
`live_host_command`, `tool_run_disabled_command`, `tools_command`,
`resolved_command`, `action_status_command`, `action_approve_command` and
`action_reject_command`. The registered command set is unchanged.

## Configuration

The following settings had no runtime effect and were removed from their
schemas and, where explicitly present, `sources/config.yml`:

| Removed setting | Existing effective behaviour retained |
| --- | --- |
| `topology.bulk_inspection_concurrency` | Current collector services retain their own limits. |
| `agent.conversation_segments.score_weights` | Existing retrieval scoring and tie-breaking remain. |
| `agent.conversation_segments.session_passport.score_weights` | The former schema default had no search consumer. |
| `agent.conversation_segments.hnsw_ef_runtime` | Existing RedisSearch query construction remains. |
| `agent.conversation_segments.literal_extraction` | Existing literal extraction and source references remain. |
| `agent.livestatus_query.language_file` / `language_description` | Current YAML query/interface standard supplies the live-data contract. |
| `agent.resilience.retries.retryable_tools` | Active node/provider retries and deadlines remain. |
| `agent.hitl` | No runtime gateway had been constructed. |

This release does not newly enable disconnected memory settings. Custom
configuration files should remove those stale keys when upgrading. Retained
session, selection, index, outbox and checkpoint formats are unchanged.

## Audits and regression maintenance

`PYTHONPATH=sources python sources/scripts/audit_config.py` still fails on
undeclared configuration keys. It now follows imports from the bot, scripts,
standalone entry points and explicit YAML adapter references. Comments, tests
and disconnected modules do not count as field consumers. `--show-review`
lists full setting paths and module candidates for manual inspection. Field
names can be shared across schemas, and dynamic reads/model dumps are not
fully resolved; a reference is not proof of an operational effect, nor is a
missing reference authorization to delete a field.

`PYTHONPATH=sources python sources/scripts/audit_collection_paths.py` validates
the current collector catalogue without credentials or network calls. `--live`
still requires `--host` and uses the container's actual registered adapters and
identity resolver. `--selector SOURCE.COLLECTION=VALUE` uses paths listed by
the offline audit. The former wrapper paths are retired. The compatibility
flag `--all-pages` is accepted; current adapters already return complete retained
selections, and any collector-side limits remain explicit in coverage.
Local SNMP walk archive inspection remains available with `--walk-archive`.

Tests of retired implementations were removed with their APIs. Shared tests
now construct generated answer schemas from the real YAML standard and call
the production renderer/delivery functions. Assertions inspect complete nested
Details as well as overview text, rather than recreating a second renderer in
test support. Existing bootstrap, source-policy, paging, persistence and recovery
regressions remain part of the normal CI suite.

## Publication and rollback

Publish through the existing CI and release workflow. Deployment remains the
operator's separate restart-only action. A Git revert restores the removed
source/configuration files; no data rollback or Redis reset is required.
