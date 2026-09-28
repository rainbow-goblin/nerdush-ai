"""P0.2: the log_anomalies fallback must react to real query results.

Regression for the confirmed defect where the fallback-to-log-files decision
was made by a separate liveness probe (journalctl --since "-5 minutes",
unrelated to the request's actual window) *before* the real,
user-requested journalctl query ever ran. A host that was quiet in the
last five minutes could fail that probe and fall back even though
journalctl held the exact event further back; a host with unrelated
recent activity could pass the probe and then return nothing for the
real window (clock drift, rotation, an empty facility) with no fallback
ever attempted.

Static substring assertions (as in test_linux_probes_are_fixed_read_only_
and_validate_selectors) cannot catch this class of bug: the words
"journalctl" and "fallback_dmesg" appear in the generated command text
whether the control flow is correct or not. Only actually running the
generated shell under a controlled PATH proves the decision reacts to the
real output rather than a proxy for it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from nerdush.discovery.linux_proc_tools import _probe_script


def _isolated_path(tmp_path: Path, *, journalctl: str | None) -> Path:
    """A directory containing only the coreutils the script needs, with
    journalctl either faked to a given behavior or absent entirely.
    Isolating PATH this way (rather than prepending to the real PATH) is
    required on any host that happens to have a real, installed-but-
    non-functional journalctl binary -- prepending would not exclude it
    for a "journalctl is absent" scenario.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "head", "tail", "cat"):
        real = Path("/usr/bin") / tool
        assert real.exists(), f"expected {real} on the test host"
        (bin_dir / tool).symlink_to(real)
    (bin_dir / "dmesg").write_text("#!/bin/sh\necho '[fake dmesg output]'\n")
    (bin_dir / "dmesg").chmod(0o755)
    if journalctl is not None:
        (bin_dir / "journalctl").write_text(journalctl)
        (bin_dir / "journalctl").chmod(0o755)
    return bin_dir


# Run log anomalies script.
def _run_log_anomalies_script(bin_dir: Path) -> str:
    script = _probe_script("log_anomalies", "", max_file_bytes=4096)
    result = subprocess.run(
        ["sh", "-c", script],
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.stdout


# Regression case: fallback is skipped when journalctl returns real content.
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell only")
def test_fallback_is_skipped_when_journalctl_returns_real_content(
    tmp_path: Path,
) -> None:
    bin_dir = _isolated_path(
        tmp_path,
        journalctl="#!/bin/sh\necho 'kernel: CRIT ECC memory error on DIMM3'\n",
    )
    output = _run_log_anomalies_script(bin_dir)
    assert "CRIT ECC memory error" in output
    assert "@@NERDUSH_COMMAND:fallback_logfiles@@" not in output
    assert "@@NERDUSH_COMMAND:fallback_dmesg@@" not in output


# Regression case: fallback runs when journalctl exists but window is empty.
def test_fallback_runs_when_journalctl_exists_but_window_is_empty(
    tmp_path: Path,
) -> None:
    bin_dir = _isolated_path(tmp_path, journalctl="#!/bin/sh\nexit 0\n")
    output = _run_log_anomalies_script(bin_dir)
    assert "@@NERDUSH_COMMAND:journal_priority@@" in output
    assert "@@NERDUSH_COMMAND:fallback_logfiles@@" in output
    assert "@@NERDUSH_COMMAND:fallback_dmesg@@" in output
    assert "[fake dmesg output]" in output


# Regression case: fallback runs when journalctl is entirely absent.
def test_fallback_runs_when_journalctl_is_entirely_absent(tmp_path: Path) -> None:
    bin_dir = _isolated_path(tmp_path, journalctl=None)
    output = _run_log_anomalies_script(bin_dir)
    assert "@@NERDUSH_COMMAND:journal_priority@@" not in output
    assert "@@NERDUSH_COMMAND:fallback_logfiles@@" in output
    assert "@@NERDUSH_COMMAND:fallback_dmesg@@" in output
    assert "[fake dmesg output]" in output
