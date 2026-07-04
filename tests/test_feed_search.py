from types import SimpleNamespace

import pytest

import server


def test_list_videos_from_hashtag_uses_ytdlp_playlist_and_dedupes(monkeypatch):
    calls = []

    def fake_ytdlp(*args):
        return ["yt-dlp", *args]

    def fake_run(cmd, capture_output, text):
        calls.append((cmd, capture_output, text))
        return SimpleNamespace(
            returncode=0,
            stdout="\nhttps://www.instagram.com/reel/one/\n\n"
            "https://www.instagram.com/p/two/\n"
            "https://www.instagram.com/reel/one/\n",
            stderr="",
        )

    monkeypatch.setattr(server, "_ytdlp", fake_ytdlp)
    monkeypatch.setattr(server.subprocess, "run", fake_run)

    urls = server._list_videos_from_page(
        "https://www.instagram.com/explore/tags/claudeai/"
    )

    assert urls == [
        "https://www.instagram.com/reel/one/",
        "https://www.instagram.com/p/two/",
    ]
    assert calls == [
        (
            [
                "yt-dlp",
                "--flat-playlist",
                "--print",
                "webpage_url",
                "https://www.instagram.com/explore/tags/claudeai/",
            ],
            True,
            True,
        )
    ]


def test_list_videos_from_explore_and_audio_feeds_use_ytdlp(monkeypatch):
    listed = []

    def fake_list(url):
        listed.append(url)
        return [f"{url}post"]

    monkeypatch.setattr(server, "_list_via_ytdlp_playlist", fake_list)

    assert server._list_videos_from_page("https://www.instagram.com/explore/") == [
        "https://www.instagram.com/explore/post"
    ]
    assert server._list_videos_from_page(
        "https://www.instagram.com/reels/audio/123/"
    ) == ["https://www.instagram.com/reels/audio/123/post"]
    assert listed == [
        "https://www.instagram.com/explore/",
        "https://www.instagram.com/reels/audio/123/",
    ]


def test_instagram_feed_detection_rejects_lookalike_hosts():
    assert server._is_instagram_ytdlp_feed(
        "https://www.instagram.com/explore/tags/claudeai/"
    )
    assert not server._is_instagram_ytdlp_feed(
        "https://notinstagram.com/explore/tags/claudeai/"
    )


def test_list_videos_from_saved_collection_still_uses_collection_scraper(monkeypatch):
    def fail_ytdlp(_url):
        raise AssertionError("saved collections should not use yt-dlp")

    monkeypatch.setattr(server, "_list_via_ytdlp_playlist", fail_ytdlp)
    monkeypatch.setattr(
        server,
        "_list_instagram_collection",
        lambda url: [f"{url}post"],
    )

    assert server._list_videos_from_page(
        "https://www.instagram.com/nethum/saved/list/123/"
    ) == ["https://www.instagram.com/nethum/saved/list/123/post"]


def test_list_videos_from_saved_path_on_lookalike_host_uses_ytdlp(monkeypatch):
    def fail_collection(_url):
        raise AssertionError("lookalike hosts should not use Instagram scraping")

    monkeypatch.setattr(server, "_list_instagram_collection", fail_collection)
    monkeypatch.setattr(
        server,
        "_list_via_ytdlp_playlist",
        lambda url: [f"{url}post"],
    )

    assert server._list_videos_from_page(
        "https://notinstagram.com/nethum/saved/list/123/"
    ) == ["https://notinstagram.com/nethum/saved/list/123/post"]


def test_list_via_ytdlp_playlist_raises_stderr_excerpt(monkeypatch):
    monkeypatch.setattr(server, "_ytdlp", lambda *args: ["yt-dlp", *args])
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Instagram rate limited this request",
        ),
    )

    with pytest.raises(RuntimeError, match="Instagram rate limited"):
        server._list_via_ytdlp_playlist(
            "https://www.instagram.com/explore/tags/claudeai/"
        )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("#ClaudeAI", "https://www.instagram.com/explore/tags/claudeai/"),
        ("sourdough bread", "https://www.instagram.com/explore/tags/sourdoughbread/"),
        (
            "https://www.instagram.com/explore/tags/buildinpublic/",
            "https://www.instagram.com/explore/tags/buildinpublic/",
        ),
    ],
)
def test_resolve_search_feed_url(query, expected):
    assert server._resolve_search_feed_url(query, "instagram") == expected


@pytest.mark.parametrize("query", ["", "   ", "#!!!"])
def test_resolve_search_feed_url_rejects_empty_queries(query):
    with pytest.raises(ValueError):
        server._resolve_search_feed_url(query, "instagram")


def test_resolve_search_feed_url_rejects_unsupported_platform_and_url():
    with pytest.raises(ValueError, match="only Instagram search"):
        server._resolve_search_feed_url("#claudeai", "twitter")

    with pytest.raises(ValueError, match="only Instagram feed URLs"):
        server._resolve_search_feed_url("https://www.tiktok.com/tag/claudeai", "instagram")

    with pytest.raises(ValueError, match="only Instagram feed URLs"):
        server._resolve_search_feed_url(
            "https://notinstagram.com/explore/tags/claudeai/",
            "instagram",
        )


def test_search_feed_transcribes_limited_results_and_keeps_errors(monkeypatch):
    monkeypatch.setattr(
        server,
        "_list_videos_from_page",
        lambda url: [
            "https://www.instagram.com/reel/one/",
            "https://www.instagram.com/reel/two/",
            "https://www.instagram.com/reel/three/",
        ],
    )

    def fake_get_transcript(url, lang="en"):
        if url.endswith("/two/"):
            raise RuntimeError("transcription failed")
        return f"content {url} {lang}"

    monkeypatch.setattr(server, "get_transcript", fake_get_transcript)

    results = server.search_feed("#claudeai", limit=2, lang="es")

    assert results == [
        {
            "url": "https://www.instagram.com/reel/one/",
            "content": "content https://www.instagram.com/reel/one/ es",
            "query": "#claudeai",
            "platform": "instagram",
            "feed_url": "https://www.instagram.com/explore/tags/claudeai/",
        },
        {
            "url": "https://www.instagram.com/reel/two/",
            "content": "[error: transcription failed]",
            "query": "#claudeai",
            "platform": "instagram",
            "feed_url": "https://www.instagram.com/explore/tags/claudeai/",
        },
    ]


def test_search_feed_returns_empty_for_non_positive_limit(monkeypatch):
    monkeypatch.setattr(
        server,
        "_list_videos_from_page",
        lambda _url: pytest.fail("limit <= 0 should not enumerate feeds"),
    )

    assert server.search_feed("#claudeai", limit=0) == []
    assert server.search_feed("#claudeai", limit=-1) == []


def test_search_feed_accepts_instagram_feed_url_and_registers_mcp_tool(monkeypatch):
    monkeypatch.setattr(
        server,
        "_list_videos_from_page",
        lambda url: [f"{url}post"],
    )
    monkeypatch.setattr(server, "get_transcript", lambda url, lang="en": "content")

    results = server.search_feed(
        "https://www.instagram.com/explore/tags/buildinpublic/",
        platform="twitter",
        limit=1,
    )

    assert results == [
        {
            "url": "https://www.instagram.com/explore/tags/buildinpublic/post",
            "content": "content",
            "query": "https://www.instagram.com/explore/tags/buildinpublic/",
            "platform": "instagram",
            "feed_url": "https://www.instagram.com/explore/tags/buildinpublic/",
        }
    ]
    assert "search" in server.mcp._tool_manager._tools
