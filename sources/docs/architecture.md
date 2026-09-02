# Architecture and context model

## Request paths

Nerdush has two deliberately separate paths:

1. **Deterministic action path.** Language detection and linguistic matching select a
   reviewed Action DSL definition. The definition calls only allow-listed tools,
   resolvers, transforms, and renderers with explicit arguments.
2. **Ordinary conversation path.** A request that does not match a deterministic
   action proceeds through the normal LangGraph conversation and tool-agent flow.

The phrase catalogue, embeddings, Redis search, conversation history, and an LLM do
not decide what a deterministic action does. The owner defines both the phrases and
the sequence of permitted steps.

```mermaid
flowchart TD
  A[Telegram request] --> B[Load context]
  B --> C[Detect language and analyse]
  C --> D{Deterministic match?}
  D -- yes --> E[Execute Action DSL]
  E --> F[Validate and persist result]
  D -- no --> G[Conversation / tool-agent path]
  G --> F
```

## Action safety boundary

An Action DSL file is declarative YAML, not executable code. It cannot contain shell
commands, Python, SQL, Jinja, or arbitrary expressions. The compiler and startup
checks reject:

- tools absent from the allow-list or runtime registry;
- unknown or missing tool arguments;
- invalid slot and step references;
- unsupported renderer, resolver, transform, or control-flow type;
- unbounded `foreach` loops and excessive execution limits;
- an LLM step without an explicit `result.allow_llm: true` declaration.

This makes a deterministic action auditable: read its ordered `steps` array to see
the exact execution sequence. A later step can refer only to an earlier step through
a narrow reference, for example `$steps.resolve_host.canonical_name`.

## Three-tier context management

The context design separates information by freshness and responsibility:

| Tier | Purpose | Typical content | Handling |
|---|---|---|---|
| L1: system contract | Stable execution rules | policies, allowed tools, output rules | Reviewed configuration; always applicable |
| L2: conversation memory | User/session continuity | current task, accepted assumptions, prior turns | Summarized and bounded to preserve context budget |
| L3: fresh evidence | Verifiable current facts | Livestatus responses, tool output, inventory records | Retrieved on demand; cited/validated before an answer |

L2 is never a substitute for L3. A statement about the current monitoring state must
come from a fresh tool result, not from an earlier chat turn. Deterministic actions
can require fresh data explicitly and render the verified tool output without an LLM.

## Language processing contract

English, Russian, Spanish, and Portuguese use full trained SpaCy pipelines. Hebrew
uses CPU Stanza in the same application Python environment—there is no separate
virtual environment and no Hebrew subprocess worker. All backends produce a canonical
token record with text, lemma, POS, morphology, dependency information, and offsets
for compilation audit. Routing itself uses bounded matcher rules rather than a
generative model.

The application is intended for a CPU-only server. Hebrew Stanza models are installed
when the image is built; normal starts do not download models or use a GPU.

## Observability and data minimization

Control-plane logs record identifiers, selected action/rule IDs, tool names,
argument-key names, outcome, error type, and duration. They must not log user text,
slot values, tool arguments, evidence payloads, or secret values. This provides a
route audit trail without turning operational logs into an evidence store.
