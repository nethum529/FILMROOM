import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cookies
import server


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def test_health_ffmpeg_reports_missing_binary(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    result = server._health_ffmpeg()
    assert result["ok"] is False
    assert result["error"] == "ffmpeg not found in PATH"


def test_health_tesseract_reads_version_from_stderr(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert cmd == ["tesseract", "--version"]
        return _completed(stderr="tesseract 5.3.0\n leptonica-1.82.0\n")

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    result = server._health_tesseract()
    assert result["ok"] is True
    assert result["version"].startswith("tesseract 5.3.0")


def test_health_ytdlp_reports_nonzero_exit(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert cmd[-1] == "--version"
        return _completed(returncode=1, stderr="some traceback line\n")

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    result = server._health_ytdlp()
    assert result["ok"] is False
    assert result["error"] == "some traceback line"


def test_health_cuda_whisper_handles_probe_failure(monkeypatch):
    def boom():
        raise RuntimeError("libcuda broke")

    monkeypatch.setattr(server.ctranslate2, "get_cuda_device_count", boom)
    result = server._health_cuda_whisper()
    assert result["ok"] is False
    assert "CUDA probe failed" in result["error"]


def test_health_cookie_profile_without_source(monkeypatch):
    monkeypatch.setattr(
        cookies, "cookie_source", lambda: {"spec": None, "profile_dir": None}
    )
    result = server._health_cookie_profile()
    assert result["ok"] is False
    assert "No cookie source found" in result["error"]


def test_health_instagram_session_missing_profile(monkeypatch):
    monkeypatch.setattr(
        cookies, "cookie_source", lambda: {"spec": None, "profile_dir": None}
    )
    result = server._health_instagram_session()
    assert result["found"] is False
    assert "sessionid could be looked up" in result["error"]


def test_health_instagram_session_uses_public_accessor(monkeypatch):
    monkeypatch.setattr(
        cookies,
        "cookie_source",
        lambda: {"spec": "firefox:/tmp/fake", "profile_dir": "/tmp/fake"},
    )
    monkeypatch.setattr(cookies, "has_instagram_session", lambda: True)
    assert server._health_instagram_session() == {"found": True}

    monkeypatch.setattr(cookies, "has_instagram_session", lambda: False)
    missing = server._health_instagram_session()
    assert missing["found"] is False
    assert "sessionid" in missing["error"]


def test_health_x_auth_token_found_and_missing(monkeypatch):
    rows_with = [{"name": "auth_token"}, {"name": "guest_id"}]
    monkeypatch.setattr(cookies, "get_cookies_for_domain", lambda domain: rows_with)
    assert server._health_x_auth_token() == {"found": True}

    monkeypatch.setattr(cookies, "get_cookies_for_domain", lambda domain: [])
    missing = server._health_x_auth_token()
    assert missing["found"] is False
    assert "auth_token" in missing["error"]

    def raise_no_profile(domain):
        raise RuntimeError("No Firefox-family profile with cookies found")

    monkeypatch.setattr(cookies, "get_cookies_for_domain", raise_no_profile)
    failed = server._health_x_auth_token()
    assert failed["found"] is False
    assert "profile" in failed["error"]


def test_health_cache_db_counts_rows(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    import cache

    cache.cache_set("https://example.com/a", content="hello")

    result = server._health_cache_db()
    assert result["ok"] is True
    assert result["path"] == str(tmp_path / "transcripts.db")
    assert result["rows"] == 1


def test_health_check_never_raises_and_covers_all_checks(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    def broken_run(cmd, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr(server.subprocess, "run", broken_run)

    report = server.health_check()

    expected = {name for name, _ in server._HEALTH_CHECKS}
    assert set(report) == expected
    for name in ("ffmpeg", "tesseract", "ytdlp"):
        assert report[name]["ok"] is False
        assert isinstance(report[name]["error"], str)


def test_health_check_tool_is_registered_on_mcp_server(tmp_path):
    tools = server.mcp._tool_manager._tools
    assert "health_check" in tools
