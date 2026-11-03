# Organizations and native graph domains

Nerdush is the technical application root. Each configured organization owns
an independent topology2 repository, generation, source connections and query
result store. They share one conversational AgentService/LangGraph, the existing
Redis clients, persistence outbox, segment manager and registered tool interfaces.
Evogene is the first configured organization.

```mermaid
flowchart TD
  N[Nerdush] --> E[Evogene]
  N --> O[Additional organization]
  T[Configured Telegram chats] --> E
  E --> I[Infrastructure]
  E --> G[GCP]
  E --> K[Kubernetes]
  I --> H[Canonical Host assets]
  I --> S[Scoped networks]
  G --> P[Projects and native resources]
  K --> C[Clusters and native objects]
  C -->|Exact reference| P
  P -->|Exact reference| H
  C -->|Exact reference| H
```

The diagram describes ownership, not a second serialized inventory. A resident
Snapshot belongs to exactly one Organization. Existing query/storage paths
(`hosts`, `monitoring_targets`, `subnets`, DNS records) remain intact; `organization`,
`gcp` and `kubernetes` extend the same schema. There is no move or copy of assets.
The application-level organization map is the level above these snapshots.
A chat's graph dump exports its selected snapshot, with a `scope` envelope naming
the platform and organization. It does not expose another organization's graph,
chat bindings, credentials or connection settings.

## Configuration and access

`sources/config.yml` owns `organizations.<immutable-id>`:

- `name` and `attributes` carry display metadata, domains and operator labels.
- `telegram.allowed_chat_ids` explicitly binds group **and private** chats.
  The existing global `telegram.allowed_user_ids` remains an additional check.
  Empty organization chat lists grant no access; a chat cannot belong to two
  organizations. Global chat bindings must be empty when organizations exist.
- `conversation_namespace` is the immutable existing history namespace.
  Evogene deliberately uses `telegram`; additional organizations default to
  their own immutable IDs. Namespaces must be unique. Do not change an existing
  namespace or reassign chats to migrate history: that requires a separately
  planned history/access migration.
- `network_domains` declares independent LAN, VRF, VPC or overlay address spaces.
- `infrastructure` owns the existing typed source settings. Evogene explicitly
  selects `use_global_configuration: true`, preserving operator values and
  deployed source paths. Only one organization can own that configuration.
  Other organizations supply their own `checkmk`, `topology`, optional
  `network_discovery` and `dns_resolution`; they never inherit Evogene's inputs.

Remote sources/tools require explicit organization inventory input, runtime
inventory and lock paths. Runtime outputs/locks must not overlap. Use a separate
directory per organization, preserving the established `ansible-hosts` and
`.ansible-hosts.lock` basenames. Relative paths resolve against `paths.base_dir`;
YAML catalogue paths resolve against the configuration file directory.
Declare the transport/credential paths for the new sources explicitly and keep
credentials outside graph metadata. Missing DNS/discovery configurations are
disabled. Additional cloud-only source configurations are not active until an
installed collector consumes them.

The application binds the organization before commands, normal messages and
callbacks run. Agent requests validate the thread namespace; background archive,
extraction and finalization jobs restore it from their existing thread IDs.
Queries and user text cannot switch that binding. Unscoped multi-organization
service calls fail. Local operator tools accept `--organization`; a sole
organization remains the default. This does not authorize any live command.

No Redis cleanup or history rewrite is required. Existing Evogene session,
passport, checkpoint and archive keys remain unchanged. New source/probe cache
prefixes include the organization and configured routing scope; old cache entries
are left to their existing TTL/janitor policy. Source refreshes stage and publish
per organization; one failed organization does not discard another's generation.

## Graph and identity contracts

| Record | Identity and behavior |
|---|---|
| Organization | Immutable configured ID; internal boundary, distinct from a GCP organization resource |
| Host | Existing asset allocation and generation stability; no new asset registry |
| NetworkDomain | Organization-local immutable routing domain ID |
| Subnet | Exact record key plus organization/network domain; CIDR remains a locator |
| GcpProject | Exact project number, scoped to the internal organization |
| GcpResource | Full provider resource name plus native object ID; missing native ID remains generation-bound |
| KubernetesCluster | Configured immutable cluster incarnation ID; a recreated cluster receives a new ID |
| KubernetesObject | Organization, cluster ID and metadata.uid; name/namespace/kind are locators |

`identity.context` adds organization scope to the existing EntityIndex. There is
no canonical `entities` collection. Native objects remain valid without Host
ancestry. Same names or UIDs in different scopes stay separate; duplicate exact
evidence within one scope remains ambiguous. Missing native evidence retains a
generation-bound collection reference instead of inventing a stable identity.

The YAML `reference_links` contract derives adjacency in the same generation's
GraphIndexes. `REPRESENTS_HOST`, `IN_PROJECT`, `RESOURCE_PARENT`, `HOSTED_ON`,
`OWNED_BY` and `SCHEDULED_ON` consume exact entity references. Foreign, stale,
missing or ambiguous references remain unresolved and report issues. Kubernetes
owner/scheduling links must retain the same cluster scope. Link construction
never uses matching display names, addresses or shared paths as identity proof.

Organization/native records reuse source-owned raw extensions, SourceMetadata,
SourceCoverage and Resolution. Native canonical field origins use the `$record`
branch. Selected observation times propagate into query evidence; graph publish
time and Kubernetes resourceVersion do not become observation times.

## Network membership

`topology.network_domain_id` declares the routing scope of the existing
infrastructure inputs. Host/Interface `network_domain_id` may explicitly narrow
or override that context. `network_discovery.networks[].network_domain_id` must
name a declared organization domain and match the local probe execution scope.
The present local scanner does not claim access to arbitrary VRFs/VPCs.

Configured roots and source-identified native networks remain Subnet records.
An interface prefix alone does not create a global network or populate
`Interface.network_id`. Unlisted Docker/bridge/loopback prefixes remain fully
available on interfaces and source evidence. This incorporates the relevant
configured-subnet work from PR #149.

Cypher IN_SUBNET, typed identity, SemanticView and the compact overview retain
the routing domain and exact network identity. Equal CIDRs in separate domains
do not join. Missing routing scope remains unresolved unless a direct configured
network reference supplies the binding. Equally specific ambiguous management
subnets do not select an arbitrary first match.

## Current integration boundary

This release implements organization isolation and the native GCP/Kubernetes
schema, identity, reference, provenance and coverage contracts. **It does not
install GCP or Kubernetes API collectors, credentials or connections.** Their
default acquisition state is `not_configured`; empty native queries therefore
report incomplete source coverage instead of proving that no resources exist.
Infrastructure queries remain independent of those optional source gaps.

Future API integration must extend the existing registered collectors and
`query_infrastructure`, populate the declared native records, and retain coverage,
applicability, conflicts and original observation times. See the
[existing transition contract](extended-identity-transition.md).

Native identity references:
[Kubernetes object names and UIDs](https://kubernetes.io/docs/concepts/overview/working-with-objects/names/),
[Google Cloud Asset resource format](https://docs.cloud.google.com/asset-inventory/docs/reference/rest/v1/Asset).
