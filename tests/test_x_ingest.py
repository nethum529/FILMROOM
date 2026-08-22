"""Tests for the X ingestion pipeline. No network; fixtures recorded live."""

import json
import os

import pytest

import cache
import ingest
import x_ingest

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "x")


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return json.load(handle)


def fixture_tweets():
    """Real tweet results from the recorded bookmarks page 1."""
    payload = load_fixture("x_bookmarks_page1.json")
    timeline = payload["data"]["bookmark_timeline_v2"]["timeline"]
    tweets = []
    for instruction in timeline["instructions"]:
        for entry in instruction.get("entries", []):
            result = (((entry.get("content") or {}).get("itemContent") or {})
                      .get("tweet_results") or {}).get("result")
            if result and result.get("rest_id"):
                tweets.append(result)
    return tweets


# tweet order in the fixture: photo+grok, note+quoted+video, four photos
GROK_TWEET, NOTE_TWEET, PHOTOS_TWEET = fixture_tweets()


@pytest.fixture(autouse=True)
def _no_heavy_work(monkeypatch):
    monkeypatch.setattr(x_ingest.ingest, "extract_audio",
                        lambda video, tmp: "/fake/audio.wav")
    monkeypatch.setattr(
        x_ingest.ingest, "transcribe_audio",
        lambda path: ingest.TranscriptResult(
            "hello from the audio", -0.5,
            segments=[{"start": 0.0, "end": 2.0, "text": "hello from the audio"}],
        ),
    )
    monkeypatch.setattr(x_ingest.ingest, "ocr_image",
                        lambda url: f"OCR:{url[-20:]}")


@pytest.fixture
def temp_cache(monkeypatch, tmp_path):
    db_path = tmp_path / "transcripts.db"
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(db_path))
    return db_path


# ---------------------------------------------------------------------------
# Extraction helpers against real payloads
# ---------------------------------------------------------------------------

def test_tweet_text_prefers_note_tweet_result():
    assert x_ingest.tweet_text(NOTE_TWEET).startswith("\U0001F389 Introducing")
    # The same tweet's truncated legacy body is ignored.
    assert x_ingest.tweet_text(NOTE_TWEET) != NOTE_TWEET["legacy"]["full_text"]


def test_tweet_text_falls_back_to_full_text():
    text = x_ingest.tweet_text(GROK_TWEET)
    assert text == GROK_TWEET["legacy"]["full_text"]
    assert "VoiceStudio" not in text  # still t.co at this stage


def test_expand_links_replaces_tco_in_cjk_text_without_corruption():
    raw = x_ingest.tweet_text(GROK_TWEET)
    expanded = x_ingest.expand_links(raw, x_ingest.entities_urls(GROK_TWEET))
    assert "https://github.com/testorg/VoiceStudio" in expanded
    assert "t.co" not in expanded
    # The Chinese prose around the link must survive byte for byte.
    assert raw.replace("https://t.co/r8xxKiCGun", "").strip().startswith(
        expanded.split("链接：")[0].strip()
    )


def test_expand_links_also_expands_media_tco_link():
    urls = x_ingest.entities_urls(GROK_TWEET)
    kinds = {u.get("expanded_url", "") for u in urls}
    assert any("/photo/" in k for k in kinds)


def test_parse_created_at_handles_x_date_format():
    real = GROK_TWEET["legacy"]["created_at"]
    assert x_ingest.parse_created_at(real) == "2026-08-19"
    assert x_ingest.parse_created_at("") is None


def test_best_video_url_picks_highest_bitrate_mp4_and_skips_hls():
    media = next(m for m in x_ingest.media_items(NOTE_TWEET)
                 if m["type"] == "video")
    url = x_ingest.best_video_url(media)
    assert url.endswith(".mp4?tag=14")
    assert "1080x720" in url  # 2176000 bitrate variant of the real ladder


def test_photo_large_url_keeps_format_and_requests_large():
    media = x_ingest.media_items(GROK_TWEET)[0]
    url = x_ingest.photo_large_url(media)
    assert url == (
        "https://pbs.twimg.com/media/SyntheticMediaId.png?format=png&name=large"
    )


def test_quoted_line_is_one_level_deep_with_handle():
    line = x_ingest.quoted_line(NOTE_TWEET)
    assert line.startswith("@testuser_four: ")
    assert "\n" not in line.split(": ", 1)[0]


def test_grok_translation_only_when_available():
    assert x_ingest.grok_translation(GROK_TWEET).startswith(
        "Bro, this voice cloning thing"
    )
    assert x_ingest.grok_translation(NOTE_TWEET) == ""


def test_tweet_stats_and_views_from_real_payload():
    stats = x_ingest.tweet_stats(GROK_TWEET["legacy"])
    assert stats == {"favorite": 3200, "retweet": 683, "reply": 103,
                     "quote": 6, "bookmark": 3842}
    assert x_ingest.view_count_int(GROK_TWEET) == 155484
    assert x_ingest.view_count_int({"views": {"count": None}}) is None


def test_collect_image_urls_photos_and_poster_frames():
    photos = x_ingest.collect_image_urls(PHOTOS_TWEET)
    assert len(photos) == 4
    assert all("name=large" in u for u in photos)
    poster = x_ingest.collect_image_urls(NOTE_TWEET)
    assert len(poster) == 1
    assert "amplify_video_thumb" in poster[0]  # video cover for vision pass


def test_unwrap_retweet_uses_inner_tweet():
    # Wrapper structure per the bundle-verified report; inner payload is a
    # real recorded tweet.
    wrapper = {"rest_id": "999", "legacy": {
        "retweeted_status_result": {"result": dict(NOTE_TWEET)}}}
    inner, is_rt = x_ingest.unwrap_retweet(wrapper)
    assert is_rt is True
    assert inner["rest_id"] == NOTE_TWEET["rest_id"]
    plain, is_rt_plain = x_ingest.unwrap_retweet(GROK_TWEET)
    assert is_rt_plain is False and plain is GROK_TWEET


# ---------------------------------------------------------------------------
# Pipeline into the cache
# ---------------------------------------------------------------------------

def test_process_tweet_writes_full_cache_row(temp_cache):
    record = x_ingest.process_tweet(GROK_TWEET)

    assert record["status"] == "new"
    url = "https://x.com/testuser_two/status/1800000000000000001"
    post = cache.cache_get(url)
    assert post["source"] == "x"
    assert post["creator"] == "testuser_two"
    assert post["posted_at"] == "2026-08-19"
    assert post["view_count"] == 155484
    assert post["like_count"] == 3200
    assert post["translation"].startswith("Bro, this voice cloning thing")
    assert post["stats"]["bookmark"] == 3842
    assert post["image_urls"] == [
        "https://pbs.twimg.com/media/SyntheticMediaId.png?format=png&name=large"
    ]
    content = post["content"]
    assert "[Tweet]" in content
    assert "https://github.com/testorg/VoiceStudio" in content
    assert "[Translation]" in content
    assert "[Stats] likes 3200, reposts 683" in content
    assert "[Images]" in content and "OCR:" in content


def test_process_tweet_transcribes_video_with_shared_whisper(temp_cache):
    x_ingest.process_tweet(NOTE_TWEET)
    url = ("https://x.com/testuser_one/status/1800000000000000002")
    post = cache.cache_get(url)
    assert post["transcript"] == "hello from the audio"
    assert "[Transcript]" in post["content"]
    assert post["needs_vision"] is False
    # t10: whisper segment timings are stored, not discarded.
    assert post["segments"] == [
        {"start": 0.0, "end": 2.0, "text": "hello from the audio"}
    ]


def test_process_tweet_skips_cached_row_unless_forced(temp_cache):
    first = x_ingest.process_tweet(GROK_TWEET)
    second = x_ingest.process_tweet(GROK_TWEET)
    forced = x_ingest.process_tweet(GROK_TWEET, force=True)
    assert (first["status"], second["status"], forced["status"]) == (
        "new", "skipped", "new")


def test_resolve_folder_falls_back_when_collections_unauthorized(monkeypatch):
    def raise_not_authorized():
        raise RuntimeError(
            "X: Authorization: User is not authorized to use bookmark "
            "collections."
        )

    monkeypatch.setattr(x_ingest.x_api, "list_bookmark_folders",
                        raise_not_authorized)
    folder_id, note = x_ingest.resolve_folder("ai stuff")
    assert folder_id is None
    assert "not available for this account" in note
    assert "all bookmarks" in note


def test_resolve_folder_empty_ref_means_all_bookmarks():
    assert x_ingest.resolve_folder("") == (None, "")
    assert x_ingest.resolve_folder("   ") == (None, "")


def test_ingest_bookmarks_summary_over_fixture_tweets(temp_cache, monkeypatch):
    monkeypatch.setattr(x_ingest.x_api, "bookmarks",
                        lambda folder_id=None: iter(fixture_tweets()))

    summary = x_ingest.ingest_bookmarks()

    assert summary["folder"] == "all"
    assert (summary["total"], summary["new"], summary["skipped"],
            summary["failed"]) == (3, 3, 0, 0)
    assert summary["seconds"] >= 0

    rerun = x_ingest.ingest_bookmarks()
    assert (rerun["total"], rerun["new"], rerun["skipped"]) == (3, 0, 3)


def test_ingest_bookmarks_respects_limit(temp_cache, monkeypatch):
    monkeypatch.setattr(x_ingest.x_api, "bookmarks",
                        lambda folder_id=None: iter(fixture_tweets()))
    summary = x_ingest.ingest_bookmarks(limit=1)
    assert summary["total"] == 1


def test_process_tweet_flags_vision_when_transcription_fails(temp_cache):
    def explode(media, tmpdir):
        raise RuntimeError("whisper unavailable")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(x_ingest, "transcribe_video", explode)
    try:
        record = x_ingest.process_tweet(NOTE_TWEET)
    finally:
        monkeypatch.undo()
    assert record["status"] == "new"
    url = "https://x.com/testuser_one/status/1800000000000000002"
    assert cache.cache_get(url)["needs_vision"] is True
