# Stage 13 — explicit V2 integration root

`nerdush.app.runtime.prepare_application` composes the registered infrastructure and
knowledge capabilities, authority, acquisition, memory, understanding, planning,
engines, answer composition/validation, durable graph checkpoints and Telegram.
Importing the package starts no network work. Construction initializes only the
explicit V2 directory and, without an injected understanding port, prepares all five
Stanza languages before returning readiness. There is no V1 runtime import.

## Registered read paths

| Family | V2 paths | Source and scope |
|---|---|---|
| Checkmk | `monitoring.host_state`, `memory`, `resources`, `fleet`, `overview`, `groups`, `critical`, `host_critical` | Native asynchronous Livestatus Unix socket; exact configured host names; complete host/service rows; actual group memberships. |
| Linux | `linux.system`, `hardware`, `interfaces`, `storage`, `zfs`, `diagnostics`; `monitoring.logs` | Fixed read-only OpenSSH commands; logs since the remote host's local midnight. Complete stdout is retained. |
| Junos | `junos.system`, `chassis`, `interfaces`, `diagnostics`, `committed_config` | OpenSSH NETCONF subsystem; base 1.0 hello and reply identity validated; fixed read-only RPCs. |
| pfSense | `pfsense.config` | Read-only configuration XML; repeated elements and attributes retained; credential fields redacted before retention. |
| Network | `network.ping`, `trace`, `ports`, `interfaces`, `discovery` | Fixed ICMP/traceroute, configured TCP ports, optional SNMP interface counters. IP locators come from inventory, not model arguments. |
| Inventory | `inventory.hardware`, `fleet_hardware`, `query` | Explicitly dated safe hardware snapshots; source observation time retained. Physical-only selection requires explicit physical evidence; hypervisor role alone is insufficient. |
| Topology | `topology.graph`, `network`, `history`, `changes`, `unaccounted`, `identity`, `neighborhood`, `impact` | Immutable tenant-scoped generations; Checkmk authority with hardware, network, LLDP and pfSense enrichment. |

The catalog has 37 read paths, six reviewed NLP actions, two explicit critical
report actions and one parameterized query action without NLP datasets. Each collector has one allowed attempt. Source
errors cannot become empty success, and evidence is bound to the exact target/path.
Checkmk observation time is the snapshot read time; each monitoring row also retains
its original `last_check`. Inventory uses the supplied observation timestamp.

Action meanings are preserved for host status, today's Linux logs, memory comparison,
fleet resources, monitoring summary and group membership. The six recipes use the
common action executor, full source retention and five-language deterministic reports.
Collection limits from V1 recipes are not copied into V2 authoritative data collection.

The payload contains both the complete safe source document and typed table rows.
Common table validation requires registered columns and all eligible retained arrays;
models select references, never supply replacement rows. Supported layouts include
host state, groups, CPU/RAM/storage/GPU and hardware. A requested subset or reordered
selection of registered columns keeps the same checked pointers and all source rows;
conflicting bindings and invented columns are rejected.
Physical-only hardware retains excluded unknown names and the full original snapshot
in the raw artifact. Its final table contains only proven physical hosts.

## Models and prompt contracts

`config/v2/providers.json` carries model identities, per-profile ordering and options
transcribed from the verified V1 configuration. It creates distinct provider identities
for different options on the same model. Existing E2/E3/E4 profiles and V2 answer budgets
are retained. Secrets are read from the named environment variables; no credential
is written to source, prompt or audit payload.

Adapters implement OpenAI Responses, Fireworks chat completions, Gemini Interactions
and Ollama chat. They send closed structured-output schemas with no infrastructure
tools, disable hidden retries, reject incomplete/tool/refusal responses and retain
reported token usage. A known HTTP 429 rejection may use the explicit next candidate;
timeouts and uncertain HTTP outcomes do not silently fail over. Cancellation propagates.

The default preflight estimate is the UTF-8 byte size of the complete serialized
provider request plus a 1,024-unit framing reserve. It is deliberately conservative,
not exact tokenizer or billing telemetry. An exact model counter can be injected.
Every candidate is counted again, including its response schema and options; overflow
fails without truncating evidence. Actual reported usage is stored separately. Provider
acceptance, tokenizer tightness, cache-hit rates and live model availability were not
measured by controlled IO tests.

A remains system instructions. C is frozen data, D contains exact canonical pairs,
E remains the original user text, and F contains untrusted dynamic material. Replies,
forwarded context and attachment metadata enter F. Structured schemas and untrusted
markers do not constitute proof that a remote model can never follow injected text;
plan/permission/output validation remains authoritative.

Protocol references: [OpenAI structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs),
[Fireworks chat](https://docs.fireworks.ai/api-reference/post-chatcompletions),
[Gemini Interactions](https://ai.google.dev/api/interactions-api),
[Ollama chat](https://docs.ollama.com/api/chat).

## Operator entry point

Install the pinned contract/graph, NLP and optional network dependency files in an
isolated environment. Use `config/v2/application.example.json` as a path template.
All state/config/model/inventory/socket paths must be explicit and absolute. Telegram
access must contain a nonempty allowed-user list. The example is not a production
configuration and contains no real user IDs, inventory, token or keys.

```sh
PYTHONPATH=src python -m nerdush.app preflight --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app verify-connections --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app check --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app recover --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app run --config /absolute/v2-application.json
```

`preflight` reads configuration, environment presence, mounted paths and dependency
metadata without creating state, connecting to Redis, importing Stanza models or making
network requests. `verify-connections` explicitly reads full Checkmk inventory and
Telegram `getMe`/`getWebhookInfo`, without consuming updates, sending messages,
executing models or constructing application state. Neither grants deployment acceptance.

`check` initializes V2 storage and prepares Stanza; it performs no Telegram polling,
source reads or model inference. Its result says `configured`, with
`live_sources_verified=false`. It is not a deployment health check. All stateful
commands, including `check`, acquire `application.lock` before opening stores or the
NLP cache. `run` explicitly
starts polling/processing/delivery and archive work. These commands were not run
against a user's live configuration during this stage.

Inventory JSON has `tenant_id` and an `assets` array. Each asset has a canonical `name`
and optional `aliases`, `address` (IP), `platform`, `ssh_user`, `ssh_port`, `private_key`
(path), `password_env` (environment variable name), `known_hosts` (path), `groups`, `hardware` (JSON-encoded object), and
`observed_at` (timezone-aware ISO timestamp). SSH requires a known-hosts file and strict
host-key checking. Inventory `groups` is not treated as authoritative Checkmk membership.
Password authentication uses a temporary secret-free askpass helper and the child
environment; passwords are never persisted or placed in argv. Cancellation kills the
whole subprocess group, including Ansible/SSH children. SNMP is configured only if `NERDUSH_SNMP_COMMUNITY` is supplied; it has no SDK retries.

The configured knowledge search is hybrid; planner knowledge retrieval remains
disabled until explicitly enabled. Archive recall is wired separately. The
registered local collections are `knowledge.runbooks`, `knowledge.incidents` and `knowledge.history`;
enablement is explicit and remains subject to ACL/provenance gates. Applications
using hybrid retrieval inject `HTTPEmbeddings` with the exact configured profile,
revision and dimension into `prepare_application(embeddings=...)`.

## Commands and recovery

`/live_summary`, `/live_host <canonical name or exact alias>` and
`/live_crit [host]` produce ordinary action intents inside the common graph. Unknown or
ambiguous hosts clarify without collection. `/infra_query <JSON>` also compiles into
the common action graph. `/system_health` and `/system_tools` expose runtime metadata.
`/system_profile [status|start [wall|cpu]|stop|top [N] [app|all]|requests [N]]` restores
the on-demand Yappi controls. Complete profile files and a thread-scoped request
timing journal are retained in the explicit V2 directory. Profiling is inactive by default.
Existing session, approval, reference and outbox behavior remains at the transport boundary.

Redis graph checkpoints, channel blobs and pending writes are durable. Serializer
pickle fallback is disabled; checkpoint/version conflicts fail. `Application.recover`
reconciles committed canonical receipts and existing approval interrupts without
re-executing uncertain work. A running/unknown request without proof stays blocked.
An unknown Telegram delivery stays unknown until the existing explicit reconciliation
API is given independent acknowledgement evidence. Never clear the journals to retry.

No executable mutation is registered in the production catalog. The durable approval
restart test uses a synthetic test capability, not a production command.

## Parity and cutover boundary

`parity-matrix.json` maps all 35 Stage-0 behavioral goldens to existing automated tests.
`check_v2_parity.py` validates traceability; it does not run tests or declare behavioral
success by itself. The full suite and real five-language Stanza gate are separate,
mandatory checks. `reused-domains.json` records the verified V1 source provenance.

The named software replacement gaps from the first Stage-13 checkpoint are implemented
below and covered by the extension acceptance matrix. This is controlled software
acceptance, not a claim that real endpoints or production credentials were exercised.
Stage 14, V1 removal, deployment, real Telegram polling/sending and legacy data migration
remain separate actions. No credentials, Redis keys, Docker services or production data
were modified while implementing or testing Stage 13.

## Discovery and immutable inventory

`discovery.json` explicitly configures IPv4 networks, DNS servers, fast/deep TTLs,
batch/concurrency bounds, hardware and service probes, retired DNS zones, and an optional
NVDCT JSON path. Empty networks cannot be scanned. `enabled` starts the weekly scheduler
only under `run`; the default is false. `check` performs no discovery. `refresh` is an
explicit operator command, also protected by `application.lock`:

```sh
PYTHONPATH=src python -m nerdush.app refresh --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app scan --config /absolute/v2-application.json --network-id configured-id --stage deep
```

Fping accepts only configured CIDRs. Nmap processes every discovered IP in batches,
retains complete XML, and maintains independent per-host fast/TCP/UDP observation TTLs.
Fast openness governs the fast/deep projection; prior scan evidence remains available.
Deep scan uses the reviewed fixed V1 NSE set and is an explicit operation; the scheduler
uses fast scans. Interactive graph deadlines still apply to `/infra_query` discovery;
long deep scans belong to the explicit operator `scan` command.

Refresh requires a successful full authoritative Checkmk catalogue. Fixed Ansible setup
collects Linux facts; fixed NETCONF RPCs collect Junos system/chassis/interfaces/LLDP;
pfSense XML contributes a secret-free dependency projection. Optional Checkmk-agent,
SNMP-system and TCP NETCONF-port probes retain complete observations and distinguish
port availability from a verified protocol. Network discoveries can enrich topology or
become unaccounted observations, but never inherit SSH credentials. Only explicitly
configured assets receive authenticated hardware probes.

Linux fact collection uses the operator-installed Ansible CLI and its documented
[`--tree` JSON output](https://docs.ansible.com/projects/ansible/latest/cli/ansible.html).
Password handling requires the documented
[`ssh_askpass` mechanism from ansible-core 2.19+](https://docs.ansible.com/projects/ansible/latest/collections/ansible/builtin/ssh_connection.html).
The required OS clients are `ssh`, `ansible`, `fping`, `nmap`, `ping` and `traceroute`.

Redis transaction publication atomically advances an immutable generation with a previous-head
compare-and-swap. Failed authority and cancelled runs publish nothing. Partial hardware
failure keeps dated last-known facts and explicit source errors. Checkmk can add
monitoring-only assets; restart restores observations while current operator configuration
continues to own credentials. Generations and observations have no automatic deletion.
Freshness expires eligibility, not retained data. Direct topology views use a seven-day
observation validity; historical queries retain their original dates and source status.

## Query and topology operations

The ordinary natural-language path can request the registered complete inventory,
monitoring and topology data paths. Precise parameterized operations use the same
executor through `/infra_query`, without adding a second language router or datasets.
For example:

```text
/infra_query {"operation":"fields","paths":["ansible_devices.*.model"]}
/infra_query {"operation":"compare","hosts":["host-a","host-b"],"paths":["checkmk.host.state"]}
/infra_query {"operation":"group","query":"monitoring.service_state"}
/infra_query {"operation":"impact","query":"host-a","depth":3}
```

| Operations | Behavior |
|---|---|
| `list`, `search`, `fields`, `compare` | Complete selected inventory; hardware wildcard paths; source dates and safe facts retained. |
| `evidence`, `fleet_evidence`, `monitoring_overview` | Actual Checkmk rows and original path extractors, without an implicit host/result cap. |
| `group` | Exact Checkmk group membership or closed selectors for host/service state, problem service, acknowledgement and downtime. |
| `history`, `changes` | All retained generations; added, removed and changed nodes/edges; observation-clock-only changes ignored. |
| `resolve` | Exact canonical name/IP/MAC/UUID/alias, including interface ownership; qualified DNS can only join existing Checkmk authority; ambiguity and retired DNS zones stay explicit. |
| `neighborhood`, `impact` | Depth 1–3 and optional relation filter; impact follows reverse causal edges only. No node/edge row cap. |
| `unaccounted`, `discover` | Unaccounted observations and explicitly configured network scans; no SSH authority promotion. |

The caller cannot override the canonical fleet selector or request unconfigured live
hosts. Generic query results keep their source type and dates; historical graph data
never substitutes for a requested live Checkmk/SSH path.

## External search and offline historical import

`web-search.json` enables the Tavily adapter with `TAVILY_API_KEY`; the default is false.
Enable `knowledge.web` explicitly in the existing per-engine planning knowledge policy
(`mode: optional` or `required`, `sources: [knowledge.web]`). No profile or baseline is
added. The compiled turn objective becomes the search query on each turn of an enabled
engine; the default planning policy sends no web searches. The adapter follows the
[Tavily Search contract](https://docs.tavily.com/documentation/api-reference/endpoint/search),
uses Bearer authentication, retains every returned result without local content/title
truncation, and caches the response for up to 300 seconds within the tenant/actor/thread
and policy scope. `max_results` is an explicit upstream search bound, not a local cut
of authoritative infrastructure data. Source text is `unverified` and `untrusted_data`
in F, with retained provenance and revalidation. It grants no live coverage or tools.

`scripts/import_v1_history.py` consumes an explicit offline `nerdush.legacy-export/v1`
JSON containing `tenant_id`, `exported_at`, `incidents` and `sessions`. Incidents require
V1 canonical `status: confirmed` and a human `resolution_confirmed` timeline event.
Sessions contain `session_id` and the complete ordered `SessionMessageRecord` messages
(`id`, `seq`, `role`, `content`, `created_at`). Exact message text and incident timelines
are preserved as historical documents. A separate operator-provided DocumentAccess JSON
must name explicit actor IDs. Validation precedes writes; identical replay is idempotent
and conflicting revisions are refused. The importer writes the configured V2 Redis
namespace. It does not read V1 Redis keys, replay V1 actions, grant approvals, or
manufacture current V2 L1 turns.

```sh
PYTHONPATH=src python scripts/import_v1_history.py --export /absolute/export.json --access /absolute/access.json --tenant tenant-id --config /opt/nerdush/operator/application.json
```

Actual user history was not imported in this session. Media parity was checked against
V1: the legacy handler accepted text/captions and rejected unsupported bytes; it did not
supply OCR or transcription. V2 retains captions and untrusted attachment metadata with
an explicit `not_extracted` status. No OCR/transcription gap is concealed as completed.

Provider preflight remains a documented conservative full-wire estimate, not an exact
tokenizer. Actual provider usage is separately measured. Live source/protocol/model
commissioning is required before deployment or V1 removal; it was outside this session's
implementation authorization.
