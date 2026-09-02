# Deterministic multilingual NLP actions

Release `0.9.00` replaces embedding/RedisSearch path selection with a controlled,
versioned NLP catalogue and a declarative Action DSL.

The request path is:

```text
load_context
  → detect_language
  → full linguistic analysis
  → SpaCy Matcher
  → deterministic action | ordinary fallback
```

RedisSearch, embeddings, user history and an LLM do not choose an action. The owner
controls both the phrases that identify an action and every step executed after the
match.

## Directory contract

```text
routing/nlp/
├── actions/
│   ├── monitoring_summary.yml
│   ├── host_status.yml
│   └── host_group_report.yml
├── datasets/
│   ├── en/<same action filenames>
│   ├── ru/<same action filenames>
│   ├── he/<same action filenames>
│   ├── pt/<same action filenames>
│   └── es/<same action filenames>
├── tool-catalog.v1.yml
└── compiled/
    ├── actions.v2.yml
    └── compilation-report.v2.json
```

One file in `actions/` defines what happens. Five same-named files in `datasets/`
define how users can ask for it. Compilation fails if any configured language is
missing a same-named dataset.

## Phrase dataset

The author writes ordinary phrases and typed placeholders, not lemma/POS rules:

```yaml
schema: nerdush-intent-dataset/v2
action_id: host_status
language: ru
source: manual
priority: 0
phrases:
  - Покажи состояние {host}
  - text: Проверь текущее состояние {host}
    priority: 10
```

`{host}` is declared in the matching action. During compilation it becomes a bounded
SpaCy wildcard with a named slot binding. At runtime the matching span is copied into
`route_plan[].slots.host` and can be passed to a resolver or tool.

For an exceptional construction, one phrase can contain a reviewed manual SpaCy
`pattern` and `slot_bindings`. Ordinary datasets should use natural-language text.

Priority is resolved lexicographically, not by adding unrelated weights:

1. fixed source priority (`manual` > `curated` > `external`);
2. action priority from `actions/<action>.yml`;
3. phrase-set priority from the language dataset;
4. optional individual phrase priority;
5. matched span length and stable rule ID.

An external dictionary therefore cannot override a manually maintained phrase,
regardless of its action or phrase weight. Source priorities are configured centrally,
and configuration validation requires `manual` to remain strictly highest.

Additional phrase collections can be kept in the same language/action file:

```yaml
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
```

The top-level `phrases` list remains the default manually maintained set. This keeps
existing files simple while allowing future dictionaries to be added without mixing
their trust level with owner-authored requests.

## Transparent action definition

Actions contain no Python, shell, SQL, Jinja or arbitrary expression evaluation.
Every tool, argument and reference is explicit:

```yaml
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
```

Allowed references are deliberately small:

| Reference | Meaning |
|---|---|
| `$slots.host` | Value extracted from the matched user phrase |
| `$context.language` | Detected request language |
| `$steps.inspect` | Complete output of an earlier step |
| `$steps.resolve_host.canonical_name` | One field from an earlier step |
| `$vars.item` | Current value inside a bounded `foreach` |

Supported step types are `tool`, `resolver`, `transform`, `renderer`, explicit
`llm`, `branch`, `parallel`, bounded `foreach`, `clarify` and `fail`. `llm` is never
implicit: it must name the controlled model tool and its arguments in the action.

`tool-catalog.v1.yml` is the compile-time allow-list. It declares accepted argument
names, required arguments and enumerated constant values. Startup additionally checks
compiled actions against the actual LangChain `args_schema`, so a renamed or missing
runtime tool stops startup instead of failing after a user request.

## Compilation and models

Run from `sources/`:

```bash
python3 scripts/compile_nlp_routing.py --config config.yml
```

The command reads all paths and models from `agent.nlp_routing`; no worker path is
hard-coded in the compiler. The production default is `compile_on_startup: true`: on
every container restart, Nerdush first prepares/verifies linguistic backends and then
recompiles the catalog before accepting Telegram traffic. A failed preparation or
compilation prevents startup; it never serves an old or empty catalog.

The container image installs `sources/requirements.txt` directly. A change to that
file, including a SpaCy or language-model update, requires an image rebuild; a
restart-only deployment cannot add Python dependencies.

English, Russian, Spanish and Portuguese use full trained SpaCy pipelines:

| Language | Model |
|---|---|
| English | `en_core_web_sm` |
| Russian | `ru_core_news_sm` |
| Spanish | `es_core_news_sm` |
| Portuguese | `pt_core_news_sm` |

Every ordinary phrase is parsed once during compilation. The artifact records each
token's text, lemma, POS, morphology and dependency label for audit. Match patterns
use lemmas for linguistic words and literal lowercase matching for identifiers such
as hostnames, IP addresses, versions and command options.

Hebrew uses Stanza in the same Python 3.13 environment as Nerdush. There is no
secondary virtual environment or subprocess worker. The CPU-oriented
`he/default_fast` package provides tokenization, MWT expansion, lemma, UPOS,
morphological features and dependency parsing.

The image build downloads the pinned Hebrew models into
`/usr/local/share/stanza_resources`. Runtime pipelines use `download_method=None`,
so container restarts never install packages or download models. Startup verifies
the baked model, performs full parsing while compiling datasets, and then keeps the
lighter `tokenize,mwt,pos,lemma` pipeline for request routing. GPU use is explicitly
disabled.

All backends emit the same canonical token contract: `text`, `lemma`, `upos`,
`feats`, `head`, `deprel`, character offsets and `space_after`. The compiled YAML is
reviewable independently of whether SpaCy or Stanza parsed the source language.
Hebrew niqqud is normalized automatically; Latin hostnames, IP addresses and typed
placeholders remain literal.

Compilation validates all actions, all five language files, all slots, references,
tool arguments, duplicate patterns and cross-action conflicts before writing
`actions.v2.yml`. The JSON report contains source hash, action/rule counts,
per-language phrase counts and conflicts.

## LangGraph nodes and fallback

`detect_language` and `route_request` run before the graph selects an execution path.
A matched `destination: deterministic_action` goes to `execute_action`, then through
the common result validator and persistence path. No match returns
`fallback_conversation`, which follows the ordinary LLM conversation path. Existing
tool-agent, evidence, delegation, clarification and provenance destinations remain
available for manually authored non-action routing rules and future extensions.

Multiple non-overlapping clauses can produce a multi-item `route_plan`. They execute
in priority/span order only when every selected action has `composable: true`; otherwise
the runtime asks the user to split the request.

## Content-free logging

The runtime records control-plane facts without user text or tool payloads:

- `NLP_LANGUAGE`: request ID, language, confidence and backend;
- `NLP_MATCHER`: language, selected rule IDs/action and plan size;
- `NLP_ROUTE`: destination, rule IDs, plan size and policy-key names;
- `ACTION_STEP`: action/step/type/tool, argument-key names, status and duration;
- `ACTION_EXECUTION`: request ID, action IDs, status, step count and error type;
- Hebrew backend success/failure: model names, counts, latency or error type.

This makes the route and action sequence observable while keeping requests, extracted
slot values, lemmas, tool arguments and evidence payloads out of application logs.
