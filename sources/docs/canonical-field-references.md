# Canonical field references

Schema 26 extends lossless, conditional storage aliases. Public Python, GET and
Cypher paths retain their names, types and cardinalities. References are internal
record state; ordinary query results contain the resolved values.

## Scope

The migration covers shared network fields in `hardware.ports`,
`network.aggregates` and `network.interfaces`, exact server/chassis/CPU/memory
facts in `SemanticHost`, original Mount fields in `SemanticNfsMount`, and exact
PCI/vendor/model facts in `SemanticGpu`. Other entities keep their existing
ownership. Equal strings or numeric values do not establish entity identity.

The schema owns two declarations:

* `storage_aliases` on a record kind maps compatible historical fields to paths
  in a declared target kind.
* `storage_links` binds owner-local record maps using the **same collection key**
  and explicit identity context. The shipped rule requires equal name, kind,
  source context and SNMP index in the same Host.

The Aggregate rule also requires equal source context and SNMP index, the same
Host/key and `Interface.kind=aggregate`. These declarative endpoint constraints
only control storage sharing; they do not remove records or their independent
values from queries. Aggregate-specific LACP observations remain on Aggregate.

An alias can declare ordered fallback paths ending in the same field, such as
`hardware.server.model` followed by `hardware.chassis.model`. The first nonempty
immutable leaf supplies the candidate. Equality is checked afterward: a later
matching value cannot override a different present primary value. Model and
serial select their leaves independently. The semantic builder's existing
server/chassis selection behavior is preserved.

SemanticNfsMount references exact equal `source`, `source_path` and `source_host`
values on its own Mount. Parsed authority/type and paths derived from the source
string remain computed. Trimming or parsing differences never overwrite a Mount.

DnsNameBinding can share equal addresses/lookup keys with the same exact
DnsResolution target only when that resolution names one candidate asset: its
owner. Binding timestamps, expiry and completeness stay independent. Compaction
copies changed owner spines and commits them with the other references only
after the cancellation check. A changed or missing target detaches old values.

ConfiguredRelation has a schema-declared source condition `relation=dns_record`.
Only its exact name/address operands reference the provider's own immutable
ConfiguredDnsRecord. Resolver observations and active host usage are separate
records and never replaced by this reference. Other configuration relationships
retain their independently derived operands. Target record classes are checked.

All public semantic projection classes and ConfiguredRelation are generated from
the schema. Historical constructors remain usable, including the keyword-only
configured_relations argument on SemanticView. Unchanged immutable host name/group
tuples are reused directly; mutable Host headers are not followed by a pinned view.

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

Graph dump format **10** uses compact canonical hosts, including aggregate
references. An aliased Port can contain:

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
old expanded records and format-9/10 aliases. Compact imports validate the declared
source, exact owner/key, field names, target existence and identity context,
then restore typed objects and internal links without mutating the input.
Aliases with simultaneous stored values, foreign keys or undeclared fields are
rejected. Versions before 1.1.40 do not understand Aggregate references in
format 10; callers needing the old JSON shape can use the expanded export API.
The additional DNS/configuration links in schema 26 are internal references;
their existing JSON representation expands them, so dump format 10 is unchanged.

## Model-facing contract

The generated type catalogue publishes `shared_when_equal` on every declared
shared field and explains `first_present` fallback priority. Owner-local rule
summaries name the canonical target, key/context match and target-role guard.
Detailed schema responses retain the structured `storage_alias_of` and
`storage_alias_conditional` metadata. Historical fields, all query aliases and
conflicting values remain queryable. No question classifier, semantic veto or
usefulness filter selects fields in code; answer guidance remains in YAML.

The complete reviewed model surface and retained-data rationale are recorded in
`deduplication-audit.md` and `deduplication-audit.yml`. They are documentation and
contract checks, not runtime visibility policies.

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

The schema-26 audit also replays the 67-host format-10 capture from 1.1.40.
All graph/semantic values, ten Cypher and three GET selections remain exact,
including the original compact wire representation. Additional regressions
cover unique DNS owners, detached old values, source-role guards, mismatched
configured/observed DNS answers, generated view constructors and complete audit
coverage. The transient metric adapters retain every source occurrence.
