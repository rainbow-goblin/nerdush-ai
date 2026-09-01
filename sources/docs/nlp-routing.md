# Deterministic NLP routing

The runtime path is strictly:

```text
load_context → detect_language → compiled SpaCy Matcher → route destination
```

There are no phrase-specific hard policy gates before the matcher. The controlled
dataset is therefore the sole authority for selecting provenance, live evidence,
delegation and clarification routes. RedisSearch, embeddings, L3 and user-message
history are not queried to choose a route.

Install `requirements-nlp-language-detection.txt` in production to enable
FastText-backed detection for Latin-script languages. The base profile retains
deterministic Hebrew and Cyrillic script gates.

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
