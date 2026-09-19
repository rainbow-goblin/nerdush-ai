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
| Network | `network.ping`, `trace`, `ports`, `interfaces` | Fixed ICMP/traceroute, configured TCP ports, optional SNMP interface counters. IP locators come from inventory, not model arguments. |
| Inventory | `inventory.hardware`, `fleet_hardware` | Explicitly dated safe hardware snapshots; source observation time retained. Physical-only selection requires explicit physical evidence; hypervisor role alone is insufficient. |
| Topology | `topology.graph`, `network` | Reused canonical graph builder over a complete Checkmk snapshot within the configured inventory. This is not a new discovery scan. |

The catalog has 29 read paths, six reviewed NLP actions, and two explicit critical
report actions without NLP datasets. Each collector has one allowed attempt. Source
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
host state, groups, CPU/RAM/storage/GPU and hardware. New layouts are registrations.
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
PYTHONPATH=src python -m nerdush.app check --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app recover --config /absolute/v2-application.json
PYTHONPATH=src python -m nerdush.app run --config /absolute/v2-application.json
```

`check` initializes V2 storage and prepares Stanza; it performs no Telegram polling,
source reads or model inference. Its result says `configured`, with
`live_sources_verified=false`. It is not a deployment health check. `recover` and
`run` require exclusive process ownership through `application.lock`. `run` explicitly
starts polling/processing/delivery and archive work. These commands were not run
against a user's live configuration during this stage.

Inventory JSON has `tenant_id` and an `assets` array. Each asset has a canonical `name`
and optional `aliases`, `address` (IP), `platform`, `ssh_user`, `ssh_port`, `private_key`
(path), `known_hosts` (path), `groups`, `hardware` (JSON-encoded object), and
`observed_at` (timezone-aware ISO timestamp). SSH requires a known-hosts file and strict
host-key checking. Inventory `groups` is not treated as authoritative Checkmk membership.
SNMP is configured only if `NERDUSH_SNMP_COMMUNITY` is supplied; it has no SDK retries.

The default knowledge policy stays lexical and disabled by planning policy. The
registered local collections are `knowledge.runbooks` and `knowledge.incidents`;
enablement is explicit and remains subject to ACL/provenance gates. Applications
using hybrid retrieval inject `HTTPEmbeddings` with the exact configured profile,
revision and dimension into `prepare_application(embeddings=...)`.

## Commands and recovery

`/live_summary`, `/live_host <canonical name or exact alias>` and
`/live_crit [host]` produce ordinary action intents inside the common graph. Unknown or
ambiguous hosts clarify without collection. `/system_health`, `/system_tools`,
`/system_profile` expose configuration; they do not probe sources or mutate profiles.
Existing session, approval, reference and outbox behavior remains at the transport boundary.

SQLite graph checkpoints, channel blobs and pending writes are durable. Serializer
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

This integration checkpoint is **not complete V1 feature parity or permission to remove
V1**. Concrete open replacement work includes automatic discovery/inventory refresh,
full topology history/diff/blast-radius/unaccounted views, V1 generic query operations,
external web-search integration, and legacy operational-knowledge/history import.
The present fixed Linux/Junos/pfSense probes also need source-by-source acceptance
against the real environment; unsupported or inaccessible operations fail explicitly.
`/system_profile` reports model profiles, not the old profiler controls. Media bytes
are not OCR/transcribed; captions and untrusted metadata remain supported.

Before Stage 14, resolve those named replacement gaps and perform separately authorized
read-only commissioning with actual inventory, known-hosts data, model credentials and
Telegram configuration. Preserve V1, its tests, Redis and runtime data until that gate.
No credentials, Redis keys, Docker services or production data are modified by this work.
