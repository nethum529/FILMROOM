"""Server surface tests for the X tools. No network."""

import pytest

import cache
import server


def _tool_names():
    return {tool.name for tool in server.mcp._tool_manager.list_tools()}


@pytest.fixture
def temp_cache(monkeypatch, tmp_path):
    db_path = tmp_path / "transcripts.db"
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(db_path))
    return db_path


def test_x_bookmark_tools_are_registered():
    names = _tool_names()
    assert {"index_x_bookmarks", "list_x_bookmark_folders"} <= names


def test_get_transcript_routes_x_status_url_through_pipeline(
    temp_cache, monkeypatch
):
    calls = []

    def fake_process(url, force=False):
        calls.append(url)
        canonical = "https://x.com/testuser_two/status/1800000000000000001"
        cache.cache_set(canonical, content="[Tweet]\nhello", source="x")
        return {"status": "new", "url": canonical}

    def fail_ytdlp(*args, **kwargs):
        raise AssertionError("yt-dlp fallback must not run for X URLs")

    monkeypatch.setattr(server.x_ingest, "process_single_url", fake_process)
    monkeypatch.setattr(server, "_get_caption", fail_ytdlp)
    monkeypatch.setattr(server, "_get_video_transcript", fail_ytdlp)

    pasted = "https://x.com/testuser_two/status/1800000000000000001?s=20&t=abc"
    content = server.get_transcript(pasted)

    # The pipeline receives and caches under the canonical URL form.
    canonical = "https://x.com/testuser_two/status/1800000000000000001"
    assert calls == [canonical]
    assert content == "[Tweet]\nhello"
    # Second call, even with tracking params, hits the canonical cache.
    assert server.get_transcript(pasted) == "[Tweet]\nhello"
    assert len(calls) == 1


def test_get_transcript_survives_x_pipeline_failure(temp_cache, monkeypatch):
    def boom(url, force=False):
        raise RuntimeError("no ct0 cookie found")

    monkeypatch.setattr(server.x_ingest, "process_single_url", boom)
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server, "_get_video_transcript", lambda url, lang, tmp: ("", False)
    )

    content = server.get_transcript("https://x.com/someone/status/123")
    assert content == "[no content extracted]"
