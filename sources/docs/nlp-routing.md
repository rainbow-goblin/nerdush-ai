# Deterministic NLP routing

The runtime path is strictly:

```text
load_context → detect_language → compiled SpaCy Matcher → route destination
```

There are no phrase-specific hard policy gates before the matcher. The controlled
dataset is therefore the sole authority for selecting provenance, live evidence,
delegation and clarification routes. RedisSearch, embeddings, L3 and user-message
history are not queried to choose a route.

## Hebrew: SpaCy and HebSpaCy

Nerdush uses both frameworks:

- the primary process runs current SpaCy and its `Matcher` for every language;
- Hebrew text is tokenized by HebSpaCy's `he_ner_news_trf` transformer model
  in an isolated compatible Python environment;
- the resulting Hebrew token stream is passed back to the primary SpaCy Matcher.

Isolation is required because the upstream HebSpaCy package pins `spacy==3.2.2`,
while Nerdush's primary runtime uses SpaCy 3.8+.

Create the worker environment once:

```bash
python3.11 -m venv /opt/nerdush/hebrew-nlp
/opt/nerdush/hebrew-nlp/bin/pip install -U pip
/opt/nerdush/hebrew-nlp/bin/pip install -r requirements-nlp-hebrew.txt
```

The profile installs `hebspacy` and:

```text
https://github.com/8400TheHealthNetwork/HebSpacy/releases/download/he_ner_news_trf-3.2.1/he_ner_news_trf-3.2.1-py3-none-any.whl
```

The default `agent.nlp_routing.hebrew_worker_python` is
`/opt/nerdush/hebrew-nlp/bin/python`; set it to the actual worker interpreter
when deployment uses another location. With `require_hebrew_backend: true`, a
Hebrew rule cannot match when the worker or model is unavailable.

Install `requirements-nlp-language-detection.txt` in production to enable
FastText-backed detection for Latin-script languages. Hebrew and Cyrillic retain
deterministic script detection.


## Operational logging

Nerdush emits one content-free record per routing stage:

- `NLP_LANGUAGE`: request ID, detected language, confidence and backend;
- `NLP_MATCHER`: language, rule count, matched rule IDs and selected
  destination;
- `NLP_ROUTE`: selected path/destination, matched rule IDs, RoutePlan size and
  policy keys;
- `HEBSPACY_ANALYSIS`: model name, token/entity counts and latency;
- `HEBSPACY_ANALYSIS_FAILED`: only the error type.

The original request, Hebrew tokens, matched entity text and tool payloads are
never written into these records.

## Authoring a route dataset

Create a YAML file under `sources/routing/nlp/datasets/<language>/`. The author
owns the examples, patterns, priority and policy metadata. A route selects one of
the current execution destinations:

- `conversation` — direct E0 response;
- `tools` — bounded read-only tool-agent;
- `infra_evidence` — target resolution and current Check_MK evidence;
- `explicit_escalation` — mandatory evidence followed by E2/E3/E4 delegation;
- `execution_provenance` — report the previous execution manifest;
- `clarification` — deterministic scope question.

Use `policy` to pass reviewed route parameters. For example:

```yaml
path_id: delegated_e3_analysis
destination: explicit_escalation
priority: 100
policy:
  delegation_level: E3
  requires_live_evidence: true
examples:
  - Проведи E3-анализ node3.
```

## Compile

```bash
python3 scripts/compile_nlp_routing.py \
  --source-dir routing/nlp/datasets \
  --output-file routing/nlp/compiled/routes.v1.yml \
  --rules-version v1
```

The compiler emits exact `LOWER` token patterns for an unannotated example. A
dataset may supply an explicit SpaCy Matcher `pattern` after linguistic review.
Patterns using `LEMMA`, `POS` or `MORPH` require a configured model that
actually provides those annotations.

Every start calls `NlpRouter.initialize()`, which validates the generated YAML
and builds matchers in memory. A missing or empty compiled rule set is valid and
sends requests to `fallback_conversation`; malformed compiled YAML fails startup.

Unmatched text never alters datasets or rules. Its destination remains visible in
content-free route telemetry, so the author can promote real phrases deliberately.
