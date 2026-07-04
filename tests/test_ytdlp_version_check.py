import json
from types import SimpleNamespace
from unittest.mock import patch

import server


class FakePyPIResponse:
    def __init__(self, version):
        self.body = json.dumps({"info": {"version": version}}).encode()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.body


def fake_version_result(version):
    return SimpleNamespace(returncode=0, stdout=f"{version}\n", stderr="")


def run_check(installed, latest, warn=True):
    with (
        patch("server.subprocess.run", return_value=fake_version_result(installed)) as run,
        patch("server.urllib.request.urlopen", return_value=FakePyPIResponse(latest)) as urlopen,
    ):
        status = server._check_ytdlp_version(warn=warn)

    return status, run, urlopen


def test_check_ytdlp_version_warns_when_extractors_are_stale(capsys):
    status, run, urlopen = run_check("2026.06.01", "2026.06.10")

    assert status == {
        "installed": "2026.06.01",
        "latest": "2026.06.10",
        "outdated": True,
        "stale": True,
        "days_outdated": 9,
        "warning": (
            "[reel-watcher] yt-dlp 2026.06.01 is outdated (latest: 2026.06.10). "
            "Extractors may be stale. Run: pip install -U yt-dlp"
        ),
        "error": "",
    }
    assert "pip install -U yt-dlp" in capsys.readouterr().err
    run.assert_called_once()
    urlopen.assert_called_once_with("https://pypi.org/pypi/yt-dlp/json", timeout=3)


def test_check_ytdlp_version_does_not_warn_within_stale_threshold(capsys):
    status, _, _ = run_check("2026.06.03", "2026.06.10")

    assert status["outdated"] is True
    assert status["stale"] is False
    assert status["days_outdated"] == 7
    assert status["warning"] == ""
    assert capsys.readouterr().err == ""


def test_check_ytdlp_version_does_not_warn_when_current(capsys):
    status, _, _ = run_check("2026.06.10", "2026.06.10")

    assert status["outdated"] is False
    assert status["stale"] is False
    assert status["days_outdated"] == 0
    assert capsys.readouterr().err == ""


def test_check_ytdlp_version_handles_newer_local_version(capsys):
    status, _, _ = run_check("2026.06.11", "2026.06.10")

    assert status["outdated"] is False
    assert status["stale"] is False
    assert status["days_outdated"] == -1
    assert capsys.readouterr().err == ""


def test_check_ytdlp_version_is_nonfatal_when_ytdlp_fails(capsys):
    with patch("server.subprocess.run", side_effect=OSError("yt-dlp missing")):
        status = server._check_ytdlp_version()

    assert status["error"] == "yt-dlp missing"
    assert status["outdated"] is False
    assert status["stale"] is False
    assert capsys.readouterr().err == ""


def test_check_ytdlp_version_is_nonfatal_when_pypi_fails(capsys):
    with (
        patch("server.subprocess.run", return_value=fake_version_result("2026.06.01")),
        patch("server.urllib.request.urlopen", side_effect=TimeoutError("offline")),
    ):
        status = server._check_ytdlp_version()

    assert status["error"] == "offline"
    assert status["outdated"] is False
    assert status["stale"] is False
    assert capsys.readouterr().err == ""


def test_start_ytdlp_version_check_honors_skip_env(monkeypatch):
    monkeypatch.setenv("REEL_WATCHER_SKIP_YTDLP_VERSION_CHECK", "1")

    with patch("server.threading.Thread") as thread:
        server._start_ytdlp_version_check()

    thread.assert_not_called()


def test_start_ytdlp_version_check_runs_in_daemon_thread(monkeypatch):
    monkeypatch.delenv("REEL_WATCHER_SKIP_YTDLP_VERSION_CHECK", raising=False)

    with patch("server.threading.Thread") as thread:
        server._start_ytdlp_version_check()

    thread.assert_called_once_with(target=server._check_ytdlp_version, daemon=True)
    thread.return_value.start.assert_called_once_with()


def test_check_ytdlp_version_tool_is_registered_and_uses_helper(monkeypatch):
    expected = {
        "installed": "2026.06.01",
        "latest": "2026.06.10",
        "outdated": True,
        "stale": True,
        "days_outdated": 9,
        "warning": "warning",
        "error": "",
    }
    calls = []

    def fake_check(warn=True):
        calls.append(warn)
        return expected

    monkeypatch.setattr(server, "_check_ytdlp_version", fake_check)

    assert server.check_ytdlp_version() == expected
    assert calls == [False]
    assert "check_ytdlp_version" in server.mcp._tool_manager._tools
