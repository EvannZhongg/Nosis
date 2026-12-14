"""Rebuild directory.sqlite from current Workspace and Session metadata with Nosis stopped."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.directory import MetadataDirectory
from agent_core.session_paths import default_sessions_directory


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions-dir", type=Path, default=default_sessions_directory())
    root = parser.parse_args().sessions_dir.expanduser().resolve()
    if not root.is_dir():
        parser.error(f"Session directory does not exist: {root}")
    directory = MetadataDirectory(root)
    with directory.connect() as db:
        directory.rebuild(db)
    print(f"Rebuilt {directory.path}")
