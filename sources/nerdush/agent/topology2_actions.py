"""The existing NLP action IDs executed exclusively against topology2."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from nerdush.topology2.repository import Topology2Repository
from .presentation import AnswerContent, AnswerDraft, Presentation


def path(value: str) -> dict:
    return {"path": value}


def op(name: str, *args: dict) -> dict:
    return {"op": name, "args": list(args)}


def literal(value: object) -> dict:
    return {"literal": value}


def host_query(*, root: str = "hosts", names: list[str] | None = None) -> dict:
    query = {
        "operation": "query",
        "from": {"root": root, "as": "h"},
        "select": [
            {"name": "host", "value": path("h.name")},
            {"name": "state", "value": path("h.live.state")},
            {"name": "output", "value": path("h.live.plugin_output")},
        ],
    }
    if names:
        query["pre_where"] = op("in", path("h.name"), literal(names))
    return query


def critical_query(
    *, root: str = "hosts", names: list[str] | None = None, actionable: bool = False
) -> dict:
    query = host_query(root=root, names=names)
    query["joins"] = [{"from": {"path": "h.services"}, "as": "s", "type": "inner"}]
    query["select"] = [
        {"name": "host", "value": path("h.name")},
        {"name": "service", "value": path("s.checkmk_description")},
        {"name": "state", "value": path("s.live.state")},
        {"name": "output", "value": path("s.live.plugin_output")},
    ]
    predicates = [op("eq", path("s.live.state"), literal(2))]
    if actionable:
        predicates.extend(
            [
                op("eq", path("s.live.hard_state"), literal(2)),
                op("eq", path("s.live.acknowledged"), literal(0)),
                op("eq", path("s.live.scheduled_downtime_depth"), literal(0)),
            ]
        )
    query["where"] = (
        predicates[0] if len(predicates) == 1 else {"op": "and", "args": predicates}
    )
    return query


class Topology2Actions:
    def __init__(
        self, repository: Topology2Repository, query: Callable[[dict], Awaitable[dict]]
    ) -> None:
        self.repository, self.query = repository, query

    async def execute(self, plan: list[dict], *, language: str) -> AnswerDraft:
        refs, caveats = [], []
        for item in plan:
            action, slots = item.get("action_id"), item.get("slots", {})
            if action not in {
                "monitoring_summary",
                "host_status",
                "host_logs_today",
                "compare_hosts",
                "host_group_report",
                "fleet_resources",
            }:
                raise ValueError("unsupported_topology2_action")
            names = []
            for key in ("host", "host_a", "host_b"):
                if key not in slots:
                    continue
                assets = self.repository.resolve_reference(str(slots[key]))
                if len(assets) != 1:
                    message = {
                        "ru": "Нужно уточнить хост: ",
                        "he": "נדרש זיהוי מדויק של המארח: ",
                    }.get(language, "Host reference needs clarification: ")
                    caveats.append(message + str(slots[key]))
                    return AnswerDraft(content=AnswerContent(caveats=caveats))
                names.append(self.repository.snapshot.hosts[assets[0]].name)
            if action == "host_logs_today":
                caveats.append(
                    {
                        "ru": "Логи за сегодня пока отсутствуют в topology2.",
                        "he": "יומני היום אינם זמינים ב-topology2.",
                    }.get(language, "Today's logs are not available in topology2.")
                )
                continue
            queries = []
            if action == "monitoring_summary":
                for root in ("hosts", "monitoring_targets"):
                    summary = host_query(root=root)
                    summary.pop("select")
                    summary["group_by"] = [
                        {"name": "state", "value": path("h.live.state")}
                    ]
                    summary["aggregates"] = [{"name": "hosts", "op": "count"}]
                    queries.append(summary)
                queries.append(critical_query())
                if self.repository.snapshot.monitoring_targets:
                    caveats.append(
                        "Service coverage is limited to registered topology2 hosts; monitoring-only targets have no services branch."
                    )
            else:
                query = host_query(names=names)
                if action in {"fleet_resources", "compare_hosts", "host_status"}:
                    query["select"].extend(
                        [
                            {
                                "name": "ram_bytes",
                                "value": path("h.hardware.memory.usable_bytes"),
                            },
                            {"name": "cpu", "value": path("h.hardware.cpu")},
                            {"name": "storage", "value": path("h.storage")},
                            {"name": "gpu", "value": path("h.hardware.gpus")},
                        ]
                    )
                if action in {"compare_hosts", "host_status"}:
                    query["select"].extend(
                        [
                            {
                                "name": "memory_live",
                                "value": path("h.hardware.memory.live"),
                            },
                            {"name": "cpu_live", "value": path("h.hardware.cpu.live")},
                        ]
                    )
                if action == "host_group_report":
                    selector = str(slots.get("selector", "")).strip()
                    for root in ("hosts", "monitoring_targets"):
                        if selector == "monitoring.host_state":
                            queries.append(host_query(root=root))
                            continue
                        if root == "monitoring_targets":
                            if self.repository.snapshot.monitoring_targets:
                                caveats.append(
                                    "Service coverage is limited to registered topology2 hosts."
                                )
                            continue
                        selected = critical_query(root=root)
                        if selector == "monitoring.service_state":
                            selected.pop("where")
                        elif selector == "monitoring.problem_service":
                            selected["where"] = op(
                                "ne", path("s.live.state"), literal(0)
                            )
                        elif selector == "monitoring.acknowledged":
                            selected["where"] = op(
                                "eq", path("s.live.acknowledged"), literal(1)
                            )
                        elif selector == "monitoring.downtime":
                            selected["where"] = op(
                                "gt",
                                path("s.live.scheduled_downtime_depth"),
                                literal(0),
                            )
                        else:
                            raise ValueError("unsupported_topology2_selector")
                        queries.append(selected)
                else:
                    queries.append(query)
            for query in queries:
                result = await self.query(query)
                if result.get("error"):
                    caveats.append("topology2: " + str(result["error"]))
                elif result.get("result_ref"):
                    refs.append(result["result_ref"])
                if not result.get("query_complete", False):
                    caveats.append("topology2: incomplete query coverage")
        return AnswerDraft(
            content=AnswerContent(caveats=caveats),
            presentation=Presentation(kind="table", result_refs=refs),
        )
