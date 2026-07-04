import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def _result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["yt-dlp"], returncode, stdout=stdout, stderr=stderr)


def test_auth_failure_with_valid_session_retries_once_without_session_error(monkeypatch):
    calls = []
    probe_browsers = []
    results = [
        _result(1, stderr="ERROR: Login required to access this post"),
        _result(1, stderr="ERROR: temporary network failure"),
    ]

    def fake_run(args, capture_output=True, text=True):
        calls.append((args, capture_output, text))
        return results.pop(0)

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    def fake_session_active(browser):
        probe_browsers.append(browser)
        return True

    monkeypatch.setattr(server, "_instagram_session_active", fake_session_active)

    result = server._run_ytdlp(
        [
            "yt-dlp",
            "--cookies-from-browser",
            "chrome",
            "https://www.instagram.com/reel/example/",
        ]
    )

    assert result.stderr == "ERROR: temporary network failure"
    assert len(calls) == 2
    assert probe_browsers == [("chrome", None, None, None)]


def test_auth_failure_with_dead_session_raises_session_cookie_error(monkeypatch):
    calls = []
    probe_browsers = []

    def fake_run(args, capture_output=True, text=True):
        calls.append(args)
        return _result(1, stderr="ERROR: Sign in to confirm your age")

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    def fake_session_active(browser):
        probe_browsers.append(browser)
        return False

    monkeypatch.setattr(server, "_instagram_session_active", fake_session_active)

    with pytest.raises(server.SessionCookieError, match="Log in to Instagram"):
        server._run_ytdlp(
            [
                "yt-dlp",
                "--cookies-from-browser",
                "edge",
                "https://www.instagram.com/reel/example/",
            ]
        )

    assert len(calls) == 1
    assert probe_browsers == [("edge", None, None, None)]


def test_auth_classifier_ignores_generic_cookie_and_private_mentions():
    assert not server._yt_dlp_auth_failure("WARNING: cookies were loaded from browser")
    assert not server._yt_dlp_auth_failure("ERROR: this private post has no extractable media")
    assert not server._yt_dlp_auth_failure("ERROR: private content may need cookies")
    assert server._yt_dlp_auth_failure("ERROR: Login required to view this content")


def test_non_instagram_auth_failure_does_not_probe_instagram_session(monkeypatch):
    def fail_session_probe(browser):
        raise AssertionError("unexpected probe")

    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda args, capture_output=True, text=True: _result(
            1,
            stderr="ERROR: Login required to view this content",
        ),
    )
    monkeypatch.setattr(server, "_instagram_session_active", fail_session_probe)

    result = server._run_ytdlp(["yt-dlp", "https://www.youtube.com/watch?v=example"])

    assert result.returncode == 1


def test_instagram_auth_probe_uses_command_cookie_browser(monkeypatch):
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda args, capture_output=True, text=True: _result(
            1,
            stderr="ERROR: Login required to view this content",
        ),
    )

    seen = []

    def fake_session_active(browser):
        seen.append(browser)
        return False

    monkeypatch.setattr(server, "_instagram_session_active", fake_session_active)

    with pytest.raises(server.SessionCookieError):
        server._run_ytdlp(
            [
                "yt-dlp",
                "--cookies-from-browser=chromium",
                "https://www.instagram.com/reel/example/",
            ]
        )

    assert seen == [("chromium", None, None, None)]


def test_instagram_auth_probe_preserves_full_cookie_browser_spec(monkeypatch):
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda args, capture_output=True, text=True: _result(
            1,
            stderr="ERROR: Login required to view this content",
        ),
    )

    seen = []

    def fake_session_active(browser_spec):
        seen.append(browser_spec)
        return False

    monkeypatch.setattr(server, "_instagram_session_active", fake_session_active)

    with pytest.raises(server.SessionCookieError):
        server._run_ytdlp(
            [
                "yt-dlp",
                "--cookies-from-browser",
                "firefox:Work::none",
                "https://www.instagram.com/reel/example/",
            ]
        )

    assert seen == [("firefox", "Work", None, "none")]


def test_cookie_loader_uses_ytdlp_browser_extractor(monkeypatch):
    import yt_dlp.cookies

    calls = []
    fake_cookie = types.SimpleNamespace(
        name="sessionid",
        value="abc123",
        domain=".instagram.com",
        path="/",
    )
    ignored_cookie = types.SimpleNamespace(
        name="other",
        value="ignored",
        domain=".example.com",
        path="/",
    )

    def fake_extract_cookies_from_browser(browser, profile=None, *, keyring=None, container=None):
        calls.append((browser, profile, keyring, container))
        return [fake_cookie, ignored_cookie]

    monkeypatch.setattr(
        yt_dlp.cookies,
        "extract_cookies_from_browser",
        fake_extract_cookies_from_browser,
    )
    monkeypatch.setattr(
        server,
        "_find_firefox_cookies",
        lambda: (_ for _ in ()).throw(AssertionError("unexpected cookie_file lookup")),
    )

    cookies = server._instagram_cookies("chrome+gnomekeyring:Profile 2")

    assert calls == [("chrome", "Profile 2", "GNOMEKEYRING", None)]
    assert cookies == [
        {
            "name": "sessionid",
            "value": "abc123",
            "domain": ".instagram.com",
            "path": "/",
        }
    ]


def test_video_transcript_preserves_no_video_formats_as_carousel(monkeypatch, tmp_path):
    calls = []

    def fake_run_ytdlp(args):
        calls.append(args)
        if "--write-auto-sub" in args:
            return _result(0)
        return _result(1, stderr="ERROR: No video formats found")

    monkeypatch.setattr(server, "_run_ytdlp", fake_run_ytdlp)

    transcript, is_carousel = server._get_video_transcript(
        "https://www.instagram.com/p/carousel/",
        "en",
        str(tmp_path),
    )

    assert transcript == ""
    assert is_carousel is True
    assert len(calls) == 2
