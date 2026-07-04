from types import SimpleNamespace
from unittest.mock import patch

import pytest

import cache
import server


def test_classify_error_detects_geo_blocked_video():
    stderr = "ERROR: [youtube] abc123: This video is not available in your country"

    assert server._classify_error(stderr) == (
        "[Geo-blocked] This video is not available in your region."
    )


def test_classify_error_detects_private_account_before_generic_login():
    stderr = "ERROR: [Instagram] Private account. Login required to continue"

    assert server._classify_error(stderr) == (
        "[Private] This video is private or the account is private."
    )


def test_classify_error_detects_cookie_and_session_failures():
    stderr = "ERROR: unable to extract cookies; cookies are no longer valid. Please sign in"

    assert server._classify_error(stderr) == (
        "[Cookie error] Browser cookies are missing or stale. Refresh your browser session."
    )


def test_classify_error_detects_login_required_without_cookie_hint():
    stderr = "ERROR: [Instagram] Login required to view this reel"

    assert server._classify_error(stderr) == (
        "[Login required] Check that your browser is logged into this platform."
    )


def test_classify_error_detects_rate_limit_case_insensitively():
    stderr = "ERROR: HTTP Error 429: TOO MANY REQUESTS"

    assert server._classify_error(stderr) == (
        "[Rate-limited] Too many requests. Wait a few minutes before trying again."
    )


def test_classify_error_detects_unsupported_url():
    stderr = "ERROR: Unsupported URL: https://example.com/not-a-platform"

    assert server._classify_error(stderr) == (
        "[Unsupported URL] This URL format is not supported yet."
    )


def test_classify_error_detects_no_audio_post():
    stderr = "ERROR: [Instagram] ABC123: No video formats found!"

    assert server._classify_error(stderr) == (
        "[No audio] Image carousel or music-only post: no audio to transcribe."
    )


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "ERROR: This video has been removed by the uploader",
            "[Removed] This video was deleted or is no longer available.",
        ),
        (
            "ERROR: Video unavailable. Blocked on copyright grounds",
            "[Copyright] This video is blocked due to a copyright claim.",
        ),
        (
            "ERROR: Video unavailable. This video is age-restricted. Sign in to confirm your age",
            "[Age-restricted] Sign in to an account old enough to view this content.",
        ),
    ],
)
def test_classify_error_detects_issue_37_structured_categories(stderr, expected):
    assert server._classify_error(stderr) == expected


def test_classify_error_detects_whisper_audio_failure():
    stderr = "RuntimeError: failed to load audio: invalid data found when processing input"

    assert server._classify_error(stderr) == (
        "[Transcription error] Whisper could not read the downloaded audio."
    )


def test_classify_error_falls_back_to_short_structured_message():
    stderr = "ERROR: " + ("x" * 250)

    message = server._classify_error(stderr)

    assert message.startswith("[Error] Could not retrieve content: ERROR: ")
    assert len(message) < 240


def test_get_video_transcript_returns_classified_ytdlp_error(tmp_path):
    subtitle_result = SimpleNamespace(returncode=0, stdout="", stderr="")
    audio_result = SimpleNamespace(returncode=1, stdout="", stderr="HTTP Error 429")

    with (
        patch("server.subprocess.run", side_effect=[subtitle_result, audio_result]) as run,
        patch("server.glob.glob", return_value=[]),
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.youtube.com/shorts/rate-limit",
            "en",
            str(tmp_path),
        )

    assert run.call_count == 2
    assert "-x" in run.call_args_list[1].args[0]
    assert "--audio-format" in run.call_args_list[1].args[0]
    assert transcript == (
        "[Rate-limited] Too many requests. Wait a few minutes before trying again."
    )
    assert is_carousel is False


def test_get_video_transcript_keeps_carousel_signal_with_classified_error(tmp_path):
    completed = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="ERROR: [Instagram] ABC123: No video formats found!",
    )

    with (
        patch("server.subprocess.run", return_value=completed),
        patch("server.glob.glob", return_value=[]),
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/p/carousel/",
            "en",
            str(tmp_path),
        )

    assert transcript == (
        "[No audio] Image carousel or music-only post: no audio to transcribe."
    )
    assert is_carousel is True


def test_get_video_transcript_does_not_try_carousel_ocr_for_non_instagram_url(tmp_path):
    completed = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="ERROR: [youtube] ABC123: No video formats found!",
    )

    with (
        patch("server.subprocess.run", return_value=completed),
        patch("server.glob.glob", return_value=[]),
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.youtube.com/shorts/no-formats",
            "en",
            str(tmp_path),
        )

    assert transcript == (
        "[No audio] Image carousel or music-only post: no audio to transcribe."
    )
    assert is_carousel is False


def test_get_video_transcript_treats_instagram_requested_format_as_carousel(tmp_path):
    completed = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="ERROR: requested format is not available",
    )

    with (
        patch("server.subprocess.run", return_value=completed),
        patch("server.glob.glob", return_value=[]),
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.instagram.com/p/carousel/",
            "en",
            str(tmp_path),
        )

    assert transcript == (
        "[No audio] Image carousel or music-only post: no audio to transcribe."
    )
    assert is_carousel is True


def test_get_transcript_caches_structured_error_when_carousel_ocr_has_no_images(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[No audio] Image carousel or music-only post: no audio to transcribe.",
            True,
        ),
    )
    monkeypatch.setattr(server, "_get_carousel_image_urls", lambda url: [])

    url = "https://www.instagram.com/p/no-images/"
    content = server.get_transcript(url)

    assert content == (
        "[No audio] Image carousel or music-only post: no audio to transcribe."
    )
    assert cache.cache_get(url)["content"] == content


def test_get_transcript_caches_stable_structured_ytdlp_error(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[Geo-blocked] This video is not available in your region.",
            False,
        ),
    )

    url = "https://www.youtube.com/shorts/geo-blocked"
    content = server.get_transcript(url)

    assert content == "[Geo-blocked] This video is not available in your region."
    post = cache.cache_get(url)
    assert post["content"] == content
    assert post["transcript"] == content


def test_get_transcript_does_not_cache_transient_structured_error(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[Rate-limited] Too many requests. Wait a few minutes before trying again.",
            False,
        ),
    )

    url = "https://www.youtube.com/shorts/rate-limited"
    content = server.get_transcript(url)

    assert content == (
        "[Rate-limited] Too many requests. Wait a few minutes before trying again."
    )
    assert cache.cache_get(url) is None


def test_get_transcript_does_not_cache_transient_error_with_caption(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "Creator caption")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[Login required] Check that your browser is logged into this platform.",
            False,
        ),
    )

    url = "https://www.instagram.com/reel/login-required/"
    content = server.get_transcript(url)

    assert content == (
        "[Caption]\nCreator caption\n\n"
        "[Login required] Check that your browser is logged into this platform."
    )
    assert cache.cache_get(url) is None


@pytest.mark.parametrize(
    "classified_error",
    [
        "[Private] This video is private or the account is private.",
        "[Age-restricted] Sign in to an account old enough to view this content.",
    ],
)
def test_get_transcript_does_not_cache_retryable_error_with_caption(
    monkeypatch,
    tmp_path,
    classified_error,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "Creator caption")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (classified_error, False),
    )

    url = "https://www.instagram.com/reel/retryable-error/"
    content = server.get_transcript(url)

    assert content == f"[Caption]\nCreator caption\n\n{classified_error}"
    assert cache.cache_get(url) is None


def test_get_transcript_returns_no_audio_error_for_non_instagram_carousel_signal(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[No audio] Image carousel or music-only post: no audio to transcribe.",
            True,
        ),
    )

    with patch("server._get_carousel_image_urls") as image_urls:
        content = server.get_transcript("https://www.youtube.com/shorts/no-audio")

    image_urls.assert_not_called()
    assert content == (
        "[No audio] Image carousel or music-only post: no audio to transcribe."
    )


def test_get_transcript_returns_cookie_error_when_carousel_ocr_setup_fails(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[No audio] Image carousel or music-only post: no audio to transcribe.",
            True,
        ),
    )
    monkeypatch.setattr(
        server,
        "_get_carousel_image_urls",
        lambda url: (_ for _ in ()).throw(RuntimeError("Could not find Firefox cookie file")),
    )

    content = server.get_transcript("https://www.instagram.com/p/cookie-fail/")

    assert content == (
        "[Cookie error] Browser cookies are missing or stale. Refresh your browser session."
    )


def test_get_video_transcript_classifies_whisper_iteration_failure(tmp_path):
    audio_path = tmp_path / "audio.mp3"
    audio_path.write_bytes(b"audio")

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio_file, language):
            def fail_segments():
                raise RuntimeError("failed to load audio: invalid data found")
                yield

            return fail_segments(), None

    with (
        patch("server.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")),
        patch("server.glob.glob", side_effect=[[], [str(audio_path)]]),
        patch.dict("sys.modules", {"faster_whisper": SimpleNamespace(WhisperModel=FakeModel)}),
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://www.youtube.com/shorts/bad-audio",
            "en",
            str(tmp_path),
        )

    assert transcript == (
        "[Transcription error] Whisper could not read the downloaded audio."
    )
    assert is_carousel is False


def test_get_transcript_prefers_carousel_ocr_over_no_audio_error(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    monkeypatch.setattr(server, "_get_caption", lambda url: "")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: (
            "[No audio] Image carousel or music-only post: no audio to transcribe.",
            True,
        ),
    )
    monkeypatch.setattr(server, "_get_carousel_image_urls", lambda url: ["https://img"])
    monkeypatch.setattr(server, "_ocr_images", lambda urls: "Slide text")

    content = server.get_transcript("https://www.instagram.com/p/with-images/")

    assert content == "[Slides]\nSlide text"
