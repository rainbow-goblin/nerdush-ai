# Extended identity transition

The canonical topology2 records remain the source of truth. Entity references,
locator postings and scope postings are derived within the existing
GraphIndexes bundle. The existing E0 and query_infrastructure interface stay
in place. The approved transition consists of two source releases.

## Release A: declarations and indexes

`identity.entities` in YAML/schema.yml maps an indexed record collection path
to key operands, named scope operands, stability and named locator namespaces.
Kind names come from that same schema's traversal. Operands read declared
static fields and enclosing collection keys; Live evaluation is unavailable.

An exact reference contains version, kind, scope and key. A native reference
omits generation only when every declared key and scope component is present.
Other references include the graph generation. Missing evidence retains the
canonical record with a generation-local collection address. Component types,
case and boundaries are preserved. Equal references may point to several
canonical records; resolution returns ambiguity instead of merging them.

Repository.resolve_entity_identity accepts an exact reference or typed
locators, optional scope constraints and explicit locator namespaces. Host
compatibility uses the same published evidence with its existing freshness
rules. Identity alone does not grant SSH/SNMP/NETCONF transport access.

## Independent placement and worker lifecycle

Kubernetes Cluster, API Node and Host have separate identity. Host may be a
physical machine or VM; Node remains addressable without a Host match. VM to
hypervisor/cloud-resource links require confirmed source evidence. Bare
metal, virtual, cloud, mixed and unknown placement use the same mechanism.

Node to Host associations, membership and roles represent observations. They
may change while a native Node identity remains the same. A new UID creates a
different API object even when its name is reused. Adding/removing a worker
changes the next published graph, and a removed registration alone does not
prove destruction of its machine. Source gaps, stale observations, confirmed
removal and contradictory evidence retain their distinct existing provenance.
Known observation times do not invent an exact unobserved replacement time.

## Main configuration contract for later API integrations

- topology.collectors.gcp / kubernetes enable the installed collectors.
- topology.gcp.connections names access configurations, credentials references,
  organization IDs and project discovery/include/exclude scopes. Connection
  names are not resource identities. Explicit projects may be used when an
  organization is unavailable. Partial listing/access is coverage, not absence.
- Organization domain_aliases are optional operator-declared search aliases.
  They do not replace native organization/project IDs or DNS network context.
- topology.kubernetes.clusters uses a persistent cluster key independent of
  placement, kubeconfig context, endpoint and credentials. A recreated cluster
  receives a new key. Namespace filters constrain collection coverage;
  cluster-scoped resources such as Node have their own actual access coverage.
- Workers are discovered through the API, not enumerated or permanently bound
  to Host in config.yml. Credentials remain in external credential/kubeconfig
  files; existing paths.base_dir resolves relative paths.
- Local DNS retains network_discovery.networks[].dns_domains / dns_servers.
  Cloud DNS zones use their actual project and network context when connected.

These settings are a future integration contract. Active settings and loaders
are introduced only with an installed collector that consumes them.

## Release B: consumers and new persisted references

Query consumers, explicit external Cypher references and newly persisted
selection/history references use the typed contract in 1.1.55. Preserve Cypher Node.uid,
DISTINCT, grouping and old result shapes. Exercise write/outbox/archive/read,
restart and re-resolution. Historical observations never become current facts
merely because an equally named resource exists.

`infra.entityRef(node)` returns an exact reference. `CALL topology.resolveIdentity`
resolves a reference or explicit kind/namespace/scope locators against the query's
pinned generation. Catalog discovery exposes the actual YAML identity rules.
Returned Node rows keep their old shape; reference sidecars preserve identities
and original generations through retained selections. Default previews hide
these technical anchors. Scalar cells carry an identity only where their reads
identify a single candidate of that kind; explicit Node collections retain all.

In 1.1.56 the pure resolver also accepts row expressions. Prefer server-side
composition to copying opaque references through model text:

```cypher
MATCH (p:Port)
WITH infra.entityRef(p) AS ref
CALL topology.resolveIdentity(ref) YIELD row
RETURN row.status AS status, row.entity_kind AS entity_kind, row.reference AS reference
```

The same composition works after `topology.result` restores a retained Node.
Other procedure arguments remain constants or parameters. Resolver discovery
declares optional `row_fields`; project scalar fields for a human display profile.
Validation and final rendering use the same actual row view.

In 1.1.57 sparse resolver outcomes keep the schema-declared optional fields in
that inner view, even when the current record only has status/generation and an
empty candidate list. Missing optional values remain unknown. Mixed wrapper and
inner fields are still invalid. Ordinary presentation hides `entity:v1:` values;
these are internal identifiers, not browser links.

For an explicitly requested exact scalar identifier, use the existing fact
binding instead of transcribing a source value into model prose:

```yaml
content:
  facts:
    - result_ref: "<original retained result_ref>"
      key: rows.0.reference
      label: Technical ID
      requested: true
      display: code
presentation:
  include_rows: false
```

The renderer reads that scalar verbatim, preserves evidence provenance and does
not create a table just because a fact references its result. An explicit ID
table uses the original reference column with `show_references: true`.

Archived reference previews include `topology_reference_coverage`. An incomplete
preview cannot establish that a Port or other entity is absent from the passport.
Read `get_conversation_segment(view="passport")` and follow its `next_cursor`
until `complete` to enumerate all retained identities. Message/event cursors
remain independent. Reference pages include the stored identity even when
current topology is unavailable. Omitted large resolution details are marked
explicitly. This read contract does not change persisted passport format v3.

Final selections stamp their source references into the canonical assistant
message transaction. Host UUID/serial evidence is captured at query time, not
looked up from today's same-named replacement during archival. Stored IDs can
be archived while topology is unavailable. Unobserved names in prose remain
unverified locators. Passport, active-window and archive-job format is v3;
canonical/search passport namespaces are v3 and no v2 passport reader is added.

## Deployment and addressable conversation reset

Stop application intake and every writer/worker before updating and cleaning.
Use the maintenance CLI in the same configured Python environment, from the
repository root. Relative runtime paths still resolve through paths.base_dir.

```bash
PYTHONPATH=sources python sources/scripts/reset_conversation_memory.py --config sources/config.yml --all --dry-run
PYTHONPATH=sources python sources/scripts/reset_conversation_memory.py --config sources/config.yml --all --apply --writers-stopped
```

The default is inspection. Review discovered conversations/checkpoint threads,
key counts and queued-job counts. Apply removes known conversation categories
in sessions/memory/vectors, configured saved selections and turn receipts.
Old/current passport namespaces and session manifests are included. Checkpoints
are deleted through the installed saver's thread API for discovered threads.
Known archive/extraction/finalization/projection jobs, attempts, completion
markers and leases are retired before deleting their source data. Unknown
outbox job families and unrelated infrastructure/cache keys are preserved.
Persona preferences are preserved. Search postings follow deletion of their
owned documents; shared DBs and search namespaces are not flushed.

Restart a consistent 1.1.55 application/worker version after cleanup. An old
paging/Details reference remains expired. For rollback, stop writers, use this
maintenance CLI to discard incompatible new conversations, restore the prior
source/config version and restart with new sessions. Deployment and actual
cleanup are operator actions, not effects of publishing either source release.

The user permits deleting old conversations. At deployment, stop old writers
and workers, addressably remove old sessions and their archives, selections,
checkpoints, conversation vectors and queued jobs, then restart a consistent
application/worker version. Shared Redis databases must not be flushed. Source
release publication and actual deployment/cleanup are distinct operations.

## Verification and rollback

The 1.1.53 baseline passed 159 focused identity/index/Cypher tests. An offline
64-host, two-port fixture fixes the legacy reference-index fingerprint. Before
evaluating changes, tolerances were set to 1.35x index-build time, 1.25x peak
traced memory and 1.30x lookup time. Compare the same input population; a newly
discovered real host may legitimately make a formerly unique name ambiguous.

Each release uses the existing full CI. Targeted regressions run during work.
Release A rollback restores the previous source and rebuilds the resident graph.
Release B rollback may discard incompatible new conversations and start fresh.
Live TestBridge requires an explicitly requested run against a deployed bot.
