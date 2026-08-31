# Controlled NLP routing datasets

Create one YAML dataset for each route and language, for example `ru/inspect_current_state.yml`.

```yaml
path_id: infra_evidence
destination: infra_evidence
priority: 80
evidence_profile: live_monitoring
tool_group: monitoring_read_only
delegation_policy: evidence_required
examples:
  - Покажи текущее состояние node3 через Check_MK.
  - text: Проверь node2 по актуальным данным.
    pattern:
      - {LOWER: "проверь"}
      - {LOWER: "node2"}
```

The compiler emits exact `LOWER` token patterns by default. A manually supplied
`pattern` is an explicit reviewed SpaCy Matcher pattern and may use linguistic
attributes only when the configured language model provides them.
