# Responsibility boundaries

The model requests logical data and explains supported findings. The infrastructure
query service establishes what data is available. The executor manages the call
loop. Presentation reads ready results and delivers them to the user.

| Component | Owns | Does not own |
|---|---|---|
| Model and prompt layers | User intent and context; entity roles and relationships; requested scope and freshness; logical Cypher plan; answer substance and presentation declaration | Source implementation, joining preview rows, execution budgets or delivery-time calculations |
| `infrastructure_query` | Request parsing, identity resolution, source eligibility and priority, acquisition, full-selection transformations, observation provenance and result completeness | Conversational prose or Telegram layout |
| Runtime / LangGraph | Conversation state, tool calls, structural answer normalization, model-visible delivery bounds, E0 execution policy, budgets, model/provider fallback, retries and progress | Infrastructure query semantics or final data transformations |
| Presentation and Telegram delivery | Reading exact retained references and fields, labels, display units, layout and paging | Collecting sources, executing queries, filtering or combining selections, changing retained values |

The same infrastructure service is used by model tools, deterministic NLP
actions and the fixed `/live_crit` command. NLP selects an action and supplies its
parameters; its YAML catalogue declares the LQL and presentation request. The
command uses that catalogue too, and renders the full retained result rather
than the model-sized preview. Retained-result paging can bypass the model because
it delivers an already selected result.

Runtime normalizes every answer into the YAML-generated AnswerDraft model. Before
rendering, `InfrastructureQueryService.finalize_answer` handles compatible legacy
single-result `GET result` views through the query engine and records the outcome
in diagnostics. New answers request transformations explicitly through the tool;
comparison purpose alone does not merge results during presentation.

Since 1.1.05, deterministic answer repair checks only technical structure:
scoped result references, existing columns/summaries and scalar fact paths.
It does not infer a second meaning from the question, check prose numbers,
require mentioned hosts as rows, or override declared presentation from keywords.
Fact references do not implicitly select rows, and a technical failure cannot
choose a substitute answer from the last query. Semantic quality is improved
through the existing YAML prompts, supplied evidence and model evaluations.

## Standards and configuration

`sources/YAML/standards/interface.yml` defines the shared exchange standard: LQL request
metadata, observations, result status and coverage, and the final answer schema.
Its enums and field declarations are consumed by normalization, validation,
model guidance and renderers. Deployment defaults, bounds and source switches
remain in `sources/config.yml`.

`sources/YAML/prompts/e0_contract.yml` contains tool descriptions and model-facing
instructions. The historical filename is retained to preserve configured paths.
It no longer declares answer forms. `sources/YAML/prompts/answer.yml` explains how to
use the answer standard; a concise schema guide is generated from the standard,
instead of copying its YAML body into the system prompt.

`sources/YAML/presentation/telegram.yml` owns user-facing wording, layout and paging.
`sources/YAML/presentation/answers.yml` owns field/value labels. Declaring a new form
requires a supported renderer capability; adding a YAML name does not implement
an algorithm.

## Data guarantees

A query result describes execution, coverage, freshness and model preview as
independent axes. A source can successfully return stale observations, a complete
result can have a partial preview, and useful rows can coexist with incomplete
field coverage. Empty rows do not prove global absence when the search scope or
eligible sources are incomplete.

An observation retains its original source and observation timestamp even when
read through memory or Redis. Source priority governs suitable competing values;
a storage location is not a new original source. Identity ambiguity and
contradictions are preserved as diagnostics instead of selecting an arbitrary
candidate or erasing useful data.

A retained result contains the complete selected data and its provenance.
`GET result` performs transformations over that complete selection and creates a
new reference. Model previews are for interpretation; they are never an input to
full-scope counting, filtering or joining in the renderer. Runtime can further
reduce the model preview to fit its actual input budget while preserving the
independent metadata and saved reference. Infrastructure serialization preserves
the standard's JSON structure; framework budget failures use the same standard.

Bootstrap registers resident topology and, when configured, Checkmk Livestatus
plus fixed SSH and SNMP/NETCONF collectors. Available collector methods determine
which fields each adapter advertises; source switches and query suitability then
determine which reads are eligible. Remote collectors require explicitly resolved,
bounded targets and use existing read-only collection methods. They provide
hardware, RAM, kernel, ZFS, syslog, interface and physical inventory capabilities
as declared in `YAML/standards/collectors.yml`.

Listing another source in the priority configuration grants no acquisition
capability. Unsupported, disabled or failed sources remain explicit gaps. A new
adapter needs declared fields and operations, identity mapping, provenance,
freshness and coverage behavior, and a bounded read implementation.

Static graph enrichment has its own acquisition phase at startup and explicit
refresh. It first forms and validates an Ansible connection inventory from
Checkmk and the operator baseline, then collects fixed setup facts, NETCONF and
SNMP observations. `YAML/enrichment.yml` references the canonical forms
and conversion profiles in `YAML/schema.yml`; source order and bounds
are set by `topology.enrichment` in `config.yml`. These declarations are backend
configuration, not model prompts. Enrichment adds observations to existing graph
branches and reuses existing LLDP binding. Queries perform no implicit graph
refresh and retain the inventory belonging to their captured generation.

## Prompt composition

All prompt texts remain in `sources/YAML/prompts/`. The configured base, interpretation
and execution layers have distinct purposes:

1. `base.yml`: identity, evidence discipline and communication.
2. `interpret.yml`: preserve user intent, contextual selection and analysis scope.
3. `e0.yml`, `e1.yml` or `e2.yml`: execution-specific analysis guidance.
4. `e0_contract.yml`: concise query interface guidance; tool descriptions are sent
   through tool definitions, not repeated as a full schema inside prompt text.
5. Shared answer schema guide generated from `YAML/standards/interface.yml`.
6. YAML-owned persona guidance and any selected profiles, followed by `answer.yml`.

Dynamic language, current execution metadata and historical context follow the
stable instructions. `e0_contract.yml.runtime_messages` owns model-facing headings,
conversation-state guidance, runtime identity and repair text. Runtime supplies
conversation values as JSON; Python implements the state and execution logic. Prompt loading renders only explicit `prompt` text and ordered
includes, never automatically injecting unrelated YAML mappings.

The current active execution path selects E0 and its configured primary-to-reserve
model pipeline. E1/E2 prompt and model declarations remain available in configuration;
this implementation does not automatically escalate to those levels.

All final model answers use AnswerDraft. An ordinary conversation may contain
only prose; infrastructure responses add exact ready result references. Provider
fallback prose is accepted and normalized into the same answer structure. Unknown
forms or malformed optional fields are normalized with diagnostics where useful
content can be preserved. Normalization does not invent data, missing references
or absent observations. A malformed structured response is repaired only if usable
answer content cannot be recovered. A display failure adds a specific YAML-owned
gap while keeping healthy prose, blocks, rows and bound facts.

## Preserving earlier implementations

Earlier collectors, query engines, NLP parsing and renderer algorithms remain
available during migration. New shared modules reuse their tested behavior behind
one query service. Legacy standalone tool and prompt files can remain until their
last consumer is removed. They are not registered as model tools merely because
the files still exist.


