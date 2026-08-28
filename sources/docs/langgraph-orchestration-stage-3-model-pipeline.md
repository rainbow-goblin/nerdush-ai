# LangGraph orchestration Stage 3: model-call pipeline

**Release:** `0.7.50`  
**Orchestration profile:** `model_call_pipeline_v1`

## Scope

Stage 3 moves ordered provider fallback from the outer response node into the
model-call boundary of one LangChain agent loop. The outer LangGraph remains
linear and routing, evidence collection, delegation policy, prompts, and tools
remain unchanged.

For every model call the runtime now:

1. receives the full accumulated agent state, including completed tool results;
2. rebuilds the provider-specific static system prefix;
3. applies the selected model profile's context and output budgets;
4. invokes the primary candidate;
5. invokes the next candidate only for a retryable provider/output failure;
6. returns to the same agent loop without replaying completed tools.

Context-budget, type, assertion, and value errors fail closed instead of being
masked by a provider switch. Hidden reasoning and an empty final answer are
bounded output failures and may use the next candidate for that same model call.

## Configuration contract

Every configured chat profile has explicit `context_length` and
`max_output_tokens`. `agent.max_model_calls` independently bounds model-loop
iterations; `agent.max_tool_iterations` remains the graph recursion guard.

The request output limit is the smaller of the route/request limit and the
selected model profile limit. Provider-specific settings such as Fireworks
session affinity are rebuilt for each candidate rather than copied from the
primary provider.

## Observability

`ORCHESTRATION_BASELINE` schema 4 distinguishes:

- `models.attempt_count`: all provider candidate attempts;
- `models.model_call_count`: logical model calls in the agent loop;
- `models.fallback_count`: attempts whose `candidate_index` is greater than zero;
- `model_call_index`: groups primary and fallback attempts for one logical call.

This prevents ordinary multi-step tool loops from being misreported as provider
fallback.

## Regression fixed from Stage 2 smoke testing

Explicit directives with a dash are recognized: `E2-анализ`, `E3-analysis`,
and variants with en/em dashes. Identifier-like text such as `host-e3-cache`
remains excluded.

## Acceptance criteria

- a provider failure after a completed tool result exposes that same ToolMessage
  to the fallback candidate;
- completed tools are not invoked again solely because the model changed;
- each candidate uses its own static prefix and configured budget;
- a context-budget violation does not trigger blind fallback;
- model calls and fallback attempts are separately observable;
- Stage 0 golden scenarios and the full test suite remain green.
