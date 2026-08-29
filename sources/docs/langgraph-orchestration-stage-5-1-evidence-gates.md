# Stage 5.1: evidence-completeness gates

This corrective release follows the Stage 5 production acceptance run.

## Current Check_MK target gate

An explicit request for current data through Check_MK that names a host is a
hard routing gate.  It reaches target resolution and the live-evidence path
before the general tool-agent loop.  If the named monitored host is absent,
the response is the controlled `target_not_identified` outcome; a matching
interface or asset must not be presented as that host's current status.

## Complete switch inventory gate

A request that explicitly asks for a complete/full list of switches together
with model, hardware, or chassis data performs one unfiltered,
fully-paginated `query_hardware_inventory` request first.  The response model
receives only that snapshot as the completeness basis and is instructed to
enumerate every returned network device, not a name-filtered subset.

If the stored hardware snapshot is unavailable, truncated, or contains no
network-device records, the request fails closed with a precise operational
failure instead of asserting a complete list.

## Regression coverage

`test_active_evidence_routing.py` covers both hard gates.  The existing graph
contract test confirms the new collection node and its success/failure edges.
