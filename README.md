# Nerdush AI

## V2 integration and cutover candidate

The `v2-rebuild` branch starts a clean replacement architecture from
`main@2a56669` (V1 0.9.79). The new source root is `src/nerdush`.
Stage 1 established structure and dependency rules. Stage 2 added immutable
canonical contracts, their invariants and schema gates. Stage 3 adds explicit
capability registration, catalog validation and atomic publication. Stage 4 adds
one-pass UD understanding and tool-free adaptive classification. Stage 5 adds
the pure PlanCompiler with scoped authority and complete evidence planning. Stage 6 adds
the domain-independent LangGraph lifecycle, bounded evidence/repair loops and guarded HITL.
Stage 7 adds seven plan-bound execution strategies and the deterministic Action DSL,
with real graph integration and checked raw-evidence/acquisition ports.
Stage 8 implements the Context Broker, authorized paginated tool runtime and durable
SQLite evidence/operation stores behind those ports. Stage 9 connects common answer composition,
candidate budgets, durable model claims and structural/semantic validation to the same graph.
Stage 10 adds durable canonical memory, archives and cache telemetry. Stage 11 adds
versioned knowledge indexes, ACL-first retrieval, ranking and retained RAG provenance.
Stage 12 implements Telegram intake, admission, session controls and durable delivery.
Stage 13 connects real domain/provider adapters and the single application entry point;
its controlled software acceptance passed. Stage 14 now supplies an isolated V2 image,
operator preflight, read-only connection checks and a cutover/rollback runbook.
**Live acceptance, production switching and V1 deletion remain pending.**

Use [the cutover runbook](docs/v2/cutover.md) and `Dockerfile.v2` for the candidate.
The root Dockerfile and V1 service remain the rollback baseline until live acceptance.

- [V2 architecture, ownership and dependency rules](docs/v2/architecture.md)
- [Stage 1 report and next-stage gate](docs/v2/stage-1-report.md)
- [Canonical contracts and boundary guarantees](docs/v2/contracts.md)
- [Stage 2 report and stop gate](docs/v2/stage-2-report.md)
- [Runtime Catalog and extension registration](docs/v2/runtime-catalog.md)
- [Stage 3 report](docs/v2/stage-3-report.md)
- [Understanding Plane](docs/v2/understanding.md)
- [Stage 4 report](docs/v2/stage-4-report.md)
- [PlanCompiler and exact planning behavior](docs/v2/planning.md)
- [Stage 5 report](docs/v2/stage-5-report.md)
- [Turn lifecycle and exact transitions](docs/v2/lifecycle.md)
- [Stage 6 report](docs/v2/stage-6-report.md)
- [Execution engines and Action DSL](docs/v2/engines.md)
- [Stage 7 report](docs/v2/stage-7-report.md)
- [Context Broker, evidence and durable acquisition](docs/v2/acquisition.md)
- [Stage 8 report](docs/v2/stage-8-report.md)
- [Common answer composition and validation](docs/v2/composition.md)
- [Stage 9 report](docs/v2/stage-9-report.md)
- [Durable memory and cache continuity](docs/v2/memory.md)
- [Stage 10 report](docs/v2/stage-10-report.md)
- [Knowledge indexing, retrieval and provenance](docs/v2/knowledge.md)
- [Stage 11 report](docs/v2/stage-11-report.md)
- [Telegram transport](docs/v2/transport.md)
- [Stage 12 report](docs/v2/stage-12-report.md)
- [Integrated V2 application and operators' commands](docs/v2/integration.md)
- [Stage 13 software acceptance](docs/v2/stage-13-report.md)
- [Stage 14 cutover preparation and remaining gate](docs/v2/stage-14-report.md)
- [Machine-readable boundaries](architecture/v2-boundaries.json)

Install the pinned contract and graph dependencies in a development environment, then
run the hermetic V2 checks from the repository root:

```sh
python3 -m pip install -r requirements-v2-graph.txt -r requirements-v2-network.txt
python3 scripts/check_architecture.py
PYTHONPATH=src python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=src python3 scripts/contract_schemas.py --check
python3 -m compileall -q src scripts tests
```

Pydantic, LangGraph and their pinned dependencies are needed; no service credentials,
Stanza models, LLM, Redis or infrastructure calls. CI uses Python 3.13.
Existing V1 code, tests and runtime entry points remain under `sources/` and
are unchanged. Run V1 tests separately from that directory. Never mix the V1
and V2 source roots in one interpreter.

Implementation stops after every stage. Runtime implementation/cutover,
removal of V1, data migration and deployment require their respective
explicit stage permissions; the presence of this branch does not authorize them.
