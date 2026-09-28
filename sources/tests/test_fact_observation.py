"""The persisted fact observation must stay complete enough to recompile."""

from nerdush.topology.hardware import sanitize_hardware_facts


# Set up the test scenario for facts.
def _facts() -> dict[str, dict[str, object]]:
    return {
        "worker1-hpc": {
            "ansible_hostname": "worker1",
            "ansible_product_serial": "NCS0CG00006V",
            "ansible_product_uuid": "f9b63c24-2ac8-a38b-42b5-50ebf651edc6",
            "ansible_board_serial": "220198056100104",
            "ansible_all_ipv4_addresses": ["192.168.72.1", "192.168.21.1"],
            "ansible_interfaces": ["eth0", "virbr0"],
            "ansible_eth0": {
                "macaddress": "08:c0:eb:15:35:ec",
                "ipv4": {"address": "192.168.72.1"},
                "ipv4_secondaries": [{"address": "192.168.21.1"}],
            },
            "ansible_mounts": [{"mount": "/", "size_total": 1}],
            "ansible_env": {"HOME": "/root", "VAULT_TOKEN": "s.live"},
        }
    }


def test_observation_retains_identity_facts_beyond_the_former_allow_list() -> None:
    """Hardware identity and secondary addresses must survive persistence."""
    observed = sanitize_hardware_facts(_facts())["worker1-hpc"]
    for key in (
        "ansible_product_serial",
        "ansible_product_uuid",
        "ansible_board_serial",
        "ansible_all_ipv4_addresses",
        "ansible_mounts",
    ):
        assert key in observed, key
    assert observed["ansible_eth0"]["ipv4_secondaries"] == [{"address": "192.168.21.1"}]


# Regression case: observation redacts secret bearing keys.
def test_observation_redacts_secret_bearing_keys() -> None:
    observed = sanitize_hardware_facts(_facts())["worker1-hpc"]
    assert observed["ansible_env"]["VAULT_TOKEN"] == "<redacted>"
    assert observed["ansible_env"]["HOME"] == "/root"


def test_observation_preserves_every_collected_key() -> None:
    """Persistence must not drop keys; only values may be redacted."""
    facts = _facts()
    observed = sanitize_hardware_facts(facts)
    assert set(observed["worker1-hpc"]) == set(facts["worker1-hpc"])
