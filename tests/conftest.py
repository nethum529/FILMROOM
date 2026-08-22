"""Test setup for reel-watcher."""

import os

# server.py may re-exec itself at import to set LD_LIBRARY_PATH for CUDA.
# That replay uses the caller's sys.argv, which makes no sense when the
# importer is the pytest runner, and kills the run. Tests never need the
# CUDA compat path, so preset the restart guard to skip the re-exec.
os.environ.setdefault("__REEL_WATCHER_RESTARTED", "1")
