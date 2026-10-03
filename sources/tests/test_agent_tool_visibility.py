"""build_agent_tools deliberately hides most collectors from the model: only
a handful of broad, aggregating tools are ever offered to it, while dozens of
narrow, per-platform collectors stay internal-only, reachable by name but
never by model choice. That split lives entirely in one place --
INTERNAL_RUNTIME_TOOL_NAMES, a frozenset of strings kept by hand, separate
from the tool definitions themselves. The final tool list handed to
AgentService is also not built by build_agent_tools alone: bootstrap.py
extends it with a second, smaller factory (segment_tools.py's
build_conversation_segment_tools) -- a fact this test discovered the hard
way, by counting the real, wired-up tool list instead of trusting a static
read of one file.

This is exactly the kind of hand-maintained list that has drifted from the
code it describes elsewhere in this project (see the lemma tables that
replaced two independent keyword lists, or the release-note test that
compared __version__ against a stale literal). Before any refactor moves
these tool definitions to new modules, this test pins the current, correct
split as a checkable contract: if a rename, a move, or a copy-paste mistake
changes which tools the model can see, this fails immediately instead of
silently widening or narrowing the model's tool surface.
"""

from __future__ import annotations

import os
from pathlib import Path

from nerdush.agent.tools import INTERNAL_RUNTIME_TOOL_NAMES
from nerdush.bootstrap import build_container
from nerdush.config import load_settings

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yml"

# The only tools the model is ever allowed to choose directly. Everything
# else reachable by _tools_by_name is internal: called by name from inside
# one of these, or by the deterministic Action DSL executor, never offered
# to the model's own tool-choice schema.
MODEL_VISIBLE_TOOL_NAMES = frozenset(
    {
        "consult_model",
        "explore_topology",
        "inspect_infrastructure",
        "query_infrastructure",
        "query_topology2",
        "read_evidence_parts",
        "run_network_diagnostics",
        "search_operational_knowledge",
        "search_web",
        # From segment_tools.py, not build_agent_tools -- concatenated onto
        # the same list in bootstrap.py before AgentService ever sees it.
        "get_conversation_segment",
        "search_conversation_segments",
    }
)


# Set up the test scenario for agent.
def _agent():
    os.environ.setdefault("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    settings = load_settings(str(CONFIG_PATH))
    return build_container(settings).agent


# Regression case: internal tool names are all real tools.
def test_internal_tool_names_are_all_real_tools() -> None:
    agent = _agent()
    all_tool_names = set(agent._tools_by_name)
    missing = INTERNAL_RUNTIME_TOOL_NAMES - all_tool_names
    assert not missing, (
        f"INTERNAL_RUNTIME_TOOL_NAMES lists tools that no longer exist: "
        f"{sorted(missing)}"
    )


# Regression case: model visible tools are exactly this set.
def test_model_visible_tools_are_exactly_this_set() -> None:
    agent = _agent()
    visible = {tool.name for tool in agent.tools}
    assert visible == MODEL_VISIBLE_TOOL_NAMES, (
        "The model-visible tool set changed. If this is intentional, update "
        "MODEL_VISIBLE_TOOL_NAMES here deliberately; if it is not, something "
        "moved a tool across the INTERNAL_RUNTIME_TOOL_NAMES boundary by "
        f"accident. Now visible: {sorted(visible)}"
    )


# Regression case: every real tool is accounted for as visible or internal.
def test_every_real_tool_is_accounted_for_as_visible_or_internal() -> None:
    # Catches the opposite drift: a brand new tool added to neither set, so
    # it silently becomes model-visible (or silently becomes uncallable)
    # without anyone deciding that on purpose.
    agent = _agent()
    all_tool_names = set(agent._tools_by_name)
    accounted_for = MODEL_VISIBLE_TOOL_NAMES | INTERNAL_RUNTIME_TOOL_NAMES
    unaccounted = all_tool_names - accounted_for
    assert not unaccounted, (
        f"Tools exist that are neither model-visible nor internal: "
        f"{sorted(unaccounted)} -- decide which list they belong in"
    )


# Regression case: tool count includes standard snmp collectors.
def test_tool_count_includes_standard_snmp_collectors() -> None:
    # A blunt tripwire: the total count changing at all, in either direction,
    # is worth a human look during the refactor even if the two tests above
    # already passed (e.g. one tool renamed to another tool's old name).
    agent = _agent()
    assert len(agent._tools_by_name) == 54
