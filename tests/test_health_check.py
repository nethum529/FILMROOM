import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import server


def _completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_health_check_reports_ready_when_all_dependency_checks_pass():
    def fake_import(name):
        if name == "faster_whisper":
            return SimpleNamespace(WhisperModel=object)
        if name == "scrapling.fetchers":
            return SimpleNamespace(DynamicFetcher=object)
        raise AssertionError(f"unexpected import: {name}")

    with (
        patch.object(
            server.subprocess,
            "run",
            side_effect=[
                _completed("2026.01.01\n"),
                _completed("ffmpeg version 7.0\n"),
                _completed("tesseract 5.3.0\n"),
            ],
        ) as run,
        patch.object(server, "_import_module", side_effect=fake_import),
        patch.object(server, "_check_playwright_chromium", return_value={"status": "ok", "detail": "chromium launches"}),
        patch.object(server, "_detect_browser", return_value="firefox"),
        patch.object(server, "_find_firefox_cookies", return_value="/tmp/cookies.sqlite"),
        patch.object(server, "_instagram_cookies", return_value=[{"name": "sessionid"}]),
        patch.object(server, "_get_cuda_device_count", return_value=1),
        patch.object(server, "_DEVICE", "cuda"),
        patch.object(server, "_COMPUTE_TYPE", "float16"),
        patch.object(server, "_WHISPER_MODEL", "small"),
    ):
        result = server.health_check()

    assert result["status"] == "ready"
    checks = result["checks"]
    assert result["yt_dlp"] == checks["yt_dlp"]
    assert checks["yt_dlp"]["detail"] == "2026.01.01"
    assert checks["ffmpeg"]["detail"] == "ffmpeg version 7.0"
    assert checks["whisper"] == {
        "status": "ok",
        "detail": "faster-whisper import ok",
        "device": "cuda",
        "compute_type": "float16",
        "model": "small",
    }
    assert checks["firefox_cookies"]["cookie_count"] == 1
    assert checks["cuda"]["device_count"] == 1
    assert run.call_args_list[0].args[0] == [
        sys.executable,
        "-m",
        "yt_dlp",
        "--version",
    ]
    assert run.call_args_list[1].args[0] == ["ffmpeg", "-version"]
    assert run.call_args_list[2].args[0] == ["tesseract", "--version"]


def test_health_check_reports_issues_when_optional_session_checks_warn():
    with (
        patch.object(server, "_run_version_check", return_value={"status": "ok", "detail": "ok"}),
        patch.object(server, "_check_whisper", return_value={"status": "ok", "detail": "ok"}),
        patch.object(server, "_check_scrapling", return_value={"status": "ok", "detail": "ok"}),
        patch.object(server, "_check_playwright_chromium", return_value={"status": "ok", "detail": "ok"}),
        patch.object(server, "_check_browser", return_value={"status": "warning", "detail": "no browser"}),
        patch.object(server, "_check_firefox_cookies", return_value={"status": "warning", "detail": "no cookies"}),
        patch.object(server, "_check_cuda", return_value={"status": "ok", "detail": "ok"}),
    ):
        result = server.health_check()

    assert result["status"] == "issues_found"
    assert result["checks"]["browser"]["status"] == "warning"
    assert result["checks"]["firefox_cookies"]["status"] == "warning"


def test_run_version_check_marks_missing_when_binary_is_not_found():
    with patch.object(server.subprocess, "run", side_effect=FileNotFoundError):
        result = server._run_version_check(["ffmpeg", "-version"], "install ffmpeg")

    assert result == {"status": "missing", "detail": "install ffmpeg"}


def test_run_version_check_includes_stderr_from_failed_command():
    with patch.object(
        server.subprocess,
        "run",
        return_value=_completed(stderr="No module named yt_dlp\n", returncode=1),
    ):
        result = server._run_version_check(
            [sys.executable, "-m", "yt_dlp", "--version"],
            "run: pip install yt-dlp",
        )

    assert result["status"] == "missing"
    assert result["detail"] == "run: pip install yt-dlp: No module named yt_dlp"


def test_run_version_check_handles_timeout_as_error():
    with patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 10)):
        result = server._run_version_check(["ffmpeg", "-version"], "install ffmpeg")

    assert result == {
        "status": "error",
        "detail": "version check timed out",
        "command": ["ffmpeg", "-version"],
    }


def test_check_whisper_reports_missing_dependency():
    with patch.object(server, "_import_module", side_effect=ImportError):
        result = server._check_whisper()

    assert result == {"status": "missing", "detail": "run: pip install faster-whisper"}


def test_check_whisper_reports_broken_dependency():
    with patch.object(server, "_import_module", return_value=SimpleNamespace()):
        result = server._check_whisper()

    assert result["status"] == "error"
    assert "WhisperModel" in result["detail"]


def test_check_playwright_chromium_reports_missing_browser_binary():
    browser_type = SimpleNamespace(
        launch=lambda headless=True: (_ for _ in ()).throw(RuntimeError("Executable doesn't exist"))
    )
    playwright = SimpleNamespace(chromium=browser_type)

    class PlaywrightManager:
        def __enter__(self):
            return playwright

        def __exit__(self, exc_type, exc, tb):
            return None

    manager = PlaywrightManager()
    module = SimpleNamespace(sync_playwright=lambda: manager)

    with patch.object(server, "_import_module", return_value=module):
        result = server._check_playwright_chromium()

    assert result["status"] == "missing"
    assert result["detail"].startswith("run: python -m playwright install chromium")


def test_check_cuda_reports_ctranslate2_import_failure_without_crashing():
    with (
        patch.object(server, "ctranslate2", None),
        patch.object(server, "_CTRANSLATE2_IMPORT_ERROR", ImportError("no ctranslate2")),
    ):
        result = server._check_cuda()

    assert result["status"] == "error"
    assert "ctranslate2 import failed" in result["detail"]


def test_check_firefox_cookies_warns_without_profile_or_session():
    with patch.object(server, "_find_firefox_cookies", side_effect=RuntimeError("no cookies")):
        result = server._check_firefox_cookies()

    assert result == {"status": "warning", "detail": "no cookies"}


def test_health_check_is_registered_as_mcp_tool():
    assert "health_check" in server.mcp._tool_manager._tools
