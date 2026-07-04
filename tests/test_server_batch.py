import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cache
import server


@pytest.fixture
def temp_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))


def test_batch_paginates_before_fetching_transcripts(monkeypatch, temp_cache):
    urls = [f"https://example.com/video-{index}" for index in range(7)]
    fetched = []

    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)

    def fake_get_post(url, lang, mode):
        fetched.append(url)
        return {
            "url": url,
            "content": f"content for {url}",
            "caption": "",
            "transcript": "",
            "slides": "",
            "creator": "",
            "posted_at": None,
            "view_count": None,
            "tags": [],
            "fetched_at": int(time.time()),
        }, False, True

    monkeypatch.setattr(server, "_get_post_for_mode", fake_get_post)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        page=2,
        page_size=3,
    )

    assert [row["url"] for row in response["results"]] == urls[3:6]
    assert sorted(fetched) == sorted(urls[3:6])
    assert response["page"] == 2
    assert response["page_size"] == 3
    assert response["total"] == 7
    assert response["has_more"] is True
    assert response["fetched_count"] == 3


def test_batch_fetches_page_items_concurrently_with_bounded_workers(
    monkeypatch,
    temp_cache,
):
    urls = [f"https://example.com/video-{index}" for index in range(6)]
    lock = threading.Lock()
    two_started = threading.Event()
    active = 0
    max_seen = 0

    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)

    def fake_get_post(url, lang, mode):
        nonlocal active, max_seen
        with lock:
            active += 1
            max_seen = max(max_seen, active)
            if active == 2:
                two_started.set()

        if not two_started.wait(timeout=1):
            raise AssertionError("batch did not process more than one item at a time")

        time.sleep(0.01)
        with lock:
            active -= 1

        return {
            "url": url,
            "content": f"content for {url}",
            "caption": "",
            "transcript": "",
            "slides": "",
            "creator": "",
            "posted_at": None,
            "view_count": None,
            "tags": [],
            "fetched_at": int(time.time()),
        }, False, True

    monkeypatch.setattr(server, "_get_post_for_mode", fake_get_post)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        page_size=6,
        max_workers=2,
    )

    assert [row["url"] for row in response["results"]] == urls
    assert response["fetched_count"] == 6
    assert max_seen == 2


def test_batch_caps_configured_workers_at_safe_default(monkeypatch, temp_cache):
    urls = [f"https://example.com/video-{index}" for index in range(8)]
    lock = threading.Lock()
    active = 0
    max_seen = 0

    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)

    def fake_get_post(url, lang, mode):
        nonlocal active, max_seen
        with lock:
            active += 1
            max_seen = max(max_seen, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return {
            "url": url,
            "content": f"content for {url}",
            "caption": "",
            "transcript": "",
            "slides": "",
            "creator": "",
            "posted_at": None,
            "view_count": None,
            "tags": [],
            "fetched_at": int(time.time()),
        }, False, True

    monkeypatch.setattr(server, "_get_post_for_mode", fake_get_post)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        page_size=8,
        max_workers=99,
    )

    assert max_seen <= 4


def test_batch_keeps_original_order_when_workers_finish_out_of_order(
    monkeypatch,
    temp_cache,
):
    urls = [f"https://example.com/video-{index}" for index in range(4)]
    delays = {
        urls[0]: 0.04,
        urls[1]: 0.01,
        urls[2]: 0.03,
        urls[3]: 0.0,
    }

    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)

    def fake_get_post(url, lang, mode):
        time.sleep(delays[url])
        return {
            "url": url,
            "content": f"content for {url}",
            "caption": "",
            "transcript": "",
            "slides": "",
            "creator": "",
            "posted_at": None,
            "view_count": None,
            "tags": [],
            "fetched_at": int(time.time()),
        }, False, True

    monkeypatch.setattr(server, "_get_post_for_mode", fake_get_post)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        page_size=4,
        max_workers=4,
    )

    assert [row["url"] for row in response["results"]] == urls
    assert [row["content"] for row in response["results"]] == [
        f"content for {url}" for url in urls
    ]


def test_batch_returns_error_row_for_failed_worker(monkeypatch, temp_cache):
    urls = ["https://example.com/ok", "https://example.com/fail"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)

    def fake_get_post(url, lang, mode):
        if url.endswith("/fail"):
            raise RuntimeError("download failed")
        return {
            "url": url,
            "content": "ok content",
            "caption": "",
            "transcript": "",
            "slides": "",
            "creator": "",
            "posted_at": None,
            "view_count": None,
            "tags": [],
            "fetched_at": int(time.time()),
        }, False, True

    monkeypatch.setattr(server, "_get_post_for_mode", fake_get_post)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        page_size=2,
        max_workers=2,
    )

    assert response["results"] == [
        {"url": urls[0], "content": "ok content"},
        {"url": urls[1], "content": "[error: download failed]"},
    ]


def test_batch_returns_empty_page_without_fetching_when_query_has_no_matches(
    monkeypatch,
    temp_cache,
):
    urls = ["https://example.com/a", "https://example.com/b"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)
    monkeypatch.setattr(server, "_get_caption", lambda url: "pasta recipe")

    def fail_fetch(*args):
        raise AssertionError("full transcript should not be fetched for non-matches")

    monkeypatch.setattr(server, "_get_post_for_mode", fail_fetch)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        query="cold email",
    )

    assert response["results"] == []
    assert response["total"] == 0
    assert response["total_unfiltered"] == 2
    assert response["fetched_count"] == 0


def test_query_filters_cached_content_before_pagination(monkeypatch, temp_cache):
    urls = [
        "https://example.com/cold-1",
        "https://example.com/pasta",
        "https://example.com/cold-2",
    ]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)
    cache.cache_set(urls[0], content="cold email opener", caption="first")
    cache.cache_set(urls[1], content="fresh pasta", caption="second")
    cache.cache_set(urls[2], content="cold outreach reply", caption="third")

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        query="cold",
        page=1,
        page_size=1,
    )

    assert [row["url"] for row in response["results"]] == [urls[0]]
    assert response["total"] == 2
    assert response["has_more"] is True
    assert response["cached_count"] == 1
    assert response["fetched_count"] == 0


def test_field_selection_avoids_transcript_fetch_for_metadata_only(monkeypatch, temp_cache):
    urls = ["https://example.com/video"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)

    def fail_fetch(*args):
        raise AssertionError("metadata-only fields should not fetch transcripts")

    monkeypatch.setattr(server, "_get_post_for_mode", fail_fetch)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        fields=["url", "views", "creator", "posted", "tags"],
    )

    assert response["results"] == [
        {
            "url": urls[0],
            "views": None,
            "creator": "",
            "posted": None,
            "tags": [],
        }
    ]
    assert response["fetched_count"] == 0


def test_caption_mode_skips_audio_processing(monkeypatch, temp_cache):
    urls = ["https://example.com/video"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)
    monkeypatch.setattr(server, "_get_caption", lambda url: "quick caption")

    def fail_video(*args):
        raise AssertionError("caption mode should not process audio")

    monkeypatch.setattr(server, "_get_video_transcript", fail_video)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        mode="caption",
        fields=["url", "content", "caption"],
    )

    assert response["results"] == [
        {
            "url": urls[0],
            "content": "quick caption",
            "caption": "quick caption",
        }
    ]
    assert response["fetched_count"] == 0


def test_transcript_field_overrides_caption_mode_to_fetch_full_post(monkeypatch, temp_cache):
    urls = ["https://example.com/video"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)
    calls = []

    def fake_get_post(url, lang, mode):
        calls.append(mode)
        return {
            "url": url,
            "content": "[Caption]\ncaption\n\n[Transcript]\nspoken words",
            "caption": "caption",
            "transcript": "spoken words",
            "slides": "",
            "creator": "",
            "posted_at": None,
            "view_count": None,
            "tags": [],
            "fetched_at": int(time.time()),
        }, False, True

    monkeypatch.setattr(server, "_get_post_for_mode", fake_get_post)

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        mode="caption",
        fields=["url", "transcript"],
    )

    assert calls == ["full"]
    assert response["results"] == [{"url": urls[0], "transcript": "spoken words"}]
    assert response["fetched_count"] == 1


def test_summary_mode_returns_first_three_sentences(monkeypatch, temp_cache):
    url = "https://example.com/video"
    cache.cache_set(
        url,
        content=(
            "[Caption]\nFirst sentence. Second sentence! Third sentence? "
            "Fourth sentence."
        ),
        caption="First sentence.",
    )
    monkeypatch.setattr(server, "_list_videos_from_page", lambda page_url: [url])

    response = server.get_transcripts_from_page(
        "https://example.com/playlist",
        mode="summary",
    )

    assert response["results"] == [
        {
            "url": url,
            "content": "First sentence. Second sentence! Third sentence?",
        }
    ]
    assert response["cached_count"] == 1


def test_check_cache_reports_collection_counts(monkeypatch, temp_cache):
    urls = ["https://example.com/cached", "https://example.com/missing"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)
    cache.cache_set(urls[0], content="cached content")

    response = server.check_cache("https://example.com/playlist?list=abc")

    assert response == {
        "total": 2,
        "cached": 1,
        "uncached": 1,
        "estimated_fetch_time_seconds": 7,
    }


def test_check_cache_reports_single_url_age(monkeypatch, temp_cache):
    url = "https://example.com/cached"
    cache.cache_set(url, content="cached content")

    response = server.check_cache(url)

    assert response == {"cached": True, "age_days": 0}


def test_get_transcript_can_return_cache_info_without_breaking_default(
    monkeypatch,
    temp_cache,
):
    monkeypatch.setattr(server, "_get_caption", lambda url: "caption")
    monkeypatch.setattr(
        server,
        "_get_video_transcript",
        lambda url, lang, tmp: ("transcript.", False),
    )
    url = "https://example.com/video"

    assert server.get_transcript(url) == "[Caption]\ncaption\n\n[Transcript]\ntranscript."

    response = server.get_transcript(url, include_cache_info=True)

    assert response["content"] == "[Caption]\ncaption\n\n[Transcript]\ntranscript."
    assert response["cached"] is True
    assert response["fetched"] is False
    assert response["cache_age_days"] == 0


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"page": 0}, "page must be >= 1"),
        ({"page_size": 0}, "page_size must be >= 1"),
        ({"max_workers": 0}, "max_workers must be >= 1"),
        ({"mode": "tiny"}, "mode must be one of"),
        ({"fields": ["url", "bad"]}, "unknown fields"),
    ],
)
def test_batch_validates_inputs(monkeypatch, temp_cache, kwargs, message):
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: ["https://example.com"])

    with pytest.raises(ValueError, match=message):
        server.get_transcripts_from_page("https://example.com/playlist", **kwargs)
