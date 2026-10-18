"""Restore private SSH key permissions lost when Git materializes files."""

from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

logger = logging.getLogger(__name__)
_PRIVATE_KEY_HEADER = re.compile(br"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
_PRIVATE_KEY_MODE = 0o600


def secure_private_keys(directory: Path) -> int:
    """Secure existing OpenSSH/PEM keys without logging their contents.

    The directory comes from the configured NETCONF key path. Inspecting the
    header also finds other inventory keys there, regardless of their names.
    Public keys and known-host files do not have a private-key header.
    """
    if not directory.exists():
        return 0

    secured = 0
    path = directory

    def walk_error(error: OSError) -> None:
        raise error

    try:
        for root, directories, files in os.walk(directory, onerror=walk_error):
            directories.sort()
            for name in sorted(files):
                path = Path(root) / name
                if not path.is_file():
                    continue
                with path.open("rb") as key:
                    if not _PRIVATE_KEY_HEADER.fullmatch(key.readline(256).rstrip(b"\r\n")):
                        continue
                    before = stat.S_IMODE(os.fstat(key.fileno()).st_mode)
                    if before != _PRIVATE_KEY_MODE:
                        os.fchmod(key.fileno(), _PRIVATE_KEY_MODE)
                    after = stat.S_IMODE(os.fstat(key.fileno()).st_mode)
                    if after != _PRIVATE_KEY_MODE:
                        raise PermissionError("private SSH key permissions did not change")
                secured += 1
                logger.info("SSH private key permissions path=%s previous=%04o current=%04o",
                            path, before, after)
    except OSError as exc:
        logger.error("SSH private key permission setup failed path=%s errno=%s", path, exc.errno)
        raise RuntimeError(f"Cannot set private SSH key permissions to 0600: {path}") from exc
    return secured
