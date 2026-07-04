import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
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


def test_format_timestamp_uses_minutes_until_an_hour():
    assert server._format_timestamp(62.9) == "[01:02]"
    assert server._format_timestamp(3661.2) == "[01:01:01]"
    assert server._format_timestamp(-3) == "[00:00]"


def test_clean_srt_keeps_default_untimestamped_transcript():
    srt = """1
00:00:02,100 --> 00:00:04,000
Hello world

2
00:00:04,000 --> 00:00:07,000
Hello world from video
"""

    assert server._clean_srt(srt) == "Hello world from video"


def test_clean_srt_can_anchor_each_caption_cue_to_start_time():
    srt = """1
00:00:02,100 --> 00:00:04,000
Hello world

2
00:00:04,000 --> 00:00:07,000
Hello world from video

3
01:02:03,500 --> 01:02:05,000
A later cue
"""

    assert server._clean_srt(srt, timestamps=True) == (
        "[00:02] Hello world\n"
        "[00:04] from video\n"
        "[01:02:03] A later cue"
    )


def test_clean_srt_handles_cues_without_numeric_indexes():
    srt = """00:00:01,000 --> 00:00:02,000
First line
second line

00:00:03,000 --> 00:00:04,000
Next cue
"""

    assert server._clean_srt(srt, timestamps=True) == (
        "[00:01] First line second line\n"
        "[00:03] Next cue"
    )


def test_clean_srt_preserves_arrow_text_and_plain_fallback():
    srt = """1
00:00:01,000 --> 00:00:02,000
Click File --> Export
"""

    assert server._clean_srt(srt, timestamps=True) == (
        "[00:01] Click File --> Export"
    )
    assert server._clean_srt("Plain caption\nClick File --> Export") == (
        "Plain caption Click File --> Export"
    )


def test_get_video_transcript_preserves_srt_timestamps_without_audio_download(tmp_path):
    srt = tmp_path / "video.en.srt"

    def fake_run(*args, **kwargs):
        srt.write_text(
            "1\n"
            "00:00:05,000 --> 00:00:06,000\n"
            "Caption text\n",
            encoding="utf-8",
        )
        return _completed()

    with patch("server.subprocess.run", side_effect=fake_run) as run:
        transcript, is_carousel = server._get_video_transcript(
            "https://youtu.be/example",
            "en",
            str(tmp_path),
            timestamps=True,
        )

    assert transcript == "[00:05] Caption text"
    assert is_carousel is False
    assert run.call_count == 1


def test_get_video_transcript_formats_whisper_segment_timestamps(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append((cmd, kwargs))
        assert kwargs == {"capture_output": True, "text": True}
        if "-x" in cmd:
            (tmp_path / "audio.mp3").write_bytes(b"fake audio")
        return _completed()

    class FakeWhisperModel:
        def __init__(self, model_name, *, device, compute_type):
            self.model_name = model_name
            self.device = device
            self.compute_type = compute_type

        def transcribe(self, audio_path, *, language):
            assert audio_path == str(tmp_path / "audio.mp3")
            assert language == "en"
            return (
                iter(
                    [
                        SimpleNamespace(start=12.8, end=15.0, text=" First thought "),
                        SimpleNamespace(start=75.1, end=78.0, text=""),
                        SimpleNamespace(start=75.1, end=78.0, text="Second thought"),
                    ]
                ),
                None,
            )

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=FakeWhisperModel),
    )

    with patch("server.subprocess.run", side_effect=fake_run):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/reel/example/",
            "en",
            str(tmp_path),
            timestamps=True,
        )

    assert transcript == "[00:12] First thought\n[01:15] Second thought"
    assert is_carousel is False
    assert len(calls) == 2
    assert calls[0][0][-3:] == [
        "--output",
        str(tmp_path / "%(id)s.%(ext)s"),
        "https://www.instagram.com/reel/example/",
    ]
    assert "-x" in calls[1][0]
    assert calls[1][0][-1] == "https://www.instagram.com/reel/example/"


def test_get_video_transcript_keeps_whisper_default_flat_output(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append((cmd, kwargs))
        assert kwargs == {"capture_output": True, "text": True}
        if "-x" in cmd:
            (tmp_path / "audio.mp3").write_bytes(b"fake audio")
        return _completed()

    class FakeWhisperModel:
        def __init__(self, model_name, *, device, compute_type):
            pass

        def transcribe(self, audio_path, *, language):
            return (
                iter(
                    [
                        SimpleNamespace(start=2.0, end=4.0, text=" First "),
                        SimpleNamespace(start=5.0, end=7.0, text="second"),
                    ]
                ),
                None,
            )

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=FakeWhisperModel),
    )

    with patch("server.subprocess.run", side_effect=fake_run):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/reel/example/",
            "en",
            str(tmp_path),
        )

    assert transcript == "First second"
    assert is_carousel is False
    assert len(calls) == 2
    assert calls[0][0][-1] == "https://www.instagram.com/reel/example/"
    assert "-x" in calls[1][0]
    assert calls[1][0][-1] == "https://www.instagram.com/reel/example/"


def test_get_transcript_timestamps_are_opt_in_and_do_not_reuse_plain_cache(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    calls = []

    def fake_caption(url):
        return "A walkthrough"

    def fake_video_segments(url, lang, tmp):
        calls.append((url, lang))
        return [server._TranscriptSegment(3.0, "Use this code example.")], False

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_segments", fake_video_segments)

    url = "https://www.instagram.com/reel/timestamp-cache/"

    plain = server.get_transcript(url)
    timestamped = server.get_transcript(url, timestamps=True)
    cached_plain = server.get_transcript(url)

    assert plain == "[Caption]\nA walkthrough\n\n[Transcript]\nUse this code example."
    assert timestamped == (
        "[Caption]\nA walkthrough\n\n[Transcript]\n[00:03] Use this code example."
    )
    assert cached_plain == plain
    assert calls == [
        (url, "en"),
        (url, "en"),
    ]
    assert cache.cache_get(url)["content"] == plain


def test_get_transcript_filters_timestamped_no_speech(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_segments",
        lambda url, lang, tmp: (
            [server._TranscriptSegment(0.0, "[no speech detected]")],
            False,
        ),
    )

    assert server.get_transcript("https://youtu.be/silent", timestamps=True) == (
        "[no content extracted]"
    )


def test_get_transcripts_from_page_passes_timestamp_option(monkeypatch):
    calls = []

    monkeypatch.setattr(
        server,
        "_list_videos_from_page",
        lambda url: ["https://youtu.be/one", "https://youtu.be/two"],
    )

    def fake_get_transcript(url, *, lang="en", timestamps=False, chapters=True):
        calls.append((url, lang, timestamps, chapters))
        return f"content for {url}"

    monkeypatch.setattr(server, "get_transcript", fake_get_transcript)

    assert server.get_transcripts_from_page(
        "https://youtube.com/playlist?list=abc",
        lang="es",
        timestamps=True,
    ) == [
        {"url": "https://youtu.be/one", "content": "content for https://youtu.be/one"},
        {"url": "https://youtu.be/two", "content": "content for https://youtu.be/two"},
    ]
    assert calls == [
        ("https://youtu.be/one", "es", True, True),
        ("https://youtu.be/two", "es", True, True),
    ]
