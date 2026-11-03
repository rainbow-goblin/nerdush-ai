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
  T[Configured Telegram group] --> E
  U[Telegram user] -->|Membership| E
  U -->|Membership| O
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
- `telegram.allowed_chat_ids` explicitly binds group chats. The sender must also
  have enabled membership in that organization. Empty organization chat lists
  grant no group access; a group cannot belong to two organizations. Private
  chats use the sender's enabled memberships and `/organization` choice.
  Global chat bindings must be empty when organizations exist.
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
callbacks run. Agent requests validate membership, chat and thread namespace; background archive,
extraction and finalization jobs restore it from their existing thread IDs.
Queries and user text cannot switch that binding. Unscoped multi-organization
service calls fail. Local operator tools accept `--organization`; a sole
organization remains the default. This does not authorize any live command.

No Redis cleanup or history rewrite is required. Existing Evogene session,
passport, checkpoint and archive keys remain unchanged. New source/probe cache
prefixes include the organization and configured routing scope; old cache entries
are left to their existing TTL/janitor policy. Source refreshes stage and publish
per organization; one failed organization does not discard another's generation.

## Users and profiles

`telegram.users` is the canonical configured user registry, keyed by the numeric
Telegram user ID. Do not use usernames as identities or infer memberships from
profile text, email/domain names or professional roles. One user can have several
memberships without duplicating their common profile. This is a temporary
membership allowlist, not an RBAC or account-management system.
The new user registry requires configured organizations; it cannot enable the
legacy unscoped access mode by leaving the organization map empty.

```yaml
telegram:
  users:
    123456789:  # Example ID: replace with a verified Telegram user ID.
      enabled: true
      profile:
        name: Example operator
        language: ru
        timezone: Asia/Jerusalem
        background: [Linux, FreeBSD, Ansible, ZFS]
        preferences: [Concise technical explanations]
      memberships:
        evogene:
          enabled: true
          position: Infrastructure engineer
          team: IT
          responsibilities: [Server infrastructure, storage]
          context: Supports the company's on-premises infrastructure.
        another-org: {}  # Must also exist under organizations.
```

All profile fields are optional. Disabling a user blocks all new requests;
disabling a membership blocks only that organization. Membership IDs must name
configured organizations. Unknown profile fields and invalid timezones fail
startup validation. The four existing configured users retain Evogene access;
their profiles remain empty until an operator supplies verified information.

| Context | Selection and access |
|---|---|
| Configured group | Fixed organization; sender must be a member |
| Private chat, one membership | Automatic selection |
| Private chat, several memberships | Explicit `/organization` selection stored in the existing SessionRepository |
| Missing or revoked stored selection | Show the selection menu; no data request runs |
| No enabled memberships | Deny access |

The first request without a selection is not executed or replayed: choose an
organization, then send the request. The menu states this explicitly. Switching
organization resumes that organization's separate conversation, persona settings
and retained results; it does not copy history. Existing Evogene keys still use
`telegram:<chat>:<topic>:<user>`. Old persona/paging callbacks remain bound to their
original conversation. Already-running requests keep their captured scope.

Each update rechecks configured membership. Selection callbacks are bound to the
actual Telegram sender and accept only currently enabled memberships. A persisted
preference never grants access. Accepted archive/outbox jobs still restore their
trusted original scope after membership revocation, so history can finish
committing; new AgentService requests are blocked before history/model/tool use.

The current user's common profile, selected membership and organization attributes
enter the existing E0 dynamic system context. Other users and memberships are
excluded. Explicit requests and manual `/persona` choices take precedence over
profile preferences. Job titles and profile notes neither grant permissions nor
prove infrastructure facts. LLM interpretation remains responsible for meaning;
code enforces membership and typed scope. Profiles are not graph records or
checkpoint/history fields and are not copied to operational knowledge. Existing
prompt diagnostics can include this request context under their configured
logging/retention policy; do not put secrets in profile text.

Legacy single-organization configs with `allowed_user_ids` are converted in memory
to memberships of that sole organization. There is no file, Redis or history
rewrite. Supplying both nonempty `users` and `allowed_user_ids` is rejected;
legacy flat allowlists with several organizations require explicit memberships.
Old private-chat bindings may remain in an operator config but do not choose a
multi-membership user's private scope. For new configs, list groups only.

Evogene's `attributes.domains` records `evo.corp`, `evogrid.internal`,
`evogene.secure` and `evogene.host` as operator-supplied context. They are not
ownership verification, DNS lookup results, access rules or routing domains.
No public/internal or active/retired classification is inferred in this release.

## Graph and identity contracts

Graph dumps retain the canonical Snapshot `network_domain_id` along with their
record roots. Restoring and reindexing a dump therefore preserves inherited
Interface-to-Subnet membership, including unknown scope and overlapping CIDRs
in distinct domains. Reverse indexes are still derived; there is no per-host
duplication of the default. Older dumps that omitted this field require their
original configured routing context; the exporter cannot infer it from addresses.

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
