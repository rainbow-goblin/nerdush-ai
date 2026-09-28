"""Check source-backed numeric claims before publishing an infrastructure answer.

Only claims with an unambiguous source and meaning are checked. Unknown prose
and unrelated numbers are left alone; a disagreement replaces the answer with
the complete, deterministic inventory rather than editing model prose.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


_TRANSCEIVER_REQUEST = re.compile(
    r"\b(?:gbics?|transceivers?|xcvrs?|sfp|qsfp|оптик[аиуы]|трансивер[а-я]*)\b",
    re.I,
)
_TOTAL_CLAIM = re.compile(
    r"\b(\d+)\s+(?:installed\s+|установленн[а-я]*\s+)?"
    r"(?:transceivers?|gbics?|xcvrs?|трансивер[а-я]*|модул[а-я]*)\b",
    re.I,
)
_ASSET_COUNT = re.compile(
    r"\b(\d+)\s+(?:hosts?|devices?|хост[а-я]*|устройств[а-я]*)\b", re.I
)


@dataclass(frozen=True, slots=True)
class TransceiverInventory:
    host: str
    observed_at: str
    modules: tuple[tuple[str, str, str], ...]

    # Produce counts for the agent's evidence workflow.
    @property
    def counts(self) -> Counter[str]:
        return Counter(kind for _, kind, _ in self.modules)


@dataclass(frozen=True, slots=True)
class InventorySelection:
    selector: str
    columns: tuple[str, ...]
    rows: tuple[tuple[object, ...], ...]

    # Count the requested value.
    @property
    def count(self) -> int:
        return len(self.rows)


# Produce walk modules for the agent's evidence workflow.
def _walk_modules(value: object) -> Iterable[Mapping[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _walk_modules(item)
    elif isinstance(value, dict):
        if re.fullmatch(r"Xcvr\s+\d+", str(value.get("name", "")), re.I):
            yield value
        for key in ("chassis-module", "chassis-sub-module", "chassis-sub-sub-module"):
            if key in value:
                yield from _walk_modules(value[key])


# Produce inventory for the agent's evidence workflow.
def _inventory(entry: object) -> TransceiverInventory | None:
    if (
        getattr(entry, "name", None) != "get_junos_chassis"
        or getattr(entry, "status", None) != "ok"
    ):
        return None
    try:
        payload = json.loads(entry.payload)
        chassis = payload["data"]["chassis-inventory"]["chassis"]
    except (TypeError, ValueError, KeyError):
        return None
    modules = tuple(
        (
            str(item["name"]),
            str(item["description"]),
            str(item.get("serial-number") or ""),
        )
        for item in _walk_modules(chassis)
        if item.get("name") and item.get("description")
    )
    if not modules:
        return None
    return TransceiverInventory(
        host=str(payload.get("host") or ""),
        observed_at=str(payload.get("collected_at") or ""),
        modules=modules,
    )


# Check wrong quantity for the agent's evidence workflow.
def _wrong_quantity(answer: str, inventory: TransceiverInventory) -> bool:
    if any(
        int(match) != len(inventory.modules) for match in _TOTAL_CLAIM.findall(answer)
    ):
        return True

    # Check numbers attached to a known type, in prose and in Quantity tables.
    for kind, expected in inventory.counts.items():
        name = re.escape(kind)
        prose = re.compile(r"(?<!\d)(\d+)\s*[×x]\s*" + name + r"(?![\w+-])", re.I)
        summary = "\n".join(
            line for line in answer.splitlines() if re.search(r"\btotal\s*:", line, re.I)
        )
        if summary and any(int(value) != expected for value in prose.findall(summary)):
            return True
        if re.search(r"\|\s*Quantity\s*\|", answer, re.I):
            table = re.compile(r"\|\s*" + name + r"\s*\|\s*(\d+)\s*\|", re.I)
            quantities = [int(value) for value in table.findall(answer)]
            if quantities and sum(quantities) != expected:
                return True
        elif not summary:
            quantities = [int(value) for value in prose.findall(answer)]
            if quantities and sum(quantities) != expected:
                return True
    return False


# Produce verified inventory for the agent's evidence workflow.
def _verified_inventory(inventory: TransceiverInventory) -> str:
    lines = [
        f"**{inventory.host}: {len(inventory.modules)} transceivers** "
        "(Junos NETCONF chassis inventory).",
        "",
        "| Type | Quantity |",
        "|---|---:|",
        *(f"| {kind} | {quantity} |" for kind, quantity in sorted(inventory.counts.items())),
        "",
        "| Component | Type | Serial |",
        "|---|---|---|",
        *(f"| {name} | {kind} | {serial or '—'} |" for name, kind, serial in inventory.modules),
    ]
    if inventory.observed_at:
        lines.extend(("", f"NETCONF collected at: {inventory.observed_at}."))
    return "\n".join(lines)


# Produce selection for the agent's evidence workflow.
def _selection(entry: object) -> InventorySelection | None:
    if getattr(entry, "name", None) not in {"get_network_inventory", "query_infrastructure"}:
        return None
    if getattr(entry, "status", None) != "ok":
        return None
    try:
        payload = json.loads(entry.payload)
    except (TypeError, ValueError):
        return None
    if payload.get("source_tool") == "get_network_inventory":
        payload = payload.get("result")
    if not isinstance(payload, dict) or payload.get("view") != "summary":
        return None
    selector = str(payload.get("selector") or entry.arguments.get("selector") or "")
    coverage = payload.get("coverage") or {}
    hosts = payload.get("hosts") or {}
    if (
        not selector.startswith("group:")
        or coverage.get("complete") is not True
        or payload.get("next_offset") is not None
        or not isinstance(hosts, dict)
        or hosts.get("format") != "table-v1"
    ):
        return None
    columns = hosts.get("columns")
    rows = hosts.get("rows")
    if (
        not isinstance(columns, list)
        or "canonical_host" not in columns
        or not isinstance(rows, list)
        or payload.get("available_hosts") != len(rows)
        or any(not isinstance(row, list) or len(row) != len(columns) for row in rows)
    ):
        return None
    return InventorySelection(selector, tuple(columns), tuple(tuple(row) for row in rows))


# Produce verified selection for the agent's evidence workflow.
def _verified_selection(selection: InventorySelection) -> str:
    names = selection.columns.index("canonical_host")
    ip = selection.columns.index("primary_ip") if "primary_ip" in selection.columns else None
    model = selection.columns.index("model") if "model" in selection.columns else None
    fields = ["Host"]
    if ip is not None:
        fields.append("IP address")
    if model is not None:
        fields.append("Model")
    lines = [
        f"**{selection.selector}: {selection.count} hosts** (complete inventory selection).",
        "",
        "| " + " | ".join(fields) + " |",
        "|" + "---|" * len(fields),
    ]
    for row in selection.rows:
        values = [row[names]]
        if ip is not None:
            values.append(row[ip])
        if model is not None:
            values.append(row[model])
        rendered = (
            str(value).replace("|", "\\|") if value is not None else "—"
            for value in values
        )
        lines.append("| " + " | ".join(rendered) + " |")
    return "\n".join(lines)


def _listed_hosts(answer: str) -> Counter[str] | None:
    """Read explicit device/host table cells; never infer membership from prose."""

    lines = answer.splitlines()
    for index, line in enumerate(lines[:-1]):
        if not line.lstrip().startswith("|"):
            continue
        headings = [cell.strip().casefold() for cell in line.strip().strip("|").split("|")]
        if not headings or headings[0] not in {"host", "device", "хост", "устройство"}:
            continue
        separator = lines[index + 1].strip().strip("|").split("|")
        if len(separator) != len(headings) or not all(
            re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in separator
        ):
            continue
        host_columns = (
            range(len(headings))
            if all(head in {"host", "device", "хост", "устройство"} for head in headings)
            else range(1)
        )
        listed: Counter[str] = Counter()
        for row in lines[index + 2:]:
            if not row.lstrip().startswith("|"):
                break
            cells = [cell.strip().strip("*`") for cell in row.strip().strip("|").split("|")]
            if len(cells) != len(headings):
                return None
            for column in host_columns:
                if cells[column] and cells[column] not in {"—", "-"}:
                    listed[cells[column].casefold()] += 1
        return listed or None
    return None


# Check wrong group members for the agent's evidence workflow.
def _wrong_group_members(answer: str, selection: InventorySelection) -> bool:
    listed = _listed_hosts(answer)
    if listed is None:
        return False
    position = selection.columns.index("canonical_host")
    expected = Counter(str(row[position]).casefold() for row in selection.rows)
    return listed != expected


def verify_numeric_answer(
    question: str, answer: str, entries: Iterable[object]
) -> tuple[str, bool]:
    """Return a source-derived replacement only for a proven numeric mismatch."""

    records = list(entries)
    if _TRANSCEIVER_REQUEST.search(question):
        inventories = [
            inventory for entry in records if (inventory := _inventory(entry))
        ]
        # Ambiguous multi-device evidence must not be assigned to a single switch.
        if len(inventories) == 1 and _wrong_quantity(answer, inventories[0]):
            return _verified_inventory(inventories[0]), True

    selections = [selection for entry in records if (selection := _selection(entry))]
    if selections and all(
        selection.selector == selections[0].selector
        and selection.rows == selections[0].rows
        for selection in selections
    ):
        selected = selections[0]
        group_name = selected.selector.partition(":")[2].replace("_", " ").casefold()
        if group_name in question.replace("_", " ").casefold():
            claims = [int(value) for value in _ASSET_COUNT.findall(answer)]
            if (claims and any(value != selected.count for value in claims)) or (
                re.search(r"\b(?:all|every|все|всех)\b", question, re.I)
                and _wrong_group_members(answer, selected)
            ):
                return _verified_selection(selected), True
    return answer, False
