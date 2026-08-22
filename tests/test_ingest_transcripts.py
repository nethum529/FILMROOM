"""Transcript decision tree tests. All I/O faked, no network."""

import pytest

import ingest


@pytest.fixture(autouse=True)
def temp_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))


def tr(text="", logprob=0.0, no_speech_prob=0.0, duration=0.0, segments=None):
    """Shorthand TranscriptResult builder for fakes."""
    return ingest.TranscriptResult(
        text=text,
        logprob=logprob,
        no_speech_prob=no_speech_prob,
        duration_seconds=duration,
        segments=segments or [],
    )


def make_reel(**clips_extra):
    media = {
        "pk": 3963817986500087847,
        "id": "3963817986500087847_1",
        "code": "BaAaAaAaAaA",
        "media_type": 2,
        "product_type": "clips",
        "taken_at": 1786744033,
        "like_count": 10,
        "play_count": 100,
        "saved_collection_ids": ["17900000000000001"],
        "caption": {"text": "some caption"},
        "user": {"username": "creator"},
    }
    clips = {"audio_type": "original_sounds", "music_info": None}
    clips.update(clips_extra)
    media["clips_metadata"] = clips
    return media


def test_subtitles_win_over_everything(monkeypatch):
    monkeypatch.setattr(
        ingest, "fetch_srt_text", lambda media, tmpdir: "real transcript from srt"
    )

    def boom(*args, **kwargs):
        raise AssertionError("whisper should not run when SRT exists")

    monkeypatch.setattr(ingest, "transcribe_audio", boom)

    transcript, needs_vision, segments = ingest.transcribe_video_media(make_reel(), "/tmp/x")

    assert transcript == "real transcript from srt"
    assert needs_vision == 0


def test_original_sound_with_speech_goes_to_whisper(monkeypatch, tmp_path_factory):
    workdir = str(tmp_path_factory.mktemp("work"))
    calls = {}

    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)

    def fake_audio(media, tmpdir):
        calls["audio"] = True
        return "audiofile"

    monkeypatch.setattr(ingest, "get_audio_input", fake_audio)

    def fake_whisper(path):
        calls["path"] = path
        return tr("spoken words here", logprob=-0.4,
                  no_speech_prob=0.02, duration=12.0)

    monkeypatch.setattr(ingest, "transcribe_audio", fake_whisper)

    reel = make_reel()
    reel["clips_metadata"]["original_sound_info"] = {
        "progressive_download_url": "https://cdn/audio.mp4"
    }
    transcript, needs_vision, segments = ingest.transcribe_video_media(reel, workdir)

    assert calls["audio"] is True
    assert calls["path"] == "audiofile"
    assert transcript == "spoken words here"
    assert needs_vision == 0


def test_no_speech_music_reel_gets_placeholder_and_needs_vision(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)
    monkeypatch.setattr(ingest, "get_audio_input", lambda media, tmpdir: "a")
    monkeypatch.setattr(
        ingest, "transcribe_audio", lambda path: tr("", duration=10.0)
    )

    reel = make_reel(
        audio_type="licensed_music",
        music_info={"title": "Neon Nights", "artist": "DJ Test"},
    )
    transcript, needs_vision, segments = ingest.transcribe_video_media(reel, "/tmp/x")

    assert transcript == "[music: Neon Nights - DJ Test]"
    assert needs_vision == 1


def test_no_speech_without_music_info(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)
    monkeypatch.setattr(ingest, "get_audio_input", lambda media, tmpdir: "a")
    monkeypatch.setattr(
        ingest, "transcribe_audio", lambda path: tr("", duration=10.0)
    )

    reel = make_reel(audio_type="original_sounds")  # music_info None
    transcript, needs_vision, segments = ingest.transcribe_video_media(reel, "/tmp/x")

    assert transcript == "[music]"
    assert needs_vision == 1


def test_low_confidence_licensed_music_gets_prefix(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)
    monkeypatch.setattr(ingest, "get_audio_input", lambda media, tmpdir: "a")
    monkeypatch.setattr(
        ingest, "transcribe_audio",
        lambda path: tr("mumbled words", logprob=-1.5, duration=4.0),
    )

    reel = make_reel(audio_type="licensed_music")
    transcript, needs_vision, segments = ingest.transcribe_video_media(reel, "/tmp/x")

    assert transcript == "[low confidence] mumbled words"
    assert needs_vision == 0


def test_low_confidence_original_sound_also_gets_prefix(monkeypatch):
    # The gate is signal-based, not tag-based: a low-confidence pass on
    # an original_sounds reel is marked exactly like licensed_music.
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)
    monkeypatch.setattr(ingest, "get_audio_input", lambda media, tmpdir: "a")
    monkeypatch.setattr(
        ingest, "transcribe_audio",
        lambda path: tr("decent words", logprob=-1.2, duration=4.0),
    )

    reel = make_reel(audio_type="original_sounds")
    transcript, _, segments = ingest.transcribe_video_media(reel, "/tmp/x")

    assert transcript == "[low confidence] decent words"


# ---------------------------------------------------------------------------
# Quality gate behaviour in the decision tree
# ---------------------------------------------------------------------------

def test_healthy_pass_returns_plain_text(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)
    monkeypatch.setattr(ingest, "get_audio_input", lambda media, tmpdir: "a")
    healthy = tr("a full healthy transcript of clear speech",
                 logprob=-0.4, no_speech_prob=0.05, duration=4.0,
                 segments=[{"start": 0.0, "end": 4.0,
                            "text": "a full healthy transcript of clear speech"}])
    monkeypatch.setattr(ingest, "transcribe_audio", lambda path: healthy)

    reel = make_reel(audio_type="original_sounds")
    transcript, needs_vision, segments = ingest.transcribe_video_media(
        reel, "/tmp/x"
    )

    assert transcript == "a full healthy transcript of clear speech"
    assert needs_vision == 0
    # t10: whisper timings survive instead of being thrown away.
    assert segments[0]["start"] == 0.0 and segments[0]["end"] == 4.0


def test_too_short_pass_returns_plain_unprefixed(monkeypatch):
    # Junk fragment on a long reel trips the shortness rule; without a
    # better alternative the text is kept as-is (no distrust prefix,
    # that is reserved for low confidence).
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda media, tmpdir: None)
    monkeypatch.setattr(ingest, "get_audio_input", lambda media, tmpdir: "a")
    junk = tr("Okay.", logprob=-0.6, no_speech_prob=0.3, duration=58.0)
    monkeypatch.setattr(ingest, "transcribe_audio", lambda path: junk)

    reel = make_reel(audio_type="original_sounds")
    transcript, _, segments = ingest.transcribe_video_media(reel, "/tmp/x")

    assert transcript == "Okay."


# ---------------------------------------------------------------------------
# Gate unit tests
# ---------------------------------------------------------------------------

def test_looks_bad_reason_matrix():
    assert ingest.looks_bad(tr("")) == "empty"
    assert ingest.looks_bad(tr("   ")) == "empty"
    # 10 chars over 20 s -> 0.5 chars/s.
    assert ingest.looks_bad(tr("okay okay", logprob=-0.3, duration=20.0)) \
        == "too_short"
    # 40 chars over 10 s is fine length-wise, but confidence is not.
    assert ingest.looks_bad(tr("x" * 40, logprob=-1.4, duration=10.0)) \
        == "low_confidence"
    # Healthy length and confidence, but whisper doubts it heard speech.
    assert ingest.looks_bad(tr("y" * 80, logprob=-0.5,
                               no_speech_prob=0.9, duration=20.0)) \
        == "no_speech_prob"
    # Healthy pass: 16 chars/s, good confidence, low no_speech.
    assert ingest.looks_bad(tr("z" * 160, logprob=-0.5,
                               no_speech_prob=0.05, duration=10.0)) is None
    # Unknown duration skips only the shortness rule.
    assert ingest.looks_bad(tr("short but no duration data",
                               logprob=-0.5)) is None
    # Exactly at thresholds counts as acceptable (strict comparisons).
    assert ingest.looks_bad(tr("z" * 25, logprob=-1.0,
                               no_speech_prob=0.75, duration=10.0)) is None


# ---------------------------------------------------------------------------
# process_media end to end with fakes
# ---------------------------------------------------------------------------

def test_process_media_stores_full_record_for_video(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda m, t: "hello world")
    monkeypatch.setattr(ingest, "collect_slides", lambda media: [])

    record = ingest.process_media(make_reel())

    assert record["status"] == "new"
    post = __import__("cache").cache_get(
        "https://www.instagram.com/reel/BaAaAaAaAaA/"
    )
    assert post["transcript"] == "hello world"
    assert post["creator"] == "creator"
    assert post["code"] == "BaAaAaAaAaA"
    assert post["media_type"] == 2
    assert post["like_count"] == 10
    assert post["play_count"] == 100
    assert post["saved_collection_ids"] == ["17900000000000001"]
    assert post["needs_vision"] is False
    assert post["posted_at"] == "2026-08-14"
    # Fresh rows always store a concrete segments value: [] (known absent,
    # here because subtitles carry no timings) never NULL (pre-dates t10).
    assert post["segments"] == []


def test_process_media_skips_cached_posts_unless_force(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda m, t: "t")

    first = ingest.process_media(make_reel())
    second = ingest.process_media(make_reel())
    forced = ingest.process_media(make_reel(), force=True)

    assert (first["status"], second["status"], forced["status"]) == (
        "new", "skipped", "new",
    )


def test_process_media_empty_transcript_becomes_no_speech(monkeypatch):
    # Safety net (e): a video whose final transcript is near-empty must be
    # stored as [no speech], never left blank.
    monkeypatch.setattr(
        ingest, "transcribe_video_media", lambda media, tmpdir: ("   ", 0, [])
    )

    record = ingest.process_media(make_reel())

    assert record["status"] == "new"
    post = __import__("cache").cache_get(record["url"])
    assert post["transcript"] == "[no speech]"
    assert "[Transcript]\n[no speech]" in post["content"]


def test_process_media_ytdlp_fallback_when_api_media_missing(monkeypatch):
    # No video_versions and no original sound: API path cannot download,
    # yt-dlp fallback produces the transcript instead.
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda m, t: None)

    def fake_audio(media, tmpdir):
        raise RuntimeError("no downloadable audio/video")

    monkeypatch.setattr(ingest, "get_audio_input", fake_audio)
    monkeypatch.setattr(
        ingest, "ytdlp_fallback", lambda url, lang, tmpdir: ("fallback words", 0, [])
    )

    reel = make_reel()
    record = ingest.process_media(reel)

    assert record["status"] == "new"
    post = __import__("cache").cache_get(record["url"])
    assert post["transcript"] == "fallback words"


def test_process_media_failed_when_everything_fails(monkeypatch):
    monkeypatch.setattr(ingest, "fetch_srt_text", lambda m, t: None)

    def fake_audio(media, tmpdir):
        raise RuntimeError("no downloadable audio/video")

    monkeypatch.setattr(ingest, "get_audio_input", fake_audio)
    monkeypatch.setattr(
        ingest, "ytdlp_fallback", lambda url, lang, tmpdir: ("", 0, [])
    )

    record = ingest.process_media(make_reel())

    assert record["status"] == "failed"
    assert __import__("cache").cache_get(record["url"]) is None
