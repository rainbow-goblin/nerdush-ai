# Kubernetes inventory

Kubernetes is a read-only domain collector in the existing topology2 pipeline.
It uses the official Python Kubernetes client and the configured kubeconfig
context. `kubectl` is not a runtime dependency. The same organization-scoped
repository, identity index, generated schema, `query_infrastructure` tool and E0
conversation handle Kubernetes objects alongside infrastructure records.

## First connection

The supplied operator configuration keeps `topology.collectors.kubernetes: false`.
The prepared selector for Evogene's `evogene-k8s` cluster points to
`/opt/nerdush/credentials/kubeconfig`, with all namespaces selected and that file's
`current-context`. A configured path, installed dependency or visible credential
file does not enable the collector. Review the manual diagnostic below before
opting in.

### Enable and disable

For the shipped Evogene configuration, the acquisition switch is in
`sources/config.yml`:

```yaml
topology:
  collectors:
    kubernetes: false
```

Keep `false` to block every registered Kubernetes acquisition path: application
startup, full static refresh, dedicated polls and `freshness="live"` queries.
Set it to `true` to enable those paths after reviewing credentials, scope and
the resulting data. Manual diagnostics and exports do not change this switch.
Settings are loaded once: apply either change through the established deployment
script with `restart`, or restart the existing application container after
updating its effective configuration. No image rebuild is required to change
this switch. Editing GitHub or the on-disk YAML alone does not change an already
running process. Do not remove the kubeconfig file as a substitute for disabling
the source; that leaves repeated failed attempts enabled.

`refresh_interval_seconds: 0` disables only dedicated Kubernetes polls. While the
source remains enabled, startup, full refresh and explicit live acquisition can
still read the API. `topology.enabled` is not the Kubernetes master switch.
For an organization using its own topology configuration, change
`organizations.<id>.infrastructure.topology.collectors.kubernetes` instead;
the global switch does not override independent organization settings.
Disabling collection does not delete chat history, saved results or exported
files. Do not wipe Redis to disable a source.

### Prepare the connection

1. Keep your trusted kubeconfig at `/opt/nerdush/credentials/kubeconfig`, outside
   the checkout at `/opt/nerdush/bot/code`. Keep referenced certificate and token
   files under the same private `/opt/nerdush` credential directory, preserving
   their relative paths. `kubeconfig_file` is the absolute path **inside the
   application container**: verify that the existing deployment exposes that
   file and permits the runtime account to read it. An existing parent mount of
   `/opt/nerdush` may already expose the directory; inspect the actual deployment
   before adding a mount. Provision credential mounts read-only through the
   existing operator workflow when needed. Credential plugins must also be
   available inside that runtime.
2. Keep the file's `current-context` or configure an explicit `context` override.
   A missing or unknown selected context produces a sanitized authentication
   failure; the collector never guesses the first context or reads an ambient
   `KUBECONFIG`. To inspect names locally without contacting the API or printing
   credentials, use
   `kubectl --kubeconfig /opt/nerdush/credentials/kubeconfig config get-contexts -o name`.
3. The relevant `sources/config.yml` fields are below. Preserve the other
   collector switches and enrichment settings when changing this configuration:

```yaml
topology:
  collectors:
    kubernetes: false  # Enable explicitly only after reviewing the connection.
  kubernetes:
    clusters:
      evogene-k8s:
        name: Evogene Kubernetes
        kubeconfig_file: /opt/nerdush/credentials/kubeconfig
        # context: exact-context-name  # Optional override of the file's current-context.
        namespaces: []
    refresh_interval_seconds: 60
    request_timeout_seconds: 30
    page_size: 500
    concurrency: 4
```

`evogene-k8s` is an operator-selected immutable cluster ID within the owning
organization. Keep it when renaming the cluster display name, endpoint or
context. Allocate a new ID when replacing the cluster with a new incarnation.
Add more entries to `clusters` for additional contexts. Configure an explicit
override for each additional context in the same file. Configuring the same
file/context selector twice in one organization is rejected.

`namespaces: []` requests the API's all-namespace collections; it requires the
corresponding RBAC permission. For restricted access, use an explicit list such
as `namespaces: [research, pipelines]`. This limits namespaced resource reads.
Cluster-scoped Nodes, Namespaces and PersistentVolumes are still requested
independently; denial of those reads is reported as a coverage gap.
`page_size` controls each API response, not the retained object count: the
collector follows every continuation page. `concurrency` limits concurrent
cluster acquisitions. Each API request uses `request_timeout_seconds`.

Only an organization with
`organizations.<id>.infrastructure.use_global_configuration: true` owns the
top-level `topology` settings; the shipped owner is Evogene. Additional
organizations put their own settings under
`organizations.<id>.infrastructure.topology`. They do not inherit the top-level
kubeconfig or other source connections. See [organization configuration](organizations.md).
An enabled Kubernetes collector also requires the existing `topology.enrichment`
declaration and a configured cluster. Kubernetes collection does not require an
Ansible inventory; independently enabled host collectors/tools retain their own
inventory requirements.

## Dependencies and restart

The authoritative dependency file is `sources/requirements.txt`, which now
includes `kubernetes>=37.0.2,<38`. The existing Dockerfile installs it during
image build; a separate pip-install command in Compose is unnecessary. For a
permanent dependency update, use the existing Compose build configuration and
recreate only the application service after updating the checkout:

```bash
cd /opt/nerdush
docker compose up -d --build --no-deps nerdush-ai
```

This build is a separate operator deployment action. Keeping the collector
disabled does not require it. Ordinary bind-mounted code/configuration updates
continue to use the established restart-only deployment script.

If the operator deliberately uses the existing running container without an
image rebuild, the temporary dependency preparation is:

```bash
docker exec nerdush-ai python3 -m pip install 'kubernetes>=37.0.2,<38'
```

That installation survives a restart but is lost when recreating from an old
image. This feature does not change the Dockerfile, entrypoint or deployment
assets. A restart cannot add a new Docker bind mount: if there is no
existing suitable credential mount, provision its read-only mount separately
through the operator's existing deployment process.

Kubeconfig authentication uses an isolated client configuration with
`persist_config=False`; the collector does not rewrite your file. Client
certificates, tokens and supported credential-provider configuration are handled
by the official client. A kubeconfig `exec` credential plugin requires its helper
executable and authentication prerequisites in that runtime. The configured HTTP
request timeout applies to API requests; it does not limit a credential helper's
execution time. Use your own trusted kubeconfig: a configured credential
plugin can execute a local helper. Do not send tokens, private keys, certificate
data or complete kubeconfig content in Telegram or commit them to Git.

## Manual diagnostic before opt-in

`sources/scripts/check_kubernetes.py` runs independently of the bot. Its offline
plan and `--probe` modes do not load bot settings, start workers, refresh topology,
write kubeconfig or persist cluster records. No `kubectl` executable is required. The resource catalogue
comes from the existing `YAML/enrichment.yml` declaration, not a second registry.

From the host, use the container so network access, credentials and dependencies
match the application runtime. Preview the request plan first:

```bash
docker exec nerdush-ai python3 /opt/nerdush/bot/code/sources/scripts/check_kubernetes.py \
  --kubeconfig /opt/nerdush/credentials/kubeconfig
```

The default mode makes no network requests and does not run credential helpers.
Only when ready, explicitly run the probe:

```bash
docker exec nerdush-ai python3 /opt/nerdush/bot/code/sources/scripts/check_kubernetes.py \
  --kubeconfig /opt/nerdush/credentials/kubeconfig --probe
```

Use `--context exact-context-name` to override the file's `current-context`.
Use repeatable `--namespace research --namespace pipelines` for restricted
namespace access; omission tests all-namespace reads, exactly as `namespaces: []`
does. It does not enumerate namespaces and guess an accessible subset.
Credential plugins are blocked unless explicitly allowed with
`--allow-credential-plugin`; review the trusted helper and its prerequisites
before doing so. TLS verification remains required.

The probe makes GET requests for `/version`, the declared API resource discovery
documents, and one metadata-only list page (`limit=1`) per declared kind and
selected scope. It does not follow continuation tokens or fetch full inventory.
It never requests Secrets, ConfigMaps, logs, exec, metrics or Prometheus. It does
not fall back to full objects if the API cannot provide metadata-only responses.
Metadata itself can include labels and annotations; returned object metadata is
discarded rather than printed or saved. See Kubernetes
[metadata-only fetches](https://kubernetes.io/docs/reference/using-api/api-concepts/#metadata-only-fetches).

The report shows connection outcomes, API support, actual list access per scope,
and the safe fields the collector is configured to retain. It excludes object
names, bodies and credential payloads. Discovery support is not permission;
`/version` success alone also does not prove authentication. Only a successful
list probe establishes that read for the tested credential and scope at that
time. An empty first page still permits a list; it does not establish object
totals or validate Nerdush's projection/publication path. A 403 across all
namespaces does not prove that a named namespace is forbidden.

`--timeout` sets the supervised overall deadline, including credential loading
(default: 60 seconds). `--request-timeout` sets each HTTP request timeout
(default: 5 seconds). Timeout, Ctrl+C or SIGTERM terminates the child process group. It does not retry
indefinitely. Cluster/API failures produce sanitized outcomes rather than raw
exception strings or helper stderr. Running this script never enables the bot's
collector.

The JSON report includes `probe_requested`, `api_requests_attempted` and per-scope
outcomes. Exit codes are `0` for an offline plan or entirely successful probes,
`2` for partial/denied/unsupported reads, `1` for a local or credential failure,
`124` for the overall deadline, `130` for Ctrl+C and `143` for SIGTERM. A nonzero
access result does not change the bot configuration.

### Recommended collection scope

| Data | Practical value | Initial scope |
|---|---|---|
| Nodes | Readiness, conditions, capacity and allocatable resources | Include |
| Pods | Placement, phase, restarts and container failure reasons | Include |
| Deployments, ReplicaSets, StatefulSets, DaemonSets, Jobs, CronJobs | Ownership, desired/available replicas and execution state | Include |
| Namespaces, Services, Ingresses | Isolation and application entry points | Include |
| PVCs, PVs and Pod volume/mount associations | Storage binding, requests and workload dependencies | Include |
| Structured Events | Reason, type, count and occurrence times | Include; retain source times |
| Container requests and limits | Declared resource reservations and ceilings | Include; these are not current usage |
| Measured CPU/RAM and history | Load, trends and capacity planning | Separate later monitoring/Prometheus stage |
| Secret/ConfigMap bodies, environment, commands, logs and exec | Potentially sensitive application payloads | Excluded from this collector and diagnostic |

API support and access do not establish which fields are populated or useful in
this particular cluster. Decide the final collection scope after reviewing the
diagnostic; actual data quality requires a separately authorized collection.

Version 1.1.72 accepts empty Kubernetes label values without removing them.
This fixes the offline reproduction of a canonical validation failure; API
connection success alone still does not establish successful graph publication.
Manual export validates its own canonical records before publishing a file.

## One-off snapshot export

Keep `topology.collectors.kubernetes: false`. `--collect-once` is a separate
explicit manual action, mutually exclusive with `--probe`. It uses the existing
registered collector's projection, pagination and source-evidence mechanisms,
without starting the bot, polling, Redis persistence or an infrastructure refresh.

After deploying this version, run from the host:

```bash
docker exec nerdush-ai python3 /opt/nerdush/bot/code/sources/scripts/check_kubernetes.py \
  --kubeconfig /opt/nerdush/credentials/kubeconfig \
  --collect-once \
  --organization-id evogene --organization-name Evogene --cluster-id evogene-k8s \
  --output /opt/nerdush/diagnostics/kubernetes/snapshot.json \
  --timeout 300 --request-timeout 30
```

The IDs and organization display name are explicit operator-supplied metadata,
matching the prepared Evogene configuration;
they are not inferred from a context name, IP or endpoint. Keep the cluster ID
when changing its display name or connection selector. The output path is inside
the container; retain it on the existing host-backed `/opt/nerdush` deployment
mount. No kubeconfig contents are included in the snapshot.

The default namespace scope is all namespaces, as in the configured source.
Repeat `--namespace NAME` to restrict it. The same explicit context, trusted
credential-plugin option, required TLS verification and supervised timeout
controls apply. `--output` is required; use a path outside the source checkout.
The script creates a private staged file and new private parent directories,
validates the captured canonical data, then publishes the completed JSON
atomically with mode `0600`. It refuses an existing destination rather than
overwriting it. Timeout or interruption during collection does not publish a
new final file. Existing parent-directory permissions are preserved.

The exported data includes all pages of the 14 declared resource kinds, native
UIDs and resolved source links, selected object fields, per-source observation
times and per-kind/namespace coverage. Counts are calculated from all saved
objects. There is no sample limit or silent selection cap. The script does not
load a previous snapshot, so failed scopes have explicit gaps rather than stale
objects or a false complete/empty result. An export with API failures can be
saved as a partial/failed diagnostic snapshot with a nonzero exit code; inspect
coverage before interpreting an empty kind as absent in the cluster.
Exit `2` means a diagnostic snapshot was saved but acquisition is incomplete
(`partial` or `failed`), or a publication warning needs review. For example,
`publication_warning: output_directory_fsync_failed` means a validated file was
published but directory durability could not be confirmed; the report retains
`saved: true` and its path. Exit `1` means export/validation failed before
publication and no new final file was published.

Each complete resource list is consistent with its own API resource version.
Different kinds can have different acquisition times; the file is not an atomic
transaction across every resource in the cluster. The JSON preserves these
times. The summary on stdout reports the file, exact saved counts and outcome;
object bodies remain in the private file. Export does not import records into
the running bot or enable its collector.
Producer metadata records the loaded Nerdush version and fingerprints of the
applied collector declaration and compiled schema. These identify the export
contract; they do not claim a Git revision or a globally simultaneous snapshot.

The useful-field additions include:

- CronJob schedule, explicitly reported time zone, suspend flag and last
  schedule/success times. An absent time zone remains unknown.
- Job active/succeeded/failed counts, requested completions/parallelism and
  start/completion times.
- Service ports, protocols, target ports, node ports and selectors.
- Ingress host/path routes, default backends, service/resource references and
  TLS hostnames. TLS secret names and credential payloads are excluded.

This is a complete export of the declared safe set, not every API kind or every
field available in Kubernetes. It retains the existing exclusions for Secret and
ConfigMap contents, annotations, environment, commands, arguments and Pod logs.
It does not call exec, metrics or Prometheus. Review the snapshot before changing
automatic collection settings.

## Collection and freshness

When `topology.collectors.kubernetes` is enabled, the repository collects
Kubernetes at application startup and during the
existing full static topology refresh. It also schedules Kubernetes-only refreshes
through the existing Telegram JobQueue, with a separate job for each enabled
organization. `topology.kubernetes.refresh_interval_seconds` defaults to `60`.
The first poll is scheduled after that interval; subsequent polls account for
the preceding refresh duration. This is a target cadence: API duration and other
operations holding the organization's repository lock can delay publication.

The job calls `refresh_domains(sources=("kubernetes",))` through the existing
registry/domain pipeline. It stages the new Kubernetes records, rebuilds the
shared generation-local indexes and atomically publishes a new generation.
It preserves the host inventory, its collection timestamps and inventory path,
without rerunning Checkmk, Ansible, SSH, network discovery or DNS collection.
Full refresh and Kubernetes-only publication use the same repository lock;
cancelled or failed publication leaves the preceding generation available.

Set `refresh_interval_seconds: 0` to disable Kubernetes-only polling. Startup
collection and enabled full static refreshes still collect the source. The
existing `agent.topology2_query.static_ttl_seconds` controls full refreshes
independently; `static_ttl_seconds: 0` does not disable Kubernetes-only polling.

The `query_infrastructure` freshness mode determines acquisition for validated
queries reading native Kubernetes records:

| `freshness` | Kubernetes behavior |
|---|---|
| `auto` | Read the published generation, updated by configured polling. |
| `snapshot` | Read the published generation without a source acquisition. |
| `live` | Acquire the enabled native domain through the registry before executing the resident query, then use one newly published generation. |

The live path uses the validated record dependencies, including typed nested
fields, to select the native domain. It refreshes its configured clusters and
namespace scope without recollecting host sources. Invalid resident expressions
are rejected before this acquisition. It does not refresh previously retained
`result_ref` rows. A failed API scope preserves prior observations with their
source times and explicit failed-attempt evidence; inspect coverage before
treating returned status as current. There is no Kubernetes watch: every result
is a timestamped observation from its selected generation.

## Objects, identity and evidence

The collector retains Nodes, Namespaces, Pods, Services, PersistentVolumes,
PersistentVolumeClaims, Deployments, ReplicaSets, StatefulSets, DaemonSets, Jobs,
CronJobs, Ingresses and Events as declared in `YAML/enrichment.yml`. Public typed fields include
names, namespaces, image references, native status/conditions, replica counts,
restart counters, node capacity/allocatable quantities, Service addresses and
PVC storage requests. Pod `container_resources` preserves requests and limits
per regular, init or ephemeral container; these are declared quantities rather
than measured usage. Pod `volumes` and `volume_mounts` retain Pod-local volume
names, PVC locators and the container-to-mount-path association. An absent
`read_only` flag remains unknown. Secret/ConfigMap source details, host paths and
mount subpaths are excluded. Quantities remain the reported Kubernetes values.
Events retain native reason/type, counts, involved-object UID and reported
occurrence/series timestamps; unstructured Event messages are excluded.
Projection fields and resource endpoints are declared in YAML.

Native identity is `organization_id + cluster_id + metadata.uid`.
Namespaces and names are locators; matching IPs or host names never merge a
Kubernetes Node with a Host. Objects recreated under the same name receive a new
identity. `OWNED_BY` resolves native owner UIDs within the collected cluster;
`SCHEDULED_ON` resolves the Pod's reported node name to a unique Node in that
cluster. Missing or out-of-scope owners remain recorded as `owner_uids` without
inventing a resolved link. GCP and Host placement require separately evidenced
exact references.

`INVOLVES` links an Event to the exact involved UID when that object is present.
`USES_PVC` links a Pod-local volume to the unique claim UID resolved in the same
namespace and cluster. Unresolved locators remain visible without a fabricated
link. Native Event occurrence times remain distinct from acquisition times.

Each resource-kind/namespace list is published only after all its continuation
pages succeed. An expired continuation (HTTP 410) triggers the declared full-list
restart instead of mixing pages from different snapshots. `resource_version`
records the API's version token, not a wall-clock observation time.
A successful complete list replaces its previous scope, including
deletions. Authentication failures, 403 denials, unsupported 404 endpoints,
timeouts and invalid/incomplete lists retain the previous objects for the
affected scope with their previous observation times and failed-refresh evidence.
Successfully read scopes can advance in the same generation. A first failed
read with no prior data remains an acquisition gap; an empty map alone does not
prove that a cluster has no objects. Removed configured clusters/namespaces are
not implicitly retained outside the new configured scope.

Collection status is available through the existing typed domain acquisition
and source evidence: domain `acquisition`, cluster
`sources.kubernetes.metadata`, and per-kind/namespace
`sources.kubernetes.coverage`. Diagnostics record outcome codes and times,
excluding raw API error bodies and authentication payloads.

The collector does not request Secrets or ConfigMaps and does not retain
container environment values, commands, arguments, annotation bodies, Pod logs
or exec output. It performs only the declared read requests; it does not apply,
patch, delete or restart Kubernetes resources.

## Read-only access example

The following is a documentation example for an existing dedicated credential.
It is not automatically applied by Nerdush. Bind the role to the appropriate
existing identity through your normal cluster administration workflow. No
Secret/ConfigMap or Pod subresource permission is needed.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: nerdush-inventory-reader
rules:
  - apiGroups: [""]
    resources: [nodes, namespaces, pods, events, services, persistentvolumeclaims, persistentvolumes]
    verbs: [get, list]
  - apiGroups: [apps]
    resources: [deployments, replicasets, daemonsets, statefulsets]
    verbs: [get, list]
  - apiGroups: [batch]
    resources: [jobs, cronjobs]
    verbs: [get, list]
  - apiGroups: [networking.k8s.io]
    resources: [ingresses]
    verbs: [get, list]
```

Namespace-restricted roles may supply the namespaced permissions instead of a
cluster-wide binding. Configure those exact namespaces in Nerdush. Independently
grant or omit cluster-scoped access deliberately; omitted reads appear as
coverage gaps. The collector does not require `watch`, write verbs,
`pods/log`, `pods/exec`, impersonation or access to credential resources.

## Query examples

These resident queries use the existing `query_infrastructure` interface:

```cypher
MATCH (c:KubernetesCluster)
RETURN c.id, c.name
ORDER BY c.id
```

```cypher
MATCH (p:KubernetesObject)
WHERE p.kind = 'Pod'
RETURN p.namespace, p.name, p.phase, p.restart_count
ORDER BY p.namespace, p.name
```

Use the published type catalogue for additional fields and relationship paths.
Full selections, paging, retained `result_ref` follow-ups and Details use the
same mechanisms as other topology2 records.
