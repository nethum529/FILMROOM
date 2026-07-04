import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import server


def test_clean_transcript_removes_audio_tags_and_duplicate_sentences():
    text = "[Music] Ship the smallest useful fix. Ship the smallest useful fix. [Applause]"

    assert server._clean_transcript(text) == "Ship the smallest useful fix."


def test_clean_transcript_trims_hashtag_blocks_and_emoji_sequences():
    text = "Build notes 🚀🔥 #python #ai #mcp #coding #dev #tools"

    assert server._clean_transcript(text) == "Build notes #python #ai #mcp (+3 more)"


def test_clean_transcript_keeps_space_after_trimmed_hashtag_block():
    text = "Build notes #python #ai #mcp #coding with context"

    assert server._clean_transcript(text) == "Build notes #python #ai #mcp (+1 more) with context"


def test_clean_transcript_collapses_repeated_fillers_per_sentence():
    text = "Um, um, we should, you know, you know, ship it, right, then right again."

    assert server._clean_transcript(text) == "Um we should, you know ship it, right, then right again."


def test_clean_transcript_preserves_meaningful_like_usage():
    text = "I like apples and I like oranges."

    assert server._clean_transcript(text) == text


def test_clean_transcript_preserves_meaningful_right_usage():
    text = "Turn right and then right at the light."

    assert server._clean_transcript(text) == text


def test_clean_transcript_collapses_adjacent_like_fillers():
    text = "Like, like, like, this is the useful part."

    assert server._clean_transcript(text) == "Like this is the useful part."


def test_clean_transcript_preserves_comma_interrupted_like_usage():
    text = "I like, really like, this tool."

    assert server._clean_transcript(text) == text


def test_clean_transcript_collapses_excessive_non_adjacent_like_fillers():
    text = (
        "Like, useful, like, concise, like, practical, like, focused, like, clear, "
        "like, direct, like, done, like, shipped."
    )

    assert server._clean_transcript(text) == "Like useful, concise, practical, focused, clear, direct, done, shipped."


def test_clean_transcript_collapses_excessive_non_adjacent_right_fillers():
    text = (
        "This works, right, it saves tokens, right, it is cleaner, right, useful, "
        "right, compact, right, readable, right, direct, right, done, right, shipped."
    )

    assert server._clean_transcript(text) == (
        "This works, right it saves tokens, it is cleaner, useful, compact, readable, direct, done, shipped."
    )


def test_clean_transcript_preserves_meaningful_eight_count_like_and_right_usage():
    text = (
        "I like apples, I like oranges, I like pears, I like bananas, I like mangoes, "
        "I like plums, I like peaches, I like grapes. "
        "Turn right, then right, then right, then right, then right, then right, then right, then right."
    )

    assert server._clean_transcript(text) == text


def test_clean_transcript_collapses_trailing_word_repetition():
    text = "The final answer is ready ready ready ready"

    assert server._clean_transcript(text) == "The final answer is ready"


def test_clean_transcript_preserves_short_intentional_repetition():
    text = "This is very very very very important. Go go go go now."

    assert server._clean_transcript(text) == text


def test_srt_transcript_is_cleaned_offline(tmp_path):
    srt = tmp_path / "captions.srt"
    srt.write_text(
        "1\n"
        "00:00:00,000 --> 00:00:01,000\n"
        "[Music] Start here. Start here.\n",
    )

    with patch("server.subprocess.run") as run:
        transcript, is_carousel = server._get_video_transcript(
            "https://youtu.be/example",
            "en",
            str(tmp_path),
        )

    assert transcript == "Start here."
    assert is_carousel is False
    run.assert_called_once()


def test_whisper_transcript_is_cleaned_offline(tmp_path, monkeypatch):
    (tmp_path / "audio.mp3").write_bytes(b"fake audio")

    faster_whisper = types.ModuleType("faster_whisper")

    class Segment:
        def __init__(self, text):
            self.text = text

    class WhisperModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio_path, language):
            assert audio_path == str(tmp_path / "audio.mp3")
            assert language == "en"
            return [
                Segment("[Laughter] Basically, basically, keep going."),
                Segment("Done done done done."),
                Segment("Done done done done."),
            ], None

    faster_whisper.WhisperModel = WhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", faster_whisper)

    with patch("server.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="",
            stderr="",
        )
        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/reel/example/",
            "en",
            str(tmp_path),
        )

    assert transcript == "Basically keep going. Done."
    assert is_carousel is False
    assert run.call_count == 2


def test_get_transcript_returns_and_caches_cleaned_content(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(
        server,
        "_get_caption",
        lambda url: "Build tools 🚀🚀 #python #ai #mcp #coding #dev",
    )
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[Music] Um, um, build it. Done done done done. Done done done done.",
            False,
        ),
    )

    content = server.get_transcript("https://www.instagram.com/reel/clean-me/")

    assert content == (
        "[Caption]\n"
        "Build tools #python #ai #mcp (+2 more)\n\n"
        "[Transcript]\n"
        "Um build it. Done."
    )

    post = cache.cache_get("https://www.instagram.com/reel/clean-me/")
    assert post["content"] == content
    assert post["caption"] == "Build tools #python #ai #mcp (+2 more)"
    assert post["transcript"] == "Um build it. Done."
