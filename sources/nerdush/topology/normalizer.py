"""Compile collector observations into one ready-for-use canonical graph."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .graph import build_canonical_graph

OBSERVATION_SOURCES = (
    "checkmk",
    "checkmk_config",
    "network_config",
    "nmap",
    "nvdct",
    "ansible_inventory",
    "service_probes",
    "pfsense_config",
    "ansible_facts",
    "source_status",
)


# Produce hosts for versioned topology queries.
def _hosts(value: Mapping[str, Any] | None) -> Mapping[str, Mapping[str, Any]]:
    hosts = (value or {}).get("hosts")
    return hosts if isinstance(hosts, Mapping) else {}


class TopologyNormalizer:
    """Read immutable source observations and build the canonical graph.

    Collectors own only their source document. The normalizer is the sole place
    where those documents are reconciled, deduplicated and converted into the
    graph consumed by tools and the LLM-facing projections.
    """

    # Initialize TopologyNormalizer from the supplied settings and collaborators.
    def __init__(self, repository: Any) -> None:
        self.repository = repository

    # Normalize run.
    async def normalize_run(
        self,
        run_id: str,
        *,
        source_status: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        observations = {
            source: await self.repository.get_observation(run_id, source)
            for source in OBSERVATION_SOURCES
        }
        checkmk = observations["checkmk"]
        if checkmk is None:
            raise LookupError(
                f"cannot normalize discovery run {run_id}: checkmk observation missing"
            )
        recorded_status = observations["source_status"]
        effective_status = (
            dict(source_status)
            if source_status is not None
            else dict(recorded_status or {})
        )
        return build_canonical_graph(
            checkmk=checkmk,
            checkmk_config=observations["checkmk_config"],
            configured_networks=(observations["network_config"] or {}).get(
                "networks", []
            ),
            nmap=observations["nmap"],
            nvdct=observations["nvdct"],
            inventory_hosts=_hosts(observations["ansible_inventory"]),
            ansible_facts=_hosts(observations["ansible_facts"]),
            service_probes=_hosts(observations["service_probes"]),
            pfsense_configs=_hosts(observations["pfsense_config"]),
            source_status=effective_status,
        )
