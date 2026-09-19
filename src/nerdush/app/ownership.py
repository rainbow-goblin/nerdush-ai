"""Acquire process ownership before opening any application store or NLP cache."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path


@contextmanager
def application_ownership(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / 'application.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)
