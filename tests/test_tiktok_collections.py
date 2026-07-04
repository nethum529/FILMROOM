import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import server


class FakeSelection:
    def __init__(self, values):
        self._values = values

    def getall(self):
        return list(self._values)


class FakePage:
    def __init__(self, selector_values):
        self._selector_values = selector_values

    def css(self, selector):
        return FakeSelection(self._selector_values.get(selector, []))


def install_fake_dynamic_fetcher(monkeypatch, page):
    calls = []

    class FakeDynamicFetcher:
        @staticmethod
        def fetch(url, **kwargs):
            calls.append((url, kwargs))
            return page

    scrapling = types.ModuleType("scrapling")
    fetchers = types.ModuleType("scrapling.fetchers")
    fetchers.DynamicFetcher = FakeDynamicFetcher
    monkeypatch.setitem(sys.modules, "scrapling", scrapling)
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", fetchers)
    return calls


def test_tiktok_saved_page_detection_accepts_favorites_and_liked_urls():
    assert server._is_tiktok_saved_page("https://www.tiktok.com/@nethum/favorites")
    assert server._is_tiktok_saved_page("https://m.tiktok.com/@nethum/liked")
    assert server._is_tiktok_saved_page("https://www.tiktok.com/@nethum/favorites?lang=en")


@pytest.mark.parametrize(
    "url",
    [
        "https://www.tiktok.com/@nethum",
        "https://www.tiktok.com/@nethum/video/123",
        "https://example.com/@nethum/favorites",
    ],
)
def test_tiktok_saved_page_detection_rejects_non_collection_urls(url):
    assert not server._is_tiktok_saved_page(url)


def test_list_tiktok_collection_fetches_with_cookies_and_normalizes_links(monkeypatch):
    page = FakePage(
        {
            'a[href*="/video/"]::attr(href)': [
                "/@alice/video/111",
                "https://www.tiktok.com/@bob/video/222",
                "/@alice/video/111",
                "",
                "   /@carol/video/333   ",
            ]
        }
    )
    fetch_calls = install_fake_dynamic_fetcher(monkeypatch, page)
    cookies = [{"name": "sessionid", "value": "abc", "domain": ".tiktok.com", "path": "/"}]
    monkeypatch.setattr(server, "_browser_cookies", Mock(return_value=cookies))

    urls = server._list_tiktok_collection("https://www.tiktok.com/@me/favorites")

    assert urls == [
        "https://www.tiktok.com/@alice/video/111",
        "https://www.tiktok.com/@bob/video/222",
        "https://www.tiktok.com/@carol/video/333",
    ]
    assert fetch_calls == [
        (
            "https://www.tiktok.com/@me/favorites",
            {
                "headless": True,
                "network_idle": True,
                "cookies": cookies,
                "timeout": 25000,
                "page_action": server._scroll_collection_page,
            },
        )
    ]
    server._browser_cookies.assert_called_once_with("tiktok.com")


def test_list_tiktok_collection_returns_empty_list_when_no_video_links(monkeypatch):
    fetch_calls = install_fake_dynamic_fetcher(
        monkeypatch,
        FakePage({'a[href*="/video/"]::attr(href)': []}),
    )
    monkeypatch.setattr(server, "_browser_cookies", Mock(return_value=[]))

    assert server._list_tiktok_collection("https://www.tiktok.com/@me/liked") == []
    assert len(fetch_calls) == 1


def test_instagram_collection_keeps_existing_cookie_helper_path(monkeypatch):
    page = FakePage(
        {
            'a[href*="/p/"]::attr(href)': ["/p/abc/"],
            'a[href*="/reel/"]::attr(href)': ["/reel/def/"],
        }
    )
    fetch_calls = install_fake_dynamic_fetcher(monkeypatch, page)
    cookies = [{"name": "sessionid", "value": "abc", "domain": ".instagram.com", "path": "/"}]
    monkeypatch.setattr(server, "_instagram_cookies", Mock(return_value=cookies))

    assert server._list_instagram_collection("https://www.instagram.com/user/saved/list/123/") == [
        "https://www.instagram.com/p/abc/",
        "https://www.instagram.com/reel/def/",
    ]
    assert fetch_calls[0][1]["cookies"] == cookies
    server._instagram_cookies.assert_called_once_with()


def test_list_videos_from_page_routes_tiktok_saved_urls_without_ytdlp(monkeypatch):
    expected = ["https://www.tiktok.com/@alice/video/111"]
    monkeypatch.setattr(server, "_list_tiktok_saved", Mock(return_value=expected))

    with patch.object(server.subprocess, "run", side_effect=AssertionError("yt-dlp should not run")):
        assert server._list_videos_from_page("https://www.tiktok.com/@me/favorites") == expected

    server._list_tiktok_saved.assert_called_once_with("https://www.tiktok.com/@me/favorites")


def test_list_videos_from_page_keeps_ytdlp_path_for_public_tiktok_video(monkeypatch):
    completed = SimpleNamespace(
        returncode=0,
        stdout="https://www.tiktok.com/@alice/video/111\n",
        stderr="",
    )
    monkeypatch.setattr(server, "_list_tiktok_saved", Mock())

    with patch.object(server.subprocess, "run", return_value=completed) as run:
        assert server._list_videos_from_page("https://www.tiktok.com/@alice/video/111") == [
            "https://www.tiktok.com/@alice/video/111"
        ]

    assert server._list_tiktok_saved.call_count == 0
    run.assert_called_once()


def test_get_transcripts_from_page_transcribes_each_tiktok_saved_video(monkeypatch):
    urls = [
        "https://www.tiktok.com/@alice/video/111",
        "https://www.tiktok.com/@bob/video/222",
    ]
    monkeypatch.setattr(server, "_list_videos_from_page", Mock(return_value=urls))
    monkeypatch.setattr(
        server,
        "get_transcript",
        Mock(side_effect=["[Transcript]\nfirst", "[Transcript]\nsecond"]),
    )

    results = server.get_transcripts_from_page("https://www.tiktok.com/@me/favorites", lang="es")

    assert results == [
        {"url": urls[0], "content": "[Transcript]\nfirst"},
        {"url": urls[1], "content": "[Transcript]\nsecond"},
    ]
    assert server.get_transcript.call_args_list[0].kwargs == {"lang": "es"}
    assert server.get_transcript.call_args_list[1].kwargs == {"lang": "es"}


def test_get_transcripts_from_page_records_per_video_errors_for_tiktok(monkeypatch):
    urls = [
        "https://www.tiktok.com/@alice/video/111",
        "https://www.tiktok.com/@bob/video/222",
    ]
    monkeypatch.setattr(server, "_list_videos_from_page", Mock(return_value=urls))
    monkeypatch.setattr(
        server,
        "get_transcript",
        Mock(side_effect=[RuntimeError("download failed"), "[Transcript]\nsecond"]),
    )

    assert server.get_transcripts_from_page("https://www.tiktok.com/@me/liked") == [
        {"url": urls[0], "content": "[error: download failed]"},
        {"url": urls[1], "content": "[Transcript]\nsecond"},
    ]


def test_browser_cookies_uses_detected_firefox_profile(monkeypatch):
    cookie = SimpleNamespace(
        name="sessionid",
        value="secret",
        domain=".tiktok.com",
        path="/",
    )
    browser_cookie3 = types.ModuleType("browser_cookie3")
    browser_cookie3.firefox = Mock(return_value=[cookie])
    monkeypatch.setitem(sys.modules, "browser_cookie3", browser_cookie3)
    monkeypatch.setattr(server, "_BROWSER", "firefox")
    monkeypatch.setattr(server, "_find_firefox_cookies", Mock(return_value="/tmp/cookies.sqlite"))

    assert server._browser_cookies("tiktok.com") == [
        {"name": "sessionid", "value": "secret", "domain": ".tiktok.com", "path": "/"}
    ]
    browser_cookie3.firefox.assert_called_once_with(
        cookie_file="/tmp/cookies.sqlite",
        domain_name="tiktok.com",
    )


def test_browser_cookies_uses_detected_non_firefox_browser(monkeypatch):
    cookie = SimpleNamespace(name="sid", value="value", domain="", path="")
    browser_cookie3 = types.ModuleType("browser_cookie3")
    browser_cookie3.chrome = Mock(return_value=[cookie])
    monkeypatch.setitem(sys.modules, "browser_cookie3", browser_cookie3)
    monkeypatch.setattr(server, "_BROWSER", "chrome")

    assert server._browser_cookies("tiktok.com") == [
        {"name": "sid", "value": "value", "domain": ".tiktok.com", "path": "/"}
    ]
    browser_cookie3.chrome.assert_called_once_with(domain_name="tiktok.com")
