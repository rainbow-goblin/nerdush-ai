# Deterministic multilingual NLP routing

Since 1.1.67, the conversational LangGraph always enters E0. The grammar matcher
cannot select or execute a conversational action. Language detection remains
active; the existing grammar compiler and action catalogue are retained for
compatibility, offline evaluation and explicit fixed commands. The matcher
description below documents that retained subsystem, not conversational dispatch.

## Purpose

Nerdush routes known requests to reviewed deterministic actions. An action specifies
the exact ordered operation sequence; language datasets specify the many ways users may
ask for that action. The matcher, not an LLM, chooses a deterministic action.

~~~text
load context → detect language → full UD analysis → grammar-frame matcher
  → deterministic action | ordinary conversation fallback
~~~

Universal Dependencies v2 is the normative syntax layer for every supported
language: English, Russian, Hebrew, Spanish and Portuguese. Stanza performs
tokenization, morphology, lemmatization and dependency parsing for all five
languages. Nerdush compiles the trees into `nerdush-ud-grammar-frame/v5` and
matches semantic relations instead of requiring adjacent words.

V5 enforces declared polarity and selected morphology constraints, validates a
single connected dependency component, and rejects unmatched predicates and
meaning-bearing content. Model-produced dependency forests are normalized in
the same deterministic way at compile time and runtime; no literal edge is
loosened to make a malformed tree pass.

## Source layout

~~~text
routing/nlp/
├── actions/<action_id>.yml
├── datasets/en/<action_id>.yml
├── datasets/ru/<action_id>.yml
├── datasets/he/<action_id>.yml
├── datasets/pt/<action_id>.yml
├── datasets/es/<action_id>.yml
└── tool-catalog.v1.yml
~~~

One action requires one same-named dataset in every configured language. Generated
output is runtime data, not source code:

~~~text
/opt/nerdush/nlp/compiled/actions.v5.yml
/opt/nerdush/nlp/compiled/compilation-report.v5.json
/opt/nerdush/nlp/compiled/compilation-manifest.v5.json
~~~

## Define an action and its order

Create routing/nlp/actions/host_status.yml:

~~~yaml
schema: nerdush-action/v2
action_id: host_status
priority: 90
composable: true

slots:
  host:
    type: asset_ref
    required: true
    max_tokens: 1

steps:
  - id: resolve_host
    type: resolver
    resolver: canonical_asset
    arguments:
      candidate: $slots.host
    on_ambiguous: clarify
    on_not_found: fail

  - id: inspect
    type: tool
    tool: inspect_infrastructure
    arguments:
      targets: $steps.resolve_host.canonical_name
      sections: summary
      time_range_minutes: 60
      depth: 1
      detail: summary
      force_refresh: false

  - id: render
    type: renderer
    renderer: host_status_v1
    arguments:
      data: $steps.inspect
      language: $context.language

result:
  source: $steps.render.output
  allow_llm: false
limits:
  max_tool_calls: 2
  timeout_seconds: 45
~~~

The order of the YAML steps list is the execution order. Read the list to know what
will happen. A step may reference only a preceding step, for example
$steps.resolve_host.canonical_name. Its full result is $steps.resolve_host.
Slots are the values extracted from a phrase, such as $slots.host.

Supported types are tool, resolver, transform, renderer, explicit llm, branch,
parallel, bounded foreach, clarify, and fail. The renderer
monitoring_status_report_v1 produces state totals and a CRIT service table with host,
service, duration, and a compact description. The tool catalogue is a compile-time
allow-list, and startup verifies each action against the actual runtime tool schema.
YAML actions cannot run shell, Python, SQL, Jinja, or arbitrary expressions.

## Write phrases

The English dataset datasets/en/host_status.yml:

~~~yaml
schema: nerdush-intent-dataset/v2
action_id: host_status
language: en
source: manual
priority: 0
phrases:
  - Show the status of {host}
  - text: Check {host}
    priority: 10
~~~

The Hebrew dataset datasets/he/host_status.yml follows exactly the same contract:

~~~yaml
schema: nerdush-intent-dataset/v2
action_id: host_status
language: he
source: manual
priority: 0
phrases:
  - הצג את המצב של {host}
  - בדוק את {host}
~~~

Create the ru, pt, and es files with the same filename and matching action_id.
Hebrew does not require a special authoring process: write natural Hebrew phrases and
use the same ASCII placeholder, for example {host}. Do not manually supply POS,
lemma, morphology, or dependency rules for normal phrases. Compilation performs the
full Stanza UD analysis and stores the validated frame plus source text, source
file, source position and a rule fingerprint. The large token-analysis dump is
omitted from v5 artifacts by default; enable `emit_compilation_analysis` only for a
bounded compiler investigation.
Every literal token explicitly authored in a phrase remains required, including
function words. This prevents intent-bearing constructions such as `Что по {host}`
from collapsing into a naked wildcard. Extra tokens are accepted only when they are
punctuation or a reviewed neutral politeness form. Thus
`Покажи состояние {host}` accepts inserted `мне`, while
`Покажи состояние {host} и перезагрузи его` is rejected as a compound request.

Typed slots are validated before route selection. In `grammar_v5`, an `asset_ref`
is first located as an exact name, alias, IP address, FQDN, or MAC in a
generation-scoped index of authoritative Check_MK hosts. Longest raw character spans
are selected before Stanza tokenization, so punctuation inside FQDNs and MACs
cannot split the identity. The verified span is replaced with the same stable
surrogate used at compile time; the grammar matcher may bind the slot only at that
fixed position and therefore never enumerates arbitrary nouns as hosts. This is a
bounded in-process lookup, not a tool call or evidence collection.

An alias shared by multiple authoritative hosts is retained as an ambiguous verified
span. The action's mandatory `canonical_asset` resolver then produces its reviewed
clarification instead of sending the utterance to conversation. Because protected
surrogates receive statistically unstable dependency labels, an `asset_ref` proves
same-clause membership rather than an exact slot edge. Authored literal anchors keep
their dependency checks; a literal directly headed by that protected slot receives
the same narrow treatment. Other slot types keep exact UD attachment.
For literal anchors, an exact surface form plus its exact lemma may tolerate a
statistical POS-tag difference; inflected forms still require the reviewed POS.
This handles short-command tagging drift without turning lemma similarity into a
general wildcard.

`asset_selector` is deliberately different from `asset_ref`: it is a bounded
grouping field, not a host identity. Grammar v5 accepts only canonical fields in
`asset_selector_allowlist`; arbitrary nouns fail closed. Release 0.9.07 starts with
`monitoring.host_state`, `monitoring.service_state`,
`monitoring.problem_service`, `monitoring.acknowledged`, and
`monitoring.downtime`. Expanding this into a typed cross-source query language is a
separate change from matcher remediation.

A placeholder must exist in the action slots mapping. Use literal identifiers for
hostnames, IP addresses, versions, and command options.

## Manual priority and external dictionaries

Priority is lexicographic:

1. source: manual > curated > external;
2. number of bound, verified typed slots;
3. semantic anchor count;
4. required lexical anchor count;
5. action priority;
6. phrase-set and individual phrase priority;
7. matched span length and stable rule ID.

This guarantees that a manually maintained phrase has higher precedence than a
curated or external dictionary, regardless of numeric weights in that dictionary.
Keep imported sources in named sets:

~~~yaml
phrase_sets:
  - id: operations-curated
    source: curated
    priority: 50
    phrases:
      - Show operational state of {host}
  - id: imported-dictionary
    source: external
    priority: 100
    phrases:
      - Show health for {host}
~~~

The top-level phrases list remains the owner-maintained manual set.

## Compile, restart, and inspect

Compile manually inside the deployed container:

~~~bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/compile_nlp_routing.py --config config.yml
'
~~~

Inspect the report:

~~~bash
docker exec nerdush-ai sh -lc '
  python3 -m json.tool /opt/nerdush/nlp/compiled/compilation-report.v5.json
'
~~~

Restart after changing source routing files so in-memory matchers are rebuilt:

~~~bash
cd /opt/nerdush
docker compose restart nerdush-ai
~~~

The normal startup also compiles automatically. Manual compilation is useful for fast
validation and diagnosis. The compiler rejects missing language files, invalid slots
and references, stale grammar-frame schemas, tool schema errors, unsafe short selector
frames, frames that cannot match their own backend analysis, duplicate patterns, and
action conflicts before it writes an artifact. An
`asset_ref` is admitted by the matcher only after an exact topology-index check and is
then resolved again by the action's mandatory `canonical_asset` step before inspection
runs.

## Matcher mode, model cache and identity-index policy

The production configuration selects `agent.nlp_routing.matcher_mode: grammar_v5`.
Older compiled schemas are rejected at startup rather than reinterpreted with
new parser semantics.

Stanza resources live in `/opt/nerdush/nlp/stanza/`. A manifest fingerprints
the installed Stanza package version, resources version, per-language processor
profiles and packages. Startup takes an exclusive filesystem lock and performs
no download when the manifest and required language directories match. A
changed fingerprint refreshes the configured models and replaces the manifest
atomically. Request handling always constructs pipelines with downloads
disabled.

Compiled catalogs live in `/opt/nerdush/nlp/compiled/`. Their manifest
fingerprints every dataset and action, the tool catalog, compiler implementation,
grammar schema, relevant settings, and the prepared Stanza model fingerprint. A
matching manifest and artifact digests skip compilation. Changed or corrupt inputs
rebuild under an exclusive lock into temporary files before atomic publication; a
failed rebuild preserves the last working catalog.

Prepare the cache explicitly, or repair it after damaged files, with:

~~~bash
docker exec nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/prepare_nlp_models.py --config config.yml
'

# Force integrity repair even when the manifest matches:
docker exec nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/prepare_nlp_models.py --config config.yml --force
'
~~~

`identity_index_startup_policy` is `warn` or `fail`. Startup always rejects a guarded
catalog when its validator or identity resolver is not wired. With `fail`, an absent/empty
authoritative topology index also prevents startup; with `warn`, startup continues,
emits an alert, and affected turns return `identity_index_unavailable` rather than a
silent `no_pattern_matched`.

Rejected grammar matches log one aggregate `NLP_MATCHER_REJECTED` record containing counts
for `lemma_mismatch`, `dependency_mismatch`, `extra_predicate`, `negation_mismatch`,
`asset_not_verified`, and `slot_extraction_failed`, plus the top reason and rule. The
router surfaces `asset_not_verified`, `identity_index_unavailable`,
`slot_normalization_failed`, and `verified_asset_no_intent_match` in
`RouteDecision.reason` where applicable; no per-token/per-frame trace is emitted.
Both accepted and rejected records include end-to-end routing latency. Trained model
parsing and Python frame matching run outside the asyncio event loop.

## Use a lightweight model with collected action evidence

An `llm` step can receive explicitly named results from preceding action steps. This
is the reviewed deterministic path for a short analytical conclusion: it does not use
the primary chat model, and it does not depend on the global model-visible evidence
registry.

~~~yaml
- id: assess_risk
  type: llm
  tool: consult_model
  arguments:
    level: E2
    task: >-
      Write two to four cautious risk-analysis lines in the user's language.
      Use only the supplied evidence; do not claim a root cause.
  evidence:
    monitoring_summary: $steps.collect_summary.result
    critical_services: $steps.collect_critical
~~~

The `evidence` block may contain only mappings or lists and may reference only earlier
steps. At runtime it is passed solely to `consult_model` from an Action DSL execution.
Calls from ordinary chat cannot supply `action_evidence`. The executor decodes the
lossless `table-v1` tool representation at the Action DSL boundary, so both this LLM
step and subsequent renderers receive ordinary JSON objects and lists.

The normal order is: collect → optional `llm` with explicit evidence → renderer. The
renderer formats the already collected facts and the model's bounded conclusion; it
does not collect or repackage evidence.

## Render correctly

A renderer is a final deterministic formatting step. For a monitoring action, a tool
often returns an envelope. Pass the nested monitoring result, not the whole envelope:

~~~yaml
- id: render
  type: renderer
  renderer: monitoring_summary_table_v1
  arguments:
    data: $steps.collect.result
    language: $context.language
~~~

If the table shows zeroes while the CLI tool returns real counts, inspect the tool JSON
and correct the action data reference. See [Tool CLI and renderers](tool-cli.md) for
the local testing procedure.

## Backend contract

Every supported language uses CPU Stanza in the same application Python environment.
Compilation and runtime enable `tokenize,mwt,pos,lemma,depparse` and consume the same
backend-neutral UD token records directly. Models live in the persistent
`/opt/nerdush/nlp/stanza/` cache; a matching versioned manifest prevents all download
calls during ordinary starts, and request handling always disables downloads.

Punctuation remains in the UD document. Sentence roots, `conj`, `parataxis`, `neg`
and `punct` are safety signals: an unmatched coordinated command or unexpected
negation falls back to ordinary conversation instead of partially executing a
deterministic action.
