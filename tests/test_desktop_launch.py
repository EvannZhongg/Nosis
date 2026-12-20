import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_runtime.desktop.launch import open_app, open_url


class DesktopLaunchTest(unittest.TestCase):
    def test_windows_resolves_executable_names_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root / "notepad.exe"
            exe.touch()
            with (
                patch.object(sys, "platform", "win32"),
                patch.dict(os.environ, PATH=folder),
                patch("os.startfile", create=True) as start,
            ):
                open_app("notepad")
                start.assert_called_once_with(str(exe))
                open_app("notepad.exe")
                start.assert_called_with(str(exe))

    def test_windows_uses_only_unique_system_display_names(self) -> None:
        com = Mock(com_error=OSError)
        client = Mock()
        folder = client.Dispatch.return_value.NameSpace.return_value
        editor = Mock(Name="My Editor")
        paint = Mock(Name="画图")
        folder.Items.return_value = [editor, paint]
        with (
            patch.object(sys, "platform", "win32"),
            patch.dict(sys.modules, {"pythoncom": com, "win32com.client": client}),
            patch("os.get_exec_path", return_value=[]),
            patch("os.startfile", create=True) as start,
        ):
            open_app("my editor")
            editor.InvokeVerb.assert_called_once_with()
            open_app("画图")
            paint.InvokeVerb.assert_called_once_with()
            for name in ("Editor", "notepad --flag", "paint", "设置", "vscode"):
                with self.assertRaisesRegex(ValueError, "could not find"):
                    open_app(name)
            folder.Items.return_value = [editor, Mock(Name="MY EDITOR")]
            with self.assertRaisesRegex(ValueError, "Multiple apps"):
                open_app("my editor")
            editor.InvokeVerb.assert_called_once_with()
            start.assert_not_called()
            self.assertEqual(com.CoInitialize.call_count, com.CoUninitialize.call_count)

    def test_rejects_paths_switches_uris_and_invalid_web_targets(self) -> None:
        with patch.object(sys, "platform", "win32"), patch("os.startfile", create=True) as start:
            for app in (None, "  ", "/bin/sh", r"C:\app.exe", "--args", "file:foo", "x|y"):
                with self.subTest(app=app), self.assertRaises(ValueError):
                    open_app(app)
            for url in (
                None, "", "http://", "https:///bad", "file:///tmp/x", "javascript:alert(1)",
                "ms-settings:", "http://user@example.org", "https://example.org:99999",
                "example.org\nother", r"example.org\path",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    open_url(url)
            start.assert_not_called()

    def test_mac_uses_one_argument_per_target_and_reports_failure(self) -> None:
        with patch.object(sys, "platform", "darwin"), patch("subprocess.run") as run:
            run.return_value.returncode = 0
            open_app("Text Edit")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-a", "Text Edit"])
            open_url("localhost:8080/a?b=1&c=2")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "https://localhost:8080/a?b=1&c=2"])
            run.return_value.returncode = 1
            run.return_value.stderr = "unknown app"
            with self.assertRaisesRegex(RuntimeError, "unknown app"):
                open_app("Missing")

    def test_linux_launch_does_not_inherit_bridge_streams(self) -> None:
        with (
            patch.object(sys, "platform", "linux"),
            patch("shutil.which", return_value=os.path.abspath("editor")) as which,
            patch("subprocess.Popen") as popen,
        ):
            open_app("editor")
            which.assert_called_once_with("editor")
            self.assertEqual(popen.call_args.args[0], (which.return_value,))
            for stream in ("stdin", "stdout", "stderr"):
                self.assertEqual(popen.call_args.kwargs[stream], subprocess.DEVNULL)
            open_url("http://example.com")
            self.assertEqual(popen.call_args.args[0], ("xdg-open", "http://example.com"))
