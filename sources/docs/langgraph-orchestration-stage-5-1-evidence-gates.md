# Stage 5.1: evidence-completeness gates

This corrective release follows the Stage 5 production acceptance run.

## Current Check_MK target gate

An explicit request for current data through Check_MK that names a host is a
hard routing gate.  It reaches target resolution and the live-evidence path
before the general tool-agent loop.  If the named monitored host is absent,
the response is the controlled `target_not_identified` outcome; a matching
interface or asset must not be presented as that host's current status.

## Complete switch inventory

The attempted hard routing gate for complete switch inventory was removed in
0.7.54 after production acceptance testing showed that it rejected valid
Russian requests while the established inventory tool path returned all six
Juniper devices. Completeness is therefore kept as a model/tool contract until
the dedicated Stage 6 validator can validate it without changing tool routing.

## Regression coverage

`test_active_evidence_routing.py` covers the current Check_MK target gate.
