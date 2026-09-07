# Evidence Projection v1

Evidence Projection is the deterministic boundary between Nerdush source
collectors and model-visible capability tools. A caller supplies a bounded set
of registered logical paths and canonical targets. The resolver validates the
whole request before source access, groups acquisition by `(source, section)`,
and returns exactly the same requested path set for every target.

## Runtime boundary

- The model sees capability tools such as `inspect_infrastructure` and
  `query_infrastructure`.
- Source collectors such as `get_host_context` stay available to deterministic
  actions and the broker, but are excluded from the model tool schema.
- Repeated source access in one request reuses the exact cached payload and its
  evidence identifier. Cache-reference text is never treated as source data.
- Renderers are pure. They consume a projection and perform no network access.

## Projection contract

The wire schema is `nerdush-evidence-projection/v1`. Every leaf contains its
logical path, target, status, value, canonical unit, reason, provenance list,
optional remedy, and original source value. The initial status vocabulary is:

`present`, `not_requested`, `not_applicable`, `source_failed`, `filtered_out`,
`absent_by_state`, `stale`, `truncated`, and `unmapped`.

An absent value is never represented as an unexplained null. Unrecognized
source data is recorded in the projection's `unmapped` quarantine and logged as
`EVIDENCE_UNMAPPED_PATH`.

## Registered Check_MK paths

- `checkmk.host.state`
- `checkmk.services[*].state`
- `checkmk.services[*].plugin_output`
- `checkmk.services[*].metrics[*].value`

The metric path uses the strict Nagios/Check_MK performance-data parser. Zero
is a present numeric value; the explicit `U` marker is retained as unknown;
malformed or duplicate metrics fail explicitly.

## Broker operations

Use `query_infrastructure(operation="evidence")` for registered live paths.
`operation="compare"` automatically selects Evidence Projection when any
requested path starts with `checkmk.`; retained hardware comparisons keep their
existing behavior.

The reviewed `compare_hosts` action maps memory-comparison phrases in English,
Russian, Hebrew, Spanish, and Portuguese to four fixed registered metrics. It
resolves both asset identities before collection and renders the projection
without an LLM step.

## Required invariants

CI fixtures must keep these properties:

1. unknown paths are rejected before collection;
2. one source section is fetched once per target per request;
3. every target has the same ordered requested path set;
4. zero, typed absence, freshness, and source failures remain explicit;
5. each projected value retains the correct request-local evidence identifier;
6. the host-status renderer prefers the registered memory projection over
   heuristic parsing.

## Production checkpoint

After merge, production still requires the repository deployment script and
live Telegram/Check_MK smoke tests. That operational step is intentionally not
performed by CI or by the resolver itself.
