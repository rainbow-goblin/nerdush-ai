"""Log classification must catch real kernel wording and fold repetitions."""

import pytest
from nerdush.discovery.linux_proc_tools import _LOG_PATTERNS, _log_dedup_key


# Set up the test scenario for classify.
def classify(line: str) -> tuple[str, str] | None:
    return next(
        (
            (signal, severity)
            for signal, severity, _, pattern in _LOG_PATTERNS
            if pattern.search(line)
        ),
        None,
    )


# Regression case: real kernel wording is classified.
@pytest.mark.parametrize(
    ("line", "signal"),
    [
        # A closing word boundary after a colon or space never matches, so these
        # were declared and silently dead.
        ("kernel: Oops: 0000 [#1] SMP PTI", "kernel_crash"),
        ("kernel: BUG: unable to handle kernel NULL pointer", "kernel_crash"),
        # The kernel writes Corruption, not corrupt.
        (
            "kernel: XFS (dm-3): Corruption detected. Unmount and run xfs_repair",
            "filesystem_corruption",
        ),
        # md writes failure, not failed.
        (
            "kernel: md/raid1:md0: Disk failure on sdb1, disabling device",
            "raid_or_pool_failure",
        ),
        # PCIe AER writes Uncorrectable, not uncorrected.
        (
            "pcieport 0000:00:02.0: AER: Uncorrectable (Non-Fatal) error received",
            "hardware_uncorrectable",
        ),
        (
            "mce: [Hardware Error]: Processor context corrupt",
            "hardware_uncorrectable",
        ),
    ],
)
def test_real_kernel_wording_is_classified(line: str, signal: str) -> None:
    matched = classify(line)
    assert matched is not None, line
    assert matched[0] == signal


# Regression case: signals taken from the checkmk logwatch set.
@pytest.mark.parametrize(
    ("line", "signal"),
    [
        (
            "kernel: bond0: link status flip flop detected on port eth1",
            "link_instability",
        ),
        ("kernel: INPUT: dropped packet from 10.0.0.1", "packet_filter_drop"),
        (
            "smartd[812]: Device: /dev/sda, 1 Currently unreadable (pending) sectors",
            "disk_health_warning",
        ),
        ("kernel: sd 0:0:0:0: [sda] Attached SCSI disk", "hardware_topology_change"),
        (
            "kernel: bond0: changed ethernet address to 00:11:22:33:44:55",
            "hardware_topology_change",
        ),
    ],
)
def test_signals_taken_from_the_checkmk_logwatch_set(line: str, signal: str) -> None:
    matched = classify(line)
    assert matched is not None, line
    assert matched[0] == signal


def test_no_alternative_is_unreachable() -> None:
    """A closing boundary after punctuation makes an alternative dead."""
    import re

    dead = []
    for signal, _, _, pattern in _LOG_PATTERNS:
        found = re.search(r"\\b\(\?:(.*)\)\\b", pattern.pattern, re.DOTALL)
        if not found:
            continue
        for alternative in found.group(1).split("|"):
            text = alternative.strip()
            if text and text[-1] in ":;,. -":
                dead.append((signal, text))
    assert dead == []


def test_repetitions_fold_on_what_stays_constant() -> None:
    """The same defect repeats with a fresh timestamp, pid and container id."""
    template = (
        "2026-09-09T21:37:{fraction}+03:00 worker1 containerd[{pid}]: "
        'level=error msg="unable to parse max 0 as a uint from Cgroup file '
        "/sys/fs/cgroup/kubepods.slice/kubepods-burstable-pod{pod}.slice/"
        'cri-containerd-{container}.scope/hugetlb.1GB.events"'
    )
    lines = [
        template.format(
            fraction=f"29.{850000 + index}",
            pid=3973 + index,
            pod=pod,
            container=container,
        )
        for index, (pod, container) in enumerate(
            [
                ("176024aa_6a37_4382_b571_ea3f82ff59cf", "f52f4023256e804cc572a937"),
                ("cce150d9_5a51_48c9_bbcc_5cbf78cae760", "1aa6ac9e0448e7702cb223d9"),
                ("fd4d3262_98ec_4352_a375_3d91650bdd1e", "df44c8b34233aa09019accf9"),
            ]
        )
    ]
    assert len({_log_dedup_key(line) for line in lines}) == 1


# Regression case: distinct defects do not fold.
def test_distinct_defects_do_not_fold() -> None:
    lines = [
        "kernel: Out of memory: Killed process 4321 (python3)",
        "kernel: EXT4-fs error (device sda1): reading directory",
        "sshd[777]: Failed password for root from 10.0.0.5 port 22",
    ]
    assert len({_log_dedup_key(line) for line in lines}) == len(lines)


def test_identity_mismatch_warns_without_blocking() -> None:
    """The reply is real; what is uncertain is whose reply it is."""
    from nerdush.discovery.linux_proc_tools import identity_warning

    warning = identity_warning("f9b63c24-2ac8", "32e42ce6-3b9d")
    assert "f9b63c24-2ac8" in warning
    assert "32e42ce6-3b9d" in warning
    assert identity_warning("f9b63c24-2ac8", "F9B63C24-2AC8") == ""
    assert identity_warning("", "32e42ce6-3b9d") == ""
    assert identity_warning("f9b63c24-2ac8", "") == ""


# Regression case: every probe reports which machine answered.
def test_every_probe_reports_which_machine_answered() -> None:
    from nerdush.discovery.linux_proc_tools import LINUX_OPERATIONS, build_linux_probe

    for operation in LINUX_OPERATIONS:
        selector = ""
        if operation in {"link"}:
            selector = "eth0"
        command = build_linux_probe(operation, selector=selector).command
        assert "/sys/class/dmi/id/product_uuid" in command, operation


# Regression case: identity is parsed from the probe reply.
def test_identity_is_parsed_from_the_probe_reply() -> None:
    from nerdush.discovery.linux_proc_tools import _observed_identity

    reply = "@@NERDUSH_IDENTITY@@\nf9b63c24-2ac8-a38b-42b5-50ebf651edc6\nrest"
    assert _observed_identity(reply) == "f9b63c24-2ac8-a38b-42b5-50ebf651edc6"
    assert _observed_identity("@@NERDUSH_IDENTITY@@\n@@NERDUSH_UNAVAILABLE@@") == ""
    assert _observed_identity("no marker here") == ""
