import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def test_login_required():
    stderr = (
        "ERROR: [instagram] DZ4: login required to view this content. "
        "Use --cookies-from-browser or --cookies for authentication."
    )
    message = server._friendly_ytdlp_error(stderr)
    assert message is not None
    assert "Login required" in message
    assert "cookies" in message.lower()


def test_rate_limited():
    stderr = "ERROR: unable to download video data: HTTP Error 429: Too Many Requests"
    message = server._friendly_ytdlp_error(stderr)
    assert message is not None
    assert "Rate limited" in message


def test_geo_blocked():
    stderr = (
        "ERROR: This video is not available in your country "
        "because the uploader blocked it in your country."
    )
    message = server._friendly_ytdlp_error(stderr)
    assert message is not None
    assert "Geo blocked" in message


def test_video_unavailable():
    stderr = "ERROR: [youtube] abc123: Video unavailable. This video has been removed by the uploader."
    message = server._friendly_ytdlp_error(stderr)
    assert message is not None
    assert "unavailable" in message.lower()


def test_unknown_stderr_returns_none():
    stderr = "ERROR: something completely different happened"
    assert server._friendly_ytdlp_error(stderr) is None
    assert server._friendly_ytdlp_error("") is None


def test_list_videos_raises_friendly_message(monkeypatch):
    def fake_run(cmd, **kwargs):
        stderr = (
            "ERROR: [instagram] saved: login required to view this content. "
            "Use --cookies-from-browser for authentication."
        )
        import subprocess

        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    try:
        server._list_videos_from_page("https://www.youtube.com/playlist?list=x")
        raised = False
    except RuntimeError as exc:
        raised = True
        assert "Login required" in str(exc)
        assert "--cookies-from-browser" not in str(exc)
    assert raised


def test_list_videos_raises_raw_stderr_when_unknown(monkeypatch):
    def fake_run(cmd, **kwargs):
        import subprocess

        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="ERROR: weird custom failure"
        )

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    try:
        server._list_videos_from_page("https://www.youtube.com/playlist?list=x")
        raised = False
    except RuntimeError as exc:
        raised = True
        assert "weird custom failure" in str(exc)
    assert raised
