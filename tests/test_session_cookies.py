import sys
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def _completed(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_instagram_collection_fails_before_fetch_when_session_cookie_is_missing(monkeypatch):
    fetch = Mock()
    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", SimpleNamespace(DynamicFetcher=SimpleNamespace(fetch=fetch)))
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [{"name": "csrftoken", "value": "token"}])

    with pytest.raises(server.SessionCookieError) as excinfo:
        server._list_instagram_collection("https://www.instagram.com/user/saved/list/123/")

    assert excinfo.value.details["code"] == "session_cookie_expired"
    assert excinfo.value.details["platform"] == "instagram"
    assert "missing required cookie" in excinfo.value.details["reason"]
    assert "Open Firefox" in excinfo.value.details["action"]
    fetch.assert_not_called()


def test_instagram_collection_fails_before_fetch_when_session_cookie_is_expired(monkeypatch):
    fetch = Mock()
    now = time.time()
    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", SimpleNamespace(DynamicFetcher=SimpleNamespace(fetch=fetch)))
    monkeypatch.setattr(
        server,
        "_instagram_cookies",
        lambda: [{"name": "sessionid", "value": "abc", "expires": now - 10}],
    )
    monkeypatch.setattr(server.time, "time", lambda: now)

    with pytest.raises(server.SessionCookieError) as excinfo:
        server._list_instagram_collection("https://www.instagram.com/user/saved/list/123/")

    assert excinfo.value.details["platform"] == "instagram"
    assert excinfo.value.details["reason"] == "the browser session cookie is expired"
    fetch.assert_not_called()


def test_instagram_collection_warns_for_old_session_cookie_but_continues(monkeypatch):
    now = time.time()
    page = Mock()
    page.css.return_value.getall.return_value = ["/p/abc/", "/p/abc/", "/reel/def/"]
    fetch = Mock(return_value=page)

    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", SimpleNamespace(DynamicFetcher=SimpleNamespace(fetch=fetch)))
    monkeypatch.setattr(
        server,
        "_instagram_cookies",
        lambda: [
            {
                "name": "sessionid",
                "value": "abc",
                "expires": now + 86400,
                "created_at": now - (31 * 86400),
            }
        ],
    )
    monkeypatch.setattr(server.time, "time", lambda: now)

    with pytest.warns(server.SessionCookieWarning, match="31 days old"):
        urls = server._list_instagram_collection("https://www.instagram.com/user/saved/list/123/")

    assert urls == [
        "https://www.instagram.com/p/abc/",
        "https://www.instagram.com/reel/def/",
    ]
    fetch.assert_called_once()


def test_instagram_collection_empty_result_raises_session_error(monkeypatch):
    page = Mock()
    page.css.return_value.getall.return_value = []
    fetch = Mock(return_value=page)

    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", SimpleNamespace(DynamicFetcher=SimpleNamespace(fetch=fetch)))
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [{"name": "sessionid", "value": "abc"}])

    with pytest.raises(server.SessionCookieError) as excinfo:
        server._list_instagram_collection("https://www.instagram.com/user/saved/list/123/")

    assert excinfo.value.details["platform"] == "instagram"
    assert "usually means the session has expired" in excinfo.value.details["reason"]
    fetch.assert_called_once()


def test_carousel_image_fetch_validates_instagram_session_before_scrapling(monkeypatch):
    fetch = Mock()
    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", SimpleNamespace(DynamicFetcher=SimpleNamespace(fetch=fetch)))
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [])

    with pytest.raises(server.SessionCookieError):
        server._get_carousel_image_urls("https://www.instagram.com/p/private-carousel/")

    fetch.assert_not_called()


def test_carousel_image_fetch_empty_result_raises_session_error(monkeypatch):
    page = Mock()
    page.css.return_value.getall.return_value = []
    fetch = Mock(return_value=page)

    monkeypatch.setitem(sys.modules, "scrapling", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", SimpleNamespace(DynamicFetcher=SimpleNamespace(fetch=fetch)))
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [{"name": "sessionid", "value": "abc"}])

    with pytest.raises(server.SessionCookieError) as excinfo:
        server._get_carousel_image_urls("https://www.instagram.com/p/private-carousel/")

    assert excinfo.value.details["platform"] == "instagram"
    assert "usually means the session has expired" in excinfo.value.details["reason"]
    fetch.assert_called_once()


def test_instagram_cookies_preserve_browser_cookie_age_metadata(monkeypatch):
    cookie = SimpleNamespace(
        name="sessionid",
        value="abc",
        path="/",
        expires=2_000_000_000,
        creationTime=1_700_000_000_000_000,
    )
    firefox = Mock(return_value=[cookie])
    browser_cookie3 = SimpleNamespace(firefox=firefox)
    monkeypatch.setitem(sys.modules, "browser_cookie3", browser_cookie3)
    monkeypatch.setattr(server, "_find_firefox_cookies", lambda: "/tmp/cookies.sqlite")

    cookies = server._instagram_cookies()

    assert cookies == [
        {
            "name": "sessionid",
            "value": "abc",
            "domain": ".instagram.com",
            "path": "/",
            "expires": 2_000_000_000.0,
            "created_at": 1_700_000_000.0,
        }
    ]
    firefox.assert_called_once_with(cookie_file="/tmp/cookies.sqlite", domain_name="instagram.com")


def test_instagram_cookies_read_creation_time_from_firefox_sqlite(monkeypatch, tmp_path):
    db_path = tmp_path / "cookies.sqlite"
    with sqlite3.connect(db_path) as con:
        con.execute(
            """
            create table moz_cookies (
                host text,
                path text,
                isSecure integer,
                expiry integer,
                name text,
                value text,
                isHttpOnly integer,
                creationTime integer
            )
            """
        )
        con.execute(
            """
            insert into moz_cookies
            values ('.instagram.com', '/', 1, 2000000000, 'sessionid', 'abc', 1, 1700000000000000)
            """
        )

    cookie = SimpleNamespace(name="sessionid", value="abc", domain=".instagram.com", path="/")
    firefox = Mock(return_value=[cookie])
    browser_cookie3 = SimpleNamespace(firefox=firefox)
    monkeypatch.setitem(sys.modules, "browser_cookie3", browser_cookie3)
    monkeypatch.setattr(server, "_find_firefox_cookies", lambda: str(db_path))

    cookies = server._instagram_cookies()

    assert cookies[0]["expires"] == 2_000_000_000.0
    assert cookies[0]["created_at"] == 1_700_000_000.0


def test_tiktok_video_auth_failure_becomes_structured_session_error(monkeypatch, tmp_path):
    monkeypatch.setattr(server.glob, "glob", lambda _pattern: [])
    monkeypatch.setattr(server, "_tiktok_cookies", lambda: [])

    with patch.object(server.subprocess, "run") as run:
        run.side_effect = [
            _completed(returncode=0),
            _completed(returncode=1, stderr="ERROR: HTTP Error 401: Unauthorized"),
        ]

        with pytest.raises(server.SessionCookieError) as excinfo:
            server._get_video_transcript(
                "https://www.tiktok.com/@creator/video/123",
                "en",
                str(tmp_path),
            )

    assert excinfo.value.details["platform"] == "tiktok"
    assert excinfo.value.details["code"] == "session_cookie_expired"
    assert "missing required cookie" in excinfo.value.details["reason"]
    assert "HTTP Error 401" in excinfo.value.details["yt_dlp_stderr"]


def test_tiktok_playlist_auth_failure_is_clear_instead_of_failed_to_list_videos(monkeypatch):
    monkeypatch.setattr(server, "_tiktok_cookies", lambda: [{"name": "sessionid_ss", "value": "abc"}])

    with patch.object(server.subprocess, "run", return_value=_completed(returncode=1, stderr="ERROR: login required")):
        with pytest.raises(server.SessionCookieError) as excinfo:
            server._list_videos_from_page("https://www.tiktok.com/@creator")

    assert excinfo.value.details["platform"] == "tiktok"
    assert excinfo.value.details["reason"] == "yt-dlp reported an authentication failure"
    assert "Open Firefox" in str(excinfo.value)


def test_non_auth_ytdlp_failure_still_uses_existing_carousel_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(server.glob, "glob", lambda _pattern: [])

    with patch.object(server.subprocess, "run") as run:
        run.side_effect = [
            _completed(returncode=0),
            _completed(returncode=1, stderr="ERROR: No video formats found"),
        ]

        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/p/carousel/",
            "en",
            str(tmp_path),
        )

    assert transcript == ""
    assert is_carousel is True
