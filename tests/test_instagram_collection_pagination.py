import sys
import types
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

import server


class _FakeLocator:
    def __init__(self, page):
        self.page = page

    def evaluate_all(self, script):
        return list(self.page.links)


class _FakeCssResult:
    def __init__(self, links):
        self.links = links

    def getall(self):
        return list(self.links)


class _FakeBrowserPage:
    def __init__(self, batches):
        self._batches = [list(batch) for batch in batches]
        self.links = list(self._batches[0]) if self._batches else []
        self._next_batch = 1
        self.scrolls = 0
        self.network_idle_waits = 0
        self.timeout_waits = 0

    def locator(self, selector):
        assert selector == server._INSTAGRAM_BROWSER_LINK_SELECTOR
        return _FakeLocator(self)

    def evaluate(self, script):
        assert script == "window.scrollTo(0, document.body.scrollHeight)"
        self.scrolls += 1
        if self._next_batch < len(self._batches):
            self.links += self._batches[self._next_batch]
            self._next_batch += 1

    def wait_for_load_state(self, state, timeout):
        assert state == "networkidle"
        assert timeout == 5000
        self.network_idle_waits += 1

    def wait_for_timeout(self, timeout):
        assert timeout == 1000
        self.timeout_waits += 1


class _FakeResponse:
    def __init__(self, links):
        self.links = list(links)

    def css(self, selector):
        if 'href*="/p/"' in selector:
            return _FakeCssResult([link for link in self.links if "/p/" in link])
        if 'href*="/reel/"' in selector:
            return _FakeCssResult([link for link in self.links if "/reel/" in link])
        raise AssertionError(f"unexpected selector: {selector}")


def _install_fake_scrapling(monkeypatch, batches):
    fetchers = types.ModuleType("scrapling.fetchers")

    class FakeDynamicSession:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.page = _FakeBrowserPage(batches)
            self.fetch_kwargs = None
            FakeDynamicSession.instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def fetch(self, url, **kwargs):
            self.url = url
            self.fetch_kwargs = kwargs
            page_action = kwargs.get("page_action")
            if page_action is not None:
                page_action(self.page)
            return _FakeResponse(self.page.links)

    fetchers.DynamicSession = FakeDynamicSession

    scrapling = types.ModuleType("scrapling")
    scrapling.fetchers = fetchers
    monkeypatch.setitem(sys.modules, "scrapling", scrapling)
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", fetchers)
    return FakeDynamicSession


def test_instagram_collection_scrolls_until_all_posts_are_returned(monkeypatch):
    first_page = [f"/p/post-{i}/" for i in range(1, 31)]
    second_page = [f"/reel/reel-{i}/" for i in range(31, 61)]
    third_page = [f"/p/post-{i}/" for i in range(61, 81)]
    session_cls = _install_fake_scrapling(
        monkeypatch,
        [first_page, second_page, third_page],
    )
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [{"name": "sessionid"}])

    urls = server._list_instagram_collection("https://www.instagram.com/user/saved/all/")

    assert len(urls) == 80
    assert urls[:2] == [
        "https://www.instagram.com/p/post-1/",
        "https://www.instagram.com/p/post-2/",
    ]
    assert "https://www.instagram.com/reel/reel-60/" in urls
    assert urls[-1] == "https://www.instagram.com/p/post-80/"

    session = session_cls.instances[0]
    assert session.kwargs["cookies"] == [{"name": "sessionid"}]
    assert session.kwargs["network_idle"] is True
    assert session.page.scrolls == 3
    assert session.page.network_idle_waits == 3


def test_instagram_collection_dedupes_normalizes_and_honors_max_posts(monkeypatch):
    session_cls = _install_fake_scrapling(
        monkeypatch,
        [
            ["/p/a/", "/p/b/"],
            ["/p/a/", "https://www.instagram.com/p/c/", "/p/d/"],
        ],
    )
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [])

    urls = server._list_instagram_collection(
        "https://www.instagram.com/user/saved/all/",
        max_posts=3,
    )

    assert urls == [
        "https://www.instagram.com/p/a/",
        "https://www.instagram.com/p/b/",
        "https://www.instagram.com/p/c/",
    ]
    assert session_cls.instances[0].page.scrolls == 1


def test_instagram_collection_allows_zero_max_posts_without_scrolling(monkeypatch):
    session_cls = _install_fake_scrapling(monkeypatch, [["/p/a/", "/p/b/"]])
    monkeypatch.setattr(server, "_instagram_cookies", lambda: [])

    assert server._list_instagram_collection(
        "https://www.instagram.com/user/saved/all/",
        max_posts=0,
    ) == []
    assert session_cls.instances[0].page.scrolls == 0


def test_negative_max_posts_is_rejected():
    with pytest.raises(ValueError, match="max_posts"):
        server._list_videos_from_page(
            "https://www.youtube.com/playlist?list=x",
            max_posts=-1,
        )


def test_list_videos_from_page_caps_non_instagram_playlist_without_network():
    with patch.object(
        server.subprocess,
        "run",
        return_value=CompletedProcess(
            args=[],
            returncode=0,
            stdout="https://example.com/1\nhttps://example.com/2\nhttps://example.com/3\n",
            stderr="",
        ),
    ) as run:
        urls = server._list_videos_from_page(
            "https://www.youtube.com/playlist?list=x",
            max_posts=2,
        )

    assert urls == ["https://example.com/1", "https://example.com/2"]
    run.assert_called_once()


def test_get_transcripts_from_page_passes_max_posts_to_listing(monkeypatch):
    seen = {}

    def fake_list(url, max_posts=None):
        seen["listing"] = (url, max_posts)
        return ["https://www.instagram.com/reel/1/"]

    def fake_transcript(url, lang="en"):
        seen["transcript"] = (url, lang)
        return "transcript"

    monkeypatch.setattr(server, "_list_videos_from_page", fake_list)
    monkeypatch.setattr(server, "get_transcript", fake_transcript)

    result = server.get_transcripts_from_page(
        "https://www.instagram.com/user/saved/all/",
        lang="es",
        max_posts=12,
    )

    assert result == [{"url": "https://www.instagram.com/reel/1/", "content": "transcript"}]
    assert seen == {
        "listing": ("https://www.instagram.com/user/saved/all/", 12),
        "transcript": ("https://www.instagram.com/reel/1/", "es"),
    }


def test_scroll_wait_falls_back_only_on_timeout():
    class TimeoutPage:
        timeout_waits = 0

        def wait_for_load_state(self, state, timeout):
            raise TimeoutError("network never idled")

        def wait_for_timeout(self, timeout):
            self.timeout_waits += 1

    timeout_page = TimeoutPage()
    server._wait_for_scroll_content(timeout_page)
    assert timeout_page.timeout_waits == 1

    class BrokenPage:
        def wait_for_load_state(self, state, timeout):
            raise RuntimeError("browser closed")

    with pytest.raises(RuntimeError, match="browser closed"):
        server._wait_for_scroll_content(BrokenPage())
