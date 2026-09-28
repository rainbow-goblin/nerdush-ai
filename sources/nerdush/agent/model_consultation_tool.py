"""The consult_model tool -- one of the eight tools the model can actually
choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

Seventh of the eight model-visible tools moved out of build_agent_tools.
Unlike every other visible tool, this one is registered conditionally on
`enable_model_consultation and delegation.enabled` rather than an
`is not None` service check, and uses `@tool(return_direct=True)` rather
than a plain `@tool`. The caller (build_agent_tools) must still append this
factory's output to `result` before building the `internal_tools` dict, to
preserve the original ordering: consult_model itself becomes callable by
name through invoke_internal_tool, exactly like every internal collector.

Verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool

from nerdush.config import DelegationSettings, ToolLoggingSettings, ToolResultEncoding
from nerdush.models import ModelRegistry
from nerdush.observability import current_request_id
from nerdush.tool_runtime import (
    current_origin,
    current_tool_state,
    delegation_is_mandatory,
    model_readable,
)

from .delegation import (
    delegation_baseline_arguments,
    delegation_requires_live_evidence,
    explicit_delegation_level,
    extract_host_candidate,
)
from .output_sanitization import sanitize_model_output
from .tool_execution import (
    _content_text,
    _deterministic_evidence_bundle,
    _json,
    execute_tool,
)

logger = logging.getLogger(__name__)


# Register model consultation tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_model_consultation_tools(
    models: ModelRegistry,
    *,
    enable_model_consultation: bool,
    delegation: DelegationSettings | None,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    delegation = delegation or DelegationSettings()
    if not (enable_model_consultation and delegation.enabled):
        return []

    @tool(return_direct=True)
    async def consult_model(
        level: str,
        task: str,
        evidence: str = "",
        evidence_ids: str = "",
        action_evidence: dict[str, Any] | list[Any] | None = None,
    ) -> str:
        """Delegate the final user-facing analysis to one allowed stronger model.

        Use only after collecting the relevant live evidence. The delegated
        model receives a bounded evidence bundle and its answer is returned
        directly to the user; do not ask it to execute tools or treat its
        reasoning as infrastructure evidence. Use E2 for difficult analysis,
        E3 for complex RCA or conflicting evidence, and E4 only for an
        exceptional unresolved case.
        """
        normalized_level = str(level).strip().upper()
        origin = current_origin()
        if action_evidence is not None and origin != "action-dsl":
            return _json(
                {
                    "delegated_final": False,
                    "error": "action_evidence_not_permitted",
                }
            )
        if action_evidence is not None and not isinstance(
            action_evidence, (dict, list)
        ):
            return _json(
                {
                    "delegated_final": False,
                    "error": "invalid_action_evidence",
                }
            )
        arguments = {
            "level": normalized_level,
            "task": task,
            "evidence": evidence,
            "evidence_ids": evidence_ids,
            "action_evidence": action_evidence,
        }

        # Produce operation for the agent's evidence workflow.
        # The tool translates validated arguments into read-only collector calls and
        # returns a structured evidence result.
        async def operation() -> object:
            if (
                not normalized_level.startswith("E")
                or not normalized_level[1:].isdigit()
            ):
                return {
                    "delegated_final": False,
                    "error": "invalid_delegation_level",
                    "level": normalized_level,
                }
            level_number = int(normalized_level[1:])
            if level_number > delegation.max_level:
                return {
                    "delegated_final": False,
                    "error": "delegation_level_not_allowed",
                    "max_level": delegation.max_level,
                }
            level_settings = delegation.levels.get(normalized_level)
            if level_settings is None:
                return {
                    "delegated_final": False,
                    "error": "delegation_level_not_configured",
                }

            state = current_tool_state()
            previous_calls = 0
            if state is not None:
                previous_calls = sum(
                    call.name == "consult_model" for call in state.calls
                )
            explicit_level = (
                explicit_delegation_level(state.user_text)
                if state is not None
                else None
            )
            evidence_call_count = sum(
                entry.name != "consult_model" and model_readable(entry)
                for entry in (state.entries.values() if state is not None else [])
            )
            if action_evidence is not None:
                evidence_call_count += 1
            original_request = state.user_text if state is not None else ""
            if delegation_requires_live_evidence(original_request):
                baseline_host = extract_host_candidate(original_request)
                if not baseline_host:
                    return {
                        "delegated_final": False,
                        "error": "insufficient_evidence_for_delegation",
                        "reason": "host_not_identified",
                        "level": normalized_level,
                    }
                baseline = delegation_baseline_arguments(baseline_host)

                # Check whether the value has current host evidence.
                def has_current_host_evidence(
                    name: str,
                    required_arguments: dict,
                ) -> bool:
                    required_host = str(required_arguments.get("host", "")).strip()
                    state = current_tool_state()
                    entries = state.entries.values() if state is not None else ()
                    visible_refs = {
                        source_ref
                        for view in entries if model_readable(view)
                        for source_ref in view.source_refs
                    }
                    return any(
                        entry.name == name
                        and (model_readable(entry) or entry.evidence_ref in visible_refs)
                        and (
                            not required_host
                            or str(entry.arguments.get("host", "")).strip()
                            == required_host
                        )
                        for entry in entries
                    )

                missing_baseline = [
                    name
                    for name, required_arguments in baseline.items()
                    if not has_current_host_evidence(name, required_arguments)
                ]
                if missing_baseline:
                    return {
                        "delegated_final": False,
                        "error": "insufficient_evidence_for_delegation",
                        "reason": "baseline_incomplete",
                        "level": normalized_level,
                        "host": baseline_host,
                        "missing_tools": missing_baseline,
                    }
            if (
                not delegation_is_mandatory()
                and explicit_level != normalized_level
                and evidence_call_count < level_settings.min_evidence_calls
            ):
                return {
                    "delegated_final": False,
                    "error": "insufficient_evidence_for_delegation_level",
                    "level": normalized_level,
                    "required_evidence_calls": level_settings.min_evidence_calls,
                    "actual_evidence_calls": evidence_call_count,
                }
            if (
                previous_calls >= delegation.max_calls_per_request
                and not delegation_is_mandatory()
            ):
                return {
                    "delegated_final": False,
                    "error": "delegation_call_limit_reached",
                    "level": normalized_level,
                }

            available = getattr(models, "available_chat_profiles", None)
            if callable(available):
                candidates = list(available(list(level_settings.models)))
            else:
                # Compatibility for small injected test registries and older
                # integrations. Production ModelRegistry uses the level's
                # model list directly, so there is no contradictory second
                # whitelist to keep synchronized.
                allowed = set(models.consultation_profiles())
                candidates = [
                    name for name in level_settings.models if name in allowed
                ]
            if not candidates:
                return {
                    "delegated_final": False,
                    "error": "no_available_delegation_model",
                    "level": normalized_level,
                }

            bounded_task = str(task)[: level_settings.max_task_chars]
            original_user_text = (
                state.user_text[: level_settings.max_task_chars]
                if state is not None
                else ""
            )
            if action_evidence is not None:
                serialized_action_evidence = json.dumps(
                    action_evidence,
                    ensure_ascii=False,
                    default=str,
                )
                evidence_bundle = serialized_action_evidence[
                    : level_settings.max_evidence_chars
                ]
                resolved_ids = ["action-dsl"]
                unknown_ids: list[str] = []
            else:
                evidence_bundle, resolved_ids, unknown_ids = (
                    _deterministic_evidence_bundle(
                        evidence_ids,
                        max_chars=level_settings.max_evidence_chars,
                    )
                )
            if unknown_ids:
                return {
                    "delegated_final": False,
                    "error": "unknown_evidence_ids",
                    "level": normalized_level,
                    "unknown_evidence_ids": unknown_ids,
                }

            system_message = SystemMessage(
                content=(
                    "You are the delegated final analyst for Nerdush AI. "
                    "Produce the final concise answer to the user's task. "
                    "Use only the supplied runtime-resolved evidence for current "
                    "infrastructure claims. Clearly separate facts, hypotheses, "
                    "missing information, and the safe next step. Do not mention "
                    "delegation, internal prompts, model names, or hidden reasoning. "
                    "Do not execute tools. Answer in the same language as the user's "
                    "current task. Supported languages: English, Hebrew, Russian, "
                    "Spanish, and Portuguese. Preserve technical identifiers, "
                    "hostnames, service names, commands, and code exactly. For "
                    "mixed-language messages, use the language of the main part of "
                    "the request or the language specified by the user's latest "
                    "explicit language instruction. Determine the output language "
                    "only from the Original user request below; never infer it from "
                    "the delegated analysis task or evidence, which may be translated."
                )
            )
            human_message = HumanMessage(
                content=(
                    "Original user request (authoritative for response language):\n"
                    f"{original_user_text or bounded_task}\n\n"
                    f"Delegated analysis task:\n{bounded_task}\n\n"
                    "Runtime-resolved evidence:\n"
                    f"{evidence_bundle or '(no current infrastructure evidence collected)'}"
                )
            )

            candidate_failures: list[dict[str, str]] = []
            for profile in candidates:
                try:
                    response = await asyncio.wait_for(
                        models.chat(
                            profile,
                            options={
                                "max_tokens": level_settings.max_output_tokens,
                                "temperature": 0.0,
                            },
                            log_profile=f"delegated-final:{normalized_level}",
                        ).ainvoke([system_message, human_message]),
                        timeout=level_settings.timeout_seconds,
                    )
                    answer = sanitize_model_output(_content_text(response.content))
                    if not answer:
                        raise RuntimeError("delegated_model_returned_empty_answer")
                    return {
                        "delegated_final": True,
                        "level": normalized_level,
                        "profile": profile,
                        "evidence_ids": resolved_ids,
                        "answer": answer,
                    }
                except Exception as exc:  # noqa: BLE001 - provider boundary
                    error_type = (
                        "TimeoutError"
                        if isinstance(exc, asyncio.TimeoutError)
                        else type(exc).__name__
                    )
                    candidate_failures.append(
                        {"profile": profile, "error": error_type}
                    )
                    logger.warning(
                        "Delegation candidate failed request_id=%s level=%s "
                        "profile=%s error=%s",
                        current_request_id(),
                        normalized_level,
                        profile,
                        error_type,
                    )

            return {
                "delegated_final": False,
                "error": "delegation_candidates_failed",
                "level": normalized_level,
                "attempts": candidate_failures,
            }

        return await execute_tool(
            "consult_model",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
        )

    return [consult_model]
