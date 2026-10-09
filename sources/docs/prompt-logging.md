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
