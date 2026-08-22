"""CUDA 12 runtime shim for ctranslate2 / faster-whisper.

ctranslate2 is built against CUDA 12 and needs libcublas.so.12 and the
cudnn libraries. The nvidia pip wheels (nvidia-cublas-cu12,
nvidia-cudnn-cu12) ship the real CUDA 12 runtime; symlink names from a
different CUDA major version are an ABI lie and crash with undefined
symbol errors under load.

LD_LIBRARY_PATH must be set before the process starts, so when the
wheel lib dirs exist but are not yet on the path we re-exec once,
using a guard env var so it can never loop. Without the wheels we do
nothing and let ctranslate2 fall back to system CUDA libraries.

Install the wheels with: pip install -e ".[cuda]"
CPU-only machines work without any of this.
"""

import importlib.util
import os
import sys

_RESTART_FLAG = "__REEL_WATCHER_RESTARTED"

# Each wheel ships its shared libraries under <package>/lib.
_NVIDIA_LIB_PACKAGES = ("nvidia.cublas", "nvidia.cudnn")


def _lib_dirs() -> list[str]:
    """Existing lib directories of the installed nvidia wheels.

    Never raises: a missing or odd package just contributes nothing.
    """
    dirs: list[str] = []
    for package in _NVIDIA_LIB_PACKAGES:
        try:
            spec = importlib.util.find_spec(package)
        except (ImportError, ValueError):
            continue
        if spec is None or not spec.submodule_search_locations:
            continue
        lib = os.path.join(list(spec.submodule_search_locations)[0], "lib")
        if os.path.isdir(lib):
            dirs.append(lib)
    return dirs


def ensure() -> None:
    """Put the nvidia wheel libs on LD_LIBRARY_PATH, re-execing if needed.

    Safe to call from any entry point, any number of times. No-ops when
    the packages are absent or their dirs are already on the path.
    """
    dirs = _lib_dirs()
    if not dirs:
        return

    current = os.environ.get("LD_LIBRARY_PATH", "")
    missing = [d for d in dirs if d not in current.split(os.pathsep)]
    if not missing:
        return
    if sys.argv[0] in ("-c", "-"):
        # Started as `python -c "..."` or `python -` (piped script). Here
        # argv has no script name and re-executing would lose the program
        # text, killing the process. Skip the restart and run as-is.
        return
    if _RESTART_FLAG in os.environ:
        # Already re-executed once; nothing more we can do.
        return

    env = {
        **os.environ,
        "LD_LIBRARY_PATH": os.pathsep.join(dirs + ([current] if current else [])),
        _RESTART_FLAG: "1",
    }
    os.execve(sys.executable, [sys.executable] + sys.argv, env)
