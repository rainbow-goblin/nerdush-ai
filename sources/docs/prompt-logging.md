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
- `sent_input_items` counts the transmitted `input`/`messages` items;
  `sent_item_references` counts explicit Responses item references.
- `previous_response_id_present` and its SHA-256 identify continuation without
  logging the actual provider ID. `continuation_mode` is `full`,
  `previous_response`, `conversation` or `unmeasured`.
- `full_body_bytes` equals the observed body only when no response/conversation
  continuation is present (`full_body_basis: sent_without_continuation`). For a
  continuation it is **null**: this baseline release does not reconstruct the
  hypothetical full request. `rebase_reason` is also null until an explicit
  continuation controller supplies such decisions. Do not calculate a reduction
  percentage from these incomplete comparison samples.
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
