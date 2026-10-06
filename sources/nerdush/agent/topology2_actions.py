"""Execute compiled NLP actions through resident topology and direct socket queries."""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from nerdush.topology2.repository import Topology2Repository

from .presentation import AnswerContent, AnswerDraft, Presentation


def host_query(*, names: list[str] | None = None, resources: bool = False, **unused) -> dict:
    """Select host facts directly; missing components remain nullable."""
    columns = "name AS host"
    if resources:
        columns += (", hardware.memory.usable_bytes AS ram_bytes, hardware.cpu.model AS cpu_model"
                    ", hardware.cpu.sockets * hardware.cpu.cores_per_socket AS cpu_cores"
                    ", hardware.cpu.sockets * hardware.cpu.cores_per_socket * hardware.cpu.threads_per_core AS cpu_threads"
                    ", hardware.cpu.vcpus AS vcpus, len(hardware.disks) AS inventoried_disks"
                    ", len(storage.zfs) AS inventoried_zfs_pools, len(hardware.gpus) AS inventoried_gpus")
    lines = ["GET hosts", "Columns: " + columns]
    if names:
        lines.extend("Filter: name = " + json.dumps(name, ensure_ascii=False) for name in names)
        lines.append("Or: " + str(len(names)))
    lines.append("OrderBy: name")
    return {"query": "\n".join(lines)}


def monitoring_query(*, names: list[str] | None = None, selector: str = "monitoring.host_state") -> str:
    """Let the monitoring core select current observations without graph hydration."""
    hosts = selector == "monitoring.host_state"
    lines = ["GET hosts" if hosts else "GET services",
             "Columns: name state last_state_change plugin_output" if hosts else
             "Columns: host_name description state last_state_change plugin_output"]
    if names:
        if any("\n" in name or "\r" in name for name in names):
            raise ValueError("invalid_monitoring_host_name")
        lines.extend(f"Filter: {'name' if hosts else 'host_name'} = {name}" for name in names)
        lines.append("Or: " + str(len(names)))
    filters = {"monitoring.service_state": None, "monitoring.problem_service": "state != 0",
               "monitoring.acknowledged": "acknowledged = 1", "monitoring.downtime": "scheduled_downtime_depth > 0",
               "monitoring.host_state": None}
    if selector not in filters:
        raise ValueError("unsupported_topology_selector")
    if filters[selector]:
        lines.append("Filter: " + filters[selector])
    return "\n".join(lines)


class Topology2Actions:
    """Preserve existing action IDs while separating static inventory from live state."""
    def __init__(self, repository: Topology2Repository, query: Callable[[dict], Awaitable[dict]],
                 problems: Callable[..., Awaitable[dict]] | None = None,
                 live: Callable[[str], Awaitable[dict]] | None = None) -> None:
        """Share the existing query/result services rather than introducing collectors."""
        self.repository, self.query, self.problems, self.live = repository, query, problems, live

    async def execute(self, plan: list[dict], *, language: str) -> AnswerDraft:
        """Resolve identities once and retain all successful and partial source results."""
        refs, caveats = [], []
        def retain(result):
            """Keep successful rows and disclose source errors independently."""
            if result.get("error"):
                caveats.append(str(result["error"]))
            if result.get("result_ref"):
                refs.append(result["result_ref"])
            if not result.get("query_complete", False) and not result.get("error"):
                caveats.append("Incomplete source coverage.")
        for item in plan:
            action, slots = item.get("action_id"), item.get("slots", {})
            if action not in {"monitoring_summary", "host_status", "host_logs_today", "compare_hosts", "host_group_report", "fleet_resources"}:
                raise ValueError("unsupported_topology_action")
            names = []
            for key in ("host", "host_a", "host_b"):
                if key not in slots:
                    continue
                identity = await self.repository.resolve_host_identity(str(slots[key]))
                if identity.get("status") != "verified":
                    caveats.append({"ru": "Хост не найден или неоднозначен: ", "he": "המארח לא נמצא או אינו חד משמעי: "}.get(language, "Host is unknown or ambiguous: ") + str(slots[key]))
                    return AnswerDraft(content=AnswerContent(caveats=caveats))
                names.append(identity["canonical_name"])
            selector = str(slots.get("selector", ""))
            if action == "host_logs_today":
                caveats.append({"ru": "Логи за сегодня пока отсутствуют в topology.", "he": "יומני היום אינם זמינים ב-topology."}.get(language, "Today's logs are not available in topology."))
                continue
            if action == "monitoring_summary" or (action == "host_group_report" and selector == "monitoring.problem_service"):
                if self.problems:
                    retain(await self.problems(**({"host": names[0]} if names else {})))
                elif self.live:
                    retain(await self.live(monitoring_query(names=names, selector="monitoring.problem_service")))
                else:
                    caveats.append("Live monitoring tools are disabled.")
            elif action == "host_status":
                # A reachability question requests the host observation, not its inventory.
                if self.live:
                    retain(await self.live(monitoring_query(names=names)))
                else:
                    caveats.append("Live monitoring tools are disabled; host state was not checked: " + ", ".join(names))
            elif action == "host_group_report":
                if self.live:
                    retain(await self.live(monitoring_query(names=names, selector=selector)))
                else:
                    caveats.append("Live monitoring tools are disabled.")
            else:
                # Monitoring-only objects may lack static inventory; report that gap.
                retain(await self.query(host_query(names=names, resources=True)))
                if action == "compare_hosts":
                    if self.live:
                        retain(await self.live(monitoring_query(names=names)))
                    else:
                        caveats.append("Live monitoring tools are disabled.")
        return AnswerDraft(content=AnswerContent(caveats=caveats), presentation=Presentation(
            kind="auto", purpose="overview", result_refs=refs))
