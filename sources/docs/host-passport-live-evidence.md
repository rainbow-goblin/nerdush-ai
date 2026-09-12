# Host passport and mandatory live evidence

## Purpose

Nerdush answers infrastructure questions from two complementary kinds of data:

- durable facts, collected by discovery and stored with the object;
- volatile facts, collected from an authoritative live source when the request needs them.

A missing volatile value is never evidence that the value does not exist.

## Names

| Product term | Current implementation | Responsibility |
| --- | --- | --- |
| Infrastructure map | topology graph | Global nodes, edges, dependencies and topology adjacency. |
| Host passport | host card | Complete record for one object: durable facts, access capabilities and declared live-data branches. |
| Collection planner | CollectorRegistry | Maps requested information to passport branches and installed read-only collectors. |
| Collector catalogue | internal tools | Implementations for Check_MK, SSH, NETCONF, pfSense and network probes. |
| Evidence field registry | PathRegistry | Canonical, fine-grained evidence fields used by projections and comparisons. |
| Evidence resolver | EvidenceResolver | Fetches and validates a requested projection of registered evidence fields. |
| Evidence journal | request-local tool state | Results for the current request: evidence IDs, timestamps, provenance, errors and parts. |
| Context assembler | ContextBroker | Selects a compact passport projection and evidence payloads for a model context window. |
| Dialogue orchestrator | LangGraph service | Orders target resolution, mandatory collection, analysis, validation and persistence. |

There are deliberately two registries with different scopes:

- the Collection Planner answers: **which collector must be run for this request and this object?**
- the Evidence Field Registry answers: **which exact fields can be projected from collected evidence?**

They must share names and status semantics, but they must not be forced into one class.

## Host passport contract

A host passport is complete by structure, not by the presence of every value. Every branch has one of these states:

- `value`: durable or previously observed fact, with source and confirmation time;
- `fetch`: volatile fact with one or more declared authoritative collectors;
- `not_applicable`: the fact cannot exist for this object;
- `not_implemented`: a collector has not yet been implemented.

A `fetch` branch additionally declares:

- `data_path`: stable name of the requested dynamic data;
- `collection_policy: mandatory_when_requested`;
- one or more bounded read-only collector candidates;
- fixed safe arguments and freshness expectations.

The passport contains:

1. identity and aliases;
2. platform, operating system, hardware and storage facts;
3. topology and management membership;
4. verified access capabilities;
5. the dynamic-data manifest.

The model receives a relevant projection of the passport. The complete passport remains available to the runtime.

## Mandatory live-data rule

For every dynamic information need:

1. resolve the target to a canonical passport;
2. merge deterministic requirements from the user request with any additional requirements produced by request understanding;
3. use the Collection Planner to select matching passport `fetch` branches;
4. invoke the declared collector from runtime code;
5. retain the outcome in the Evidence Journal;
6. use the Evidence Field Registry only when a field-level projection or comparison is needed;
7. load every required evidence part while it remains available;
8. permit a final answer only when each required need is present, not applicable, or has a terminal collection failure.

The model may add information needs. It cannot skip a collector chosen by the planner or turn a missing value into an absence claim. Explicit requests for raw log lines use `logs.system.lines`; anomaly searches use `logs.system.anomalies`, so an aggregate cannot silently substitute for requested records.

## Examples

### ZFS datasets on node2

```text
Request: show datasets on node2
Target: node2 -> Linux host passport
Information need: zfs
Passport branch: volatile.zfs_datasets
Collection contract: zfs.datasets -> get_linux_zfs(view=datasets)
Result: live SSH output becomes E15; the model receives E15 or its complete parts
```

### Network RCA between worker4-hpc and ex4550-01

```text
Infrastructure map: identifies the candidate path and adjacent interfaces
Passports: identify Linux and Junos collection capabilities
Information needs: current state, history, network path, interface health and logs
Collection planner: selects Check_MK, SSH, NETCONF and probe calls
Evidence journal: records every result and unread part
Context assembler: supplies topology, live counters, probe result and relevant logs
```

## Migration

1. Keep the existing full host-card representation and expose it as the Host Passport API.
2. Ensure every `volatile.*` branch declares a stable `data_path` and mandatory collection policy.
3. Keep every installed dynamic collector reachable through a passport branch.
4. Merge deterministic explicit requirements with LLM-produced information needs; known dynamic requests never depend on an LLM omission.
5. Retire `_MANDATORY_INSPECTION_HINTS` and `live_sections` as their call sites move to Collection Planner rules.
6. Keep `PathRegistry/EvidenceResolver` for precise projections; align their freshness, provenance and terminal-status vocabulary with the Collection Planner.
7. Run the mandatory collection wave before the model/tool loop and expose terminal collector failures as evidence.
