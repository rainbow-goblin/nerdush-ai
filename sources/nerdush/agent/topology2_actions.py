"""The existing NLP action IDs executed exclusively against topology2."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from nerdush.topology2.repository import Topology2Repository

from .presentation import AnswerContent, AnswerDraft, Presentation


def host_query(
    *,
    root: str = "hosts",
    names: list[str] | None = None,
    resources: bool = False,
    components: bool = False,
) -> dict:
    predicate = "WHERE h.name IN (SELECT unnest(?::VARCHAR[]))" if names else ""
    parameters = [names] if names else []
    selected = f"SELECT h.* FROM {root} h {predicate}"
    owners = f"SELECT h.ref FROM ({selected}) h"
    columns = "h.name AS host, l.state, l.plugin_output AS output, coalesce(l.data_state, 'not_collected') AS data_state"
    joins = "LEFT JOIN host_live l ON l.ref = h.ref"
    if resources:
        columns += (
            ", h.hardware.memory.usable_bytes AS ram_bytes"
            ", h.hardware.cpu.model AS cpu_model"
            ", h.hardware.cpu.sockets * h.hardware.cpu.cores_per_socket AS cpu_cores"
            ", h.hardware.cpu.sockets * h.hardware.cpu.cores_per_socket * h.hardware.cpu.threads_per_core AS cpu_threads"
            ", h.hardware.cpu.vcpus"
            ", cardinality(h.hardware.disks) AS inventoried_disks"
            ", cardinality(h.storage.zfs) AS inventoried_zfs_pools"
            ", cardinality(h.hardware.gpus) AS inventoried_gpus"
        )
    if components:
        owners += f" UNION SELECT h.hardware.memory.ref FROM ({selected}) h WHERE h.hardware.memory IS NOT NULL"
        owners += f" UNION SELECT h.hardware.cpu.ref FROM ({selected}) h WHERE h.hardware.cpu IS NOT NULL"
        columns += ", m.mem_used_percent, m.data_state AS memory_data_state, c.util AS cpu_used_percent, c.data_state AS cpu_data_state"
        joins += " LEFT JOIN memory_live m ON m.ref = h.hardware.memory.ref LEFT JOIN cpu_live c ON c.ref = h.hardware.cpu.ref"
    # Each UNION arm has its own occurrence of the same positional parameter.
    copies = 1 + (2 if components else 0)
    query = {
        "operation": "query",
        "live": {"sql": owners, "parameters": parameters * copies},
        "sql": f"SELECT {columns} FROM ({selected}) h {joins} ORDER BY h.name",
        "parameters": parameters,
        "summaries": {
            "availability": {
                "sql": "SELECT data_state, count(*) AS owners FROM host_live GROUP BY data_state"
            }
        },
    }
    if resources:
        query["summaries"]["resources"] = {
            "sql": f"SELECT count(*) AS inputs, count(h.hardware.memory.usable_bytes) AS known, count(*)-count(h.hardware.memory.usable_bytes) AS unknown, sum(h.hardware.memory.usable_bytes) AS ram_bytes FROM ({selected}) h",
            "parameters": parameters,
        }
    return query


def critical_query(
    *,
    root: str = "hosts",
    names: list[str] | None = None,
    predicate: str = "l.state = 2",
) -> dict:
    selected = f"SELECT s.* FROM service s JOIN {root} h ON h.ref = s.host_ref"
    parameters = []
    if names:
        selected += " WHERE h.name IN (SELECT unnest(?::VARCHAR[]))"
        parameters = [names]
    return {
        "operation": "query",
        "live": {"sql": f"SELECT ref FROM ({selected}) s", "parameters": parameters},
        "sql": f"SELECT s.checkmk_host_name AS host, s.checkmk_description AS service, l.state, l.plugin_output AS output, coalesce(l.data_state,'not_collected') AS data_state FROM ({selected}) s LEFT JOIN service_live l ON l.ref=s.ref WHERE {predicate} ORDER BY host, service",
        "parameters": parameters,
        "summaries": {
            "availability": {
                "sql": "SELECT data_state, count(*) AS services FROM service_live GROUP BY data_state"
            }
        },
    }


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
                # Summary and critical-service rows share one set of observations.
                query = critical_query()
                query["live"]["sql"] += (
                    " UNION SELECT ref FROM hosts UNION SELECT ref FROM monitoring_targets"
                )
                query["summaries"]["hosts"] = {
                    "sql": "SELECT data_state, state, count(*) AS hosts FROM host_live GROUP BY data_state, state"
                }
                queries.append(query)
                if self.repository.snapshot.monitoring_targets:
                    caveats.append(
                        "Service coverage is limited to registered topology2 hosts; monitoring-only targets have no services branch."
                    )
            elif action == "host_group_report":
                selector = str(slots.get("selector", "")).strip()
                if selector == "monitoring.host_state":
                    query = host_query(
                        root="(SELECT ref, name FROM hosts UNION ALL SELECT ref, name FROM monitoring_targets)"
                    )
                    queries.append(query)
                else:
                    predicates = {
                        "monitoring.service_state": "TRUE",
                        "monitoring.problem_service": "l.state <> 0",
                        "monitoring.acknowledged": "l.acknowledged = 1",
                        "monitoring.downtime": "l.scheduled_downtime_depth > 0",
                    }
                    if selector not in predicates:
                        raise ValueError("unsupported_topology2_selector")
                    queries.append(critical_query(predicate=predicates[selector]))
                    if self.repository.snapshot.monitoring_targets:
                        caveats.append(
                            "Service coverage is limited to registered topology2 hosts."
                        )
            else:
                queries.append(
                    host_query(
                        names=names,
                        resources=action
                        in {"fleet_resources", "compare_hosts", "host_status"},
                        components=action in {"compare_hosts", "host_status"},
                    )
                )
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
