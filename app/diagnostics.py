"""Small, safe checks: no media processing and no private paths in responses."""

import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from app.config import Settings

TOOL_TIMEOUT_SECONDS = 5
DATA_FOLDERS = ("inbox", "lectures", "temp")


def data_status(data_root: Path) -> dict:
    try:
        root = data_root.resolve()
        # Resolve all children before writing, including existing Windows junctions.
        folders = [root / name for name in DATA_FOLDERS]
        if any(not folder.resolve().is_relative_to(root) for folder in folders):
            raise ValueError("Data folder escapes configured root.")
        root.mkdir(parents=True, exist_ok=True)
        for folder in folders:
            folder.mkdir(exist_ok=True)
            if not folder.resolve().is_relative_to(root):
                raise ValueError("Data folder escapes configured root.")
        # Test actual writes, rather than relying on permission flags alone.
        for folder in [root, *folders]:
            with tempfile.TemporaryFile(dir=folder) as probe:
                probe.write(b"recora write check")
                probe.flush()
        return {"writable": True, "message": "Recora data folders are writable."}
    except (OSError, ValueError, RuntimeError):
        return {
            "writable": False,
            "message": "Cannot safely create or write Recora data folders. Check local configuration and permissions.",
        }


def tool_status(name: str, configured_path: str) -> dict:
    executable = shutil.which(configured_path)
    if not executable:
        return {
            "available": False, "version": None,
            "message": f"{name} was not found. Install FFmpeg manually and add its bin folder to PATH, or configure its executable path.",
        }
    # Batch files can invoke a Windows shell even with shell=False. Accept native
    # executables only on Windows, including when an explicit path is configured.
    if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
        return {"available": False, "version": None,
                "message": f"{name} must be a native .exe executable."}
    try:
        result = subprocess.run(
            [executable, "-version"], shell=False,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=TOOL_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        return {"available": False, "version": None,
                "message": f"{name} version check timed out."}
    except OSError:
        return {"available": False, "version": None,
                "message": f"{name} could not be executed. Check its installation."}
    # Return only the version token, never raw output, build flags, or paths.
    match = re.match(rf"^{name} version ([A-Za-z0-9][A-Za-z0-9._+~:-]{{0,99}})(?:\s|$)", result.stdout)
    if result.returncode != 0 or not match:
        return {"available": False, "version": None,
                "message": f"{name} did not return a valid version. Check its installation."}
    return {"available": True, "version": match.group(1),
            "message": f"{name} is available."}


def system_status(settings: Settings) -> dict:
    python_supported = sys.version_info >= (3, 11)
    checks = {
        "python": {"version": platform.python_version(), "supported": python_supported,
                   "message": "Python is supported." if python_supported else "Python 3.11 or newer is required."},
        "ffmpeg": tool_status("ffmpeg", settings.ffmpeg_path),
        "ffprobe": tool_status("ffprobe", settings.ffprobe_path),
        "data": data_status(settings.data_root),
    }
    ready = (python_supported and checks["ffmpeg"]["available"]
             and checks["ffprobe"]["available"] and checks["data"]["writable"])
    return {"status": "ok" if ready else "attention_required", "app": "recora", **checks}
