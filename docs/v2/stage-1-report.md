# Nerdush AI V2 — Stage 1 report

Date: 18 September 2026 (UTC).

Scope: source tree, component ownership and automated dependency gates.
Baseline: `main@2a56669c17af5a564d0c2936225c3f5112d9affc` (V1 0.9.79).
Delivery branch: `v2-rebuild`; no merge or runtime cutover in this stage.

## Outcome

The V2 architectural skeleton is established under `src/nerdush` with 18
explicitly owned components plus an inert root package. The shared `contracts`
package is reserved for Stage 2; this stage does not implement canonical
schemas or application behavior.

The authoritative dependency graph is in
[`architecture/v2-boundaries.json`](../../architecture/v2-boundaries.json).
[`architecture.md`](architecture.md) explains ownership, forbidden authority
overlap, memory/cache responsibilities, RAG placement and extension conventions.

The new tree is intentionally isolated from frozen V1 under `sources/`.
Both use the final `nerdush` namespace, but must not share an interpreter's
import path. The future entry-point switch remains a separate authorized step.

## Changes

| Area | Delivered |
|---|---|
| Source tree | `src/nerdush/{app,turn,contracts,nlp,planning,engines,actions,context,evidence,memory,prompting,knowledge,capabilities,tools,models,transport,observability,compatibility}`. Packages are inert ownership declarations. |
| Ownership | One purpose and an explicit direct-import allowlist per component; no implicit transitive permissions. |
| Dependency checks | AST-only checker, manifest validation, real module lookup, package completeness, cycle witnesses and nonzero failure exit. |
| Isolation | Reject legacy imports, unregistered owners, unapproved third-party imports, wildcard imports, common dynamic loaders and source-path manipulation. |
| Tests | 40 standard-library unittest cases, including intentionally invalid synthetic trees, current-tree checks, documentation consistency and isolated imports. |
| CI | Dedicated Python 3.13 architecture workflow; no application dependencies or external service setup. |
| Test discovery | Root `pyproject.toml` selects V2 only; V1's `sources/pytest.ini` is unchanged. |
| Documentation | Root README, normative architecture and this stage report. |

## Verification performed before commit

Local interpreter: Python 3.12.14.

| Check | Result |
|---|---|
| `python3 scripts/check_architecture.py` | PASS: 19 V2 Python modules, no declared or actual dependency cycles. |
| `python3 -m unittest discover -s tests -p 'test_*.py' -v` | PASS: 40 tests; no skipped cases. |
| `python3 -m compileall -q src scripts tests` | PASS. |
| Import isolation smoke test | V2 resolves from `src`; all component packages import without loading Redis, Telegram, Stanza, torch, LangChain or LangGraph. |
| Negative controls | Forbidden absolute/relative/aliased/local/TYPE_CHECKING imports, declared/actual/self cycles, missing owner/module/root, unsupported schema, symlink, dynamic-loader and external-dependency cases rejected. |

GitHub Actions independently repeats the architecture gates using Python 3.13.
Its per-commit result is available in the repository's `V2 architecture`
workflow; this pre-commit report does not predeclare that result.

No new full V1 pytest run was performed. The Stage 0 baseline result
(`800 passed, 5 skipped, 3 warnings`) is historical CI evidence for the
unchanged baseline commit, not a test result for V2 behavior. The five-language
compiled-catalog acceptance gap is not addressed by this structural stage.

## Explicitly unchanged / not claimed

- No V1 source, test, configuration, dependency, entry-point or Dockerfile changes.
- No fixes to V1 routing, evidence coverage, model permissions or memory semantics.
- No executable V2 lifecycle, PlanCompiler, RAG or storage implementation yet.
- No model calls, infrastructure queries, Stanza compilation or model download.
- No credentials, Redis, runtime data, container, deploy or restart changes.
- No release, version bump, merge, pull request or permission to start Stage 2.

The checker proves static boundaries for supported Python import patterns.
It is not a security sandbox, a proof of planner purity or evidence correctness,
nor a substitute for later schema, integration and behavioral regression tests.

## Next gate — stop here

Stage 1 is ready for review. **Do not proceed automatically.**

After explicit permission, Stage 2 implements versioned immutable canonical
contracts and schema/invariant tests. Its acceptance includes representing
existing V1 behaviors without route-specific exception fields and without
provider/graph types in the control plane. Functional routing, adapters and
runtime replacement follow their separately authorized stages.
