import subprocess
import sys
import types

import pytest

import server


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=[sys.executable, "-m", "yt_dlp"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(server.time, "sleep", sleeps.append)
    monkeypatch.setattr(server.random, "uniform", lambda _start, _end: 0)
    return sleeps


def test_caption_retries_rate_limited_ytdlp_stderr_then_succeeds(
    monkeypatch, no_retry_sleep, capsys
):
    calls = [
        _completed(1, stderr="HTTP Error 429: Too Many Requests"),
        _completed(0, stdout="caption after retry\n"),
    ]

    def fake_run(*_args, **_kwargs):
        return calls.pop(0)

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    assert server._get_caption("https://example.com/reel") == "caption after retry"
    assert no_retry_sleep == [2.0]
    assert "retrying (2/3)" in capsys.readouterr().err
    assert calls == []


def test_video_transcript_retries_audio_download_rate_limit_then_transcribes(
    monkeypatch,
    tmp_path,
    no_retry_sleep,
):
    audio_file = tmp_path / "audio.mp3"
    audio_file.write_bytes(b"fake mp3")

    calls = [
        _completed(0),
        _completed(1, stderr="ERROR: 403 throttled by remote host"),
        _completed(0),
    ]

    def fake_run(*_args, **_kwargs):
        return calls.pop(0)

    class FakeWhisperModel:
        def __init__(self, *_args, **_kwargs):
            pass

        def transcribe(self, path, language):
            assert path == str(audio_file)
            assert language == "en"
            return [types.SimpleNamespace(text="Recovered transcript.")], None

    whisper_module = types.ModuleType("faster_whisper")
    whisper_module.WhisperModel = FakeWhisperModel

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setitem(sys.modules, "faster_whisper", whisper_module)

    transcript, is_carousel = server._get_video_transcript(
        "https://example.com/reel",
        "en",
        str(tmp_path),
    )

    assert transcript == "Recovered transcript."
    assert is_carousel is False
    assert no_retry_sleep == [2.0]
    assert calls == []


def test_video_transcript_does_not_retry_non_transient_ytdlp_error(
    monkeypatch,
    tmp_path,
    no_retry_sleep,
):
    calls = [
        _completed(0),
        _completed(1, stderr="ERROR: No video formats found"),
    ]

    def fake_run(*_args, **_kwargs):
        return calls.pop(0)

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    transcript, is_carousel = server._get_video_transcript(
        "https://example.com/post",
        "en",
        str(tmp_path),
    )

    assert transcript == ""
    assert is_carousel is True
    assert no_retry_sleep == []
    assert calls == []


def test_carousel_image_fetch_retries_transient_fetch_error_then_dedupes(
    monkeypatch,
    no_retry_sleep,
):
    class FakeSelection:
        def getall(self):
            return [
                "https://cdn.example/a.jpg",
                "https://cdn.example/a.jpg",
                "https://cdn.example/b.jpg",
            ]

    class FakePage:
        def css(self, selector):
            assert selector == 'img[src*="t51.82787-15"]::attr(src)'
            return FakeSelection()

    class FakeFetcher:
        calls = 0

        @staticmethod
        def fetch(*_args, **_kwargs):
            FakeFetcher.calls += 1
            if FakeFetcher.calls == 1:
                raise RuntimeError("HTTP 503 temporarily unavailable")
            return FakePage()

    fetchers_module = types.ModuleType("scrapling.fetchers")
    fetchers_module.DynamicFetcher = FakeFetcher
    scrapling_module = types.ModuleType("scrapling")
    scrapling_module.fetchers = fetchers_module

    monkeypatch.setattr(
        server, "_instagram_cookies", lambda: [{"name": "sessionid", "value": "x"}]
    )
    monkeypatch.setitem(sys.modules, "scrapling", scrapling_module)
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", fetchers_module)

    assert server._get_carousel_image_urls("https://www.instagram.com/p/abc/") == [
        "https://cdn.example/a.jpg",
        "https://cdn.example/b.jpg",
    ]
    assert FakeFetcher.calls == 2
    assert no_retry_sleep == [2.0]


def test_carousel_image_fetch_stops_after_bounded_retry_attempts(
    monkeypatch,
    no_retry_sleep,
):
    class FakeFetcher:
        calls = 0

        @staticmethod
        def fetch(*_args, **_kwargs):
            FakeFetcher.calls += 1
            raise RuntimeError("429 rate limited")

    fetchers_module = types.ModuleType("scrapling.fetchers")
    fetchers_module.DynamicFetcher = FakeFetcher
    scrapling_module = types.ModuleType("scrapling")
    scrapling_module.fetchers = fetchers_module

    monkeypatch.setattr(server, "_instagram_cookies", lambda: [])
    monkeypatch.setitem(sys.modules, "scrapling", scrapling_module)
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", fetchers_module)

    with pytest.raises(RuntimeError, match="429 rate limited"):
        server._get_carousel_image_urls("https://www.instagram.com/p/rate-limited/")

    assert FakeFetcher.calls == 3
    assert no_retry_sleep == [2.0, 4.0]


def test_ocr_image_download_retries_rate_limit_then_reads_image(
    monkeypatch,
    no_retry_sleep,
):
    class FakeResponse:
        def __init__(self, status_code, content=b"image"):
            self.status_code = status_code
            self.content = content

    class FakeImage:
        def convert(self, mode):
            assert mode == "RGB"
            return self

    calls = [FakeResponse(429), FakeResponse(200)]

    def fake_get(*_args, **_kwargs):
        return calls.pop(0)

    fake_pytesseract = types.ModuleType("pytesseract")
    fake_pytesseract.image_to_string = lambda _img, config: "Slide text"
    fake_pil = types.ModuleType("PIL")
    fake_pil.__path__ = []
    fake_image_module = types.ModuleType("PIL.Image")
    fake_image_module.open = lambda _content: FakeImage()
    fake_pil.Image = fake_image_module

    monkeypatch.setattr(server._requests, "get", fake_get)
    monkeypatch.setattr(server, "_preprocess_for_ocr", lambda img: img)
    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_module)

    assert server._ocr_images(["https://cdn.example/a.jpg"]) == "Slide text"
    assert no_retry_sleep == [2.0]
    assert calls == []


def test_ocr_image_download_gives_up_after_bounded_retry_attempts(
    monkeypatch,
    no_retry_sleep,
):
    class FakeResponse:
        status_code = 503
        content = b""

    def fake_get(*_args, **_kwargs):
        return FakeResponse()

    fake_pytesseract = types.ModuleType("pytesseract")
    fake_pil = types.ModuleType("PIL")
    fake_pil.__path__ = []
    fake_image_module = types.ModuleType("PIL.Image")
    fake_pil.Image = fake_image_module

    monkeypatch.setattr(server._requests, "get", fake_get)
    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_module)

    assert server._ocr_images(["https://cdn.example/rate-limited.jpg"]) == ""
    assert no_retry_sleep == [2.0, 4.0]


def test_non_retryable_ytdlp_stderr_returns_without_sleep(monkeypatch, no_retry_sleep):
    calls = [_completed(1, stderr="ERROR: unsupported URL")]

    def fake_run(*_args, **_kwargs):
        return calls.pop(0)

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    assert server._get_caption("https://example.com/not-supported") == ""
    assert no_retry_sleep == []
    assert calls == []
