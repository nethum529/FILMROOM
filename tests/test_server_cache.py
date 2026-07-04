import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import pytest
import server


def test_get_transcript_returns_cached_content_without_rerunning_pipeline(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    calls = {"caption": 0, "transcript": 0}

    def fake_caption(url):
        calls["caption"] += 1
        return "A Python API walkthrough"

    def fake_transcript(url, lang, tmp):
        calls["transcript"] += 1
        return "Use this code example.", False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    url = "https://www.instagram.com/reel/cache-test/"

    first = server.get_transcript(url)
    second = server.get_transcript(url)

    assert first == second
    assert calls == {"caption": 1, "transcript": 1}

    post = cache.cache_get(url)
    assert post["content"] == first
    assert post["caption"] == "A Python API walkthrough"
    assert post["transcript"] == "Use this code example."
    assert post["slides"] == ""
    assert post["source"] == "instagram"
    assert post["tags"] == ["coding"]


def test_search_cache_and_build_wiki_are_registered_mcp_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    def fake_search_cache(query, limit):
        return [{"query": query, "limit": limit}]

    monkeypatch.setattr(server.search, "search_cache", fake_search_cache)

    search_results = server.search_cache("Searchable", 7)

    assert search_results == [{"query": "Searchable", "limit": 7}]

    called = {}

    def fake_build_wiki(output_dir="~/.cache/reel-watcher/wiki", open_browser=True):
        called["args"] = (output_dir, open_browser)
        return "/tmp/wiki"

    monkeypatch.setattr(server.wiki_export, "build_wiki", fake_build_wiki)

    assert server.build_wiki("/tmp/out", False) == "/tmp/wiki"
    assert called["args"] == ("/tmp/out", False)

    tools = server.mcp._tool_manager._tools
    assert "search_cache" in tools
    assert "build_wiki" in tools


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://www.youtube.com/playlist?list=WL",
            [
                "https://www.youtube.com/watch?v=watchlater1",
                "https://www.youtube.com/watch?v=watchlater2",
            ],
        ),
        (
            "https://www.youtube.com/playlist?list=LL",
            ["https://www.youtube.com/watch?v=liked1"],
        ),
        (
            "https://www.youtube.com/playlist?list=PLcustom",
            [
                "https://www.youtube.com/watch?v=custom1",
                "https://youtu.be/custom2",
            ],
        ),
    ],
)
def test_youtube_playlists_use_ytdlp_flat_playlist_with_browser_cookies(url, expected):
    result = SimpleNamespace(returncode=0, stdout="\n\n".join(expected) + "\n", stderr="")

    with patch.object(server, "_BROWSER", "firefox"), patch.object(
        server.subprocess, "run", return_value=result
    ) as run:
        assert server._list_videos_from_page(url) == expected

    run.assert_called_once_with(
        [
            sys.executable,
            "-m",
            "yt_dlp",
            "--cookies-from-browser",
            "firefox",
            "--flat-playlist",
            "--print",
            "webpage_url",
            url,
        ],
        capture_output=True,
        text=True,
    )


def test_list_videos_from_empty_watch_later_explains_browser_auth_requirement():
    result = SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(server, "_BROWSER", "firefox"), patch.object(
        server.subprocess, "run", return_value=result
    ):
        with pytest.raises(RuntimeError) as exc:
            server._list_videos_from_page("https://www.youtube.com/playlist?list=WL")

    message = str(exc.value)
    assert "YouTube Watch Later" in message
    assert "browser (firefox)" in message
    assert "cookies" in message


def test_list_videos_from_empty_liked_videos_explains_browser_auth_requirement():
    result = SimpleNamespace(returncode=0, stdout="\n", stderr="")

    with patch.object(server, "_BROWSER", "chrome"), patch.object(
        server.subprocess, "run", return_value=result
    ):
        with pytest.raises(RuntimeError) as exc:
            server._list_videos_from_page("https://www.youtube.com/playlist?list=LL")

    assert "YouTube Liked Videos" in str(exc.value)
    assert "browser (chrome)" in str(exc.value)


def test_list_videos_from_empty_non_youtube_page_keeps_empty_result():
    result = SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(server.subprocess, "run", return_value=result):
        assert server._list_videos_from_page("https://example.com/empty-feed") == []


def test_list_videos_from_youtube_playlist_surfaces_ytdlp_errors():
    result = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="login required for this playlist\nmore details",
    )

    with patch.object(server.subprocess, "run", return_value=result):
        with pytest.raises(RuntimeError, match="login required"):
            server._list_videos_from_page("https://www.youtube.com/playlist?list=PLprivate")


def test_get_transcripts_from_youtube_playlist_processes_each_listed_video():
    playlist = "https://www.youtube.com/playlist?list=PLcustom"
    videos = [
        "https://www.youtube.com/watch?v=one",
        "https://www.youtube.com/watch?v=two",
    ]

    def fake_get_transcript(url, lang="en"):
        return f"transcript for {url.rsplit('=', 1)[-1]} in {lang}"

    with patch.object(server, "_list_videos_from_page", return_value=videos) as list_videos:
        with patch.object(
            server, "get_transcript", side_effect=fake_get_transcript
        ) as get_transcript:
            result = server.get_transcripts_from_page(playlist, lang="es")

    assert result == [
        {"url": videos[0], "content": "transcript for one in es"},
        {"url": videos[1], "content": "transcript for two in es"},
    ]

    list_videos.assert_called_once_with(playlist)
    assert get_transcript.call_count == 2
