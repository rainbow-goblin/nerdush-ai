# Validation and execution of deterministic actions declared in the routing catalog.
# Definitions reference existing tools and renderers; this module validates references
# and assembles user-facing results.

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


logger = logging.getLogger(__name__)

ACTION_SCHEMA = "nerdush-action/v2"
CATALOG_SCHEMA = "nerdush-action-catalog/v2"
SUPPORTED_STEP_TYPES = {
    "branch",
    "clarify",
    "fail",
    "foreach",
    "llm",
    "parallel",
    "renderer",
    "resolver",
    "tool",
    "transform",
}
SUPPORTED_TRANSFORMS = {"aggregate", "filter", "project", "sort"}
_REFERENCE = re.compile(
    r"^\$(?P<root>slots|context|steps|vars)(?P<path>(?:\.[A-Za-z_][\w-]*|\[\*\])*)$"
)
_PATH_PART = re.compile(r"\.([A-Za-z_][\w-]*)|(\[\*\])")


class ActionDefinitionError(ValueError):
    """An action definition is invalid or cannot be executed safely."""


class ActionExecutionError(RuntimeError):
    """A deterministic action failed without a user-facing clarification."""


class ActionClarification(ActionExecutionError):
    """A deterministic action needs additional user input."""


@dataclass(frozen=True, slots=True)
class ActionExecutionResult:
    status: str
    answer: str
    action_ids: tuple[str, ...]
    trace: tuple[dict[str, Any], ...]
    error: str = ""


# Produce mapping for deterministic request routing.
def _mapping(value: object, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ActionDefinitionError(f"{label} must be a mapping")
    return dict(value)


# Produce sequence for deterministic request routing.
def _sequence(value: object, *, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ActionDefinitionError(f"{label} must be a list")
    return list(value)


# Load tool catalog.
def load_tool_catalog(path: Path) -> dict[str, dict[str, Any]]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    root = _mapping(raw, label=f"tool catalog {path}")
    if str(root.get("schema", "")) != "nerdush-action-tool-catalog/v1":
        raise ActionDefinitionError(f"tool catalog uses an invalid schema: {path}")
    tools = _mapping(root.get("tools"), label=f"tool catalog tools {path}")
    return {
        str(name): _mapping(spec, label=f"tool catalog entry {name}")
        for name, spec in tools.items()
    }


# Produce references for deterministic request routing.
def _references(value: object) -> list[str]:
    if isinstance(value, str) and value.startswith("$"):
        return [value]
    if isinstance(value, dict):
        return [item for child in value.values() for item in _references(child)]
    if isinstance(value, list):
        return [item for child in value for item in _references(child)]
    return []


# Validate reference.
def _validate_reference(
    reference: str,
    *,
    slots: set[str],
    prior_steps: set[str],
    variables: set[str],
) -> None:
    match = _REFERENCE.fullmatch(reference)
    if match is None:
        raise ActionDefinitionError(f"unsupported action reference: {reference}")
    parts = [left for left, _ in _PATH_PART.findall(match.group("path")) if left]
    if match.group("root") == "slots" and (not parts or parts[0] not in slots):
        raise ActionDefinitionError(f"unknown slot reference: {reference}")
    if match.group("root") == "steps" and (not parts or parts[0] not in prior_steps):
        raise ActionDefinitionError(f"step reference is not available yet: {reference}")
    if match.group("root") == "vars" and (not parts or parts[0] not in variables):
        raise ActionDefinitionError(f"unknown foreach variable: {reference}")


# Validate tool arguments.
def _validate_tool_arguments(
    step: dict[str, Any],
    *,
    tool_catalog: Mapping[str, dict[str, Any]],
) -> None:
    tool_name = str(step.get("tool", "")).strip()
    if not tool_name or tool_name not in tool_catalog:
        raise ActionDefinitionError(f"unknown action tool: {tool_name or '<missing>'}")
    arguments = _mapping(step.get("arguments", {}), label=f"arguments for {tool_name}")
    specification = tool_catalog[tool_name]
    declared = _mapping(
        specification.get("arguments", {}), label=f"catalog arguments for {tool_name}"
    )
    unexpected = sorted(set(arguments) - set(declared))
    if unexpected:
        raise ActionDefinitionError(
            f"unsupported arguments for {tool_name}: {', '.join(unexpected)}"
        )
    missing = sorted(
        name
        for name, definition in declared.items()
        if isinstance(definition, dict)
        and definition.get("required") is True
        and name not in arguments
    )
    if missing:
        raise ActionDefinitionError(
            f"missing required arguments for {tool_name}: {', '.join(missing)}"
        )
    for name, value in arguments.items():
        definition = declared.get(name)
        if not isinstance(definition, dict) or _references(value):
            continue
        allowed = definition.get("enum")
        if isinstance(allowed, list) and value not in allowed:
            choices = ", ".join(repr(item) for item in allowed)
            raise ActionDefinitionError(
                f"unsupported value for {tool_name}.{name}: {value!r}; "
                f"expected one of {choices}"
            )


# Validate steps.
def _validate_steps(
    steps: list[Any],
    *,
    slots: set[str],
    tool_catalog: Mapping[str, dict[str, Any]],
    prior_steps: set[str] | None = None,
    variables: set[str] | None = None,
) -> set[str]:
    available = set(prior_steps or ())
    scoped_variables = set(variables or ())
    for position, raw_step in enumerate(steps, start=1):
        step = _mapping(raw_step, label=f"step {position}")
        step_id = str(step.get("id", "")).strip()
        step_type = str(step.get("type", "")).strip()
        if not step_id or step_id in available:
            raise ActionDefinitionError(f"step id is missing or duplicated: {step_id}")
        if step_type not in SUPPORTED_STEP_TYPES:
            raise ActionDefinitionError(f"unsupported step type: {step_type}")
        reference_source = dict(step)
        for nested_key in ("steps", "then", "else"):
            reference_source.pop(nested_key, None)
        for reference in _references(reference_source):
            _validate_reference(
                reference,
                slots=slots,
                prior_steps=available,
                variables=scoped_variables,
            )
        if "evidence" in step and step_type != "llm":
            raise ActionDefinitionError("step evidence is supported only for llm steps")
        if step_type == "llm" and "evidence" in step:
            evidence = step["evidence"]
            if not isinstance(evidence, (dict, list)):
                raise ActionDefinitionError(
                    "llm step evidence must be a mapping or list"
                )
        if step_type in {"tool", "llm"}:
            _validate_tool_arguments(step, tool_catalog=tool_catalog)
        elif step_type == "resolver":
            if str(step.get("resolver", "")) != "canonical_asset":
                raise ActionDefinitionError(
                    "only canonical_asset resolver is supported"
                )
        elif step_type == "transform":
            if str(step.get("operation", "")) not in SUPPORTED_TRANSFORMS:
                raise ActionDefinitionError("unsupported transform operation")
        elif step_type == "renderer":
            if str(step.get("renderer", "")) not in SUPPORTED_RENDERERS:
                raise ActionDefinitionError("unsupported action renderer")
        elif step_type in {"parallel", "branch"}:
            nested_groups = (
                [step.get("steps", [])]
                if step_type == "parallel"
                else [step.get("then", []), step.get("else", [])]
            )
            for nested in nested_groups:
                _validate_steps(
                    _sequence(nested, label=f"nested steps for {step_id}"),
                    slots=slots,
                    tool_catalog=tool_catalog,
                    prior_steps=available,
                    variables=scoped_variables,
                )
        elif step_type == "foreach":
            variable = str(step.get("as", "item")).strip()
            if not variable:
                raise ActionDefinitionError("foreach variable cannot be empty")
            maximum = int(step.get("max_items", 0))
            if maximum < 1 or maximum > 500:
                raise ActionDefinitionError(
                    "foreach max_items must be between 1 and 500"
                )
            _validate_steps(
                _sequence(step.get("steps", []), label=f"foreach steps for {step_id}"),
                slots=slots,
                tool_catalog=tool_catalog,
                prior_steps=available,
                variables={*scoped_variables, variable},
            )
        available.add(step_id)
    return available


# Check contains step type for deterministic request routing.
def _contains_step_type(steps: object, expected: str) -> bool:
    for raw_step in _sequence(steps, label="action steps"):
        step = _mapping(raw_step, label="action step")
        if str(step.get("type", "")) == expected:
            return True
        if any(
            key in step and _contains_step_type(step[key], expected)
            for key in ("steps", "then", "else")
        ):
            return True
    return False


# Validate action definition.
def validate_action_definition(
    raw: object,
    *,
    expected_action_id: str,
    tool_catalog: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    action = _mapping(raw, label=f"action {expected_action_id}")
    if str(action.get("schema", "")) != ACTION_SCHEMA:
        raise ActionDefinitionError(
            f"action {expected_action_id} uses an invalid schema"
        )
    action_id = str(action.get("action_id", "")).strip()
    if action_id != expected_action_id:
        raise ActionDefinitionError(
            f"action id {action_id!r} does not match filename {expected_action_id!r}"
        )
    slot_definitions = _mapping(action.get("slots", {}), label=f"slots for {action_id}")
    for slot_name, raw_slot in slot_definitions.items():
        slot = _mapping(raw_slot, label=f"slot {slot_name}")
        if not str(slot.get("type", "")).strip():
            raise ActionDefinitionError(f"slot type is required: {slot_name}")
        maximum = int(slot.get("max_tokens", 3))
        if maximum < 1 or maximum > 32:
            raise ActionDefinitionError(f"slot max_tokens is invalid: {slot_name}")
    steps = _sequence(action.get("steps"), label=f"steps for {action_id}")
    if not steps:
        raise ActionDefinitionError(f"action requires steps: {action_id}")
    available = _validate_steps(
        steps,
        slots={str(name) for name in slot_definitions},
        tool_catalog=tool_catalog,
    )
    result = _mapping(action.get("result"), label=f"result for {action_id}")
    for reference in _references(result):
        _validate_reference(
            reference,
            slots={str(name) for name in slot_definitions},
            prior_steps=available,
            variables=set(),
        )
    if _contains_step_type(steps, "llm") and result.get("allow_llm") is not True:
        raise ActionDefinitionError(
            f"action {action_id} contains an llm step but result.allow_llm is not true"
        )
    limits = _mapping(action.get("limits", {}), label=f"limits for {action_id}")
    maximum_calls = int(limits.get("max_tool_calls", 16))
    if maximum_calls < 0 or maximum_calls > 500:
        raise ActionDefinitionError(f"action max_tool_calls is invalid: {action_id}")
    timeout = float(limits.get("timeout_seconds", 60.0))
    if timeout <= 0 or timeout > 3600:
        raise ActionDefinitionError(f"action timeout_seconds is invalid: {action_id}")
    return action


# Load action definitions.
def load_action_definitions(
    actions_dir: Path,
    *,
    tool_catalog: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    actions: dict[str, dict[str, Any]] = {}
    for path in sorted(actions_dir.glob("*.yml")):
        action_id = path.stem
        actions[action_id] = validate_action_definition(
            yaml.safe_load(path.read_text(encoding="utf-8")),
            expected_action_id=action_id,
            tool_catalog=tool_catalog,
        )
    return actions


# Format the content text from value.
def _content_text(value: object) -> str:
    if isinstance(value, str):
        return value
    content = getattr(value, "content", value)
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


def _normalize_tool_result(value: object) -> object:
    """Decode lossless tool encodings once at the Action DSL boundary."""

    if isinstance(value, list):
        return [_normalize_tool_result(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get("format") == "table-v1":
        columns = value.get("columns")
        rows = value.get("rows")
        if (
            isinstance(columns, list)
            and all(isinstance(column, str) for column in columns)
            and isinstance(rows, list)
            and all(isinstance(row, list) and len(row) == len(columns) for row in rows)
        ):
            return [
                {
                    column: _normalize_tool_result(row[index])
                    for index, column in enumerate(columns)
                }
                for row in rows
            ]
    return {str(key): _normalize_tool_result(item) for key, item in value.items()}


# Produce decoded for deterministic request routing.
def _decoded(value: object) -> object:
    text = _content_text(value).strip()
    try:
        return _normalize_tool_result(json.loads(text))
    except (TypeError, ValueError, json.JSONDecodeError):
        return text


# Produce path parts for deterministic request routing.
def _path_parts(path: str) -> list[str]:
    parts: list[str] = []
    for name, wildcard in _PATH_PART.findall(path):
        parts.append("*" if wildcard else name)
    return parts


# Select the requested value.
def _select(value: object, parts: list[str]) -> object:
    if not parts:
        return value
    head, *tail = parts
    if head == "*":
        if not isinstance(value, list):
            return []
        return [_select(item, tail) for item in value]
    if isinstance(value, dict):
        return _select(value.get(head), tail)
    return None


# Resolve value.
def resolve_value(value: object, environment: Mapping[str, object]) -> object:
    if isinstance(value, str) and value.startswith("$"):
        match = _REFERENCE.fullmatch(value)
        if match is None:
            raise ActionExecutionError(f"invalid action reference: {value}")
        return _select(
            environment.get(match.group("root")),
            _path_parts(match.group("path")),
        )
    if isinstance(value, dict):
        return {key: resolve_value(item, environment) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_value(item, environment) for item in value]
    return value


# Check condition for deterministic request routing.
def _condition(raw: object, environment: Mapping[str, object]) -> bool:
    condition = _mapping(raw, label="condition")
    left = resolve_value(condition.get("left"), environment)
    right = resolve_value(condition.get("right"), environment)
    operator = str(condition.get("operator", "truthy"))
    if operator == "truthy":
        return bool(left)
    if operator == "falsy":
        return not left
    if operator == "equals":
        return left == right
    if operator == "not_equals":
        return left != right
    if operator == "contains":
        return right in left if isinstance(left, (str, list, tuple, set)) else False
    if operator == "greater_than":
        return bool(left is not None and right is not None and left > right)
    if operator == "less_than":
        return bool(left is not None and right is not None and left < right)
    raise ActionExecutionError(f"unsupported condition operator: {operator}")


# Produce rows for deterministic request routing.
def _rows(value: object) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [dict(item) for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("items", "records", "rows", "services", "hosts"):
            if isinstance(value.get(key), list):
                return [dict(item) for item in value[key] if isinstance(item, dict)]
    return []


# Transform the requested value.
def _transform(operation: str, value: object, arguments: dict[str, Any]) -> object:
    rows = _rows(value)
    if operation == "filter":
        condition = _mapping(arguments.get("condition"), label="filter condition")
        return [
            row
            for row in rows
            if _condition(
                condition, {"slots": {}, "context": {}, "steps": {}, "vars": row}
            )
        ]
    if operation == "project":
        fields = [str(item) for item in arguments.get("fields", [])]
        return [{field: row.get(field) for field in fields} for row in rows]
    if operation == "sort":
        field = str(arguments.get("field", ""))
        reverse = str(arguments.get("direction", "ascending")) == "descending"
        return sorted(
            rows,
            key=lambda row: (row.get(field) is None, row.get(field)),
            reverse=reverse,
        )
    if operation == "aggregate":
        group_by = str(arguments.get("group_by", ""))
        counts: dict[str, int] = {}
        for row in rows:
            key = str(row.get(group_by, "unknown"))
            counts[key] = counts.get(key, 0) + 1
        return {"count": len(rows), "groups": counts}
    raise ActionExecutionError(f"unsupported transform operation: {operation}")


_DURATION_UNITS: dict[str, tuple[str, str, str, str]] = {
    "en": ("d", "h", "m", "s"),
    "ru": ("д", "ч", "мин", "с"),
    "he": ("יום", "שעות", "דק", "שנ׳"),
    "es": ("d", "h", "min", "s"),
    "pt": ("d", "h", "min", "s"),
}


def _format_duration(seconds: float, language: str) -> str:
    """Render an elapsed time as the two most significant units.

    Deterministic and locale-labelled, but not natural-language prose: this
    mirrors how monitoring dashboards report age (e.g. "4h 58m", "53d 1h"),
    which keeps every language's output the same shape and length.
    """

    day, hour, minute, sec = _DURATION_UNITS.get(language, _DURATION_UNITS["en"])
    total = max(0, int(seconds))
    days, rem = divmod(total, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, secs = divmod(rem, 60)

    if days:
        return f"{days} {day} {hours} {hour}"
    if hours:
        return f"{hours} {hour} {minutes} {minute}"
    if minutes:
        return f"{minutes} {minute} {secs} {sec}"
    return f"{secs} {sec}"


# Produce markdown table for deterministic request routing.
def _markdown_table(headers: list[str], rows: list[list[object]]) -> str:
    # Produce cell for deterministic request routing.
    def cell(value: object) -> str:
        return str(value if value is not None else "").replace("\n", " ")

    matrix = [
        [cell(item) for item in headers],
        *[[cell(item) for item in row] for row in rows],
    ]
    widths = [max(len(row[index]) for row in matrix) for index in range(len(headers))]

    # Produce line for deterministic request routing.
    def line(row: list[str]) -> str:
        return "  ".join(
            value.ljust(widths[index]) for index, value in enumerate(row)
        ).rstrip()

    output = [line(matrix[0]), line(["─" * width for width in widths])]
    output.extend(line(row) for row in matrix[1:])
    return "```text\n" + "\n".join(output) + "\n```"


# Compact text.
def _compact_text(value: object, *, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: max(1, limit - 1)].rstrip() + "…"


# Format the state age label from value.
def _state_age_label(value: object) -> str:
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError):
        return "n/a"
    days, remainder = divmod(seconds, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, _ = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


# Produce critical alerts for deterministic request routing.
def _critical_alerts(value: object) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        value = value.get("result", value.get("services", value.get("items", [])))
    return (
        [dict(item) for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


# Format the analysis text from value.
def _analysis_text(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("answer", "") if value.get("delegated_final") else ""
    text = str(value or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[:50])[:3_000]


# Render json pretty for the response surface.
def _render_json_pretty(arguments: dict[str, Any]) -> str:
    return (
        "```json\n"
        + json.dumps(arguments.get("data"), ensure_ascii=False, indent=2, default=str)
        + "\n```"
    )


def _monitoring_summary_fields(arguments: dict[str, Any]) -> tuple[dict, dict, str]:
    """Shared by every monitoring renderer: hosts/services counts plus language."""

    summary = arguments.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    hosts = summary.get("hosts") if isinstance(summary.get("hosts"), dict) else {}
    services = (
        summary.get("services") if isinstance(summary.get("services"), dict) else {}
    )
    language = str(arguments.get("language", "en"))
    return hosts, services, language


# Format the monitoring summary line from hosts and services.
def _monitoring_summary_line(hosts: dict, services: dict) -> str:
    return (
        f"Hosts: UP {hosts.get('up', 0)} | DOWN {hosts.get('down', 0)} | "
        f"UNREACHABLE {hosts.get('unreachable', 0)} | PENDING {hosts.get('pending', 0)}\n"
        f"Services: OK {services.get('ok', 0)} | WARN {services.get('warn', 0)} | "
        f"CRIT {services.get('crit', 0)} | UNKNOWN {services.get('unknown', 0)}"
    )


# Livestatus service state codes: 0 OK / 1 WARN / 2 CRIT / 3 UNKNOWN.
_SERVICE_STATE_LABELS: dict[int, tuple[str, str]] = {
    1: ("WARN", "🟡"),
    2: ("CRIT", "🔴"),
    3: ("UNKNOWN", "⚪"),
}
# Keyed on state_name (checkmk.checkmk_topology.HOST_STATES / _decorate),
# the one place a host's numeric Livestatus state code is turned into text.
# A second, numeric-keyed table here previously duplicated that mapping and
# had silently fallen out of sync with it: it had no entry for PENDING,
# so a freshly added, not-yet-checked host rendered as UNKNOWN instead.
_HOST_STATE_EMOJI: dict[str, str] = {
    "UP": "🟢",
    "DOWN": "🔴",
    "UNREACHABLE": "🟠",
    "PENDING": "⚪",
}


def _alert_line(
    host: str, description: str, output: str, label: str, emoji: str, age: str
) -> str:
    """One Telegram blockquote line: emoji + bold host + bold state/age.

    Shared by every renderer that lists Check_MK problems, so a host or
    service alert always looks the same regardless of which action produced
    it -- monitoring_summary, host_status's problem/change/downtime
    sections, all resolve to this one line shape.
    """

    return f"> {emoji} **{host}** — {description}: {output}; **{label} {age}**."


# Produce service alert lines for deterministic request routing.
def _service_alert_lines(
    rows: list[dict[str, Any]], language: str, now: float | None = None
) -> list[str]:
    now = time.time() if now is None else now
    lines = []
    for row in rows:
        host = str(row.get("host_name") or "").strip()
        description = str(row.get("description") or "").strip()
        if not host or not description:
            continue
        output = str(row.get("plugin_output") or "").strip().replace("\n", " ")
        changed = row.get("last_state_change")
        age = _format_duration(now - float(changed), language) if changed else "?"
        try:
            state_code = int(row.get("state"))
        except (TypeError, ValueError):
            state_code = -1
        label, emoji = _SERVICE_STATE_LABELS.get(state_code, ("PROBLEM", "🔴"))
        lines.append(_alert_line(host, description, output, label, emoji, age))
    return lines


# Produce host alert lines for deterministic request routing.
def _host_alert_lines(
    rows: list[dict[str, Any]], language: str, now: float | None = None
) -> list[str]:
    now = time.time() if now is None else now
    lines = []
    for row in rows:
        host = str(row.get("name") or "").strip()
        if not host:
            continue
        output = str(row.get("plugin_output") or "").strip().replace("\n", " ")
        changed = row.get("last_state_change")
        age = _format_duration(now - float(changed), language) if changed else "?"
        label = str(row.get("state_name") or "DOWN").upper()
        emoji = _HOST_STATE_EMOJI.get(label, "🔴")
        lines.append(
            _alert_line(
                host, "host", output or "no additional output", label, emoji, age
            )
        )
    return lines


# Render monitoring status report v1 for the response surface.
def _render_monitoring_status_report_v1(arguments: dict[str, Any]) -> str:
    hosts, services, language = _monitoring_summary_fields(arguments)
    labels = {
        "en": ("Critical services", "No current CRIT service details were returned."),
        "ru": ("Критические сервисы", "Нет текущих подробностей по CRIT-сервисам."),
        "he": ("שירותים קריטיים", "לא הוחזרו פרטים עדכניים על שירותי CRIT."),
        "pt": (
            "Serviços críticos",
            "Não foram retornados detalhes atuais de serviços CRIT.",
        ),
        "es": (
            "Servicios críticos",
            "No se devolvieron detalles actuales de servicios CRIT.",
        ),
    }
    title, empty_text = labels.get(language, labels["en"])
    summary_text = _monitoring_summary_line(hosts, services)
    analysis = _analysis_text(arguments.get("analysis"))
    return "\n\n".join([summary_text, f"**{title}:**", analysis or empty_text])


# Render monitoring critical list v1 for the response surface.
def _render_monitoring_critical_list_v1(arguments: dict[str, Any]) -> str:
    # Fully deterministic replacement for monitoring_status_report_v1's
    # LLM-generated bullet list: the "assess_critical" task only ever
    # reformatted evidence into one bullet per service with no
    # interpretation allowed, which is a transform, not a judgment call.
    # Building it in code removes the LLM cost, the per-language
    # formatting drift, and any chance of a fact not present in evidence.
    #
    # Each row renders as a Telegram blockquote (Telegram draws a left-side
    # bar for "> text"), prefixed with a language-independent alert emoji.
    # Both cues work without color, which Telegram bot messages cannot use
    # at all, and without relying on the model to remember to apply bold.
    hosts, services, language = _monitoring_summary_fields(arguments)
    labels = {
        "en": ("Critical services", "No current CRIT services."),
        "ru": ("Критические сервисы", "Нет текущих CRIT-сервисов."),
        "he": ("שירותים קריטיים", "אין כרגע שירותי CRIT."),
        "pt": ("Serviços críticos", "Não há serviços CRIT no momento."),
        "es": ("Servicios críticos", "No hay servicios CRIT actualmente."),
    }
    title, empty_text = labels.get(language, labels["en"])
    summary_text = _monitoring_summary_line(hosts, services)
    rows = _rows(arguments.get("critical"))
    bullets = _service_alert_lines(rows, language)
    body = "\n".join(bullets) if bullets else empty_text
    return "\n\n".join([summary_text, f"**{title}:**", body])


# Render monitoring summary table v1 for the response surface.
def _render_monitoring_summary_table_v1(arguments: dict[str, Any]) -> str:
    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    hosts = data.get("hosts") if isinstance(data.get("hosts"), dict) else {}
    services = data.get("services") if isinstance(data.get("services"), dict) else {}
    language = str(arguments.get("language", "en"))
    labels = {
        "en": ("Monitoring summary", "Scope", "Hosts", "Services", "Problems"),
        "ru": ("Сводка мониторинга", "Область", "Хосты", "Сервисы", "Проблемы"),
        "he": ("סיכום ניטור", "תחום", "מארחים", "שירותים", "תקלות"),
        "pt": ("Resumo do monitoramento", "Escopo", "Hosts", "Serviços", "Problemas"),
        "es": (
            "Resumen de monitorización",
            "Ámbito",
            "Hosts",
            "Servicios",
            "Problemas",
        ),
    }
    title, scope, host_label, service_label, problems = labels.get(
        language, labels["en"]
    )
    rows = [
        [
            host_label,
            hosts.get("up", 0),
            "—",
            hosts.get("down", 0),
            hosts.get("unreachable", 0),
            hosts.get("problem", 0),
        ],
        [
            service_label,
            services.get("ok", 0),
            services.get("warn", 0),
            services.get("crit", 0),
            services.get("unknown", 0),
            services.get("problem", 0),
        ],
    ]
    return f"### {title}\n\n" + _markdown_table(
        [scope, "OK/UP", "WARN", "CRIT/DOWN", "UNKNOWN", problems], rows
    )


# Render markdown table v1 for the response surface.
def _render_markdown_table_v1(arguments: dict[str, Any]) -> str:
    rows = _rows(arguments.get("rows"))
    columns = _sequence(arguments.get("columns", []), label="renderer columns")
    headers = [
        str(_mapping(column, label="column").get("header", "")) for column in columns
    ]
    fields = [
        str(_mapping(column, label="column").get("field", "")) for column in columns
    ]
    return _markdown_table(
        headers, [[row.get(field) for field in fields] for row in rows]
    )


_HOST_STATUS_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "problems": "Problems",
        "changes": "Recent changes",
        "downtime": "In downtime",
        "topology": "Related assets",
        "no_problems": "No current problems.",
        "unavailable": "unavailable",
        "vm_on": "VM on",
        "physical": "physical",
        "addresses": "Addresses",
        "more": "more",
        "load": "Load",
        "filesystem": "FS",
        "services": "Services",
        "since": "for",
        "ram": "RAM",
        "gpu": "GPU",
    },
    "ru": {
        "problems": "Проблемы",
        "changes": "Недавние изменения",
        "downtime": "В простое",
        "topology": "Связанные объекты",
        "no_problems": "Текущих проблем нет.",
        "unavailable": "недоступно",
        "vm_on": "ВМ на",
        "physical": "физический",
        "addresses": "Адреса",
        "more": "ещё",
        "load": "Нагрузка",
        "filesystem": "ФС",
        "services": "Сервисы",
        "since": "в течение",
        "ram": "ОЗУ",
        "gpu": "GPU",
    },
    "he": {
        "problems": "בעיות",
        "changes": "שינויים אחרונים",
        "downtime": "בהשבתה",
        "topology": "נכסים קשורים",
        "no_problems": "אין בעיות כרגע.",
        "unavailable": "לא זמין",
        "vm_on": "מכונה וירטואלית על",
        "physical": "פיזי",
        "addresses": "כתובות",
        "more": "עוד",
        "load": "עומס",
        "filesystem": "מערכת קבצים",
        "services": "שירותים",
        "since": "במשך",
        "ram": "זיכרון",
        "gpu": "GPU",
    },
    "pt": {
        "problems": "Problemas",
        "changes": "Mudanças recentes",
        "downtime": "Em downtime",
        "topology": "Ativos relacionados",
        "no_problems": "Sem problemas no momento.",
        "unavailable": "indisponível",
        "vm_on": "VM em",
        "physical": "físico",
        "addresses": "Endereços",
        "more": "mais",
        "load": "Carga",
        "filesystem": "FS",
        "services": "Serviços",
        "since": "por",
        "ram": "RAM",
        "gpu": "GPU",
    },
    "es": {
        "problems": "Problemas",
        "changes": "Cambios recientes",
        "downtime": "En downtime",
        "topology": "Activos relacionados",
        "no_problems": "Sin problemas actuales.",
        "unavailable": "no disponible",
        "vm_on": "VM en",
        "physical": "físico",
        "addresses": "Direcciones",
        "more": "más",
        "load": "Carga",
        "filesystem": "FS",
        "services": "Servicios",
        "since": "durante",
        "ram": "RAM",
        "gpu": "GPU",
    },
}

# Kept deliberately small: this is the quick status card, not a full
# inventory report. Every value below already arrives in the existing
# topology/resolver steps -- no extra tool call is made for any of it.
_MAX_LISTED_ADDRESSES = 6
_MAX_LISTED_MACS = 4
_MEMORY_USED_PATH = "checkmk.services[Memory].metrics[mem_used_percent].value"


# Format percent for display.
def _format_percent(value: float, language: str) -> str:
    rendered = f"{value:.2f}".rstrip("0").rstrip(".")
    if language in {"ru", "es", "pt"}:
        rendered = rendered.replace(".", ",")
    return rendered + "%"


def _resource_load_line(
    language: str,
    labels: dict[str, str],
    *,
    projected_memory: tuple[bool, float | None] = (False, None),
    projected_resources: tuple[bool, dict[str, Any]] | None = None,
) -> str:
    """Compact current CPU, RAM and most-filled filesystem summary.

    Every figure here comes from the evidence-registry projection
    (checkmk.resources.summary, or the narrower Memory metric path) --
    nothing in this function parses Check_MK's raw perf_data or
    plugin_output text. When the project_resources step did not run or
    did not return that schema, this reports the section as unavailable
    rather than estimating numbers from text that was never contracted
    to be machine-parsed.
    """

    resources_are_projected, resource_values = projected_resources or (False, {})
    _memory_is_projected, memory = projected_memory
    if not resources_are_projected:
        return f"**{labels['load']}:** {labels['unavailable']}"

    cpu: float | None = None
    filesystems: list[tuple[float, str]] = []
    gpu_text = ""

    cpu_value = resource_values.get("cpu", {})
    memory_value = resource_values.get("memory", {})
    storage_value = resource_values.get("storage", {})
    gpu_value = resource_values.get("gpu", {})
    if isinstance(cpu_value, dict) and cpu_value.get("status") == "present":
        cpu = float(cpu_value["used_percent"])
    if isinstance(memory_value, dict) and memory_value.get("status") == "present":
        memory = float(memory_value["used_percent"])
    if isinstance(storage_value, dict):
        filesystems = [
            (float(item["used_percent"]), str(item["mount"]))
            for item in storage_value.get("filesystems", [])
            if isinstance(item, dict)
            and item.get("used_percent") is not None
            and item.get("mount") is not None
        ]
    if isinstance(gpu_value, dict) and gpu_value.get("status") == "present":
        gpu_text = str(len(gpu_value.get("devices", [])))

    parts: list[str] = []
    if cpu is not None:
        parts.append(f"CPU **{_format_percent(cpu, language)}**")
    if memory is not None:
        parts.append(f"{labels['ram']} **{_format_percent(memory, language)}**")
    if filesystems:
        fill, mount = max(filesystems, key=lambda item: item[0])
        parts.append(
            f"{labels['filesystem']} {mount} **{_format_percent(fill, language)}**"
        )
    if gpu_text:
        parts.append(f"{labels['gpu']} **{gpu_text}**")
    return f"**{labels['load']}:** " + " | ".join(parts) if parts else ""


def _projected_memory(value: object, host: str) -> tuple[bool, float | None]:
    """Return (projection supplied, fresh value) for the canonical memory path."""

    if (
        not isinstance(value, dict)
        or value.get("schema") != "nerdush-evidence-projection/v1"
    ):
        return False, None
    records = value.get("records")
    if not isinstance(records, dict):
        return True, None
    target = records.get(host)
    if not isinstance(target, dict) and len(records) == 1:
        target = next(iter(records.values()))
    if not isinstance(target, dict):
        return True, None
    leaf = target.get(_MEMORY_USED_PATH)
    if not isinstance(leaf, dict) or leaf.get("status") != "present":
        return True, None
    try:
        result = float(leaf.get("value"))
    except (TypeError, ValueError):
        return True, None
    return True, result if 0 <= result <= 100 else None


# Produce projected resources for deterministic request routing.
def _projected_resources(value: object, host: str) -> tuple[bool, dict[str, Any]]:
    if (
        not isinstance(value, dict)
        or value.get("schema") != "nerdush-evidence-projection/v1"
    ):
        return False, {}
    records = value.get("records")
    if not isinstance(records, dict):
        return True, {}
    target = records.get(host)
    if not isinstance(target, dict) and len(records) == 1:
        target = next(iter(records.values()))
    if not isinstance(target, dict):
        return True, {}
    leaf = target.get("checkmk.resources.summary")
    if not isinstance(leaf, dict) or leaf.get("status") != "present":
        return True, {}
    projected = leaf.get("value")
    return True, dict(projected) if isinstance(projected, dict) else {}


_COMPARE_MEMORY_PATHS: tuple[tuple[str, str], ...] = (
    ("Used", _MEMORY_USED_PATH),
    ("Available", "checkmk.services[Memory].metrics[mem_available].value"),
    ("Total", "checkmk.services[Memory].metrics[mem_total].value"),
    ("Swap", "checkmk.services[Memory].metrics[swap_total].value"),
)
_COMPARE_MEMORY_LABELS: dict[str, tuple[str, str, str]] = {
    "en": ("Memory comparison", "Host", "unavailable"),
    "ru": ("Сравнение памяти", "Хост", "недоступно"),
    "he": ("השוואת זיכרון", "מארח", "לא זמין"),
    "pt": ("Comparação de memória", "Host", "indisponível"),
    "es": ("Comparación de memoria", "Host", "no disponible"),
}


# Render projected metric for the response surface.
def _render_projected_metric(leaf: object, language: str, unavailable: str) -> str:
    if not isinstance(leaf, dict) or leaf.get("status") != "present":
        if isinstance(leaf, dict):
            status = str(leaf.get("status") or unavailable)
            reason = str(leaf.get("reason") or "")
            return status + (f" ({reason})" if reason else "")
        return unavailable
    try:
        value = float(leaf.get("value"))
    except (TypeError, ValueError):
        return unavailable
    unit = str(leaf.get("unit") or "")
    if unit == "percent":
        return _format_percent(value, language)
    if unit == "bytes":
        return f"{value / (1024**3):.2f} GiB"
    return f"{value:g}" + (f" {unit}" if unit else "")


# Render compare hosts v1 for the response surface.
def _render_compare_hosts_v1(arguments: dict[str, Any]) -> str:
    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    language = str(arguments.get("language", "en"))
    title, host_label, unavailable = _COMPARE_MEMORY_LABELS.get(
        language,
        _COMPARE_MEMORY_LABELS["en"],
    )
    targets = [str(item) for item in data.get("targets", [])]
    records = data.get("records") if isinstance(data.get("records"), dict) else {}
    rows: list[list[object]] = []
    for target in targets:
        values = records.get(target) if isinstance(records.get(target), dict) else {}
        rows.append(
            [
                target,
                *[
                    _render_projected_metric(values.get(path), language, unavailable)
                    for _, path in _COMPARE_MEMORY_PATHS
                ],
            ]
        )
    if not rows:
        return f"### {title}\n\n{unavailable}"
    return f"### {title}\n\n" + _markdown_table(
        [host_label, *[label for label, _ in _COMPARE_MEMORY_PATHS]],
        rows,
    )


def _service_tally_line(tally: dict[int, int], labels: dict[str, str]) -> str:
    """Emphasize the healthy total and any non-zero problem totals."""

    rendered = []
    for state, code in (("OK", 0), ("WARN", 1), ("CRIT", 2), ("UNKNOWN", 3)):
        count = tally.get(code, 0)
        value = f"{state} {count}"
        rendered.append(f"**{value}**" if state == "OK" or count else value)
    return f"**{labels['services']}:** " + " | ".join(rendered)


def _host_summary_node(topology_result: object, host: str) -> dict[str, Any]:
    """Find this host's own compact node in the topology subgraph.

    get_topology_subgraph returns the neighborhood, so the requested host is
    one node among several; match it by name rather than assuming position.
    """

    if not isinstance(topology_result, dict):
        return {}
    for node in _rows(topology_result.get("nodes")):
        if node.get("type") == "host" and str(node.get("name") or "") == host:
            return node
    return {}


def _hardware_line(node: dict[str, Any], labels: dict[str, str]) -> str:
    """One line: model / virtualization / cpu / memory, whichever is known."""

    capacity = node.get("capacity") if isinstance(node.get("capacity"), dict) else {}
    identity = node.get("identity") if isinstance(node.get("identity"), dict) else {}
    hardware = node.get("hardware") if isinstance(node.get("hardware"), dict) else {}
    parts: list[str] = []

    role = str(capacity.get("virtualization_role") or "").strip().lower()
    virt_type = str(capacity.get("virtualization_type") or "").strip()
    if role == "guest" and virt_type:
        parts.append(f"{labels['vm_on']} {virt_type}")
    elif role == "host":
        parts.append(labels["physical"])

    model = str(identity.get("model") or hardware.get("product_name") or "").strip()
    vendor = str(hardware.get("system_vendor") or "").strip()
    if model:
        parts.append(f"{vendor} {model}".strip())

    vcpus = capacity.get("processor_vcpus")
    memory_mb = capacity.get("memory_mb")
    resources = []
    if vcpus:
        resources.append(f"{vcpus} vCPU")
    if memory_mb:
        try:
            resources.append(f"{int(memory_mb) / 1024:.0f} GiB {labels['ram']}")
        except (TypeError, ValueError):
            pass
    if resources:
        parts.append(", ".join(resources))

    return " · ".join(parts)


# Format the os line from node.
def _os_line(node: dict[str, Any]) -> str:
    platform = node.get("platform") if isinstance(node.get("platform"), dict) else {}
    name = str(platform.get("os_name") or "").strip()
    version = str(platform.get("os_version") or "").strip()
    kernel = str(platform.get("kernel") or "").strip()
    parts = [value for value in (f"{name} {version}".strip(), kernel) if value]
    return " · ".join(parts)


def _addresses_line(resolved: object, address: str, labels: dict[str, str]) -> str:
    """IPs and MACs already resolved by the action's canonical_asset step."""

    if not isinstance(resolved, dict):
        return ""
    identity = (
        resolved.get("identity") if isinstance(resolved.get("identity"), dict) else {}
    )
    ips = [
        str(item) for item in _sequence(identity.get("ipv4", []), label="ipv4") if item
    ]
    macs = [
        str(item) for item in _sequence(identity.get("macs", []), label="macs") if item
    ]
    # The primary address is already shown on the status line above.
    ips = [item for item in ips if item != address]
    if not ips and not macs:
        return ""

    segments = []
    if ips:
        shown = ips[:_MAX_LISTED_ADDRESSES]
        extra = len(ips) - len(shown)
        segments.append(
            ", ".join(shown) + (f" (+{extra} {labels['more']})" if extra else "")
        )
    if macs:
        shown = macs[:_MAX_LISTED_MACS]
        extra = len(macs) - len(shown)
        segments.append(
            "`"
            + "`, `".join(shown)
            + "`"
            + (f" (+{extra} {labels['more']})" if extra else "")
        )
    return f"**{labels['addresses']}:** " + " · ".join(segments)


def _section_result(sections: dict[str, Any], name: str) -> tuple[object | None, bool]:
    """Return (result, available). available is False on a missing/failed source."""

    section = sections.get(name)
    if not isinstance(section, dict) or "result" not in section:
        return None, False
    return section["result"], True


# Turn a host's collected state and hardware fields into a readable status report.
# The renderer owns presentation; it does not fetch evidence or invent missing fields.
def _render_host_status_v1(arguments: dict[str, Any]) -> str:
    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    language = str(arguments.get("language", "en"))
    labels = _HOST_STATUS_LABELS.get(language, _HOST_STATUS_LABELS["en"])
    records = data.get("records") if isinstance(data.get("records"), list) else []
    if not records or not isinstance(records[0], dict):
        return (
            "```json\n"
            + json.dumps(data, ensure_ascii=False, indent=2, default=str)
            + "\n```"
        )
    record = records[0]
    host = record.get("canonical_host") or record.get("requested_target") or "host"
    platform = str(record.get("platform") or "").strip()
    sections = (
        record.get("sections") if isinstance(record.get("sections"), dict) else {}
    )
    now = time.time()

    header = f"**{host}**" + (
        f" ({platform})" if platform and platform != "unknown" else ""
    )

    status_result, status_available = _section_result(sections, "status")
    status_lines = [header]
    address = ""
    if (
        status_available
        and isinstance(status_result, dict)
        and status_result.get("found")
    ):
        host_row = (
            status_result.get("host")
            if isinstance(status_result.get("host"), dict)
            else {}
        )
        label = str(host_row.get("state_name") or "UNKNOWN").upper()
        emoji = _HOST_STATE_EMOJI.get(label, "⚪")
        changed = host_row.get("last_state_change")
        age = _format_duration(now - float(changed), language) if changed else "?"
        address = str(host_row.get("address") or "").strip()
        status_lines.append(
            f"{emoji} **{label}** {labels['since']} {age}"
            + (f" — {address}" if address else "")
        )
        services = (
            status_result.get("services")
            if isinstance(status_result.get("services"), list)
            else []
        )
        tally: dict[int, int] = {}
        for svc in services:
            try:
                tally[int(svc.get("state"))] = tally.get(int(svc.get("state")), 0) + 1
            except (TypeError, ValueError):
                continue
        if services:
            status_lines.append(_service_tally_line(tally, labels))
            resource_line = _resource_load_line(
                language,
                labels,
                projected_memory=_projected_memory(
                    arguments.get("evidence"),
                    str(host),
                ),
                projected_resources=_projected_resources(
                    arguments.get("evidence"),
                    str(host),
                ),
            )
            if resource_line:
                status_lines.append(resource_line)
    elif not status_available:
        status_lines.append(labels["unavailable"])

    # Enrich the header block from evidence the action already collected:
    # the topology section carries the compact host node (model, virtualization,
    # cpu/memory, os), and the canonical_asset resolver step carries every
    # known IP and MAC. Neither requires an additional tool call.
    topology_result, topology_available = _section_result(sections, "topology")
    summary_node = (
        _host_summary_node(topology_result, str(host)) if topology_available else {}
    )
    if summary_node:
        for line in (_hardware_line(summary_node, labels), _os_line(summary_node)):
            if line:
                status_lines.append(line)
    addresses = _addresses_line(arguments.get("identity"), address, labels)
    if addresses:
        status_lines.append(addresses)

    blocks = ["\n".join(status_lines)]

    problems_result, problems_available = _section_result(sections, "problems")
    if problems_available:
        problem_lines = _service_alert_lines(_rows(problems_result), language, now)
        blocks.append(
            f"**{labels['problems']}:**\n"
            + ("\n".join(problem_lines) if problem_lines else labels["no_problems"])
        )
    else:
        # Silently omitting this block used to make "we could not check for
        # problems" look identical to "we checked and there are none" -- the
        # same failure mode _resource_load_line had before 0050.
        blocks.append(f"**{labels['problems']}:**\n{labels['unavailable']}")

    changes_result, changes_available = _section_result(sections, "changes")
    if changes_available and isinstance(changes_result, dict):
        change_lines = _host_alert_lines(
            _rows(changes_result.get("hosts")), language, now
        )
        change_lines += _service_alert_lines(
            _rows(changes_result.get("services")), language, now
        )
        if change_lines:
            blocks.append(f"**{labels['changes']}:**\n" + "\n".join(change_lines))

    downtime_result, downtime_available = _section_result(sections, "downtime")
    if downtime_available and isinstance(downtime_result, dict):
        downtime_lines = _host_alert_lines(
            _rows(downtime_result.get("hosts")), language, now
        )
        downtime_lines += _service_alert_lines(
            _rows(downtime_result.get("services")), language, now
        )
        if downtime_lines:
            blocks.append(f"**{labels['downtime']}:**\n" + "\n".join(downtime_lines))

    if topology_available and isinstance(topology_result, dict):
        node_count = (
            len(topology_result.get("nodes", []))
            if isinstance(topology_result.get("nodes"), list)
            else 0
        )
        if node_count:
            blocks.append(f"**{labels['topology']}:** {node_count}")

    return "\n\n".join(blocks)


_FLEET_LABELS = {
    "en": (
        "Fleet resources",
        "Host",
        "State",
        "CPU",
        "RAM",
        "Storage",
        "GPU",
        "unavailable",
        "Coverage",
    ),
    "ru": (
        "Ресурсы инфраструктуры",
        "Хост",
        "Состояние",
        "CPU",
        "ОЗУ",
        "Хранилище",
        "GPU",
        "недоступно",
        "Покрытие",
    ),
    "he": (
        "משאבי התשתית",
        "מארח",
        "מצב",
        "CPU",
        "זיכרון",
        "אחסון",
        "GPU",
        "לא זמין",
        "כיסוי",
    ),
    "pt": (
        "Recursos da infraestrutura",
        "Host",
        "Estado",
        "CPU",
        "RAM",
        "Armazenamento",
        "GPU",
        "indisponível",
        "Cobertura",
    ),
    "es": (
        "Recursos de infraestructura",
        "Host",
        "Estado",
        "CPU",
        "RAM",
        "Almacenamiento",
        "GPU",
        "no disponible",
        "Cobertura",
    ),
}


# Produce resource cell for deterministic request routing.
def _resource_cell(value: object, key: str, language: str, unavailable: str) -> str:
    if not isinstance(value, dict):
        return unavailable
    item = value.get(key)
    if not isinstance(item, dict) or item.get("status") != "present":
        return "—"
    if key in {"cpu", "memory"}:
        try:
            return _format_percent(float(item["used_percent"]), language)
        except (KeyError, TypeError, ValueError):
            return unavailable
    if key == "storage":
        filesystems = item.get("filesystems")
        if not isinstance(filesystems, list) or not filesystems:
            return "—"
        fullest = filesystems[0]
        try:
            return f"{fullest['mount']} {_format_percent(float(fullest['used_percent']), language)}"
        except (KeyError, TypeError, ValueError):
            return unavailable
    devices = item.get("devices")
    return str(len(devices)) if isinstance(devices, list) else unavailable


# Render fleet resources v1 for the response surface.
# This presentation step consumes existing action values; collection and evidence
# freshness are handled earlier.
def _render_fleet_resources_v1(arguments: dict[str, Any]) -> str:
    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    language = str(arguments.get("language", "en"))
    (
        title,
        host_label,
        state_label,
        cpu_label,
        ram_label,
        storage_label,
        gpu_label,
        unavailable,
        coverage_label,
    ) = _FLEET_LABELS.get(language, _FLEET_LABELS["en"])
    records = data.get("records") if isinstance(data.get("records"), dict) else {}
    rows: list[list[object]] = []
    for host in sorted(records):
        values = records[host] if isinstance(records[host], dict) else {}
        state = values.get("checkmk.host.state")
        state_text = (
            str(state.get("value"))
            if isinstance(state, dict) and state.get("status") == "present"
            else unavailable
        )
        resources = values.get("checkmk.resources.summary")
        resource_value = (
            resources.get("value")
            if isinstance(resources, dict) and resources.get("status") == "present"
            else {}
        )
        rows.append(
            [
                host,
                state_text,
                _resource_cell(resource_value, "cpu", language, unavailable),
                _resource_cell(resource_value, "memory", language, unavailable),
                _resource_cell(resource_value, "storage", language, unavailable),
                _resource_cell(resource_value, "gpu", language, unavailable),
            ]
        )
    fleet = (
        data.get("fleet_coverage")
        if isinstance(data.get("fleet_coverage"), dict)
        else {}
    )
    coverage = (
        f"**{coverage_label}:** {int(fleet.get('returned_hosts', len(rows)))}/"
        f"{int(fleet.get('monitored_hosts', len(rows)))}"
        + (" ✓" if fleet.get("inventory_complete") else " ⚠")
    )
    body = (
        _markdown_table(
            [host_label, state_label, cpu_label, ram_label, storage_label, gpu_label],
            rows,
        )
        if rows
        else unavailable
    )
    return f"### {title}\n\n{coverage}\n\n{body}"


_LOG_LABELS = {
    "en": (
        "System log",
        "No log events in the requested window.",
        "Log source unavailable",
        "Window",
    ),
    "ru": (
        "Системный журнал",
        "За запрошенный период записей нет.",
        "Источник системного журнала недоступен",
        "Период",
    ),
    "he": (
        "יומן מערכת",
        "אין אירועי יומן בטווח המבוקש.",
        "מקור יומן המערכת אינו זמין",
        "טווח",
    ),
    "pt": (
        "Log do sistema",
        "Não há eventos no período solicitado.",
        "Fonte de log indisponível",
        "Período",
    ),
    "es": (
        "Registro del sistema",
        "No hay eventos en el período solicitado.",
        "Fuente de registro no disponible",
        "Período",
    ),
}


# Render host logs v1 for the response surface.
def _render_host_logs_v1(arguments: dict[str, Any]) -> str:
    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    language = str(arguments.get("language", "en"))
    title, empty_text, unavailable, window_label = _LOG_LABELS.get(
        language, _LOG_LABELS["en"]
    )
    records = data.get("records") if isinstance(data.get("records"), list) else []
    record = records[0] if records and isinstance(records[0], dict) else {}
    host = str(record.get("canonical_host") or record.get("requested_target") or "host")
    section = (
        record.get("sections", {}).get("logs")
        if isinstance(record.get("sections"), dict)
        else None
    )
    outcome = section if isinstance(section, dict) else {}
    result = outcome.get("result") if isinstance(outcome.get("result"), dict) else {}
    if record.get("error") or outcome.get("error") or result.get("error"):
        error = record.get("error") or outcome.get("error") or result.get("error")
        return f"**{title}: {host}**\n\n{unavailable}: `{error}`."
    log_data = result.get("data") if isinstance(result.get("data"), dict) else result
    events = log_data.get("events") if isinstance(log_data.get("events"), list) else []
    window = (
        data.get("time_window") if isinstance(data.get("time_window"), dict) else {}
    )
    header = (
        f"**{title}: {host}**\n"
        f"**{window_label}:** {window.get('kind', 'rolling')} · "
        f"{window.get('minutes', log_data.get('requested_window_minutes', '?'))} min"
        + (f" · {window['timezone']}" if window.get("timezone") else "")
    )
    if not events:
        return f"{header}\n\n{empty_text}"
    lines = []
    for event in events:
        if not isinstance(event, dict):
            continue
        timestamp = str(event.get("timestamp") or "?")
        severity = str(event.get("severity") or "info").upper()
        message = " ".join(str(event.get("message") or "").split())[:1000]
        lines.append(f"- `{timestamp}` **{severity}** — {message}")
    suffix = "\n\n⚠ truncated" if log_data.get("truncated") else ""
    return header + "\n\n" + ("\n".join(lines) if lines else empty_text) + suffix


_SEARCH_LABELS: dict[str, tuple[str, str]] = {
    "en": ("Search", "No matches."),
    "ru": ("Поиск", "Совпадений не найдено."),
    "he": ("חיפוש", "לא נמצאו התאמות."),
    "pt": ("Busca", "Nenhuma correspondência."),
    "es": ("Búsqueda", "Sin coincidencias."),
}


def _render_infrastructure_search_v1(arguments: dict[str, Any]) -> str:
    """Group raw fact-search matches (source_infrastructure_inventory) by asset.

    The underlying tool returns one flat record per matched key/value pair,
    with no host grouping and no formatting -- a fact-lookup result, not a
    prepared report. This groups matches under the asset they belong to so
    "3 matches" reads as "these 3 things, on these 2 hosts" rather than a
    flat, repetitive list.
    """

    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    result = data.get("result") if isinstance(data.get("result"), dict) else data
    language = str(arguments.get("language", "en"))
    title, empty_text = _SEARCH_LABELS.get(language, _SEARCH_LABELS["en"])
    query = str(result.get("query") or "").strip()
    matches = _rows(result.get("results"))
    count = result.get("count", len(matches))
    truncated = bool(result.get("truncated"))

    header = f"**{title}: \u00ab{query}\u00bb** — {count}" + (
        " (+)" if truncated else ""
    )
    if not matches:
        return f"{header}\n\n{empty_text}"

    lines = []
    for match in matches:
        source = str(match.get("source") or "")
        if source == "hardware_inventory":
            name = str(match.get("host") or "?")
        elif isinstance(match.get("asset"), dict):
            name = str(match["asset"].get("name") or match["asset"].get("id") or "?")
        else:
            name = "?"
        path = str(match.get("path") or "")
        value = match.get("value")
        lines.append(f"> **{name}** — {path}: {value}")

    return "\n\n".join([header, "\n".join(lines)])


_GROUP_LABELS: dict[str, tuple[str, str, str, str]] = {
    "en": ("Grouping", "groups", "hosts", "No matching hosts."),
    "ru": ("Группировка", "групп", "хостов", "Подходящих хостов нет."),
    "he": ("קיבוץ", "קבוצות", "מארחים", "לא נמצאו מארחים מתאימים."),
    "pt": ("Agrupamento", "grupos", "hosts", "Nenhum host correspondente."),
    "es": ("Agrupación", "grupos", "hosts", "No hay hosts coincidentes."),
}


# Render host group report v1 for the response surface.
def _render_host_group_report_v1(arguments: dict[str, Any]) -> str:
    data = arguments.get("data")
    data = data if isinstance(data, dict) else {}
    result = data.get("result") if isinstance(data.get("result"), dict) else data
    language = str(arguments.get("language", "en"))
    title, groups_label, hosts_label, empty_text = _GROUP_LABELS.get(
        language, _GROUP_LABELS["en"]
    )
    selector = str(result.get("selector") or "").strip()
    groups = _rows(result.get("groups"))
    if result.get("error"):
        return f"**{title}: `{selector}`**\n\n{empty_text}"
    header = (
        f"**{title}: `{selector}`** — {len(groups)} {groups_label}, "
        f"{int(result.get('host_count', 0))} {hosts_label}"
    )
    if not groups:
        return f"{header}\n\n{empty_text}"
    lines = []
    for group in groups:
        hosts = [str(host) for host in group.get("hosts", [])]
        object_count = int(group.get("host_objects", 0)) + int(
            group.get("service_objects", 0)
        )
        suffix = f" · {object_count} objects" if object_count else ""
        lines.append(
            f"**{group.get('value', '?')}** ({len(hosts)}): "
            + (", ".join(hosts) if hosts else "—")
            + suffix
        )
    return "\n\n".join([header, "\n".join(lines)])


# Single source of truth: a renderer exists if and only if it has an entry
# here. SUPPORTED_RENDERERS (used by the load-time validator) and _render()
# (used at execution time) both derive from this registry, so it is no
# longer possible to register a name in one place and forget the other --
# the exact defect that let "monitoring_critical_list_v1" pass code review
# but fail catalog validation at container startup.
_RENDERERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "json_pretty": _render_json_pretty,
    "monitoring_status_report_v1": _render_monitoring_status_report_v1,
    "monitoring_critical_list_v1": _render_monitoring_critical_list_v1,
    "monitoring_summary_table_v1": _render_monitoring_summary_table_v1,
    "markdown_table_v1": _render_markdown_table_v1,
    "host_status_v1": _render_host_status_v1,
    "compare_hosts_v1": _render_compare_hosts_v1,
    "infrastructure_search_v1": _render_infrastructure_search_v1,
    "host_group_report_v1": _render_host_group_report_v1,
    "fleet_resources_v1": _render_fleet_resources_v1,
    "host_logs_v1": _render_host_logs_v1,
}

SUPPORTED_RENDERERS = frozenset(_RENDERERS)


# Render the requested value.
def _render(name: str, arguments: dict[str, Any]) -> str:
    renderer = _RENDERERS.get(name)
    if renderer is None:
        raise ActionExecutionError(f"unsupported renderer: {name}")
    return renderer(arguments)


class ActionExecutor:
    """Execute reviewed Action DSL without arbitrary code evaluation."""

    # Initialize ActionExecutor from the supplied settings and collaborators.
    def __init__(
        self, actions: Mapping[str, dict[str, Any]], tools: Mapping[str, object]
    ):
        self.actions = {str(name): dict(action) for name, action in actions.items()}
        self.tools = dict(tools)

    # Validate runtime tools.
    def validate_runtime_tools(self) -> None:
        for action in self.actions.values():
            self._validate_runtime_steps(action.get("steps", []))

    # Validate runtime steps.
    def _validate_runtime_steps(self, steps: object) -> None:
        for raw in _sequence(steps, label="runtime action steps"):
            step = _mapping(raw, label="runtime action step")
            step_type = str(step.get("type", ""))
            if step_type in {"tool", "llm"}:
                name = str(step.get("tool", ""))
                tool = self.tools.get(name)
                if tool is None:
                    raise ActionDefinitionError(
                        f"runtime action tool is unavailable: {name}"
                    )
                schema = getattr(tool, "args_schema", None)
                fields = (
                    getattr(schema, "model_fields", {}) if schema is not None else {}
                )
                unexpected = (
                    sorted(set(step.get("arguments", {})) - set(fields))
                    if fields
                    else []
                )
                if unexpected:
                    raise ActionDefinitionError(
                        f"runtime tool arguments do not match {name}: {', '.join(unexpected)}"
                    )
                missing = sorted(
                    field_name
                    for field_name, field in fields.items()
                    if field.is_required()
                    and field_name not in step.get("arguments", {})
                )
                if missing:
                    raise ActionDefinitionError(
                        f"runtime tool arguments are missing for {name}: {', '.join(missing)}"
                    )
            elif step_type == "resolver" and "resolve_host_identity" not in self.tools:
                raise ActionDefinitionError(
                    "runtime action resolver is unavailable: resolve_host_identity"
                )
            for key in ("steps", "then", "else"):
                if key in step:
                    self._validate_runtime_steps(step[key])

    # Execute a validated deterministic action definition and render its result.
    # Tool arguments and references are resolved from the action environment before use.
    async def execute(
        self,
        route_plan: list[dict[str, Any]],
        *,
        language: str,
        context: Mapping[str, object] | None = None,
    ) -> ActionExecutionResult:
        action_ids = tuple(
            str(item.get("action_id") or item.get("path_id") or "")
            for item in route_plan
        )
        actions = [self.actions.get(action_id) for action_id in action_ids]
        if not action_ids or any(action is None for action in actions):
            return ActionExecutionResult(
                "failed", "", action_ids, (), "action_not_found"
            )
        if len(actions) > 1 and any(
            not bool(action.get("composable", False)) for action in actions if action
        ):
            return ActionExecutionResult(
                "clarification",
                "The matched actions cannot be executed together. Please split the request.",
                action_ids,
                (),
                "actions_not_composable",
            )
        answers: list[str] = []
        trace: list[dict[str, Any]] = []
        try:
            for plan_item, action in zip(route_plan, actions):
                assert action is not None
                slots = dict(plan_item.get("slots", {}))
                missing = [
                    name
                    for name, spec in action.get("slots", {}).items()
                    if isinstance(spec, dict)
                    and spec.get("required", False)
                    and not slots.get(name)
                    and "default" not in spec
                ]
                if missing:
                    raise ActionClarification("missing slots: " + ", ".join(missing))
                for name, spec in action.get("slots", {}).items():
                    if (
                        name not in slots
                        and isinstance(spec, dict)
                        and "default" in spec
                    ):
                        slots[name] = spec["default"]
                answer, action_trace = await self._execute_action(
                    action,
                    slots=slots,
                    language=language,
                    context=context or {},
                )
                answers.append(answer)
                trace.extend(action_trace)
        except ActionClarification as exc:
            return ActionExecutionResult(
                "clarification", str(exc), action_ids, tuple(trace), type(exc).__name__
            )
        except Exception as exc:
            logger.exception(
                "ACTION_EXECUTION_FAILED action_ids=%s error_type=%s",
                list(action_ids),
                type(exc).__name__,
            )
            return ActionExecutionResult(
                "failed", "", action_ids, tuple(trace), type(exc).__name__
            )
        return ActionExecutionResult(
            "completed",
            "\n\n".join(answer for answer in answers if answer),
            action_ids,
            tuple(trace),
        )

    # Execute action.
    async def _execute_action(
        self,
        action: dict[str, Any],
        *,
        slots: dict[str, Any],
        language: str,
        context: Mapping[str, object],
    ) -> tuple[str, list[dict[str, Any]]]:
        limits = action.get("limits") if isinstance(action.get("limits"), dict) else {}
        environment: dict[str, object] = {
            "slots": slots,
            "context": {**context, "language": language},
            "steps": {},
            "vars": {},
        }
        budget = {
            "tool_calls": 0,
            "max_tool_calls": int(limits.get("max_tool_calls", 16)),
        }
        timeout = float(limits.get("timeout_seconds", 60.0))
        trace: list[dict[str, Any]] = []
        await asyncio.wait_for(
            self._execute_steps(
                action["steps"],
                environment=environment,
                budget=budget,
                trace=trace,
                action_id=str(action["action_id"]),
            ),
            timeout=timeout,
        )
        answer = resolve_value(action["result"]["source"], environment)
        if not isinstance(answer, str):
            answer = json.dumps(answer, ensure_ascii=False, indent=2, default=str)
        return answer, trace

    # Execute steps.
    async def _execute_steps(
        self,
        raw_steps: object,
        *,
        environment: dict[str, object],
        budget: dict[str, int],
        trace: list[dict[str, Any]],
        action_id: str,
    ) -> None:
        steps_output = environment["steps"]
        assert isinstance(steps_output, dict)
        for raw_step in _sequence(raw_steps, label="action steps"):
            step = _mapping(raw_step, label="action step")
            step_id = str(step["id"])
            step_type = str(step["type"])
            started = time.perf_counter()
            status = "completed"
            try:
                result = await self._execute_step(
                    step,
                    environment=environment,
                    budget=budget,
                    trace=trace,
                    action_id=action_id,
                )
                steps_output[step_id] = result
            except Exception:
                status = "failed"
                raise
            finally:
                event = {
                    "action_id": action_id,
                    "step_id": step_id,
                    "step_type": step_type,
                    "tool": str(step.get("tool", "")),
                    "argument_keys": sorted(step.get("arguments", {})),
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                }
                trace.append(event)
                logger.info("ACTION_STEP %s", json.dumps(event, sort_keys=True))

    # Interpret one validated action step against the current result environment.
    # Tool calls, selection, transformation, and rendering share the same reference
    # rules.
    async def _execute_step(
        self,
        step: dict[str, Any],
        *,
        environment: dict[str, object],
        budget: dict[str, int],
        trace: list[dict[str, Any]],
        action_id: str,
    ) -> object:
        step_type = str(step["type"])
        if step_type == "tool":
            return await self._invoke_tool(step, environment=environment, budget=budget)
        if step_type == "llm":
            evidence = resolve_value(step.get("evidence", {}), environment)
            if not isinstance(evidence, (dict, list)):
                raise ActionExecutionError(
                    "llm step evidence must resolve to a mapping or list"
                )
            return await self._invoke_tool(
                step,
                environment=environment,
                budget=budget,
                injected_arguments={"action_evidence": evidence},
            )
        if step_type == "resolver":
            candidate = resolve_value(
                step.get("arguments", {}).get("candidate"), environment
            )
            resolver_step = {
                "tool": "resolve_host_identity",
                "arguments": {"query": candidate, "from_text": False},
            }
            result = await self._invoke_tool(
                resolver_step, environment=environment, budget=budget
            )
            if not isinstance(result, dict) or result.get("status") != "verified":
                status = (
                    str(result.get("status", "")) if isinstance(result, dict) else ""
                )
                behavior = str(
                    step.get("on_not_found", "fail")
                    if status in {"not_found", "absent"}
                    else step.get("on_ambiguous", "clarify")
                )
                if behavior == "clarify":
                    raise ActionClarification(
                        "Target identity is missing or ambiguous."
                    )
                raise ActionExecutionError("canonical_asset_resolution_failed")
            return result
        if step_type == "transform":
            source = resolve_value(step.get("input"), environment)
            arguments = resolve_value(step.get("arguments", {}), environment)
            return _transform(str(step.get("operation")), source, dict(arguments))
        if step_type == "renderer":
            arguments = resolve_value(step.get("arguments", {}), environment)
            return {"output": _render(str(step.get("renderer")), dict(arguments))}
        if step_type == "branch":
            branch = (
                step.get("then", [])
                if _condition(step.get("when"), environment)
                else step.get("else", [])
            )
            nested = {**environment, "steps": dict(environment["steps"])}
            await self._execute_steps(
                branch,
                environment=nested,
                budget=budget,
                trace=trace,
                action_id=action_id,
            )
            return {"steps": nested["steps"]}
        if step_type == "parallel":

            # Run the requested value.
            async def run(raw: object) -> dict[str, object]:
                nested = {**environment, "steps": dict(environment["steps"])}
                await self._execute_steps(
                    [raw],
                    environment=nested,
                    budget=budget,
                    trace=trace,
                    action_id=action_id,
                )
                return dict(nested["steps"])

            return {
                "steps": await asyncio.gather(
                    *(run(item) for item in step.get("steps", []))
                )
            }
        if step_type == "foreach":
            items = resolve_value(step.get("input"), environment)
            if not isinstance(items, list):
                raise ActionExecutionError("foreach input is not a list")
            maximum = int(step.get("max_items", 1))
            if len(items) > maximum:
                raise ActionExecutionError("foreach input exceeds max_items")
            variable = str(step.get("as", "item"))
            outputs = []
            for item in items:
                nested = {
                    **environment,
                    "steps": dict(environment["steps"]),
                    "vars": {**dict(environment.get("vars", {})), variable: item},
                }
                await self._execute_steps(
                    step.get("steps", []),
                    environment=nested,
                    budget=budget,
                    trace=trace,
                    action_id=action_id,
                )
                outputs.append(nested["steps"])
            return {"items": outputs}
        if step_type == "clarify":
            raise ActionClarification(
                str(step.get("message", "Additional input is required."))
            )
        if step_type == "fail":
            raise ActionExecutionError(str(step.get("error", "action_failed")))
        raise ActionExecutionError(f"unsupported action step: {step_type}")

    # Invoke tool.
    async def _invoke_tool(
        self,
        step: Mapping[str, object],
        *,
        environment: Mapping[str, object],
        budget: dict[str, int],
        injected_arguments: Mapping[str, object] | None = None,
    ) -> object:
        budget["tool_calls"] += 1
        if budget["tool_calls"] > budget["max_tool_calls"]:
            raise ActionExecutionError("action tool call budget exceeded")
        name = str(step.get("tool", ""))
        tool = self.tools.get(name)
        if tool is None:
            raise ActionExecutionError(f"action tool is unavailable: {name}")
        arguments = resolve_value(step.get("arguments", {}), environment)
        if not isinstance(arguments, dict):
            raise ActionExecutionError(
                "action tool arguments must resolve to a mapping"
            )
        if injected_arguments:
            arguments = {**arguments, **dict(injected_arguments)}
        return _decoded(await tool.ainvoke(arguments))
