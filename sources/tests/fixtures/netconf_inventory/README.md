The seven XML bundles retain real reply structures from the NETCONF captures
provided on 24 September and 8 October 2026. They cover EX4550 and QFX5110,
Junos 15.1R5/15.1R7/15.1X53, old EX VLAN and ELS VLAN/FDB vocabularies,
single-channel and four-lane optics, logical address families and abbreviated
IPv4 destination networks.

Each bundle contains separate RPC replies identified by `message-id`.
The XML is stored with standard gzip compression to avoid repeated XML markup
inflating the repository; Python's standard library reads it directly.
Host names, MAC addresses, serials and internal address prefixes are anonymized;
interface names, protocol fields, units, namespaces, XML attributes, hardware
models and cardinalities are retained. No configuration replies or credentials
are included. These dated examples are offline fixtures, never startup data.
