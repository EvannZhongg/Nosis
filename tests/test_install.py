import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import venv
from unittest.mock import patch

from pip._vendor.distlib.scripts import ScriptMaker, enquote_executable

from scripts import install


class InstallTest(unittest.TestCase):
    def test_locked_sync_failure_keeps_existing_global_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = root / "nosis-server"
            command.write_bytes(b"existing command")
            with (
                patch.object(install, "ROOT", root),
                patch.object(install.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "uv")),
                patch.object(install.subprocess, "check_output") as locate,
                self.assertRaises(subprocess.CalledProcessError),
            ):
                install.main(["--server"])
            locate.assert_not_called()
            self.assertEqual(command.read_bytes(), b"existing command")

    def test_global_launchers_use_the_synced_environment_from_another_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ("源码 checkout " + "nested-" * 12)
            scripts = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
            venv.EnvBuilder(with_pip=False).create(root / ".venv")
            executable_directory = Path(directory) / "全局 commands"
            executable_directory.mkdir()
            (root / "pyproject.toml").write_text(
                '[project.scripts]\nnosis = "interfaces.launch:main"\nnosis-server = "interfaces.application_host:main"\n',
                encoding="utf-8",
            )
            names = ["nosis", "nosis-server"]
            maker = ScriptMaker(None, str(scripts))
            maker.executable = enquote_executable(str(scripts / ("python.exe" if os.name == "nt" else "python")))
            maker.variants = {""}
            # Standard console launchers must retain their interpreter path
            # when copied out of a long environment path with spaces and Unicode.
            for name in names:
                maker.make(f"{name} = json.tool:main")
                filename = name + (".exe" if os.name == "nt" else "")
                (executable_directory / filename).write_bytes(b"stale command")

            def run(command, **kwargs):
                if command[:2] == ["uv", "sync"]:
                    self.assertIn("--locked", command)
                    self.assertIn("--no-dev", command)
                    self.assertEqual(command[-2:], ["--extra", "server"])
                    self.assertEqual(kwargs["cwd"], root)
                    self.assertEqual(kwargs["env"]["UV_PROJECT_ENVIRONMENT"], str(root / ".venv"))
                return subprocess.CompletedProcess(command, 0)

            with (
                patch.object(install, "ROOT", root),
                patch.object(install.subprocess, "run", side_effect=run),
                patch.object(install.subprocess, "check_output", return_value=str(executable_directory) + "\n"),
            ):
                install.main(["--server"])

            for name in names:
                filename = name + (".exe" if os.name == "nt" else "")
                result = subprocess.run(
                    [str(executable_directory / filename), "--sort-keys"],
                    cwd=directory, input='{"b": 2, "a": 1}',
                    capture_output=True, text=True, check=True,
                    timeout=30,
                )
                self.assertEqual(list(json.loads(result.stdout)), ["a", "b"])

    def test_development_install_keeps_dev_dependencies_and_defaults_to_no_http(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text("[project.scripts]\n", encoding="utf-8")
            with (
                patch.object(install, "ROOT", root),
                patch.object(install.subprocess, "run") as run,
                patch.object(install.subprocess, "check_output", return_value=str(root / "bin")),
            ):
                install.main(["--dev"])
            self.assertEqual(run.call_args_list[0].args[0], ["uv", "sync", "--locked"])


if __name__ == "__main__":
    unittest.main()
