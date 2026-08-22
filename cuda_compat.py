"""CUDA 13 compat shim for ctranslate2 / faster-whisper.

LD_LIBRARY_PATH must be present when the process starts; os.environ changes
after startup don't affect the dynamic linker's search path cache. If the
CUDA 13-only compat dir exists and we haven't restarted yet, re-exec with
the correct env so ctranslate2 can find libcublas.so.12.

To set up the compat dir on a CUDA 13-only system:
  mkdir -p ~/.local/lib/cuda-compat
  ln -sf /opt/cuda/lib64/libcublas.so.13   ~/.local/lib/cuda-compat/libcublas.so.12
  ln -sf /opt/cuda/lib64/libcublasLt.so.13 ~/.local/lib/cuda-compat/libcublasLt.so.12
  ln -sf /opt/cuda/lib64/libcudart.so.13   ~/.local/lib/cuda-compat/libcudart.so.12
"""

import os
import sys

_CUDA_COMPAT = os.path.expanduser("~/.local/lib/cuda-compat")
_RESTART_FLAG = "__REEL_WATCHER_RESTARTED"


def ensure() -> None:
    """Make libcublas.so.12 visible before ctranslate2/faster_whisper import.

    Safe to call from any entry point, any number of times. Re-execs at
    most once per process; the restart guard survives the re-exec itself.
    """
    if not os.path.isdir(_CUDA_COMPAT):
        return
    if _RESTART_FLAG in os.environ:
        return
    env = {
        **os.environ,
        "LD_LIBRARY_PATH": _CUDA_COMPAT + ":" + os.environ.get("LD_LIBRARY_PATH", ""),
        _RESTART_FLAG: "1",
    }
    os.execve(sys.executable, [sys.executable] + sys.argv, env)
