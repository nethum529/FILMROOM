import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import server


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["yt-dlp"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_get_youtube_chapters_fetches_and_normalizes_chapter_metadata():
    payload = [
        {"title": "Demo", "start_time": 90, "end_time": 120},
        {"title": " Intro ", "start_time": 0, "end_time": 90},
        {"title": "", "start_time": 120, "end_time": 150},
        {"title": "Broken"},
    ]

    with patch(
        "server.subprocess.run",
        return_value=_completed(stdout=json.dumps(payload)),
    ) as run:
        chapters = server._get_youtube_chapters("https://youtu.be/example")

    assert chapters == [
        {"title": "Intro", "start_time": 0.0, "end_time": 90.0},
        {"title": "Demo", "start_time": 90.0, "end_time": 120.0},
    ]
    assert run.call_args.args[0][-3:] == [
        "--print",
        "%(chapters)j",
        "https://youtu.be/example",
    ]
    assert run.call_args.kwargs == {"capture_output": True, "text": True}


def test_get_youtube_chapters_returns_empty_for_missing_or_invalid_output():
    cases = [
        _completed(returncode=1, stderr="boom"),
        _completed(stdout=""),
        _completed(stdout="NA"),
        _completed(stdout="{bad json"),
        _completed(stdout=json.dumps({"not": "a list"})),
    ]

    for result in cases:
        with patch("server.subprocess.run", return_value=result):
            assert server._get_youtube_chapters("https://youtu.be/example") == []


def test_segment_by_chapters_splits_segments_on_chapter_boundaries():
    segments = [
        server._TranscriptSegment(0.0, "Welcome."),
        server._TranscriptSegment(45.0, "Still the intro."),
        server._TranscriptSegment(90.0, "Install dependencies."),
        server._TranscriptSegment(119.9, "Run the setup."),
        server._TranscriptSegment(120.0, "Show the demo."),
    ]
    chapters = [
        {"title": "Introduction", "start_time": 0.0, "end_time": 90.0},
        {"title": "Installation", "start_time": 90.0, "end_time": 120.0},
        {"title": "Demo", "start_time": 120.0, "end_time": None},
    ]

    assert server._segment_by_chapters(segments, chapters) == (
        "## Introduction\nWelcome. Still the intro.\n\n"
        "## Installation\nInstall dependencies. Run the setup.\n\n"
        "## Demo\nShow the demo."
    )


def test_segment_by_chapters_can_keep_timestamps_inside_each_chapter():
    segments = [
        server._TranscriptSegment(5.0, "First point."),
        server._TranscriptSegment(65.0, "Second point."),
    ]
    chapters = [
        {"title": "Opening", "start_time": 0.0, "end_time": 60.0},
        {"title": "Main", "start_time": 60.0, "end_time": None},
    ]

    assert server._segment_by_chapters(segments, chapters, timestamps=True) == (
        "## Opening\n[00:05] First point.\n\n"
        "## Main\n[01:05] Second point."
    )


def test_segment_by_chapters_uses_next_start_when_end_time_is_missing():
    segments = [
        server._TranscriptSegment(10.0, "Intro line."),
        server._TranscriptSegment(75.0, "Main line."),
    ]
    chapters = [
        {"title": "Intro", "start_time": 0.0, "end_time": None},
        {"title": "Main", "start_time": 60.0, "end_time": None},
    ]

    assert server._segment_by_chapters(segments, chapters) == (
        "## Intro\nIntro line.\n\n"
        "## Main\nMain line."
    )


def test_segment_by_chapters_falls_back_to_flat_text_when_no_segments_match():
    segments = [server._TranscriptSegment(5.0, "Preserve this text.")]
    chapters = [{"title": "Future", "start_time": 60.0, "end_time": None}]

    assert server._segment_by_chapters(segments, chapters) == "Preserve this text."


def test_segment_by_chapters_preserves_segments_outside_chapter_ranges():
    segments = [
        server._TranscriptSegment(5.0, "Before chapters."),
        server._TranscriptSegment(30.0, "Intro line."),
        server._TranscriptSegment(75.0, "Between chapters."),
        server._TranscriptSegment(125.0, "After chapters."),
    ]
    chapters = [
        {"title": "Intro", "start_time": 20.0, "end_time": 60.0},
        {"title": "Demo", "start_time": 90.0, "end_time": 120.0},
    ]

    assert server._segment_by_chapters(segments, chapters) == (
        "## Unchaptered\nBefore chapters.\n\n"
        "## Intro\nIntro line.\n\n"
        "## Unchaptered\nBetween chapters.\n\n"
        "## Unchaptered\nAfter chapters."
    )


def test_segment_by_chapters_uses_segment_end_for_boundary_overlap():
    segments = [
        server._TranscriptSegment(55.0, "Crosses the boundary.", end=65.0),
    ]
    chapters = [
        {"title": "Intro", "start_time": 0.0, "end_time": 60.0},
        {"title": "Main", "start_time": 60.0, "end_time": 120.0},
    ]

    assert server._segment_by_chapters(segments, chapters) == (
        "## Intro\nCrosses the boundary.\n\n"
        "## Main\nCrosses the boundary."
    )


def test_get_transcript_chapterizes_youtube_transcript_and_caches_result(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_segments",
        lambda url, lang, tmp: (
            [
                server._TranscriptSegment(0.0, "Welcome to the tutorial."),
                server._TranscriptSegment(95.0, "Install the package."),
                server._TranscriptSegment(150.0, "Run the demo."),
            ],
            False,
        ),
    )
    monkeypatch.setattr(
        server,
        "_get_youtube_chapters",
        lambda url: [
            {"title": "Intro", "start_time": 0.0, "end_time": 90.0},
            {"title": "Installation", "start_time": 90.0, "end_time": 140.0},
            {"title": "Demo", "start_time": 140.0, "end_time": None},
        ],
    )

    url = "https://www.youtube.com/watch?v=chaptered"

    assert server.get_transcript(url) == (
        "[Transcript]\n"
        "## Intro\nWelcome to the tutorial.\n\n"
        "## Installation\nInstall the package.\n\n"
        "## Demo\nRun the demo."
    )
    assert cache.cache_get(url)["transcript"] == (
        "## Intro\nWelcome to the tutorial.\n\n"
        "## Installation\nInstall the package.\n\n"
        "## Demo\nRun the demo."
    )
    assert cache.cache_get(url)["transcript_format"] == "youtube_chaptered_v1"


def test_get_transcript_chapterizes_youtube_srt_with_mocked_subprocess(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    url = "https://www.youtube.com/watch?v=subprocess"
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append((cmd, kwargs))
        assert kwargs == {"capture_output": True, "text": True}
        if cmd[-3:] == ["--print", "description", url]:
            return _completed(stdout="")
        if "--write-auto-sub" in cmd:
            out_dir = Path(cmd[cmd.index("--output") + 1]).parent
            (out_dir / "video.en.srt").write_text(
                "1\n"
                "00:00:01,000 --> 00:00:03,000\n"
                "Welcome.\n\n"
                "2\n"
                "00:01:05,000 --> 00:01:08,000\n"
                "Install dependencies.\n",
                encoding="utf-8",
            )
            return _completed()
        if cmd[-3:] == ["--print", "%(chapters)j", url]:
            return _completed(
                stdout=json.dumps(
                    [
                        {"title": "Intro", "start_time": 0, "end_time": 60},
                        {"title": "Setup", "start_time": 60, "end_time": None},
                    ]
                )
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("server.subprocess.run", side_effect=fake_run):
        assert server.get_transcript(url) == (
            "[Transcript]\n"
            "## Intro\nWelcome.\n\n"
            "## Setup\nInstall dependencies."
        )

    assert len(calls) == 3


def test_get_transcript_keeps_flat_youtube_output_when_chapters_are_absent(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_segments",
        lambda url, lang, tmp: (
            [server._TranscriptSegment(12.0, "Flat transcript text.")],
            False,
        ),
    )
    monkeypatch.setattr(server, "_get_youtube_chapters", lambda url: [])

    assert server.get_transcript("https://youtu.be/no-chapters") == (
        "[Transcript]\nFlat transcript text."
    )
    assert cache.cache_get("https://youtu.be/no-chapters")["transcript_format"] == (
        "youtube_no_chapters_v1"
    )


def test_get_transcript_bypasses_legacy_youtube_cache_without_chapter_format(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    url = "https://youtu.be/legacy-cache"
    cache.cache_set(
        url,
        content="[Transcript]\nOld flat transcript.",
        transcript="Old flat transcript.",
        source="youtube",
    )
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_segments",
        lambda url, lang, tmp: (
            [server._TranscriptSegment(0.0, "Fresh transcript.")],
            False,
        ),
    )
    monkeypatch.setattr(
        server,
        "_get_youtube_chapters",
        lambda url: [{"title": "Fresh", "start_time": 0.0, "end_time": None}],
    )

    assert server.get_transcript(url) == (
        "[Transcript]\n## Fresh\nFresh transcript."
    )


def test_get_transcript_chapters_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    chapter_calls = []
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_segments",
        lambda url, lang, tmp: (
            [
                server._TranscriptSegment(0.0, "Intro text."),
                server._TranscriptSegment(70.0, "Main text."),
            ],
            False,
        ),
    )
    monkeypatch.setattr(
        server,
        "_get_youtube_chapters",
        lambda url: chapter_calls.append(url) or [
            {"title": "Intro", "start_time": 0.0, "end_time": 60.0},
            {"title": "Main", "start_time": 60.0, "end_time": None},
        ],
    )

    assert server.get_transcript("https://youtu.be/disabled", chapters=False) == (
        "[Transcript]\nIntro text. Main text."
    )
    assert chapter_calls == []
    assert cache.cache_get("https://youtu.be/disabled") is None


def test_get_transcript_timestamped_chapters_are_not_stored_in_plain_cache(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_segments",
        lambda url, lang, tmp: (
            [server._TranscriptSegment(5.0, "Timestamped line.")],
            False,
        ),
    )
    monkeypatch.setattr(
        server,
        "_get_youtube_chapters",
        lambda url: [{"title": "Intro", "start_time": 0.0, "end_time": None}],
    )

    url = "https://youtu.be/timestamped-chapter"

    assert server.get_transcript(url, timestamps=True) == (
        "[Transcript]\n## Intro\n[00:05] Timestamped line."
    )
    assert cache.cache_get(url) is None


def test_get_transcript_non_default_language_does_not_use_english_cache(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    calls = []
    monkeypatch.setattr(server, "_get_caption", lambda url: "")

    def fake_video_segments(url, lang, tmp):
        calls.append(lang)
        return [server._TranscriptSegment(0.0, f"{lang} transcript.")], False

    monkeypatch.setattr(server, "_get_video_segments", fake_video_segments)
    monkeypatch.setattr(
        server,
        "_get_youtube_chapters",
        lambda url: [{"title": "Only", "start_time": 0.0, "end_time": None}],
    )

    url = "https://youtu.be/language-cache"

    assert server.get_transcript(url, lang="en") == (
        "[Transcript]\n## Only\nen transcript."
    )
    assert server.get_transcript(url, lang="es") == (
        "[Transcript]\n## Only\nes transcript."
    )
    assert calls == ["en", "es"]


def test_get_transcripts_from_page_passes_chapter_option(monkeypatch):
    calls = []
    monkeypatch.setattr(
        server,
        "_list_videos_from_page",
        lambda url: ["https://youtu.be/one"],
    )

    def fake_get_transcript(url, *, lang="en", timestamps=False, chapters=True):
        calls.append((url, lang, timestamps, chapters))
        return "content"

    monkeypatch.setattr(server, "get_transcript", fake_get_transcript)

    assert server.get_transcripts_from_page(
        "https://youtube.com/playlist?list=abc",
        lang="es",
        timestamps=True,
        chapters=False,
    ) == [{"url": "https://youtu.be/one", "content": "content"}]
    assert calls == [("https://youtu.be/one", "es", True, False)]
