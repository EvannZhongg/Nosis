"""Keep test and child-process scratch paths short and private to each run."""

import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest


def pytest_configure(config):
    parent = Path(__file__).resolve().parents[1] / "tmp"
    parent.mkdir(exist_ok=True)
    # An ordinary directory inherits traverse permissions for Windows sandbox tokens.
    directory = parent / ("t-" + uuid4().hex[:8])
    directory.mkdir()
    assert directory.resolve().is_relative_to(parent.resolve())
    config.add_cleanup(lambda: shutil.rmtree(directory))
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setattr(tempfile, "tempdir", str(directory))
    for name in ("TMPDIR", "TEMP", "TMP"):
        patch.setenv(name, str(directory))
    if config.option.basetemp is None:
        config.option.basetemp = str(directory / "p")
