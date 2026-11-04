# Shared prompt coherence review

Status: implemented in PR #152, merged into `main` as
`dce81788f1e8610499d42b044c87513fce84c778` on 2026-11-04, on the 1.1.63
baseline (`8345ab0`). The earlier review was prepared against 1.1.62 (`72c79f3`).
The tested PR head passed compilation, Ruff and 2,860 tests (5 skipped).
These are protocol/regression checks; improved model reasoning and actual
provider cache-hit percentages were not measured by that CI run.


## Objective

Reduce simultaneous instruction competition and make precedence explicit. This
is a coherence change, not a token-budget project. All subjects remain in the
stable configured prompt; no classifier, domain router, new tool, dynamic prompt
selection or additional model call is introduced.

## Responsibilities in the assembled input

| Layer | Responsibility |
| --- | --- |
| `base.yml` | Identity, authority, evidence trust, communication and history navigation. Subject examples never expand the current task. |
| `interpret.yml` | Meaning, scope, output entities versus operands, blocking ambiguity, populations and requested computations. |
| `e0.yml` | Acquisition, suitability of retained evidence, preview limits and checking support before finishing. |
| `e0_contract.yml` tool description | Executable Cypher/discovery/source/retained-result conventions and query shapes. |
| `answer.yml` common sections | Terminal answer, evidence bindings, layout precedence, grouping, formatting and notices. |
| `answer.yml` subject sections | Existing CPU/GPU, network/LLDP/LACP, DNS and storage distinctions, applicable only to that subject. |

The interpretation remains with the model in the same E0 call. The code's
structural checks do not become semantic approval or completeness checks.

## Explicit precedence

Blocking identity or host/domain ambiguity requires clarification and waiting;
the general preference to avoid unnecessary questions cannot authorize a guess.
Infrastructure computation/fact rules no longer read as instructions to query
infrastructure for ordinary numerical conversation. History guidance distinguishes
resident static inventory from fresh current-status observations, rather than
requiring fresh collection for every infrastructure fact.

For displayed infrastructure fields:

1. Canonical hidden field policies remain binding, including requested exceptions.
2. Within allowed fields, explicit requested fields and fixed-column requirements
   override profile defaults.
3. The selected YAML profile supplies normal placement and formatting.
4. Default grouping and delivery apply where the request does not override them.

An explicitly requested exact entity reference retains its existing source-bound
display path; it does not expose other hidden fields. Scope words such as "all
hosts" select data, whereas an explicit request for every page changes delivery.

## Preservation review

| Earlier instruction cluster | Location after consolidation |
| --- | --- |
| E0 ownership of meaning; mentioned source is not necessarily an output row | `interpret.yml`: meaning and scope |
| Host name versus activity ambiguity; keep clarification pending | `interpret.yml`: identity and blocking ambiguity |
| Complete selections, numerical claims, cardinality and zero/absence evidence | `interpret.yml` computations; `e0.yml` evidence assessment |
| Reassess field meaning, scope and generation after a correction | `e0.yml`: acquisition and reuse |
| Compute common/exclusive categories, not merely juxtapose tables | `interpret.yml`: requested computations |
| Named/custom profiles, exact bindings, owner keys and grain | `answer.yml`: layout precedence and computed views |
| Hidden fields versus explicit requests versus context defaults | `answer.yml`: ordered layout precedence |
| Exact IDs are retained opaque values, not browser links | `answer.yml`: final message and evidence selection |
| Fact paths, table references, grouping counts and input lineage | `answer.yml`: evidence selection and computed views |
| Owner headings, short columns, nonrepeating Details, tooltips and paging | `answer.yml`: rows and values sections |
| Raw numeric units versus already formatted legacy text | `answer.yml`: values and Details |
| Logical CPU count, physical GPU identity and framebuffer capacity | CPU/GPU subject section |
| Physical/emulated adapters, address ownership, IPv4, MTU and speeds | Network subject section |
| Switch chassis and RoutingEngine, not server-only assumptions | Network subject section |
| LLDP host/port resolution, paired endpoints, descriptions and count units | Network subject section |
| Connected routes versus unknown next hops | Network subject section; retained query recipe |
| LACP aggregate/member grain and paired protocol observations | Network subject section; retained query recipe |
| DNS provider views, NXDOMAIN, IP versus resolver counts | DNS subject section; retained query recipe |
| Disk bus/type/layer versus mounted filesystem evidence | Storage subject section |

The duplicate presentation/delivery paragraphs were removed from the long query
description. Their policies live in the always-present answer standard. Query
recipes, all query guides, runtime repair/progress messages, argument declarations,
the generated graph catalogue and the answer wire schema are unchanged.

## Integration with 1.1.63

The organization memberships, private-chat organization selection, requester
profiles and graph-export fixes from 1.1.63 are retained. Its `user_context`
runtime message remains unchanged in `e0_contract.yml`; the updated E0 builder
still places requester/organization context in the dynamic request context.
No requester profile is added to the stable shared prefix, and the application
version remains 1.1.63. The published release/tag is not rewritten by this draft.

## Cache compatibility

The prompt assembler, include order, persona selection, per-provider static
system-message construction, explicit OpenAI cache marker, reference-base
repository and response-continuation implementation are unchanged. No request
text, timestamp, selected subject or changing lookup result is inserted into the
static prefix. The same selected persona/model/source configuration still yields
the same prefix across unrelated questions.

Changing prompt text invalidates the previous exact prefix once. The modified
query description also changes the catalogue hash once, so its reference base
must be recreated normally. Subsequent identical configurations remain reusable.
This does not guarantee a provider-side cache-hit percentage or retention time.

The SDK regression uses the shipped YAML composition and the production static
system-message builder. It checks the explicit cache marker, identical serialized
system items and tools across three subjects, one shared reference-base creation,
and isolation between question branches. Provider replies are mocked: this tests
protocol invariants, not model reasoning or actual cache hits.

## Size and validation limits

With automatic persona axes, the rendered common system text changes from
25,748 to 24,404 characters (about 5.2% smaller). The long query description
changes from 10,019 to 8,903 characters (about 11.1% smaller). These counts exclude
the generated catalogue, overview, history, tool schemas and provider wire
serialization. Size reduction is secondary to the responsibility and precedence
changes.

YAML parsing, deterministic rendering, structural schema and continuation tests
can establish compatibility. They cannot establish improved answer quality.
Live semantic comparison remains a separate authorized step after deployment;
do not describe these offline checks as live acceptance.
