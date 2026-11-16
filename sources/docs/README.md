# Nerdush operator documentation

This directory contains the operational documentation for the current Nerdush
deployment. All commands assume the standard installation:

| Item | Value |
|---|---|
| Compose directory | `/opt/nerdush` |
| Source checkout in the container | `/opt/nerdush/bot/code/sources` |
| Application container | `nerdush-ai` |
| Source checkout on the host | `/opt/nerdush/bot/code` |

Do not put passwords, bot tokens, API keys, or production evidence into phrase
datasets, action definitions, documentation, commits, or command history.

## Current runtime

The [Kubernetes collector](kubernetes.md) adds native, organization-scoped cluster
inventory to the existing topology2 pipeline. The operator configuration keeps
the collector disabled until explicit opt-in. The prepared `evogene-k8s` selector
uses `/opt/nerdush/credentials/kubeconfig` and the file's
`current-context` unless an explicit override is supplied. Its status is a
retained observation, with Kubernetes-only polling defaulting to 60 seconds
through the existing JobQueue without recollecting host sources. See the guide
for namespace coverage, explicit live-domain reads, Events/resource/mount fields
and dependency preparation before restart. API success is recorded separately
from configuration activation and credential-file visibility. The standalone
`sources/scripts/check_kubernetes.py` explains its requests offline by default;
`--probe` permits limited manual connection/access reads independently of the
disabled collector. `--collect-once` exports complete lists from the declared
safe resource set to a private JSON file, with explicit source identity and
coverage. It does not publish into the running bot. See
[1.1.72](releases/1.1.72.md).

[1.1.63](releases/1.1.63.md) adds explicit Telegram user memberships, optional
requester profiles and private-chat organization selection. It preserves routing
scope when exporting and restoring a graph. See the
[user configuration and migration contract](organizations.md#users-and-profiles).

[1.1.62](releases/1.1.62.md) introduces the Evogene organization boundary,
explicit chat bindings and separate native graph domains. See
[organizations and network scopes](organizations.md) for configuration,
history compatibility and the current API integration boundary.

[1.1.10](releases/1.1.10.md) removes deep discovery and keeps the fping-filtered
fast scan with the existing DNS/asset association. See
[network discovery and DNS placement](topology-sources.md#network-discovery).

Version [1.0.94](releases/1.0.94.md) restores initial-page table delivery with
Next / All buttons and moves runtime delivery policy into `config.yml` under
`telegram.delivery`. All displayed tables share the exact next-N row budget;
complete entity scope does not imply complete automatic output. Overview coverage
notices share one block so they do not consume the first-page message budget.
It retains the [1.0.93](releases/1.0.93.md) fixes for indexed monitoring-target
identity, heterogeneous result layouts, scalar references and configurable
nested-record overviews. Full records remain retained, and explicit
all-fields requests keep complete details. It preserves the 1.0.92 separation
of execution, inventory coverage and observation age. It retains the 1.0.91 shared structured final-answer
contract, reference validation and complete delivery from retained rows,
independently of model previews. It reduces
duplicate prompt instructions and makes the full persona catalogue optional.
It retains configurable [full prompt diagnostics](prompt-logging.md), including
tool/schema inputs and assembly provenance, and the 30-second infrastructure
cache and repeat-query fixes from 1.0.89. It uses
read-only [Cypher](cypher.md) within the
[topology2 executor architecture](architecture.md). The
[1.0.65 integrated understanding](releases/1.0.65.md) moves interpretation into the main call and removes the separate classifier/cache;
[1.0.64 bounded delivery](releases/1.0.64.md) preserves interruptible output and explicit result selection;
[DuckDB migration notes](releases/1.0.44.md) describe the SQL contract and required image rebuild;
[1.0.45 corrections](releases/1.0.45.md) align the tool contract and query guidance;
[1.0.46 presentation](releases/1.0.46.md) adds brief hardware answers and readable nested details;
[1.0.47 response contract](releases/1.0.47.md) generalizes response purpose and removes nested sampling;
[1.0.48 delivery](releases/1.0.48.md) restores source-filtered criticals and user-controlled table paging;
[1.0.49 memory correction](releases/1.0.49.md) sizes DuckDB for atomic Static and Live publication;
[1.0.50 callback and query latency](releases/1.0.50.md) makes paging callbacks explicit and removes duplicate request classification;
[1.0.51 navigation invariant](releases/1.0.51.md) keeps paging controls available until retained output is exhausted;
[1.0.52 query and table policy](releases/1.0.52.md) removes schema/page cascades, compacts repeated structures and renders wide tables as readable panels;
[1.0.53 layered prompts](releases/1.0.53.md) separates identity, understanding, execution levels, SQL interaction and the shared multilingual answer contract;
[1.0.54 model assignments](releases/1.0.54.md) configures main E0/E1/E2 executors and reserves, preserves disabled routing, and removes the old consultation engine;
[1.0.55 primary models](releases/1.0.55.md) assigns GPT-6 Luna to E0, GPT-6.1 Sol to E1 and GPT-6 Astra to E2;
[1.0.58 compact status and conversation latency](releases/1.0.58.md) restores one changing progress line, normalizes plain conversational replies locally and skips empty archive retrieval;
[1.0.57 roles, styles and filtered problems](releases/1.0.57.md) adds `/persona`, shared role profiles, runtime identity and direct source-filtered monitoring reports;
[1.0.56 detailed progress](releases/1.0.56.md) shows actual stages, models, tools, SQL, Live operations and retries with localized icons and timings;
[1.0.59 classifier diagnostics](releases/1.0.59.md) adds independently configurable routing input, results, cache outcomes, timings and applied persona logging;
[Native DuckDB design and measurements](native-duckdb-plan.md) records the resident storage change and remaining collector migration;
[1.0.42](releases/1.0.42.md) describes coverage limits and manual deployment.
Older collector/discovery guides below are historical operator references; those
paths are not part of the active E0 bot.

## Guides

- [Kubernetes inventory](kubernetes.md) — connect an existing kubeconfig context,
  preserve organization/cluster/UID identity, configure namespace scope, and
  inspect acquisition gaps with read-only API access.

- [Prompt logging](prompt-logging.md) — verbosity, complete model input, schemas, component hashes and request correlation.

- [Cypher infrastructure queries](cypher.md) — the current read-only language, complete tool contract, procedures, source patches and saved-result joins.

- [Configuration usage and model policy audit](config-audit.md) — unused runtime
  settings, supported disabled features, LLM stages and proposed E0/E1/E2 choices.
- [Operations and deployment](operations.md) — deploy, restart, rebuild, inspect
  logs, validate monitoring connectivity, and recover from common startup failures.
- [Tool CLI and renderers](tool-cli.md) — discover the configured tools, view the
  exact LLM-facing description and schema, run infrastructure tools locally, and
  understand renderer output.
- [Deterministic multilingual routing](nlp-routing.md) — create actions and phrase
  datasets, use placeholders, control source priority, compile, and troubleshoot
  routing.
- [Architecture and context](architecture.md) — request paths, action safety
  boundaries, LangGraph roles, and the three-tier context model.

## Operational rule of thumb

| Change | Required operation |
|---|---|
| Python dependencies or Dockerfile | Build a new image, then start/restart the service |
| Python code, YAML actions, phrase datasets, or configuration | Deploy the commit and restart `nerdush-ai` |
| Only inspect a tool or validate an input | Use the local tool CLI; no Telegram command is available |

The container recompiles the NLP catalogue on every normal startup. Its generated
files are runtime data under `/data/nerdush/nlp-routing/`, not tracked source files.
