# Deterministic multilingual Action DSL routing

NLP datasets describe how users express an action. The language-neutral files
in `sources/YAML/routing/nlp/actions/` describe exactly how that action is executed. Runtime routing
never invents tool names or arguments for a matched deterministic action.

Every action must have the same filename in all configured language folders:

```text
YAML/routing/nlp/actions/host_status.yml
YAML/routing/nlp/datasets/en/host_status.yml
YAML/routing/nlp/datasets/ru/host_status.yml
YAML/routing/nlp/datasets/he/host_status.yml
YAML/routing/nlp/datasets/pt/host_status.yml
YAML/routing/nlp/datasets/es/host_status.yml
```

A dataset contains phrases and typed placeholders declared by the action:

```yaml
schema: nerdush-intent-dataset/v2
action_id: host_status
language: ru
phrases:
  - Покажи состояние {host}
  - Проверь текущее состояние {host}
```

The compiler protects placeholders, runs the full configured morphological
Stanza model, emits reviewable UD grammar frames, retains complete
`LEMMA/POS/MORPH/DEP` analysis and records the slot position. Identifiers remain literal. It rejects missing translations,
unknown placeholders, invalid tool arguments, forward step references and
cross-action pattern collisions.

Compile on demand from the `sources` directory:

```bash
python3 scripts/compile_nlp_routing.py --config config.yml
```

Set `agent.nlp_routing.compile_on_startup: true` to compile before runtime
initialization. With `fail_on_compile_error: true`, an invalid user-owned rule
base prevents startup instead of silently activating stale routing.

The generated files are:

```text
YAML/routing/nlp/compiled/actions.v5.yml
/opt/nerdush/nlp/compiled/compilation-report.v5.json
/opt/nerdush/nlp/compiled/compilation-manifest.v5.json
```

Supported action steps are `tool`, `resolver`, `transform`, `renderer`, `llm`,
`branch`, `parallel`, bounded `foreach`, `clarify` and `fail`. References are
restricted to `$slots`, `$context`, `$steps` and bounded `$vars`; arbitrary
Python, shell, SQL and Jinja expressions are not accepted.

