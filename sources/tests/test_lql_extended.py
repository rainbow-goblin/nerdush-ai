"""Regression scenarios observed in production logs and dialect compatibility review."""
from dataclasses import replace

import pytest

from nerdush.topology2.records import Address, Disk, Gpu, Memory
from test_topology2_query import environment as environment, query  # noqa: F401


@pytest.mark.parametrize("operator,literal,names", [
    ("=~", "ALPHA", ["alpha"]), ("!=~", "ALPHA", ["beta", "gamma"]),
    ("~", "^al", ["alpha"]), ("~~", "^AL", ["alpha"]),
    ("!~", "^al", ["beta", "gamma"]), ("!~~", "^AL", ["beta", "gamma"]),
    ("contains", "ph", ["alpha"]), ("icontains", "PH", ["alpha"]),
])
async def test_compatible_string_operators(environment, operator, literal, names):
    result = await query(environment, f"GET hosts\nColumns: name\nFilter: name {operator} {literal}\nOrderBy: name")
    assert [row["name"] for row in result["rows"]] == names
    assert not environment[3]


@pytest.mark.parametrize("name", ["1.10", "001", "true", "null"])
async def test_string_literals_keep_their_declared_type(environment, name):
    next(iter(environment[2].hosts.values())).name = name
    result = await query(environment, f"GET hosts\nColumns: name\nFilter: name = {name}")
    assert result["rows"] == [{"name": name}]


async def test_columns_group_conditional_stats_and_post_aggregate_order(environment):
    result = await query(environment, "GET hosts\nColumns: platform\nStats: count AS hosts\nStats: hardware.memory.usable_bytes > 300 AS large\nOrderBy: hosts desc")
    assert result["rows"] == [{"platform": "linux", "hosts": 3, "large": 1}]
    assert result["coverage"]["statistics"]["large"]["unknown"] == 1


async def test_native_statistics_do_not_require_aliases(environment):
    result = await query(environment, "GET hosts\nStats: count\nStats: sum hardware.memory.usable_bytes\nStats: count_distinct platform\nStats: platform exists")
    assert result["rows"] == [{"count": 3, "sum hardware.memory.usable_bytes": 768,
                               "count_distinct platform": 1, "platform exists": 3}]


async def test_native_stat_stack_operations(environment):
    result = await query(environment, "GET hosts\nStats: name = alpha AS a\nStats: name = beta AS b\nStatsOr: 2\nStats: hardware.memory.usable_bytes > 300 AS large\nStatsNegate:")
    assert result["rows"] == [{"a": 2, "large": 1}]
    assert result["coverage"]["statistics"]["large"]["unknown"] == 1


async def test_one_disk_query_returns_devices_and_distinct_hosts(environment):
    hosts = list(environment[2].hosts.values())
    hosts[0].hardware.disks = {"a": Disk(model="common"), "b": Disk(model="common")}
    hosts[1].hardware.disks = {"a": Disk(model="common"), "b": Disk(model="rare")}
    result = await query(environment, "GET hosts.hardware.disks\nColumns: model\nStats: count AS devices\nStats: count_distinct host.name AS hosts\nOrderBy: devices desc\nLimit: 1")
    assert result["rows"] == [{"model": "common", "devices": 3, "hosts": 2}]
    assert result["selection_limited"]


async def test_alias_resolution_for_filters_grouping_and_sorting(environment):
    result = await query(environment, "GET hosts\nColumns: name AS host\nFilter: host =~ ALPHA\nStatsGroupBy: host\nStats: count AS n\nOrderBy: n desc")
    assert result["rows"] == [{"host": "alpha", "n": 1}]


async def test_cidr_retains_ip_interface_host_and_all_parent_keys(environment):
    first = next(iter(environment[2].hosts.values()))
    interface = first.network.interfaces["eth0"]
    first.network.interfaces["eth0"] = replace(interface, addresses={
        "192.168.55.162": Address(prefix=22), "2001:db8::1": Address(prefix=64)})
    result = await query(environment, "GET hosts.network.interfaces.addresses\nColumns: host.name AS host, interface.name AS interface, parent.key AS interface_key, key AS ip, value.prefix AS prefix\nFilter: key in_cidr 192.168.52.0/22")
    assert result["rows"] == [{"host": "alpha", "interface": "eth0", "interface_key": "eth0",
                               "ip": "192.168.55.162", "prefix": 22}]
    v6 = await query(environment, "GET hosts.network.interfaces.addresses\nColumns: key\nFilter: key in_cidr 2001:db8::/32")
    assert v6["rows"] == [{"key": "2001:db8::1"}]


async def test_gpu_hosts_keep_zero_nvme_counts_and_known_memory(environment):
    hosts = list(environment[2].hosts.values())
    for host in hosts[:2]:
        host.hardware.gpus = {"pci": Gpu(pci_address="01:00.0")}
        host.hardware.memory = Memory(installed_bytes=512)
    hosts[0].hardware.disks = {"a": Disk(type="nvme", size_bytes=100)}
    hosts[1].hardware.disks = {}
    text = ('GET hosts\nColumns: name, hardware.memory.installed_bytes AS ram, '
            'count_where(hardware.disks, "type ~~ nvme") AS nvme, '
            'sum_where(hardware.disks, "type ~~ nvme", "size_bytes") AS space\n'
            'Filter: any_where(hardware.gpus, "pci_address exists") = true\nOrderBy: name')
    result = await query(environment, text)
    assert result["rows"] == [{"name": "alpha", "ram": 512, "nvme": 1, "space": 100},
                              {"name": "beta", "ram": 512, "nvme": 0, "space": 0}]


async def test_uncertain_child_predicates_remain_unknown(environment):
    hosts = list(environment[2].hosts.values())
    hosts[0].hardware.disks = {"a": Disk(type=None)}
    result = await query(environment, 'GET hosts\nColumns: name, count_where(hardware.disks, "type ~~ nvme") AS n\nOrderBy: name')
    assert result["rows"][0]["n"] is None
    assert result["rows"][1]["n"] == 0


async def test_quoted_commas_and_as_tokens_are_not_separators(environment):
    result = await query(environment, 'GET hosts\nColumns: "a,b AS c" AS text\nFilter: name = alpha')
    assert result["rows"] == [{"text": "a,b AS c"}]


@pytest.mark.parametrize("suffix", ["Filter: name == alpha", "Filter: name =~ALPHA",
    "Filter: name ~ [", "Filter: key in_cidr wrong", "Stats: unsupported",
    "Stats: count AS n\nOrderBy: missing desc"])
async def test_invalid_plans_fail_even_on_empty_scopes(environment, suffix):
    result = await query(environment, "GET hosts.hardware.disks\n" + suffix)
    assert "error" in result
    assert not environment[0].results


async def test_unknown_stats_values_are_counted_separately(environment):
    result = await query(environment, "GET hosts\nStats: count_distinct hardware.memory.usable_bytes AS n")
    assert result["rows"] == [{"n": 2}]
    assert result["coverage"]["statistics"]["n"] == {"known": 2, "unknown": 1}


async def test_input_and_selected_field_coverage_are_distinct(environment):
    result = await query(environment, "GET hosts\nColumns: hardware.memory.usable_bytes AS ram\nFilter: name = gamma")
    assert result["coverage"]["fields"]["ram"] == {"known": 2, "unknown": 1}
    assert result["coverage"]["matched_fields"]["ram"] == {"known": 0, "unknown": 1}


async def test_regex_work_has_an_explicit_configured_bound(environment):
    next(iter(environment[2].hosts.values())).name = "a" * 5000 + "!"
    environment[0].limits = environment[0].limits.model_copy(update={"regex_timeout_seconds": 0.000001})
    result = await query(environment, "GET hosts\nFilter: name ~ (a+)+$")
    assert result["error"] == "regex_timeout"


async def test_collection_membership_uses_livestatus_operators(environment):
    first = next(iter(environment[2].hosts.values()))
    first.aliases = ("Alias", "alpha.local")
    result = await query(environment, "GET hosts\nColumns: name\nFilter: aliases <= ALIAS")
    assert result["rows"] == [{"name": "alpha"}]


@pytest.mark.parametrize("operator,names", [
    ("!>", ["beta"]), ("!<", ["alpha"]),
    ("!>=", ["beta"]), ("!<=", ["alpha"]),
])
async def test_negated_numeric_operators(environment, operator, names):
    result = await query(environment, f"GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes {operator} 300")
    assert [row["name"] for row in result["rows"]] == names
    assert result["coverage"]["unknown_filters"] == 1


@pytest.mark.parametrize("operator,mask,names", [
    ("~", 256, ["beta"]), ("!~", 256, ["alpha"]),
    ("=~", 768, ["alpha", "beta"]), ("!=~", 512, ["beta"]),
    ("~~", 256, ["beta"]), ("!~~", 256, ["alpha"]),
])
async def test_integer_bit_operators_follow_checkmk_intfilter(environment, operator, mask, names):
    result = await query(environment, f"GET hosts\nColumns: name\nFilter: hardware.memory.usable_bytes {operator} {mask}\nOrderBy: name")
    assert [row["name"] for row in result["rows"]] == names
    assert result["coverage"]["unknown_filters"] == 1


async def test_reciprocal_aggregates_follow_checkmk_parsedquery(environment):
    result = await query(environment, "GET hosts\nStats: suminv hardware.memory.usable_bytes AS inverse_sum\nStats: avginv hardware.memory.usable_bytes AS inverse_mean")
    assert result["rows"] == [{"inverse_sum": 1 / 512 + 1 / 256,
                               "inverse_mean": (1 / 512 + 1 / 256) / 2}]


async def test_alias_operands_are_usable_inside_arithmetic(environment):
    result = await query(environment, "GET hosts\nColumns: name, hardware.memory.usable_bytes AS ram\nFilter: ram / 256 > 1\nOrderBy: ram / 256 desc")
    assert result["rows"] == [{"name": "alpha", "ram": 512}]


async def test_pure_field_reads_are_memoized_across_filter_coverage_and_sort(environment, monkeypatch):
    from nerdush.topology2 import query_expressions
    original, reads = query_expressions.member, []

    def counted(record, name):
        if name == "name":
            reads.append(record)
        return original(record, name)

    monkeypatch.setattr(query_expressions, "member", counted)
    result = await query(environment, "GET hosts\nColumns: name\nFilter: name ~ .\nOrderBy: name")
    assert result["row_count"] == 3
    assert len(reads) == 3 and not environment[3]


async def test_expression_and_collection_work_bounds_are_configured(environment):
    environment[0].limits = environment[0].limits.model_copy(update={"max_expression_nodes": 8})
    result = await query(environment, "GET hosts\nColumns: 1 + 2 + 3 + 4 + 5 + 6")
    assert result["error"] == "expression_node_limit"
    environment[0].limits = environment[0].limits.model_copy(update={"max_expression_nodes": 256, "max_graph_objects": 5})
    result = await query(environment, 'GET hosts\nColumns: count_where(hardware.disks, "type ~~ nvme") AS n')
    assert result["error"] == "graph_object_limit"


async def test_conflicting_group_columns_fail_without_silent_changes(environment):
    result = await query(environment, "GET hosts\nColumns: platform\nStatsGroupBy: name\nStats: count")
    assert "conflicting_group_columns" in result["error"]
