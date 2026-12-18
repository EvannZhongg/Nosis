"""Launch installed applications and web URLs on the local desktop."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


def _open_windows_app(name: str) -> None:
    # Resolve only explicit PATH entries. ShellExecute on a bare name can pick
    # up a same-named executable in the workspace.
    key = name.casefold()
    exe = name if key.endswith(".exe") else name + ".exe"
    for directory in os.get_exec_path():
        path = Path(directory) / exe
        if path.is_absolute() and path.is_file():
            os.startfile(str(path))
            return

    # AppsFolder exposes localized names for both shortcuts and packaged apps.
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    try:
        folder = Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
        matches = [item for item in folder.Items() if item.Name.casefold() == key]
        if not matches:
            raise ValueError(f"open_app could not find an installed application named {name!r}")
        if len(matches) > 1:
            raise ValueError(f"Multiple apps named {name!r}. Specify an executable name on PATH.")
        matches[0].InvokeVerb()
    except pythoncom.com_error as error:
        raise OSError(f"Windows could not open {name!r}: {error}") from error
    finally:
        pythoncom.CoUninitialize()


def open_app(app: object) -> None:
    if not isinstance(app, str) or not app.strip():
        raise ValueError("open_app requires a non-empty app name")
    name = app.strip()
    if name.startswith("-") or name in {".", ".."} or re.search(r'[/\\:"<>|?*\x00-\x1f]', name):
        raise ValueError("open_app requires an application name without paths or arguments")
    if sys.platform == "win32":
        _open_windows_app(name)
    elif sys.platform == "darwin":
        _mac_open("-a", name)
    else:
        executable = shutil.which(name)
        if not executable or not os.path.isabs(executable):
            raise ValueError(f"open_app could not find {name!r} on PATH")
        _launch_linux(executable)


def open_url(url: object) -> None:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("open_url requires a non-empty url")
    url = url.strip()
    if re.search(r'[\s\\\x00-\x1f\x7f"]', url):
        raise ValueError("open_url requires a valid HTTP(S) URL")
    # A bare host:port looks like a URI scheme to urlsplit.
    if not urlsplit(url).scheme or re.match(r"^[^:/?#]+:\d+(?:[/?#]|$)", url):
        url = "https://" + url
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("open_url requires an HTTP(S) URL with a host and no credentials")
    _ = parsed.port  # Validate explicit ports before handing the URL to the OS.
    if sys.platform == "win32":
        os.startfile(url)
    elif sys.platform == "darwin":
        _mac_open(url)
    else:
        _launch_linux("xdg-open", url)


def _mac_open(*args: str) -> None:
    result = subprocess.run(["/usr/bin/open", *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "macOS could not open the requested target")


def _launch_linux(*args: str) -> None:
    # GUI processes can outlive the turn and must not inherit Bridge streams.
    subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
