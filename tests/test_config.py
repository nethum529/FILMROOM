import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import server


@pytest.fixture
def temp_config(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    monkeypatch.setenv("REEL_WATCHER_CONFIG", str(path))
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    return path


def write_config(path, **overrides):
    data = {**config.DEFAULT_CONFIG, **overrides}
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def test_load_config_creates_default_file_without_changing_legacy_defaults(temp_config):
    loaded = config.load_config()

    assert loaded["collections"] == {}
    assert loaded["lang"] == "en"
    assert loaded["whisper_model"] == ""
    assert loaded["output_format"] == "default"
    assert loaded["cache_ttl_days"] == 30
    assert temp_config.exists()


def test_set_config_updates_nested_collection_and_parses_scalars(temp_config):
    assert server.set_config("collections.food", "https://www.instagram.com/saved/food/")
    assert server.set_config("cache_ttl_days", "7")
    assert server.set_config("include_comments", "true")
    assert server.set_config("lang", '"es"')

    loaded = json.loads(temp_config.read_text(encoding="utf-8"))

    assert loaded["collections"]["food"] == "https://www.instagram.com/saved/food/"
    assert loaded["cache_ttl_days"] == 7
    assert loaded["include_comments"] is True
    assert loaded["lang"] == "es"


def test_get_transcripts_from_page_resolves_collection_and_applies_config_defaults(
    monkeypatch,
    temp_config,
):
    write_config(
        temp_config,
        collections={"coding": "https://www.instagram.com/user/saved/coding/"},
        lang="es",
        whisper_model="medium",
        cache_ttl_days=9,
    )
    seen = {}

    def fake_list(url):
        seen["page_url"] = url
        return ["https://www.instagram.com/reel/abc/"]

    def fake_caption(url):
        seen["caption_url"] = url
        return ""

    def fake_transcript(url, lang, tmp, whisper_model=None):
        seen["transcript"] = (url, lang, whisper_model)
        return "hola mundo", False

    monkeypatch.setattr(server, "_list_videos_from_page", fake_list)
    monkeypatch.setattr(server, "_get_caption", fake_caption)
    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    result = server.get_transcripts_from_page("coding")

    assert result == [
        {
            "url": "https://www.instagram.com/reel/abc/",
            "content": "[Transcript]\nhola mundo",
        }
    ]
    assert seen["page_url"] == "https://www.instagram.com/user/saved/coding/"
    assert seen["caption_url"] == "https://www.instagram.com/reel/abc/"
    assert seen["transcript"] == (
        "https://www.instagram.com/reel/abc/",
        "es",
        "medium",
    )

    with sqlite3.connect(str(temp_config.parent / "transcripts.db")) as conn:
        ttl_days = conn.execute(
            "SELECT ttl_days FROM transcripts WHERE url = ?",
            ("https://www.instagram.com/reel/abc/",),
        ).fetchone()[0]
    assert ttl_days == 9


def test_explicit_tool_arguments_override_config_defaults(monkeypatch, temp_config):
    write_config(
        temp_config,
        collections={"clip": "https://www.instagram.com/reel/override/"},
        lang="es",
        whisper_model="medium",
        output_format="json",
        cache_ttl_days=30,
    )
    seen = {}

    monkeypatch.setattr(server, "_get_caption", lambda url: "")

    def fake_transcript(url, lang, tmp, whisper_model=None):
        seen["transcript"] = (url, lang, whisper_model)
        return "overridden", False

    monkeypatch.setattr(server, "_get_video_transcript", fake_transcript)

    result = server.get_transcript(
        "clip",
        lang="en",
        whisper_model="base",
        output_format="default",
        cache_ttl_days=4,
    )

    assert result == "[Transcript]\noverridden"
    assert seen["transcript"] == (
        "https://www.instagram.com/reel/override/",
        "en",
        "base",
    )

    with sqlite3.connect(str(temp_config.parent / "transcripts.db")) as conn:
        ttl_days = conn.execute(
            "SELECT ttl_days FROM transcripts WHERE url = ?",
            ("https://www.instagram.com/reel/override/",),
        ).fetchone()[0]
    assert ttl_days == 4


def test_unknown_collection_fails_before_listing_or_subprocess(monkeypatch, temp_config):
    write_config(temp_config, collections={})
    listed = False

    def fake_list(url):
        nonlocal listed
        listed = True
        return []

    monkeypatch.setattr(server, "_list_videos_from_page", fake_list)

    with pytest.raises(ValueError, match="Unknown collection 'missing'"):
        server.get_transcripts_from_page("missing")

    assert listed is False


def test_output_format_json_for_single_transcript(monkeypatch, temp_config):
    write_config(temp_config, output_format="json")
    monkeypatch.setattr(server, "_get_caption", lambda url: "caption")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp, whisper_model=None: ("speech", False),
    )

    result = server.get_transcript("https://www.instagram.com/reel/json/")

    assert result == {
        "url": "https://www.instagram.com/reel/json/",
        "content": "[Caption]\ncaption\n\n[Transcript]\nspeech",
    }


def test_output_format_text_for_page_returns_readable_text(monkeypatch, temp_config):
    write_config(temp_config, output_format="text")
    monkeypatch.setattr(
        server,
        "_list_videos_from_page",
        lambda url: ["https://www.instagram.com/reel/text/"],
    )
    monkeypatch.setattr(
        server,
        "get_transcript",
        lambda url, **kwargs: "[Transcript]\ntext",
    )

    result = server.get_transcripts_from_page("https://www.instagram.com/saved/")

    assert result == (
        "## https://www.instagram.com/reel/text/\n\n"
        "[Transcript]\ntext"
    )


def test_invalid_output_format_is_rejected(temp_config):
    write_config(temp_config, output_format="xml")

    with pytest.raises(ValueError, match="output_format"):
        server.get_transcript("https://www.instagram.com/reel/bad-format/")


def test_get_video_transcript_uses_requested_whisper_model(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, capture_output=True, text=True):
        if "-x" in cmd:
            (tmp_path / "audio.mp3").write_text("audio", encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    class Segment:
        text = "model transcript"

    class FakeWhisperModel:
        def __init__(self, model_name, device, compute_type):
            calls.append((model_name, device, compute_type))

        def transcribe(self, audio_file, language):
            assert audio_file == str(tmp_path / "audio.mp3")
            assert language == "es"
            return [Segment()], None

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        types.SimpleNamespace(WhisperModel=FakeWhisperModel),
    )

    transcript, is_carousel = server._get_video_transcript(
        "https://www.instagram.com/reel/model/",
        "es",
        str(tmp_path),
        "medium",
    )

    assert transcript == "model transcript"
    assert is_carousel is False
    assert calls == [("medium", server._DEVICE, server._COMPUTE_TYPE)]
