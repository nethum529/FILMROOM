import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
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


def test_get_transcript_uses_carousel_ocr_when_video_has_no_formats(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    monkeypatch.setattr(server, "_get_caption", lambda _url: "Design notes")
    monkeypatch.setattr(server, "_get_video_transcript", lambda _url, _lang, _tmp: ("", True))
    monkeypatch.setattr(server, "_get_carousel_image_urls", lambda _url: ["https://img/1.jpg"])
    monkeypatch.setattr(server, "_ocr_images", lambda _urls: "Slide text from carousel")

    url = "https://www.instagram.com/p/carousel/"

    content = server.get_transcript(url)
    post = cache.cache_get(url)

    assert content == "[Caption]\nDesign notes\n\n[Slides]\nSlide text from carousel"
    assert post["caption"] == "Design notes"
    assert post["transcript"] == ""
    assert post["slides"] == "Slide text from carousel"
    assert post["tags"] == ["design"]


def test_get_transcript_does_not_cache_empty_extraction(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    monkeypatch.setattr(server, "_get_caption", lambda _url: "")
    monkeypatch.setattr(server, "_get_video_transcript", lambda _url, _lang, _tmp: ("", False))

    url = "https://youtu.be/empty"

    assert server.get_transcript(url) == "[no content extracted]"
    assert cache.cache_get(url) is None


def test_get_transcript_caches_classified_transcript_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    monkeypatch.setattr(server, "_get_caption", lambda _url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda _url, _lang, _tmp: ("[Geo-blocked]", False),
    )

    url = "https://youtu.be/geoblocked"

    assert server.get_transcript(url) == "[Transcript]\n[Geo-blocked]"
    assert cache.cache_get(url)["transcript"] == "[Geo-blocked]"


def test_get_transcripts_from_page_returns_errors_per_video(monkeypatch):
    monkeypatch.setattr(server, "_list_videos_from_page", lambda _url: ["one", "two"])

    def fake_get_transcript(url, lang="en"):
        if url == "two":
            raise RuntimeError("download failed")
        return f"{url}:{lang}"

    monkeypatch.setattr(server, "get_transcript", fake_get_transcript)

    assert server.get_transcripts_from_page("playlist", lang="es") == [
        {"url": "one", "content": "one:es"},
        {"url": "two", "content": "[error: download failed]"},
    ]


def test_get_transcripts_from_page_raises_when_page_has_no_videos(monkeypatch):
    monkeypatch.setattr(server, "_list_videos_from_page", lambda _url: [])

    try:
        server.get_transcripts_from_page("playlist")
    except RuntimeError as exc:
        assert str(exc) == "No videos found at that URL"
    else:
        raise AssertionError("expected RuntimeError")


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
