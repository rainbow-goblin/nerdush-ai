from nerdush.tool_runtime import (
    lookup_compatible_entry,
    remember_entry,
    tool_request_scope,
)


# Regression case: compatible lookup reconciles tool schema defaults.
def test_compatible_lookup_reconciles_tool_schema_defaults() -> None:
    planned = {"host": "ex4550-01", "operation": "interfaces"}
    executed = {**planned, "selector": "", "detail": "terse"}

    with tool_request_scope("reconcile-defaults"):
        entry = remember_entry(
            name="get_junos_interfaces",
            arguments=executed,
            payload='{"data": {}}',
            payload_chars=12,
            baseline_chars=12,
            encoding="json",
            visible_to_model=False,
        )

        assert lookup_compatible_entry("get_junos_interfaces", planned) is entry


# Regression case: compatible lookup prefers successful retry over exact error.
def test_compatible_lookup_prefers_successful_retry_over_exact_error() -> None:
    planned = {
        "host": "ex4550-01",
        "diagnostic": "operational_rpc",
        "selector": "get-vlan-information",
    }

    with tool_request_scope("reconcile-retry"):
        failed = remember_entry(
            name="get_junos_diagnostics",
            arguments=planned,
            payload='{"error": "netconf_rate_limited"}',
            payload_chars=34,
            baseline_chars=34,
            encoding="json",
            visible_to_model=False,
        )
        succeeded = remember_entry(
            name="get_junos_diagnostics",
            arguments={**planned, "force_refresh": True},
            payload='{"data": {}}',
            payload_chars=12,
            baseline_chars=12,
            encoding="json",
            visible_to_model=False,
        )

        assert failed is not None and failed.status == "error"
        assert lookup_compatible_entry("get_junos_diagnostics", planned) is succeeded
