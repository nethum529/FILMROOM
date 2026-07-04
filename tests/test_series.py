import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def test_detect_series_continuation_matches_common_followup_language():
    assert server._detect_series_continuation("", "Part 2 is in my bio")
    assert server._detect_series_continuation("Continued at the next post", "")
    assert server._detect_series_continuation("", "Full video on YouTube")
    assert server._detect_series_continuation("This is part 1 of 3", "")


def test_detect_series_continuation_ignores_unrelated_text():
    assert server._detect_series_continuation("Partition 2 starts here", "") is None
    assert server._detect_series_continuation("", "Regular caption with one link") is None


def test_extract_series_urls_normalizes_and_deduplicates_links():
    text = "Part 2: www.example.com/next. Backup: https://example.com/next, www.example.com/next"

    assert server._extract_series_urls(text) == [
        "https://www.example.com/next",
        "https://example.com/next",
    ]


def test_get_caption_reads_description_with_mocked_subprocess(monkeypatch):
    calls = []

    def fake_run(cmd, capture_output, text):
        calls.append((cmd, capture_output, text))
        return subprocess.CompletedProcess(cmd, 0, stdout="Part 2 in comments\n", stderr="")

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setattr(server, "_BROWSER", None)

    assert server._get_caption("https://example.com/video") == "Part 2 in comments"
    assert calls == [
        (
            [sys.executable, "-m", "yt_dlp", "--print", "description", "https://example.com/video"],
            True,
            True,
        )
    ]


def test_get_transcript_adds_series_hint_without_following_links(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    calls = []

    def fake_caption(url):
        return "Part 2 is in comments"

    def fake_transcript(url, lang, tmp):
        calls.append(url)
        return "This is the setup.", False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript("https://example.com/part-one")

    assert calls == ["https://example.com/part-one"]
    assert "[Caption]\nPart 2 is in comments" in content
    assert "[Transcript]\nThis is the setup." in content
    assert (
        "[Series]\n"
        "Creator mentions a continuation. Check their bio link or pinned comment for Part 2."
    ) in content


def test_get_transcript_does_not_fetch_linked_part_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    calls = []

    def fake_caption(url):
        return "Part 1 of 2. Part 2: https://example.com/part-two"

    def fake_transcript(url, lang, tmp):
        calls.append(url)
        return "Opening context.", False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript("https://example.com/part-one")

    assert calls == ["https://example.com/part-one"]
    assert "Found linked continuation: https://example.com/part-two" in content
    assert "[Series Part 2]" not in content


def test_get_transcript_include_series_ignores_non_series_links(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    calls = []

    def fake_caption(url):
        return "I continue using this source: https://example.com/sources"

    def fake_transcript(url, lang, tmp):
        calls.append(url)
        return "Standalone explanation.", False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript("https://example.com/post", include_series=True)

    assert calls == ["https://example.com/post"]
    assert "[Series]" not in content
    assert "[Series Part 2]" not in content


def test_get_transcript_follows_common_linked_continuation_phrases(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    captions = {
        "https://example.com/short": "Full video on YouTube: https://example.com/full",
        "https://example.com/full": "Complete walkthrough",
    }
    calls = []

    def fake_caption(url):
        return captions[url]

    def fake_transcript(url, lang, tmp):
        calls.append(url)
        return f"Transcript for {url}", False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript("https://example.com/short", include_series=True)

    assert calls == ["https://example.com/short", "https://example.com/full"]
    assert "[Series Part 2]\nSource: https://example.com/full" in content


def test_get_transcript_can_include_linked_series_parts(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    captions = {
        "https://example.com/part-one": "Part 1 of 2. Part 2: https://example.com/part-two",
        "https://example.com/part-two": "Part 2 finale. Sources: https://example.com/sources",
    }
    transcripts = {
        "https://example.com/part-one": "Opening context.",
        "https://example.com/part-two": "The conclusion.",
    }
    calls = []

    def fake_caption(url):
        return captions[url]

    def fake_transcript(url, lang, tmp):
        calls.append((url, lang))
        return transcripts[url], False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript(
        "https://example.com/part-one",
        include_series=True,
        max_series_parts=2,
    )

    assert calls == [
        ("https://example.com/part-one", "en"),
        ("https://example.com/part-two", "en"),
    ]
    assert "[Transcript]\nOpening context." in content
    assert "[Series]\nCreator mentions a continuation. Found linked continuation: https://example.com/part-two" in content
    assert "[Series Part 2]\nSource: https://example.com/part-two" in content
    assert "[Transcript]\nThe conclusion." in content
    assert "[Series Part 3]" not in content


def test_get_transcript_adds_series_section_to_existing_cached_content(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    url = "https://example.com/cached"
    server.cache.cache_set(
        url,
        content="[Caption]\nPart 2 in comments\n\n[Transcript]\nSetup only.",
        caption="Part 2 in comments",
        transcript="Setup only.",
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError("cached posts should not rerun extraction")

    monkeypatch.setattr(server, "_get_caption", fail_if_called)
    monkeypatch.setattr(server, "_get_video_transcript", fail_if_called)

    content = server.get_transcript(url)

    assert "[Series]\nCreator mentions a continuation." in content


def test_get_transcript_stops_series_chain_at_cycles(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))

    captions = {
        "https://example.com/part-one": "Part 1 of 2. Part 2: https://example.com/part-two",
        "https://example.com/part-two": (
            "Part 2 links back: https://example.com/part-one. "
            "Sources: https://example.com/sources"
        ),
    }
    calls = []

    def fake_caption(url):
        return captions[url]

    def fake_transcript(url, lang, tmp):
        calls.append(url)
        return f"Transcript for {url}", False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript(
        "https://example.com/part-one",
        include_series=True,
        max_series_parts=5,
    )

    assert calls == ["https://example.com/part-one", "https://example.com/part-two"]
    assert content.count("[Series Part 2]") == 1
    assert "[Series Part 3]" not in content
