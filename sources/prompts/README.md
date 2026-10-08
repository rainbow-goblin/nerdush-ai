# Nerdush prompt layers

All model-facing prompt text lives in `sources/YAML/prompts/`. YAML mappings that declare
schemas, tools or runtime templates are consumed explicitly by their owners; the
prompt loader renders only the `prompt` mapping and ordered `includes`.

| File | Responsibility |
|---|---|
| `base.yml` | Identity, evidence discipline, languages and communication |
| `interpret.yml` | Intent, contextual selection, ambiguity and analysis scope |
| `e0.yml`, `e1.yml`, `e2.yml` | Analysis guidance for the configured execution level |
| `e0_contract.yml` | Query interface guidance, tool descriptions and runtime message templates |
| `roles/catalog.yml`, `roles/*.yml`, `styles.yml` | YAML-owned persona guidance, task approaches and independent tones |
| `answer.yml` | How to explain findings and select ready data in the shared answer standard |

## Composition and declarations

Configuration selects the ordered stable layers: base, interpretation and
execution profile. The query interface guide and concise answer schema are
appended by configuration loading. The schema guide is derived from
`YAML/standards/interface.yml`, which also drives answer normalization and rendering.
It is not a copy of the complete YAML standard. Persona guidance and selected
manual profiles follow, then `answer.yml`. Request-local language, execution
metadata and conversation context follow the stable instructions. Their headings
and behavioral guidance come from `e0_contract.yml.runtime_messages`; Python
supplies the factual values as JSON.

Tool descriptions are transmitted through tool definitions. A full tool argument
schema is not repeated in prose. Telegram templates, labels and layout stay in
`YAML/presentation/` and are not included in model prompts. Configurable defaults,
limits and source ordering stay in `config.yml`.

Every final model answer uses AnswerDraft. Ordinary dialogue contains prose
without data attachments. Infrastructure answers select exact ready result_refs;
filters, limits, calculations and combining selections first run through
`query_infrastructure`. Plain provider fallback text is normalized into the same
structure without an extra model call solely for JSON wrapping. If the model input budget
reduces a tool preview, execution, coverage, freshness and retained result_ref
remain available independently; delivery reduction grants no additional tool.

Understanding occurs inside the main execution call; there is no separate
classification response or reasoning transcript. Roles and tones do not grant
capabilities. Only registered tools and source adapters are usable. Deterministic
Stanza actions share the infrastructure service; retained-result delivery may
bypass the model.

Execution models, provider fallback and budgets belong to runtime configuration.
The active runtime currently selects E0 and its configured primary-to-reserve
pipeline. E1/E2 descriptions and model declarations are retained, but automatic
level escalation is not implemented. A request for more careful analysis does not
itself switch models or grant access to a source. Registered SSH/SNMP/NETCONF
collectors require eligible configured queries and bounded resolved targets.

## Earlier files

`topology.yml`, `livestatus.yml` and `finish_answer.yml`
remain for legacy consumers during migration. The existence of these files does
not register the former standalone model tools. The current model-facing data
interface is `query_infrastructure` plus optional `search_web`.

## Diagnostics

Inspect the assembled prompt and generated tool schemas when reviewing changes.
Tests verify YAML loading, explicit composition, schema reuse and runtime behavior.
They do not establish live-model quality, provider caching or deployed latency.

