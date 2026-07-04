import sys
import types
from unittest.mock import patch

import pytest

import server


def completed(stdout="", stderr="", returncode=0):
    return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def test_classify_error_maps_common_ytdlp_failures():
    assert server._classify_error("This video is not available in your country") == "[Geo-blocked]"
    assert server._classify_error("Login required to access this post") == "[Login required]"
    assert server._classify_error("Video unavailable due to copyright claim") == "[Copyright blocked]"
    assert server._classify_error("HTTP Error 404: Not Found") == "[Not found]"
    assert server._classify_error("unexpected extractor failure") == "[Transcript unavailable]"


def test_get_caption_uses_ytdlp_description_and_strips_output():
    with patch("server.subprocess.run", return_value=completed(stdout=" caption\n")) as run:
        assert server._get_caption("https://youtu.be/example") == "caption"

    cmd = run.call_args.args[0]
    assert cmd[:3] == [sys.executable, "-m", "yt_dlp"]
    assert cmd[-3:] == ["--print", "description", "https://youtu.be/example"]
    assert run.call_args.kwargs == {"capture_output": True, "text": True}


def test_get_caption_returns_empty_string_when_ytdlp_fails():
    with patch("server.subprocess.run", return_value=completed(stderr="boom", returncode=1)):
        assert server._get_caption("https://youtu.be/example") == ""


def test_get_video_transcript_prefers_downloaded_subtitles(tmp_path):
    def fake_run(cmd, **_kwargs):
        if "--write-auto-sub" in cmd:
            (tmp_path / "clip.en.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nhello captions\n"
            )
        return completed()

    with patch("server.subprocess.run", side_effect=fake_run) as run:
        transcript, is_carousel = server._get_video_transcript(
            "https://youtu.be/example", "en", str(tmp_path)
        )

    assert transcript == "hello captions"
    assert is_carousel is False
    assert run.call_count == 1


def test_get_video_transcript_falls_back_to_whisper_for_audio(tmp_path):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if "-x" in cmd:
            (tmp_path / "audio.mp3").write_text("audio bytes")
        return completed()

    class FakeWhisperModel:
        init_args = None

        def __init__(self, *args, **kwargs):
            FakeWhisperModel.init_args = (args, kwargs)

        def transcribe(self, audio_path, language):
            assert audio_path == str(tmp_path / "audio.mp3")
            assert language == "en"
            return [types.SimpleNamespace(text=" hello "), types.SimpleNamespace(text="world")], None

    fake_faster_whisper = types.SimpleNamespace(WhisperModel=FakeWhisperModel)

    with patch("server.subprocess.run", side_effect=fake_run), patch.dict(
        sys.modules, {"faster_whisper": fake_faster_whisper}
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.tiktok.com/@u/video/1", "en", str(tmp_path)
        )

    assert transcript == "hello world"
    assert is_carousel is False
    assert any("-x" in cmd for cmd in calls)
    assert FakeWhisperModel.init_args == (
        (server._WHISPER_MODEL,),
        {"device": server._DEVICE, "compute_type": server._COMPUTE_TYPE},
    )


def test_get_video_transcript_marks_instagram_carousel_when_no_video_formats(tmp_path):
    responses = [
        completed(),
        completed(stderr="ERROR: no video formats found", returncode=1),
    ]

    with patch("server.subprocess.run", side_effect=responses):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/p/example/", "en", str(tmp_path)
        )

    assert transcript == ""
    assert is_carousel is True


def test_get_video_transcript_returns_classified_ytdlp_error(tmp_path):
    responses = [
        completed(),
        completed(stderr="This video is not available in your country", returncode=1),
    ]

    with patch("server.subprocess.run", side_effect=responses):
        transcript, is_carousel = server._get_video_transcript(
            "https://youtu.be/geoblocked", "en", str(tmp_path)
        )

    assert transcript == "[Geo-blocked]"
    assert is_carousel is False


def test_list_videos_from_page_uses_flat_playlist_without_network():
    stdout = "https://youtu.be/one\n\nhttps://youtu.be/two\n"

    with patch("server.subprocess.run", return_value=completed(stdout=stdout)) as run:
        assert server._list_videos_from_page("https://youtube.com/playlist?list=abc") == [
            "https://youtu.be/one",
            "https://youtu.be/two",
        ]

    assert "--flat-playlist" in run.call_args.args[0]
    assert "webpage_url" in run.call_args.args[0]


def test_list_videos_from_page_raises_when_ytdlp_fails():
    with patch(
        "server.subprocess.run",
        return_value=completed(stderr="playlist unavailable", returncode=1),
    ):
        with pytest.raises(RuntimeError, match="playlist unavailable"):
            server._list_videos_from_page("https://youtube.com/playlist?list=abc")


def test_list_videos_from_instagram_saved_routes_to_scraper(monkeypatch):
    monkeypatch.setattr(
        server,
        "_list_instagram_collection",
        lambda url: [url + "/one", url + "/two"],
    )

    with patch("server.subprocess.run") as run:
        assert server._list_videos_from_page("https://instagram.com/user/saved/set/") == [
            "https://instagram.com/user/saved/set//one",
            "https://instagram.com/user/saved/set//two",
        ]

    run.assert_not_called()


def test_list_instagram_collection_normalizes_and_deduplicates_links(monkeypatch):
    class FakeSelection:
        def __init__(self, values):
            self.values = values

        def getall(self):
            return self.values

    class FakePage:
        def css(self, selector):
            if 'href*="/p/"' in selector:
                return FakeSelection(["/p/one/", "https://www.instagram.com/p/two/"])
            return FakeSelection(["/reel/three/", "/p/one/"])

    class FakeFetcher:
        @staticmethod
        def fetch(*_args, **_kwargs):
            return FakePage()

    monkeypatch.setattr(server, "_instagram_cookies", lambda: [{"name": "sessionid"}])

    fake_fetchers = types.SimpleNamespace(DynamicFetcher=FakeFetcher)
    fake_scrapling = types.SimpleNamespace(fetchers=fake_fetchers)
    with patch.dict(
        sys.modules,
        {"scrapling": fake_scrapling, "scrapling.fetchers": fake_fetchers},
    ):
        assert server._list_instagram_collection("https://instagram.com/user/saved/") == [
            "https://www.instagram.com/p/one/",
            "https://www.instagram.com/p/two/",
            "https://www.instagram.com/reel/three/",
        ]
