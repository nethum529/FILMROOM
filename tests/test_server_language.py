import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import server


def _completed_process(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _sub_lang_from_call(call):
    command = call.args[0]
    return command[command.index("--sub-lang") + 1]


def test_auto_language_requests_caption_fallback_languages_and_reports_srt_language(tmp_path):
    srt_path = tmp_path / "video.es.srt"
    srt_path.write_text(
        "1\n"
        "00:00:00,000 --> 00:00:01,000\n"
        "Hola mundo\n",
    )

    with patch("server.subprocess.run", return_value=_completed_process()) as run:
        transcript, is_carousel, language = server._get_video_transcript(
            "https://example.com/video",
            "auto",
            str(tmp_path),
        )

    assert transcript == "Hola mundo"
    assert is_carousel is False
    assert language == "es"
    assert _sub_lang_from_call(run.call_args_list[0]) == "en,es,fr,de,hi,ar,pt,zh"
    assert run.call_count == 1


def test_auto_language_prefers_caption_language_order_when_multiple_srts_exist(tmp_path):
    (tmp_path / "video.es.srt").write_text(
        "1\n"
        "00:00:00,000 --> 00:00:01,000\n"
        "Hola mundo\n",
    )
    (tmp_path / "video.en.srt").write_text(
        "1\n"
        "00:00:00,000 --> 00:00:01,000\n"
        "Hello world\n",
    )

    with patch("server.subprocess.run", return_value=_completed_process()):
        transcript, is_carousel, language = server._get_video_transcript(
            "https://example.com/video",
            "auto",
            str(tmp_path),
        )

    assert transcript == "Hello world"
    assert is_carousel is False
    assert language == "en"


def test_auto_language_passes_none_to_whisper_and_reports_detected_language(tmp_path):
    audio_path = tmp_path / "audio.mp3"
    audio_path.write_bytes(b"audio")
    transcribe_calls = []

    class FakeModel:
        def __init__(self, model_name, device, compute_type):
            self.model_name = model_name
            self.device = device
            self.compute_type = compute_type

        def transcribe(self, audio_file, language):
            transcribe_calls.append({"audio_file": audio_file, "language": language})
            segments = [SimpleNamespace(text=" Namaste "), SimpleNamespace(text=" duniya")]
            return segments, SimpleNamespace(language="hi")

    fake_module = types.SimpleNamespace(WhisperModel=FakeModel)

    with (
        patch("server.subprocess.run", return_value=_completed_process()) as run,
        patch.dict(sys.modules, {"faster_whisper": fake_module}),
    ):
        transcript, is_carousel, language = server._get_video_transcript(
            "https://example.com/video",
            "auto",
            str(tmp_path),
        )

    assert transcript == "Namaste duniya"
    assert is_carousel is False
    assert language == "hi"
    assert transcribe_calls == [{"audio_file": str(audio_path), "language": None}]
    assert _sub_lang_from_call(run.call_args_list[0]) == "en,es,fr,de,hi,ar,pt,zh"
    assert run.call_count == 2


def test_explicit_english_still_requests_and_transcribes_english(tmp_path):
    (tmp_path / "audio.mp3").write_bytes(b"audio")
    transcribe_calls = []

    class FakeModel:
        def __init__(self, model_name, device, compute_type):
            pass

        def transcribe(self, audio_file, language):
            transcribe_calls.append(language)
            return [SimpleNamespace(text="hello")], SimpleNamespace(language="en")

    fake_module = types.SimpleNamespace(WhisperModel=FakeModel)

    with (
        patch("server.subprocess.run", return_value=_completed_process()) as run,
        patch.dict(sys.modules, {"faster_whisper": fake_module}),
    ):
        transcript, is_carousel, language = server._get_video_transcript(
            "https://example.com/video",
            "en",
            str(tmp_path),
        )

    assert transcript == "hello"
    assert is_carousel is False
    assert language == "en"
    assert transcribe_calls == ["en"]
    assert _sub_lang_from_call(run.call_args_list[0]) == "en"


def test_get_transcript_defaults_to_auto_and_includes_detected_language(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    calls = {}

    def fake_caption(url):
        return "caption text"

    def fake_transcript(url, lang, tmp):
        calls["lang"] = lang
        return "hola mundo", False, "es"

    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    content = server.get_transcript("https://www.instagram.com/reel/non-english/")

    assert calls["lang"] == "auto"
    assert content == (
        "[Language: es]\n\n"
        "[Caption]\ncaption text\n\n"
        "[Transcript]\nhola mundo"
    )
    post = cache.cache_get("https://www.instagram.com/reel/non-english/")
    assert post["content"] == content
    assert post["transcript"] == "hola mundo"


def test_get_transcripts_from_page_defaults_to_auto(monkeypatch):
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: ["https://example.com/a"])
    calls = []

    def fake_get_transcript(url, lang):
        calls.append({"url": url, "lang": lang})
        return "content"

    monkeypatch.setattr(server, "get_transcript", fake_get_transcript)

    assert server.get_transcripts_from_page("https://example.com/list") == [
        {"url": "https://example.com/a", "content": "content"}
    ]
    assert calls == [{"url": "https://example.com/a", "lang": "auto"}]


def test_failed_video_download_keeps_carousel_signal_without_language(tmp_path):
    with patch(
        "server.subprocess.run",
        side_effect=[
            _completed_process(),
            _completed_process(returncode=1, stderr="No video formats found"),
        ],
    ) as run:
        transcript, is_carousel, language = server._get_video_transcript(
            "https://example.com/carousel",
            "auto",
            str(tmp_path),
        )

    assert transcript == ""
    assert is_carousel is True
    assert language is None
    assert run.call_count == 2
