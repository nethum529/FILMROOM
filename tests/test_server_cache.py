import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import cookies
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


def test_ytdlp_injects_cookies_only_for_cookie_hosts(monkeypatch):
    monkeypatch.setattr(
        cookies,
        "_STATE",
        {"spec": "firefox:/tmp/fake-profile", "profile_dir": "/tmp/fake-profile"},
    )

    yt = server._ytdlp("--print", "description", url="https://www.youtube.com/watch?v=1")
    assert "--cookies-from-browser" not in yt

    unknown = server._ytdlp("--print", "description", url="https://example.com/x")
    assert "--cookies-from-browser" not in unknown

    ig = server._ytdlp("--print", "description", url="https://www.instagram.com/reel/abc/")
    assert ig[ig.index("--cookies-from-browser") + 1] == "firefox:/tmp/fake-profile"


def test_search_tools_are_registered_mcp_tools(monkeypatch, tmp_path, fake_embeddings):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    def fake_hybrid_search(query, limit, folder_id=None):
        return [{"url": "https://example.com/x", "score": 1.0}]

    monkeypatch.setattr(server.search, "hybrid_search", fake_hybrid_search)

    out = server.search_cache("Searchable", 7)
    assert out == {
        "query": "Searchable",
        "mode": "hybrid",
        "semantic": {"available": True},
        "results": [{"url": "https://example.com/x", "score": 1.0}],
    }

    keyword_out = server.search_cache("Searchable", 7, mode="keyword")
    assert keyword_out["mode"] == "keyword"
    assert isinstance(keyword_out["results"], list)

    tools = server.mcp._tool_manager._tools
    assert {"search_cache", "get_post", "reindex_search"} <= set(tools)


def test_get_post_returns_capped_brief(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    cache.cache_set(
        "https://example.com/full",
        content="The entire transcript body.",
        creator="maker",
        source="youtube",
        tags=["howto"],
        transcript="The entire transcript body.",
        summary="A short generated summary.",
        key_points=["point one"],
        quotes=["The entire transcript body."],
        confidence="high",
        summary_hash="h",
    )

    brief = server.get_post("https://example.com/full")
    assert brief.creator == "maker"
    assert brief.source == "youtube"
    assert brief.tags == ["howto"]
    assert brief.summary == "A short generated summary."
    assert brief.summary_confidence == "high"
    assert brief.available.transcript is True
    assert brief.truncated == []

    import pytest

    with pytest.raises(ValueError, match="not in cache"):
        server.get_post("https://example.com/nope")


def test_get_post_slide_zero_and_negative_index_return_signal_not_error(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    cache.cache_set(
        "https://example.com/carousel",
        content="[Slides]\n[Slide 1]\na\n\n[Slide 2]\nb",
        slides="[Slide 1]\na\n\n[Slide 2]\nb",
        slides_json=[
            {"index": 1, "alt": "alt one", "ocr": "a"},
            {"index": 2, "alt": "alt two", "ocr": "b"},
        ],
    )

    for bad_index in (0, -3):
        slide = server.get_post_slide("https://example.com/carousel", bad_index)
        assert slide.available is False
        assert slide.slide_count == 2
        assert "slides are numbered 1 to 2" in slide.note
    # A valid index still works after the guard.
    ok = server.get_post_slide("https://example.com/carousel", 2)
    assert ok.available is True and ok.alt == "alt two"


def test_reindex_search_reports_counts(monkeypatch, tmp_path, fake_embeddings):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    cache.cache_set("https://example.com/a", content="alpha alpha beta")
    cache.cache_set("https://example.com/b", content="gamma delta")

    report = server.reindex_search()
    assert report["fts_rows"] == 2
    assert report["rows_embedded"] == 2
    assert report["chunks_embedded"] == 2
    assert report["semantic_available"] is True

    again = server.reindex_search()
    assert again["rows_embedded"] == 0
    assert again["rows_skipped"] == 2
