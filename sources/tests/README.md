# Test scope

The active bot is wired by `nerdush.bootstrap.build_container` and
`nerdush.agent.service.AgentService`. Its tool registry contains query_topology,
query_monitoring_problems, optional query_livestatus and optional search_web.
The operator tool CLI uses that same registry. Deterministic NLP actions run
through Topology2Actions; model answers use the current presentation contract.

Tests should cover these entry points, their dependencies and maintained
operator/maintenance utilities. A historical filename or an assertion failure
alone does not make a test obsolete. Before removing a suite, check its target
against current consumers and preserve shared fixtures and relevant regressions.

## Cleanup on 2026-10-07

Reviewed the current main at 9359e019edbf0890bd569c4a5efc8eb76d972d40,
including bootstrap, AgentService/E0Nodes, operator scripts, module imports and
cross-test fixture imports. Removed 28 obsolete files and 230 test functions
in total, including obsolete cases in mixed suites. Pytest parameterizations
are not counted individually in that number.

Removed coverage of retired runtime paths:

* The former capability factory, query_infrastructure/inspect_infrastructure
  facades, hidden collector adapters and their old host locator.
* The separate understanding/target-resolution/context-planning pipeline,
  CollectorRegistry orchestration, context packing and semantic evidence views.
* The old evidence resolver, answer-rewriting validator and switch correlation
  layer, which are no longer called by the active bot or operator entry points.
* The first-generation aggregate graph, hardware documents and Ansible inventory
  pipeline, including release-specific 0.9.89/0.9.90 integration fixtures.
* Legacy ActionExecutor execution/rendering tests and a removed LangGraph routing
  test. Action catalogue compilation, enum validation, multilingual checks and
  Stanza slot extraction remain in test_action_dsl.py.
* The former injected conversation-segment tool schema scenario in
  test_context_budget.py. Current context-budget and middleware tests remain.

The two valid 0.9.91 startup regressions were renamed to test_nlp_startup.py,
without changing their behavior. test_tool_cli.py now exercises the actual
topology tool registry and its request/pagination contract instead of constructing
a retired query_infrastructure factory.

Retained current topology2/LQL and Live coverage, the LangGraph model loop,
source policy, model execution levels, NLP/compiler caches, Redis/session
storage, context limits, evidence retention, Telegram formatting/progress,
operator tools and low-level SSH/NETCONF/SNMP/network utilities. Runtime modules,
configuration, dependency files, deployment and application version are unchanged.

Validation: 121 targeted tests passed; changed-test lint, syntax and whitespace
checks passed. Remaining cross-test imports reference existing fixture modules.
No full test run, model calls, production socket or deployment was performed.

```sh
python -m pytest tests/test_action_dsl.py tests/test_context_budget.py \
  tests/test_tool_cli.py tests/test_nlp_startup.py tests/test_topology2_actions.py \
  tests/test_agent_service.py tests/test_agent_tool_visibility.py \
  tests/test_lql_extended.py tests/test_lql_results.py -q
```

Run this from the sources directory. For future changes, select the suites
covering the changed behavior and any shared fixtures they depend on.
