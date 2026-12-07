"""Sync the locked project environment and register its global commands."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tomllib


ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", action="store_true", help="Include HTTP / WebSocket dependencies")
    parser.add_argument("--dev", action="store_true", help="Include test and package build dependencies")
    options = parser.parse_args(argv)

    environment = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(ROOT / ".venv")}
    command = ["uv", "sync", "--locked"]
    if not options.dev:
        command.append("--no-dev")
    if options.server:
        command.extend(["--extra", "server"])
    subprocess.run(command, cwd=ROOT, env=environment, check=True)

    executable_directory = Path(subprocess.check_output(
        ["uv", "tool", "dir", "--bin"], cwd=ROOT, env=environment, encoding="utf-8",
    ).strip())
    executable_directory.mkdir(parents=True, exist_ok=True)
    scripts_directory = ROOT / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    # The generated launchers already select this project's Python interpreter.
    for name in project["project"]["scripts"]:
        filename = name + (".exe" if os.name == "nt" else "")
        destination = executable_directory / filename
        if destination.is_symlink():
            destination.unlink()
        shutil.copy2(scripts_directory / filename, destination)
        print(f"Installed {destination}")

    subprocess.run(["uv", "tool", "update-shell"], cwd=ROOT, env=environment, check=True)


if __name__ == "__main__":
    main()
