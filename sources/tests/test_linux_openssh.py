from pathlib import Path
from unittest.mock import patch

from nerdush.config import TopologySettings
from nerdush.discovery.linux_openssh import LinuxTarget, execute_ssh_command


def test_direct_ssh_uses_key_and_never_embeds_password(tmp_path: Path) -> None:
    key = tmp_path / "id_rsa"
    key.write_text("private", encoding="utf-8")
    target = LinuxTarget(
        "node1",
        "192.0.2.10",
        user="root",
        private_key_file=str(key),
        password="do-not-leak",
    )
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured["environment"] = kwargs["environment"]
        return type("Completed", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    with patch("nerdush.discovery.linux_openssh._run_ssh", side_effect=run):
        result = execute_ssh_command(
            target, "printf fixed", settings=TopologySettings()
        )

    assert result.stdout == "ok"
    assert captured["command"][-2:] == ["root@192.0.2.10", "printf fixed"]
    assert "IdentitiesOnly=yes" in captured["command"]
    assert "do-not-leak" not in " ".join(captured["command"])
    assert "do-not-leak" not in str(captured["environment"])
