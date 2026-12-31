"""Filesystem fixtures and capability checks shared by tests."""

import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


@contextmanager
def sandbox_directory() -> Iterator[Path]:
    root = Path(tempfile.gettempdir()) / f"nosis-sandbox-{uuid4().hex}"
    # Windows mkdtemp() creates a protected DACL. Let the restricted
    # command inherit ordinary workspace permissions from the parent.
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield root
    finally:
        shutil.rmtree(root)


def symlinks_available() -> bool:
    """Report whether this account may create symlinks.

    Windows needs Developer Mode or administrator rights.
    """
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory, "target.txt")
        target.write_text("x", encoding="utf-8")
        try:
            Path(directory, "link.txt").symlink_to(target)
        except OSError:
            return False
    return True
