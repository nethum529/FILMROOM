import os

import pytest


os.environ.setdefault("__REEL_WATCHER_RESTARTED", "1")


@pytest.fixture(autouse=True)
def isolate_config(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CONFIG", str(tmp_path / "config.json"))
