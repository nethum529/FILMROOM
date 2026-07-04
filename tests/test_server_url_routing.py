import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def _completed(cmd, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def _install_fake_whisper(monkeypatch, transcript="routed through whisper"):
    calls = []

    class FakeWhisperModel:
        def __init__(self, model, device, compute_type):
            calls.append((model, device, compute_type))

        def transcribe(self, audio_path, language):
            calls.append((audio_path, language))
            return [types.SimpleNamespace(text=transcript)], None

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        types.SimpleNamespace(WhisperModel=FakeWhisperModel),
    )
    return calls


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/example/status/123/video/1",
        "https://twitter.com/example/status/123",
        "https://mobile.twitter.com/example/status/123",
    ],
)
def test_twitter_urls_skip_caption_download_and_use_whisper(monkeypatch, tmp_path, url):
    monkeypatch.setattr(server, "_BROWSER", None)
    whisper_calls = _install_fake_whisper(monkeypatch, "twitter transcript")
    commands = []

    def fake_run(cmd, capture_output=True, text=True):
        commands.append(cmd)
        assert "--write-auto-sub" not in cmd
        if "-x" in cmd:
            (tmp_path / "audio.mp3").write_bytes(b"audio")
            return _completed(cmd)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    transcript, is_carousel = server._get_video_transcript(url, "en", str(tmp_path))

    assert transcript == "twitter transcript"
    assert is_carousel is False
    assert len(commands) == 1
    assert "-x" in commands[0]
    assert commands[0][-1] == url
    assert whisper_calls[-1] == (str(tmp_path / "audio.mp3"), "en")


@pytest.mark.parametrize(
    "url",
    [
        "https://soundcloud.com/user/interview",
        "https://open.spotify.com/episode/abc123",
        "https://anchor.fm/show/episodes/story",
        "https://cdn.example.com/podcast/interview.MP3?download=1",
        "https://cdn.example.com/audio/talk.flac",
    ],
)
def test_audio_only_urls_skip_caption_download_and_use_whisper(monkeypatch, tmp_path, url):
    monkeypatch.setattr(server, "_BROWSER", None)
    _install_fake_whisper(monkeypatch, "audio transcript")
    commands = []

    def fake_run(cmd, capture_output=True, text=True):
        commands.append(cmd)
        assert "--write-auto-sub" not in cmd
        if "-x" in cmd:
            (tmp_path / "audio.mp3").write_bytes(b"audio")
            return _completed(cmd)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    transcript, is_carousel = server._get_video_transcript(url, "en", str(tmp_path))

    assert transcript == "audio transcript"
    assert is_carousel is False
    assert len(commands) == 1
    assert "-x" in commands[0]
    assert commands[0][-1] == url


def test_caption_supported_urls_still_use_caption_fast_path(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_BROWSER", None)
    commands = []
    url = "https://www.youtube.com/watch?v=captioned"

    def fake_run(cmd, capture_output=True, text=True):
        commands.append(cmd)
        if "--write-auto-sub" in cmd:
            (tmp_path / "caption.en.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nCaption text\n",
                encoding="utf-8",
            )
            return _completed(cmd)
        raise AssertionError("caption fast-path should avoid audio download")

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    transcript, is_carousel = server._get_video_transcript(url, "en", str(tmp_path))

    assert transcript == "Caption text"
    assert is_carousel is False
    assert len(commands) == 1
    assert "--write-auto-sub" in commands[0]
    assert "-x" not in commands[0]


def test_routing_requires_real_domains_not_query_string_mentions():
    assert server._is_twitter("https://x.com/user/status/1")
    assert server._is_twitter("https://mobile.twitter.com/user/status/1")
    assert not server._is_twitter("https://example.com/watch?next=https://x.com/a")
    assert not server._is_twitter("https://notx.com/user/status/1")


def test_audio_only_detection_uses_hosts_and_path_extensions():
    assert server._is_audio_only("https://soundcloud.com/user/track")
    assert server._is_audio_only("https://cdn.example.com/show/episode.wav?token=abc")
    assert server._is_audio_only("https://cdn.example.com/show/episode.OGG")
    assert not server._is_audio_only("https://example.com/watch?file=episode.mp3")
    assert not server._is_audio_only("https://spotify.com.evil.example/episode/abc")


def test_source_from_url_classifies_new_url_types():
    assert server._source_from_url("https://twitter.com/user/status/1") == "twitter"
    assert server._source_from_url("https://x.com/user/status/1") == "twitter"
    assert server._source_from_url("https://soundcloud.com/user/interview") == "audio"
    assert server._source_from_url("https://cdn.example.com/audio/interview.mp3") == "audio"
