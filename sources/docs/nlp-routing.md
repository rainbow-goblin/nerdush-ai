# Deterministic NLP routing

The router uses **only** compiled SpaCy Matcher rules at runtime. Install\n\`requirements-nlp-language-detection.txt\` in production to enable FastText-backed\ndetection for Latin-script languages; the base profile retains deterministic Hebrew\nand Cyrillic script gates. It does not query
RedisSearch, embeddings, L3, or user message history to choose an execution path.

## Authoring a route dataset

Create a YAML file under `sources/routing/nlp/datasets/<language>/`. The
author owns the examples and the meaning of the route. A route selects one of the
current execution destinations:

- `conversation` — direct E0 response;
- `tools` — bounded read-only tool-agent fallback;
- `infra_evidence` — target resolution and current Check_MK evidence;
- `explicit_escalation` — mandatory evidence, then E2/E3/E4 delegation;
- `clarification` — deterministic scope question.

## Compile

```bash
python3 scripts/compile_nlp_routing.py \
  --source-dir routing/nlp/datasets \
  --output-file routing/nlp/compiled/routes.v1.yml \
  --rules-version v1
```

The compiler emits exact `LOWER` token patterns for an unannotated example. This
is intentional: it is safe and fully reviewable. A dataset may supply an explicit
SpaCy Matcher `pattern` after linguistic review. A future language model may then
provide `LEMMA`, `POS` and `MORPH` annotations; a pattern must not depend on
annotations that its configured pipeline does not produce.

Every start calls `NlpRouter.initialize()`, which validates and compiles the
generated YAML in memory. A missing or empty compiled rule set is valid and sends
requests to `fallback_conversation`; malformed compiled YAML fails startup.

Unmatched text never alters datasets or rules. Its eventual destination remains
visible in the content-free route telemetry, so the author can promote real
phrases into a dataset deliberately.
