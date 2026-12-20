"""Build Nosis from source, sync its locked environment and register global commands."""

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

    tools = {
        name: shutil.which("npm.cmd" if name == "npm" and os.name == "nt" else name)
        for name in ("uv", "node", "npm", "cargo")
    }
    missing = [name for name, executable in tools.items() if executable is None]
    if missing:
        raise SystemExit(
            f"Missing required tools on PATH: {', '.join(missing)}. "
            "Source installation requires uv, Node.js >= 22 (including npm), and Rust stable."
        )
    node_version = subprocess.check_output(
        [tools["node"], "--version"], cwd=ROOT, encoding="utf-8",
    ).strip()
    if int(node_version.removeprefix("v").split(".")[0]) < 22:
        raise SystemExit(f"Node.js >= 22 is required; found {node_version}.")

    environment = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(ROOT / ".venv")}
    command = [tools["uv"], "sync", "--locked"]
    if not options.dev:
        command.append("--no-dev")
    if options.server:
        command.extend(["--extra", "server"])
    steps = [
        ("Installing frontend dependencies", [tools["npm"], "ci"]),
        ("Building frontend bundles", [tools["npm"], "run", "build"]),
        ("Building sandbox helper", [tools["cargo"], "build", "--release", "--locked",
                                    "--manifest-path", "nosis-sandbox/Cargo.toml"]),
        ("Syncing Python dependencies", command),
    ]
    for index, (description, arguments) in enumerate(steps, start=1):
        print(f"[{index}/{len(steps)}] {description}", flush=True)
        subprocess.run(arguments, cwd=ROOT, env=environment, check=True)

    executable_directory = Path(subprocess.check_output(
        [tools["uv"], "tool", "dir", "--bin"], cwd=ROOT, env=environment, encoding="utf-8",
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

    subprocess.run([tools["uv"], "tool", "update-shell"], cwd=ROOT, env=environment, check=True)


if __name__ == "__main__":
    main()
