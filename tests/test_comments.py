import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import server


def test_get_comments_filters_pinned_and_uploader_comments(monkeypatch, tmp_path):
    calls = []
    info = {
        "comments": [
            {"text": "Viewer noise", "author_is_uploader": False, "is_pinned": False},
            {"text": "Pinned recipe\n1 cup flour", "is_pinned": True},
            {"text": "Creator link: https://example.com", "author_is_uploader": True},
            {"text": "Pinned recipe\n1 cup flour", "is_pinned": True},
            {"text": "", "is_pinned": True},
            {"text": None, "author_is_uploader": True},
            "not a comment object",
        ]
    }

    def fake_run(cmd, capture_output, text):
        calls.append((cmd, capture_output, text))
        (tmp_path / "abc.info.json").write_text(json.dumps(info), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    comments = server._get_comments("https://example.com/reel", str(tmp_path))

    assert comments == "Pinned recipe\n1 cup flour\n\nCreator link: https://example.com"
    cmd, capture_output, text = calls[0]
    assert "--write-comments" in cmd
    assert "--write-info-json" in cmd
    assert "--skip-download" in cmd
    assert capture_output is True
    assert text is True


def test_get_comments_returns_empty_for_missing_or_bad_info_json(monkeypatch, tmp_path):
    def fake_run_without_file(cmd, capture_output, text):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed")

    monkeypatch.setattr(server.subprocess, "run", fake_run_without_file)

    assert server._get_comments("https://example.com/reel", str(tmp_path)) == ""

    def fake_run_with_bad_json(cmd, capture_output, text):
        (tmp_path / "abc.info.json").write_text("{not json", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(server.subprocess, "run", fake_run_with_bad_json)

    assert server._get_comments("https://example.com/reel", str(tmp_path)) == ""


def test_get_transcript_default_does_not_fetch_or_return_comments(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    monkeypatch.setattr(server, "_get_caption", lambda url: "Caption text")
    monkeypatch.setattr(server, "_get_video_transcript", lambda url, lang, tmp: ("Speech text", False))

    def fail_if_called(url, tmp):
        raise AssertionError("comments should be opt-in")

    monkeypatch.setattr(server, "_get_comments", fail_if_called)

    content = server.get_transcript("https://www.instagram.com/reel/no-comments/")

    assert content == "[Caption]\nCaption text\n\n[Transcript]\nSpeech text"
    assert "[Comments]" not in content
    assert cache.cache_get("https://www.instagram.com/reel/no-comments/")["comments"] is None


def test_get_transcript_include_comments_adds_comments_section(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    monkeypatch.setattr(server, "_get_caption", lambda url: "Caption text")
    monkeypatch.setattr(server, "_get_video_transcript", lambda url, lang, tmp: ("Speech text", False))
    monkeypatch.setattr(server, "_get_comments", lambda url, tmp: "Pinned details\n\nCreator link")

    url = "https://www.instagram.com/reel/with-comments/"
    content = server.get_transcript(url, include_comments=True)

    assert content == (
        "[Caption]\nCaption text\n\n"
        "[Comments]\nPinned details\n\nCreator link\n\n"
        "[Transcript]\nSpeech text"
    )

    post = cache.cache_get(url)
    assert post["comments"] == "Pinned details\n\nCreator link"
    assert post["content"] == content


def test_include_comments_refreshes_comments_for_cached_content_without_rerunning_media(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    calls = {"caption": 0, "transcript": 0, "comments": 0}

    def fake_caption(url):
        calls["caption"] += 1
        return "Caption text"

    def fake_transcript(url, lang, tmp):
        calls["transcript"] += 1
        return "Speech text", False

    def fake_comments(url, tmp):
        calls["comments"] += 1
        return "Pinned details"

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)
    monkeypatch.setattr(server, "_get_comments", fake_comments)

    url = "https://www.instagram.com/reel/cache-upgrade/"
    assert server.get_transcript(url) == "[Caption]\nCaption text\n\n[Transcript]\nSpeech text"
    cache.cache_set(
        url,
        content="[Caption]\nCaption text\n\n[Transcript]\nSpeech text",
        caption="Caption text",
        transcript="Speech text",
        id="post-1",
        source="instagram",
        creator="creator",
        posted_at="2026-07-03",
        view_count=42,
    )
    assert server.get_transcript(url, include_comments=True) == (
        "[Caption]\nCaption text\n\n"
        "[Comments]\nPinned details\n\n"
        "[Transcript]\nSpeech text"
    )

    assert calls == {"caption": 1, "transcript": 1, "comments": 1}
    post = cache.cache_get(url)
    assert post["comments"] == "Pinned details"
    assert post["id"] == "post-1"
    assert post["creator"] == "creator"
    assert post["posted_at"] == "2026-07-03"
    assert post["view_count"] == 42


def test_empty_comment_extraction_is_cached_for_include_comments(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    calls = {"comments": 0}

    monkeypatch.setattr(server, "_get_caption", lambda url: "Caption text")
    monkeypatch.setattr(server, "_get_video_transcript", lambda url, lang, tmp: ("Speech text", False))

    def fake_comments(url, tmp):
        calls["comments"] += 1
        return ""

    monkeypatch.setattr(server, "_get_comments", fake_comments)

    url = "https://www.instagram.com/reel/no-relevant-comments/"
    first = server.get_transcript(url, include_comments=True)
    second = server.get_transcript(url, include_comments=True)

    assert first == "[Caption]\nCaption text\n\n[Transcript]\nSpeech text"
    assert second == first
    assert calls == {"comments": 1}
    assert cache.cache_get(url)["comments"] == ""


def test_include_comments_preserves_legacy_cached_content_without_component_fields(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    url = "https://www.instagram.com/reel/legacy-cache/"
    cache.cache_set(url, content="[Caption]\nLegacy content")

    def fail_if_called(url):
        raise AssertionError("caption should not rerun for cached content")

    def fail_transcript_if_called(url, lang, tmp):
        raise AssertionError("transcript should not rerun for cached content")

    monkeypatch.setattr(server, "_get_caption", fail_if_called)
    monkeypatch.setattr(server, "_get_video_transcript", fail_transcript_if_called)
    monkeypatch.setattr(server, "_get_comments", lambda url, tmp: "Pinned detail")

    assert server.get_transcript(url, include_comments=True) == (
        "[Caption]\nLegacy content\n\n[Comments]\nPinned detail"
    )


def test_get_transcripts_from_page_passes_include_comments(monkeypatch):
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: ["https://example.com/one"])

    calls = []

    def fake_get_transcript(url, lang="en", include_comments=False):
        calls.append((url, lang, include_comments))
        return "content"

    monkeypatch.setattr(server, "get_transcript", fake_get_transcript)

    result = server.get_transcripts_from_page(
        "https://example.com/page",
        lang="es",
        include_comments=True,
    )

    assert result == [{"url": "https://example.com/one", "content": "content"}]
    assert calls == [("https://example.com/one", "es", True)]
