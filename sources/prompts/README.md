# Nerdush prompt layers

| File | Responsibility | Current use |
|---|---|---|
| `base.yml` | Identity, evidence, languages and general task discipline | Stable executor prefix |
| `interpret.yml` | Understand the objective, relevant dialogue, ambiguity, selection, tone and analysis depth | Inside the main execution call |
| `e0.yml` | Routine evidence interpretation and conversation | Active E0 executor |
| `e1.yml`, `e2.yml` | Advanced and expert execution policies | Configured for future runtime selection |
| `roles/catalog.yml`, `styles.yml` | Independent task approaches and tones | Main-call catalogue and manual `/persona` profiles |
| `topology.yml`, `livestatus.yml` | Query grammar and evidence handling | Registered tool descriptions |
| `answer.yml` | Shared response and presentation contract | Appended once after persona guidance |

## Composition

The configured execution prefix is `base.yml` -> `interpret.yml` -> execution
profile. Runtime persona guidance and selected manual profiles follow; `answer.yml`
is appended once. Runtime identity, language, conversation context and messages
follow the stable instructions.

Understanding is part of the same call that answers or plans tool use. There is no
separate classifier, `RequestUnderstanding` transport schema, routing prompt,
interpretation history, semantic interpretation cache or cache validation job.
The model does not output classification metadata or a reasoning transcript.
It receives all registered, configured tools immediately and chooses tools directly.
There is no preliminary `request_tools` capability call. Tool registration and
source switches remain authoritative; a role or tone never grants permission.

Stanza deterministic actions and retained-result continuations still bypass the
main model when applicable. The active executor uses the configured E0 candidate
list and ordered provider failover. E1/E2 candidate lists and prompts remain
configured; internal analysis depth does not switch the model automatically.

`/persona` keeps its conversation-scoped saved role and style independently. Auto
axes are selected by the main model from the current objective and relevant
context. Manual selections are defaults, and a direct current instruction takes
priority. Quoted or translated role instructions do not change preferences.

## Context, languages and outputs

A self-contained task does not inherit unrelated earlier filters or roles. A
contextual continuation uses the relevant dialogue and actual earlier selection.
Preserve exact references, comparisons, units, requested fields, output language
and uncertainty. History explains references; tools establish current state.
English instructions include examples in English, Russian, Hebrew, Spanish and
Portuguese. Tone and requested reply length are independent of analysis depth.

Plain text is accepted for ordinary answers. Structured infrastructure presentation
selects retained `result_refs` explicitly, preserving the 1.0.64 delivery policy.
Invalid explicit JSON still follows bounded repair; ordinary prose needs no JSON
wrapping call.

Layer rendering is deterministic. Different user messages reuse the same static
prefix for a given model/persona/tool configuration. Provider prompt caching,
request-local tool reuse, resident topology and conversation memory remain; only
the classifier's semantic cache is removed. Existing Redis records are not erased.

Validation exercises the real model/tool loop with scripted models, prompt order,
one-call dialogue, immediate tool visibility, saved persona choices and stable
prefixes across contextual turns. It does not establish live model accuracy,
provider cache hit rates or deployed latency.
