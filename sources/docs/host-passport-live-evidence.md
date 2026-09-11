# Host passport and live evidence contract

## Purpose

Nerdush answers infrastructure questions from two complementary kinds of data:

- durable facts, collected by discovery and stored with the object;
- volatile facts, collected from an authoritative live source when the request needs them.

A missing volatile value is never evidence that the value does not exist.

## Names

| Product term | Current implementation | Responsibility |
| --- | --- | --- |
| Infrastructure map | topology graph | Global nodes, edges, dependencies and topology adjacency. |
| Host passport | host card | Complete, structured record for one object. It contains durable facts and the declared ways to obtain volatile facts. |
| Data catalogue | PathRegistry | Canonical names for facts, applicability, authoritative provider, freshness and completeness rules. |
| Collector catalogue | internal tools | Read-only implementations for Check_MK, SSH, NETCONF, pfSense and network probes. |
| Mandatory data collector | EvidenceResolver | Ensures the requested catalogue paths are fresh and complete; it invokes collectors, not the model. |
| Evidence journal | request-local tool state | Results for the current request, including evidence IDs, timestamps, provenance, errors and parts. |
| Context assembler | ContextBroker | Selects a compact passport projection and evidence payloads for a model context window. |
| Dialogue orchestrator | LangGraph service | Orders target resolution, mandatory collection, analysis, validation and persistence. |

`PathRegistry` remains the code-level compatibility name during migration. It is the single Data Catalogue; a second capability registry must not be introduced.

## Host passport contract

A host passport is complete by structure, not by the presence of every value. Every branch has one of these states:

- `value`: durable or previously observed fact, with source and confirmation time;
- `fetch`: volatile fact with one or more declared authoritative collectors;
- `not_applicable`: the fact cannot exist for this object;
- `not_implemented`: a collector has not yet been implemented.

The passport contains:

1. identity and aliases;
2. platform, operating system, hardware and storage facts;
3. topology and management membership;
4. verified access capabilities;
5. a dynamic-data manifest: named facts, allowed collectors, fixed arguments, freshness and completeness expectations.

The model receives a relevant projection of the passport. The complete passport remains available to the runtime.

## Mandatory live-data rule

For every requested dynamic data path:

1. resolve the target to a canonical passport;
2. bind the path in the Data Catalogue;
3. validate applicability using the passport;
4. reuse evidence only when it is complete and inside its freshness bound;
5. otherwise invoke the passport-declared authoritative collector;
6. load every required evidence part while it remains available;
7. permit a final answer only when each required path is present, not applicable, or has a terminal collection failure.

The model may request additional paths, but it cannot skip a required collector or turn a missing value into an absence claim.

## Examples

### ZFS datasets on node2

```text
Request: show datasets on node2
Required paths:
  linux.zfs.datasets
  linux.zfs.pools.status
Passport: node2 is Linux; SSH collection is declared
Catalogue: linux.zfs.datasets -> get_linux_zfs(view=datasets)
Result: live SSH output becomes E15; the model receives E15 or its complete parts
```

### Network RCA between worker4-hpc and ex4550-01

```text
Infrastructure map: identifies the candidate path and adjacent interfaces
Passports: identify Linux and Junos capabilities
Required paths:
  checkmk.host.state
  topology.path
  linux.network.interfaces
  juniper.interfaces.counters
  network.path_probe
  linux.logs.system
Mandatory collector: executes independent paths in parallel and records evidence
Context assembler: supplies topology, live counters, probe result and relevant logs
```

## Migration

1. Keep the existing full host-card representation and expose it as the Host Passport contract.
2. Move each existing `volatile.*` branch into the Data Catalogue with the same collector declaration.
3. Replace `_MANDATORY_INSPECTION_HINTS` and `live_sections` with catalogue-driven requirements.
4. Extend `EvidenceResolver.resolve()` into `ensure()`, which performs freshness, collection, pagination and terminal coverage checks.
5. Register every current dynamic collector by platform. Unsupported branches remain explicit `not_implemented`; they never silently disappear.
6. Make `collect_evidence` call `ensure()` before the model/tool loop.
