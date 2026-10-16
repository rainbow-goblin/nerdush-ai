# Tool inventory — 1.0.44

The current E0 data interface is `query_infrastructure(query, parameters, freshness)` using [Cypher](cypher.md), plus configured `resolve_dns` and `search_web`.
`resolve_dns(targets, mode, record_types, force_refresh)` uses the same retained
results and observation contract; [DNS policy and graph fields](topology-sources.md#dns-observations)
are configured in `config.yml` and declared in the existing YAML schema/interface.

The legacy registry catalogue below is retained as an implementation inventory; it is not the current public language contract.
The table lists all 40 tool declarations still present in the code. Retained
factories are not automatically registered or model-visible in E0.

| Module | Tool declarations |
|---|---|
| `checkmk_tools.py` | `find_monitored_objects`, `get_critical_services`, `get_downtime_problems`, `get_group_problems`, `get_host_context`, `get_monitoring_summary`, `get_problem_hosts`, `get_problem_services`, `get_recent_state_changes`, `get_service_context`, `search_confirmed_incidents` |
| `evidence_reading_tool.py` | `read_evidence_parts` |
| `infrastructure_inspection_tool.py` | `inspect_infrastructure` |
| `infrastructure_query_tool.py` | `query_infrastructure` |
| `junos_tools.py` | `get_junos_chassis`, `get_junos_committed_config`, `get_junos_diagnostics`, `get_junos_interfaces`, `get_junos_system` |
| `linux_tools.py` | `get_linux_diagnostics`, `get_linux_hardware`, `get_linux_interfaces`, `get_linux_storage`, `get_linux_system`, `get_linux_zfs`, `search_linux_log_anomalies` |
| `model_consultation_tool.py` | `consult_model` |
| `network_diagnostics_tool.py` | `run_network_diagnostics` |
| `network_discovery_tools.py` | `discover_network_hosts` |
| `network_probe_tool.py` | `run_network_probe` |
| `operational_knowledge_tool.py` | `search_operational_knowledge` |
| `pfsense_tools.py` | `get_pfsense_config` |
| `segment_tools.py` | `get_conversation_segment`, `search_conversation_segments` |
| `snmp_tools.py` | `get_snmp_interfaces`, `get_snmp_inventory`, `get_snmp_standard`, `get_snmp_subtree` |
| `topology2_tool.py` | `query_topology2` |
| `web_search_tool.py` | `search_web` |


Removed with the retired graph: `explore_topology`, `resolve_host_identity`,
`get_topology_asset`, `search_topology_assets`, `get_topology_subgraph`,
`get_topology_blast_radius`, `get_topology_changes`, `get_unaccounted_hosts`,
`list_hardware_inventory`, `get_hardware_inventory`, `query_hardware_inventory`,
`search_infrastructure_inventory`, `get_network_inventory`, `get_host_details`.
The internal topology2 identity adapter is a repository method, not a tool.
