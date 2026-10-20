# Prompt diagnostics (1.0.90)

Configure verbosity in `sources/config.yml`. The shipped configuration enables
full diagnostics for the current investigation:

```yaml
logging:
  llm:
    enabled: true
    verbosity: full
    max_content_chars: 4000
```

| Setting | Behavior |
|---|---|
| `enabled: false` | No LLM diagnostic events; usage accounting continues. |
| `verbosity: summary` | Call identity, message sizes/hashes and component provenance; no prompt or response contents. |
| `verbosity: content` | Structured messages, invocation parameters and components, with each string bounded by `max_content_chars`. |
| `verbosity: full` | Complete observed messages, invocation parameters, components and response, without character truncation. Known credentials remain masked. |

If `verbosity` is omitted, the previous `content: true/false` switch selects
`content` or `summary`. An explicit verbosity takes precedence. The character
limit has no effect in `full` mode, including for content over 100,000 characters.
Configuration is loaded at startup; apply it through the normal deployment/restart
process. No new logging service, database or authentication is introduced.

## Events and correlation

The existing `nerdush.llm` logger emits JSON `llm_start`, `llm_end` and `llm_error`
events. `request_id` connects them to a bot request; `run_id` pairs one model
invocation with its end/error. `profile`, `provider` and `model` identify the
actual selected executor. A retry or provider fallback has a separate run ID.
Read them through the existing application logs, including `docker logs nerdush-ai`.

In content/full mode, `llm_start` contains:

- `messages`: ordered batches of structured messages. They preserve content
  blocks, message identity/name, assistant `tool_calls`, tool-call IDs and tool
  status, rather than logging only their text.
- `invocation_params`: parameters exposed by the actual LangChain model adapter,
  including bound tool descriptions/argument schemas, response schema/format,
  tool choice and generation parameters when supplied. This includes the complete
  generated topology catalogue inside the infrastructure tool description.
- `prompt_components`: assembly order, source identifiers, component kinds,
  rendered content, UTF-8 sizes and SHA-256 hashes. File-backed layers also retain
  a hash of the source text captured at load time. Includes, the interface guide,
  persona guidance, selected role/style, answer instructions, language/execution
  context, conversation context and supplied segment retrieval are distinguished.
- `message_manifest`: ordered content sizes/hashes, also available in summary mode.
- `component_trace_matches_system_prefix`: whether the assembled system components
  reconstruct the prefix of the actual system message. Its remaining generated
  identity/static prefix is recorded as `runtime_identity_and_static_prefix`.

`present_in_messages` indicates whether a component appears in the observed
input. Assembly metadata is diagnostic: after context fitting a component may
have been removed or replaced. The actual `messages` and `invocation_params`
remain the authoritative snapshot of the observed model input. History and the
current user message are preserved as separate messages; initial assembly data
is request-local and is not added to the model prompt or durable checkpoint.

The callback runs after candidate selection and context fitting, at the model
adapter boundary. This is not a raw HTTP/authentication dump. Adapters can apply
additional provider-specific transformations and expose different invocation
parameters. The direct Google Interactions path captures its actual system/input,
generation configuration and response format through the same verbosity rules.

`llm_end` retains the previous response text and adds `response_message`, including
structured tool calls. Existing usage, duration and prompt-volume fields remain.
The stable/dynamic prompt-byte counters still measure message content; they do
not include bound tool schemas. Inspect `invocation_params` for those schemas.

## Redaction and comparison

Full mode preserves content beyond the old text limits. Credential-like keys,
authorization/cookie headers, known token patterns and credential values inside
JSON strings are masked. Hashes/sizes of source and message content describe the
original input before masking, so redacted text need not have the same hash/length.
SDK/client objects and transport authentication are not dumped.

To explain different answers, compare the full snapshots for both requests:
source/component hashes, actual messages and history, tool schemas, selected
model/options, generated Cypher arguments in tool calls, and returned evidence.
Logging does not change prompt instructions, query semantics or result caching.

## Answer schema and persona catalogue

The final `AnswerDraftTransport` function schema is generated from
`YAML/standards/interface.yml` and bound alongside ordinary tools. Full logging
records the actual schema and tool choice in invocation parameters. The system
prompt does not carry a second internal answer-field catalogue.
`agent.persona.include_catalog_in_prompt=false` omits role/style descriptions
from normal execution while retaining selected profiles and the `/persona` menu.
Set it to `true` to include the full recognition catalogue; component logging
tracks the exact chosen assembly in either mode.

## Prepared HTTP request metrics

`logging.llm.http_metrics_enabled: true`, together with `logging.llm.enabled`,
adds content-free `llm_http_request` and `llm_http_response` events for the existing
OpenAI/Fireworks SDK clients. It does not enable `previous_response_id`, change
messages, replace HTTP clients, or alter their timeout, proxy, TLS or retry settings.
Google/Ollama calls retain their existing model-boundary diagnostics; they do not
produce these HTTP events.

Each event includes the existing request/profile/model identifiers, LangChain
`run_id`, an `http_request_id`, and E0 model/candidate/provider-attempt indices
when available. SDK retries receive separate `http_attempt` values. Shared clients
are instrumented once; active-call metadata remains task-local.

- `http_body_bytes` is the prepared HTTP body length in bytes, before compression,
  headers or TLS overhead. `http_body_sha256` identifies those exact bytes.
  The request hook runs before transport: a request event does not prove that
  the bytes reached the network. Correlate response and model-error events;
  retain failed attempts without counting locally rejected bodies as traffic
  savings. A response event establishes that the provider returned HTTP headers,
  not that the model call or user answer completed successfully.
- `sent_input_items` counts the prepared `input`/`messages` items;
  `sent_item_references` counts explicit Responses item references.
- `previous_response_id_present` and its SHA-256 identify continuation without
  logging the actual provider ID. `continuation_mode` is `full`,
  `previous_response`, `conversation` or `unmeasured`.
- `full_body_bytes` equals the observed body when no continuation is present
  (`full_body_basis: sent_without_continuation`). Native Responses planning can
  also reconstruct the complete SDK payload with the prepared request's own JSON
  encoder (`native_sdk_full_payload`, or `native_sdk_self_contained_replay` after
  reference rejection). This comparison does not modify or send a second request.
  External continuation without a known full payload reports **null**. Do not
  infer a reduction percentage from unknown comparison samples.
- `llm_http_response` adds the HTTP status and `response_headers_ms`. This is
  elapsed time to response headers, not complete model latency or time to first
  generated token. Existing `llm_end.duration_ms` measures the complete model call.

No HTTP bodies, URLs, headers, credentials or tool-result contents are logged by
these hooks, even in full prompt verbosity. Unread streaming request bodies are
reported as unmeasured; response streams are never consumed. Measurement errors
do not replace a model response or start an extra request.

HTTP request/byte/baseline/continuation counters are accumulated in the existing
request usage object and persisted under the existing session metadata keys with
the `llm_` prefix. They include HTTP retries, so they are distinct from model
`calls`. Cache-write tokens and `cache_write_measured_calls` are also retained.
An absent or null provider cache-write counter remains unknown rather than being
reported as a measured zero. Existing prompt-size counters describe logical
LangChain input; they are not HTTP byte counts or a promise of lower token costs.

## Native Responses continuation and reference bases (1.1.37)

The shipped operator configuration enables:

```yaml
agent:
  response_continuation:
    enabled: true
  reference_context:
    enabled: true
    mode: catalogue_overview
    redis_prefix: nerdush:response-base:v1
    retention_seconds: 2592000
    metadata_timeout_seconds: 2
    creation_max_output_tokens: 256
    creation_reasoning_effort: none
```

`catalogue_overview` supplies the generated capability catalogue, existing query
instructions and a navigation overview of the published topology2 generation.
`catalogue` omits the overview for comparisons. Disable `reference_context` and
restart to restore the previous catalogue-in-tool layout. Configuration is read
at startup. `response_continuation` independently controls provider-side reuse;
when it is disabled, the complete reference remains ordinary model input.

The overview consumes canonical hosts and the existing SemanticView. It retains
monitoring-only targets, directed placements with confidence, reported LLDP
neighbors with identity-resolution status, exact NFS server/path/client/mount
relationships, subnet membership origins, configured dependency ambiguity, and
source coverage and observation times. Repeated paths, times and coverage shapes
are represented once with explicit table columns and zero-based references.
Collection time never replaces an unknown source time. This overview is not a
full inventory or a live health result; query_infrastructure remains the source
for detailed and current observations. No collector runs to create a reference.

OpenAI Responses lazily saves one base containing only this shared reference.
It contains no user's question, personal history or tool results. New questions
fork the same base ID with Nerdush-prepared history, the question and dynamic
context. Later calls in that question continue its last successful response.
Tools, instructions, response schema and model options still accompany requests.
Top-level API instructions are not inherited from previous_response_id.

The small acknowledgement uses the configured creation reasoning effort, independently
of the question model's reasoning policy.

The session Redis connection stores only response ID, creation time and catalogue
and map hashes. Keys isolate tenant, model/options, endpoint/connection and account
identity; credentials are hashed and never stored. An in-process async lock
coalesces concurrent creation. Retention is at most 30 days and metadata I/O has
its own configured timeout. A matching unexpired entry can survive a process
restart; changed content, graph generation, account or model creates another base.
The resident graph remains authoritative and is never stored in Redis by this
feature. Retention of a response does not guarantee a prompt-cache hit.

Native SDK payload construction verifies append-only message/item prefixes, the
exact preceding response, model identity and request parameters. The adapter
sets input and previous_response_id before OpenAI SDK serialization. HTTP hooks
only observe bytes and attach comparison metadata; they never replace streams,
headers, clients, authentication, pooling or transport policy. Unsupported input,
streaming, store=false, server truncation or caller-owned continuation stays full.
Other providers receive the complete ordinary reference message through their
existing adapters. Concurrent model calls inside a question disable chaining.

A structured 400/404 error identifying a rejected previous response permits one
bounded model-request recovery. The rejected base metadata is invalidated only
if its ID still matches; a concurrent replacement survives. A fresh base is
created when possible and the current question is replayed with its already
collected tool results. Unsupported base storage/parameters or an unusable acknowledgement keep complete
inline input available. Provider timeouts, outages, authorization errors and rate
limits use the existing retry/fallback policy without a duplicate primary call. Recovery never reruns deterministic tools. Optional expired item
IDs and unreconstructable unencrypted reasoning references are removed; encrypted
reasoning, messages, tool arguments and results are retained. Normal failures
keep the existing provider retry/fallback policy.

The complete reference stays in local logical messages and is included in
segment preparation and every model-input check even when absent from HTTP.
A conservative allowance covers the saved base's acknowledgement/reasoning.
Derived reference data is excluded from canonical transcripts and checkpoints;
existing segmentation, archive retrieval and session lifecycle are unchanged.

`response_base` events report created/reuse/reuse_after_restart/rebuild and content
hashes/bytes, never raw provider IDs or graph values. Base creation uses the
normal model and HTTP callbacks with reference_base=1, so its tokens and requests
are included in chat/session usage. Logical prompt bytes, prepared HTTP bytes,
provider input/cache-write/cache-read usage and complete model latency remain
separate measurements. Smaller request bodies do not make stored input free.

Release CI validates local transport and pipeline contracts. Live provider
acceptance, cache savings, latency and answer quality require a separately
requested deployment and test run.
