# Canonical field references

Schema 24 adds lossless, conditional storage aliases. Public Python, GET and
Cypher paths retain their names, types and cardinalities. References are internal
record state; ordinary query results contain the resolved values.

## Scope

The first migration covers shared network fields in `hardware.ports` and
`network.interfaces`, exact server/CPU/memory facts in `SemanticHost`, and exact
PCI/vendor/model facts in `SemanticGpu`. Other entities keep their existing
ownership. Equal strings or numeric values do not establish entity identity.

The schema owns two declarations:

* `storage_aliases` on a record kind maps compatible historical fields to paths
  in a declared target kind.
* `storage_links` binds owner-local record maps using the **same collection key**
  and explicit identity context. The shipped rule requires equal name, kind,
  source context and SNMP index in the same Host.

Only equal typed values are shared. Missing source fields remain missing.
Conflicting values retain their own slots. Physical, logical,
per-family and aggregate fields remain distinct; no new Port/Interface objects
are inferred from names, MACs or matching values.

Normalized per-source patches, original evidence, coverage and field origins
remain separate. A canonical alias is not a second source observation. Derived
counts, normalized dimensions and summaries remain generation-local computed
values; direct immutable branch facts use references where declared and equal.

## Generations and updates

Binding creates a new source record and copies the changed parent spine. Existing
readers retain their old record and target. Replacing a canonical Interface
rechecks identity **and values** before rebinding. A changed target value detaches
the corresponding Port field, retaining its selected value and provenance. The
ordinary source merger remains responsible for changing observations. If the
target disappears or loses its identity context, previous values are detached
and retained. Storage compaction never updates observations or field origins.

Semantic aliases pin the immutable **leaf owner**, such as Cpu or Memory. They
do not follow a mutable Host/Hardware parent into a later branch replacement.
Dataclass replacement detaches aliases into ordinary values; copying a complete
graph retains target sharing through deepcopy's memo.

Schema validation rejects unknown/private paths, incompatible types or units,
mutable leaf owners, cyclic field/record dependencies, and multiple binding rules
for one source collection. No global interning cache retains old generations.

## Dumps and compatibility

`to_mapping(record)` and `as_tree(snapshot)` preserve the expanded compatibility
representation. `compact=True` enables reference encoding when the entire owner
is available; a standalone Port expands rather than emitting a dangling link.

Graph dump format **9** uses compact canonical hosts. An aliased Port can contain:

```json
{
  "driver": "mlx5_core",
  "$field_aliases": {
    "target": ["network", "interfaces", "eno2"],
    "fields": ["name", "mac", "speed_mbps", "mtu"]
  }
}
```

The path is relative to that Host and consists of literal tokens. Dots and
slashes in interface/observation keys are never split. Source patches/raw records
are not compacted into canonical aliases.

`from_mapping(Host, mapping)` and `from_mapping(Snapshot, root)` accept both the
old expanded records and format-9 aliases. Compact imports validate the declared
source, exact owner/key, field names, target existence and identity context,
then restore typed objects and internal links without mutating the input.
Aliases with simultaneous stored values, foreign keys or undeclared fields are
rejected. Older application versions do not understand format 9; callers needing
the old JSON shape can use the expanded export API.

## Verification

`tests/test_topology2_field_references.py` exercises old-path reads, Cypher
filters/aggregation, owner/context separation, conflicts, missing fields,
multiple MTU/MAC meanings, dataclass copying/replacement, pinned views,
cancellation and compact/expanded dump restoration.

An isolated baseline/candidate replay of the supplied 66-host graph compared all
expanded graph values, all semantic views and ten Cypher selections. Both yielded
451 ports and 241 LLDP observations. The expanded root and semantic hashes matched
exactly, including after a compact dump round trip. That graph bound 4,955 Port
fields across 451 pairs. Raw/source evidence dominates the export size; this
migration does not claim a large archive-size or latency improvement.
