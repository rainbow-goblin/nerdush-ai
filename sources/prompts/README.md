# Nerdush prompt layers

| File | Responsibility | Current use |
|---|---|---|
| `base.yml` | Identity, evidence discipline, languages, tone and task adaptation | Configured execution/routing prefixes |
| `understand.yml` | Intent, context, tone and recommended conversation level | Existing classifier when enabled |
| `e0.yml` | E0 usual: direct facts, routine interpretation and conversation | Active executor |
| `e1.yml` | E1 advanced: comparisons, correlation and tradeoffs | Bound to E1 policy; level routing disabled |
| `e2.yml` | E2 expert: causal investigation and expert decisions | Bound to E2 policy; level routing disabled |
| `topology.yml` | Direct topology LQL, uncertainty and retained results | Generated query tool description |
| `answer.yml` | Shared deterministic presentation/output contract | Included by each execution profile |

`default.yml` has been replaced by `base.yml`. Its identity, critical judgment,
creative/translation behaviour and tone adaptation survive; obsolete collector,
host-card, consultation and file-delivery instructions do not.

## Composition and runtime scope

`config.yml: llm.defaults.system_prompt_files` lists the active prefix in order:
`base.yml`, then the selected execution profile. A profile's YAML `includes` are
appended to its rendered body; all three profiles include `answer.yml` once.
`routing_prompt_files` separately composes `base.yml` and `understand.yml`.
The classifier also receives its typed `RequestUnderstanding` contract, not an
infrastructure field catalogue or the final-answer contract.

`topology.yml` supplies the direct-object query grammar. Python composes its guide
with static types from `topology_spec/schema.yml`. Detailed semantic field
information remains available through GET schema. `livestatus.yml` describes the
independent native LQL socket interface. `answer.yml` allows natural text for
ordinary/web answers and optional structured declarations for infrastructure
presentation. The runtime can enable a task domain through `request_tools` without
re-running the classifier or asking the user.

`llm.defaults.execution_levels` assigns the main executor candidates and prompt
files for E0/E1/E2. The E0 list/prompt also supply the ordinary defaults through
YAML anchors. `level_routing_enabled: false` keeps E0 selected even when an old
interpretation recommends a higher level. `classifier_enabled: false` remains
unchanged. Once explicitly enabled, the classifier supplies the level and the
executor selects its corresponding policy; a level does not grant additional
tools. The old E2/E3/E4 delegation mechanism has been removed.

## Languages and stable prefixes

Instructions are in English to avoid maintaining five divergent policies.
Examples cover English, Russian, Hebrew, Spanish and Portuguese. Explicit reply
language takes priority over input language. Tone is independent of depth:
a frustrated request for a complete list remains E0.
The detected-language context follows the same priority and its wording is
declared in `config.yml: agent.response_language.context_template`.
Semantic intent-cache hits do not transfer an earlier utterance's tone, requested
language or style; the executor reads those from the current request.

Layer order and rendering are deterministic. Static text contains no current
timestamp, mood, route result, Live data or request ID. Dynamic context and user
messages follow it. Each selected model/profile/tool set has its own reusable
prefix; changing a model/tool is not a promise of cross-model cache reuse.
Provider cache hits must be measured from usage. No live provider calls were
used to evaluate response quality in this release.

## Comparison with public guidance and examples

- [OpenAI GPT-5 prompting guide](https://developers.openai.com/cookbook/examples/gpt-5/gpt-5_prompting_guide): scoped instructions and removal of contradictory rules. Routing and answering have different contracts instead of classification overriding an answer contract. Higher reasoning does not imply a longer reply.
- [Anthropic context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents): distinct sections, sufficient concise context, clear tools and representative examples. Nerdush separates identity, intent, profile, topology queries and output; examples show semantic distinctions rather than host-specific cases.
- [LangChain SQL-agent example](https://docs.langchain.com/oss/python/langchain/sql-agent): historical comparison only; the active runtime now queries topology objects directly and has no SQL agent.
- [LangChain router](https://docs.langchain.com/oss/python/langchain/multi-agent/router): structured interpretation selects a specialist. Nerdush describes intent/level; configured runtime policy must select available models and tools.
- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) and [Fireworks prompt caching](https://docs.fireworks.ai/guides/prompt-caching): stable instructions/tool definitions precede changing request content. YAML file boundaries alone do not determine provider caching.

Validation covers layer isolation, include-cycle detection, multilingual JSON
examples, typed routing fields, stable prefixes across different messages and
the actual LangGraph model/tool/answer loop. It does not establish live routing
accuracy or cache-hit rates; those require measured deployment traffic.
