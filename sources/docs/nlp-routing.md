# Deterministic NLP routing

The runtime path is strictly:

```text
load_context → detect_language → full linguistic analysis → SpaCy Matcher → route destination
```

The controlled YAML dataset remains the only authority for choosing a route. RedisSearch,
embeddings, L3 and user-message history do not choose the route.

## Mandatory linguistic models

The primary runtime installs and loads full trained SpaCy pipelines:

| Language | Model | Routing annotations |
|---|---|---|
| English | `en_core_web_sm` | lemma, POS, morphology, dependencies |
| Russian | `ru_core_news_sm` | lemma, POS, morphology, dependencies |
| Spanish | `es_core_news_sm` | lemma, POS, morphology, dependencies |
| Portuguese | `pt_core_news_sm` | lemma, POS, morphology, dependencies |

They are direct dependencies in `requirements.txt`. If a configured model is absent,
NLP startup fails; it never silently falls back to `spacy.blank()`.

Hebrew uses two isolated, mandatory components. Their worker path, model names and timeout come exclusively from `agent.nlp_routing` in `config.yml`:

```yaml
agent:
  nlp_routing:
    language_models:
      en: en_core_web_sm
      ru: ru_core_news_sm
      es: es_core_news_sm
      pt: pt_core_news_sm
    hebrew_worker_python: /srv/nerdush/hebrew-nlp/bin/python
    hebrew_model: he_ner_news_trf
    hebrew_morphology_backend: hebpipe
    hebrew_morphology_model: hebpipe-v4
    hebrew_worker_timeout_seconds: 90
```

The configured Hebrew components are:

- **HebPipe 4.0.2.0** — morphological segmentation, POS, morphology, lemma and
  dependency parsing;
- **HebSpaCy `he_ner_news_trf`** — transformer NER.

HebPipe's segmented tokens, lemmas, POS and morphology are returned to the main
process and used to build the `Doc` consumed by the primary SpaCy `Matcher`.
HebSpaCy entity output remains available for telemetry and later entity-aware rules.
The isolation is required because HebSpaCy pins SpaCy 3.2.2, while the main runtime
uses SpaCy 3.8.x.

Create the Hebrew worker once, then download and verify model data before accepting
Hebrew traffic:

```bash
python3.11 -m venv /opt/nerdush/hebrew-nlp
/opt/nerdush/hebrew-nlp/bin/pip install -U pip
/opt/nerdush/hebrew-nlp/bin/pip install -r requirements-nlp-hebrew.txt
python3 scripts/prepare_nlp_models.py \
  --hebrew-worker-python /opt/nerdush/hebrew-nlp/bin/python
```

The preparation command is the only path permitted to let HebPipe obtain its model
data. Request handling never performs an interactive or background model download.

## Dataset authoring

Create a YAML file under `sources/routing/nlp/datasets/<language>/`. Unannotated
examples default to `pattern_mode: lemma`, compiled with the full model for that
language:

```yaml
path_id: inspect_host
destination: infra_evidence
priority: 80
pattern_mode: lemma
examples:
  - Покажи состояние node3.
```

This produces a mixed Matcher pattern such as:

```yaml
- LEMMA: показать
- LEMMA: состояние
- LOWER: node3
```

Punctuation is not made mandatory. Identifiers containing digits, dots, underscores,
paths or options remain literal `LOWER` matches. This prevents hostnames, IPs,
MACs, versions and command switches from being altered by a lemmatizer.

Use `pattern_mode: exact` when literal wording is actually required. A manually
authored `pattern` remains authoritative and is recorded as
`pattern_mode: manual`. Each compiled rule retains both a unique `rule_id` for
auditability and its shared `path_id` intent.

The compiled artifact records the linguistic backend/model used for every language.
Rules are written deterministically by language, priority descending, path ID and
rule ID. Runtime selection independently uses priority, matched span length and rule
ID, so file ordering cannot select a route.

## Compile

```bash
python3 scripts/compile_nlp_routing.py \
  --source-dir routing/nlp/datasets \
  --output-file routing/nlp/compiled/routes.v1.yml \
  --rules-version v1 \
  --hebrew-worker-python /opt/nerdush/hebrew-nlp/bin/python
```

Compilation reads `rules_version`, `compiled_rules_file`, model mapping, Hebrew worker path,
model names and timeout from the same configuration as runtime. It fails if a full language
model or the configured Hebrew worker is unavailable. This prevents an artifact from
containing misleading lemma patterns.

## Operational logging

Nerdush emits content-free records:

- `NLP_LANGUAGE`: request ID, detected language, confidence and backend;
- `NLP_MATCHER`: language, matched rule IDs and selected destination;
- `NLP_ROUTE`: selected path/destination, matched rule IDs, RoutePlan size and
  policy keys;
- `HEBSPACY_ANALYSIS`: NER model, morphology backend/model, token/entity counts
  and latency;
- `HEBSPACY_ANALYSIS_FAILED`: error type only.

Original requests, tokens, lemmas, entity text and tool payloads are never logged.
