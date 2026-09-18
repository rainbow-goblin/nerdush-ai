# Nerdush AI

## V2 development checkpoint

The `v2-rebuild` branch starts a clean replacement architecture from
`main@2a56669` (V1 0.9.79). The new source root is `src/nerdush`.
Stage 1 establishes structure and executable dependency rules only; it is
**not a running V2 application**.

- [V2 architecture, ownership and dependency rules](docs/v2/architecture.md)
- [Stage 1 report and next-stage gate](docs/v2/stage-1-report.md)
- [Machine-readable boundaries](architecture/v2-boundaries.json)

Run the hermetic Stage 1 checks from the repository root:

```sh
python3 scripts/check_architecture.py
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 -m compileall -q src scripts tests
```

No additional packages or service credentials are needed. CI uses Python 3.13.
Existing V1 code, tests and runtime entry points remain under `sources/` and
are unchanged. Run V1 tests separately from that directory. Never mix the V1
and V2 source roots in one interpreter.

Implementation stops after every stage. Contract implementation, runtime
cutover, removal of V1, data migration and deployment require their respective
explicit stage permissions; the presence of this branch does not authorize them.
