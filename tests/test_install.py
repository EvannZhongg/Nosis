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
    def setUp(self):
        self.tools = {name: str(Path("tools") / name) for name in ("uv", "node", "npm", "npm.cmd", "cargo")}
        self.npm = self.tools["npm.cmd" if os.name == "nt" else "npm"]
        self.which = self.enterContext(patch.object(install.shutil, "which", side_effect=self.tools.get))

    def test_missing_tools_stop_before_running_any_commands(self):
        for name in ("uv", "node", "npm.cmd" if os.name == "nt" else "npm", "cargo"):
            with self.subTest(tool=name):
                available = {key: value for key, value in self.tools.items() if key != name}
                self.which.side_effect = available.get
                with (
                    patch.object(install.subprocess, "run") as run,
                    patch.object(install.subprocess, "check_output") as output,
                    self.assertRaisesRegex(SystemExit, name.removesuffix(".cmd")),
                ):
                    install.main([])
                run.assert_not_called()
                output.assert_not_called()

    def test_old_node_stops_before_installing(self):
        with (
            patch.object(install.subprocess, "run") as run,
            patch.object(install.subprocess, "check_output", return_value="v20.19.0\n"),
            self.assertRaisesRegex(SystemExit, "Node.js >= 22.*v20.19.0"),
        ):
            install.main([])
        run.assert_not_called()

    def test_failed_build_or_sync_stops_before_registering_global_commands(self):
        steps = [
            [self.npm, "ci"],
            [self.npm, "run", "build"],
            [self.tools["cargo"], "build", "--release", "--locked", "--manifest-path", "nosis-sandbox/Cargo.toml"],
            [self.tools["uv"], "sync", "--locked", "--no-dev", "--extra", "server"],
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = root / "nosis-server"
            command.write_bytes(b"existing command")
            for index, step in enumerate(steps):
                with self.subTest(step=step):
                    with (
                        patch.object(install, "ROOT", root),
                        patch.object(install.subprocess, "run", side_effect=[
                            *[subprocess.CompletedProcess(arguments, 0) for arguments in steps[:index]],
                            subprocess.CalledProcessError(1, step),
                        ]) as run,
                        patch.object(install.subprocess, "check_output", return_value="v22.0.0\n") as output,
                        self.assertRaises(subprocess.CalledProcessError),
                    ):
                        install.main(["--server"])
                    self.assertEqual([call.args[0] for call in run.call_args_list], steps[:index + 1])
                    output.assert_called_once_with([self.tools["node"], "--version"], cwd=root, encoding="utf-8")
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
                self.assertEqual(kwargs["cwd"], root)
                self.assertEqual(kwargs["env"]["UV_PROJECT_ENVIRONMENT"], str(root / ".venv"))
                self.assertTrue(kwargs["check"])
                if command[:2] == [self.tools["uv"], "sync"]:
                    self.assertIn("--locked", command)
                    self.assertIn("--no-dev", command)
                    self.assertEqual(command[-2:], ["--extra", "server"])
                return subprocess.CompletedProcess(command, 0)

            with (
                patch.object(install, "ROOT", root),
                patch.object(install.subprocess, "run", side_effect=run) as commands,
                patch.object(install.subprocess, "check_output", side_effect=["v24.0.0\n", str(executable_directory) + "\n"]),
            ):
                install.main(["--server"])
            self.assertEqual([call.args[0] for call in commands.call_args_list], [
                [self.npm, "ci"],
                [self.npm, "run", "build"],
                [self.tools["cargo"], "build", "--release", "--locked", "--manifest-path", "nosis-sandbox/Cargo.toml"],
                [self.tools["uv"], "sync", "--locked", "--no-dev", "--extra", "server"],
                [self.tools["uv"], "tool", "update-shell"],
            ])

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
                patch.object(install.subprocess, "check_output", side_effect=["v22.0.0\n", str(root / "bin")]),
            ):
                install.main(["--dev"])
            self.assertEqual(run.call_args_list[3].args[0], [self.tools["uv"], "sync", "--locked"])


if __name__ == "__main__":
    unittest.main()
