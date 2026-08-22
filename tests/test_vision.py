"""Tests for the vision pass. All CLI calls are mocked; no network."""

import sqlite3

import pytest

import cache
import ingest
import vision


@pytest.fixture
def tmp_cache(tmp_path, monkeypatch):
    db = tmp_path / "transcripts.db"
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(db))
    cache.get_connection().close()  # create schema
    return db


def _insert_post(db, url, *, source="instagram", transcript="", slides="", content="x"):
    import time as _time

    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT INTO transcripts (
                url, id, source, caption, transcript, slides, content,
                creator, posted_at, view_count, tags, fetched_at, ttl_days
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                url, "", source, "", transcript, slides, content,
                "", None, None, "[]", int(_time.time()), 30,
            ),
        )


# ---------------------------------------------------------------------------
# describe_images
# ---------------------------------------------------------------------------

def test_describe_images_batches(monkeypatch):
    calls = []

    def fake_run_cli(prompt, timeout):
        calls.append(prompt)
        return f"result {len(calls)}"

    monkeypatch.setattr(vision, "_run_cli", fake_run_cli)
    monkeypatch.setattr(vision.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(vision, "BATCH_SIZE", 2)

    out = vision.describe_images(
        [f"/tmp/p{i}.jpg" for i in range(5)], use_cache=False
    )

    assert len(calls) == 3
    assert "Image 2: /tmp/p1.jpg" in calls[0]
    assert "Image 2: /tmp/p3.jpg" in calls[1]
    assert "Image 1: /tmp/p4.jpg" in calls[2]
    assert out == "result 1\n\nresult 2\n\nresult 3"


def test_describe_images_missing_cli(monkeypatch):
    monkeypatch.setattr(vision.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="not found on PATH"):
        vision.describe_images(["/tmp/a.jpg"])


def test_describe_images_not_logged_in(monkeypatch):
    attempts = []

    def boom(prompt, timeout):
        attempts.append(1)
        raise RuntimeError("claude CLI is not logged in. Run `claude` once.")

    monkeypatch.setattr(vision, "_run_cli", boom)
    monkeypatch.setattr(vision.shutil, "which", lambda name: "/usr/bin/claude")

    with pytest.raises(RuntimeError, match="not logged in"):
        vision.describe_images(["/tmp/a.jpg"])
    assert len(attempts) == 1  # no retry on auth errors


def test_describe_images_retries_once(monkeypatch):
    attempts = []

    def flaky(prompt, timeout):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("claude CLI failed: overloaded")
        return "recovered text"

    monkeypatch.setattr(vision, "_run_cli", flaky)
    monkeypatch.setattr(vision.shutil, "which", lambda name: "/usr/bin/claude")

    assert vision.describe_images(["/tmp/a.jpg"], use_cache=False) == "recovered text"
    assert len(attempts) == 2


def test_describe_images_gives_up_after_retry(monkeypatch):
    def dead(prompt, timeout):
        raise RuntimeError("claude CLI failed: overloaded")

    monkeypatch.setattr(vision, "_run_cli", dead)
    monkeypatch.setattr(vision.shutil, "which", lambda name: "/usr/bin/claude")

    with pytest.raises(RuntimeError, match="overloaded"):
        vision.describe_images(["/tmp/a.jpg"])


# ---------------------------------------------------------------------------
# URL-hash caching
# ---------------------------------------------------------------------------

def test_cached_by_url_hash(tmp_cache, monkeypatch):
    downloads, calls = [], []

    def fake_download(urls, dest_dir):
        downloads.append(list(urls))
        return [f"{dest_dir}/img_00.jpg"]

    def fake_run_cli(prompt, timeout):
        calls.append(prompt)
        return "vision text"

    monkeypatch.setattr(vision.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(vision, "download_images", fake_download)
    monkeypatch.setattr(vision, "_run_cli", fake_run_cli)

    urls = ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"]
    first = vision.describe_images(urls)
    second = vision.describe_images(list(urls))

    assert first == second == "vision text"
    assert len(calls) == 1  # second run hit the hash cache

    third = vision.describe_images(["https://cdn.example/c.jpg"])
    assert len(calls) == 2
    assert third == "vision text"


def test_query_params_do_not_change_cache_key():
    # Instagram CDN URLs rotate signed query params between fetches;
    # the path is the stable identity.
    a = "https://scontent.cdn/v/t51.82787-15/12345_n.jpg?oh=AAA&_nc_gid=x"
    b = "https://scontent.cdn/v/t51.82787-15/12345_n.jpg?oh=BBB&_nc_gid=y"
    assert vision.sources_hash([a]) == vision.sources_hash([b])
    assert vision._stable_identity(a) == "scontent.cdn/v/t51.82787-15/12345_n.jpg"


def test_rotating_signed_urls_hit_cache(tmp_cache, monkeypatch):
    """Two fetches of the same media with rotated query params: one CLI call."""
    downloads, calls = [], []

    def fake_download(urls, dest_dir):
        downloads.append(list(urls))
        return [f"{dest_dir}/img_00.jpg"]

    def fake_run_cli(prompt, timeout):
        calls.append(prompt)
        return "ON SCREEN TEXT: hello"

    monkeypatch.setattr(vision.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(vision, "download_images", fake_download)
    monkeypatch.setattr(vision, "_run_cli", fake_run_cli)

    fetch1 = ["https://cdn.example/v/m/999_n.jpg?oh=one&oe=111"]
    fetch2 = ["https://cdn.example/v/m/999_n.jpg?oh=two&oe=222"]
    # different temp dirs each run, so only the stable identity can match
    assert vision.describe_images(fetch1) == vision.describe_images(fetch2)
    assert len(calls) == 1
    # second run short-circuits on the key: no download, no CLI call
    assert len(downloads) == 1


def test_sources_hash_order_sensitive():
    a = vision.sources_hash(["u1", "u2"])
    b = vision.sources_hash(["u2", "u1"])
    assert a != b
    assert a == vision.sources_hash(["u1", "u2"])


# ---------------------------------------------------------------------------
# Flagging heuristics
# ---------------------------------------------------------------------------

def test_looks_like_garbage():
    assert vision.looks_like_garbage("")
    assert vision.looks_like_garbage("\x0c\x0c~@#")
    assert not vision.looks_like_garbage("How to ship fast: 1. plan 2. build")


def test_needs_vision_flags():
    music_reel = {"transcript": "", "slides": ""}
    garbage_ocr = {"transcript": "some speech", "slides": "\x0c~@#%\x0c"}
    healthy_carousel = {"transcript": "", "slides": "Step 1: do the thing"}
    healthy_reel = {"transcript": "hello world", "slides": ""}
    ingest_flagged = {
        "transcript": "[music: Summer - artist]", "slides": "",
        "needs_vision": 1,
    }

    assert vision.needs_vision(music_reel)
    assert vision.needs_vision(garbage_ocr)
    assert not vision.needs_vision(healthy_carousel)
    assert not vision.needs_vision(healthy_reel)
    assert vision.needs_vision(ingest_flagged)  # ingest flag trusted


# ---------------------------------------------------------------------------
# Stored image_urls (no headless browser in the happy path)
# ---------------------------------------------------------------------------

def test_get_image_urls_parses_stored_json_without_browser(
    tmp_cache, monkeypatch
):
    _insert_post(tmp_cache, "https://www.instagram.com/p/bbb/",
                 content="x")
    with sqlite3.connect(tmp_cache) as conn:
        conn.execute(
            "UPDATE transcripts SET image_urls = ? WHERE url = ?",
            ('["https://cdn/slide1.jpg", "https://cdn/slide2.jpg"]',
             "https://www.instagram.com/p/bbb/"),
        )

    import instagram

    def no_browser(url):
        raise AssertionError("headless browser must not be used")

    monkeypatch.setattr(instagram, "get_carousel_image_urls", no_browser)
    post = cache.cache_get("https://www.instagram.com/p/bbb/")
    assert vision.get_image_urls(post) == [
        "https://cdn/slide1.jpg",
        "https://cdn/slide2.jpg",
    ]


def test_get_image_urls_warns_when_falling_back(tmp_cache, monkeypatch, capsys):
    _insert_post(tmp_cache, "https://www.instagram.com/p/old/", content="x")

    import instagram

    monkeypatch.setattr(
        instagram, "get_carousel_image_urls",
        lambda url: ["https://cdn/scraped.jpg"],
    )
    post = cache.cache_get("https://www.instagram.com/p/old/")
    urls = vision.get_image_urls(post)

    assert urls == ["https://cdn/scraped.jpg"]
    err = capsys.readouterr().err
    assert "WARNING" in err and "image_urls" in err


def test_collect_image_urls_from_media_dict():
    carousel = {
        "media_type": 8,
        "carousel_media": [
            {"image_versions2": {"candidates": [
                {"url": "https://cdn/s1_small.jpg", "width": 320, "height": 320},
                {"url": "https://cdn/s1_big.jpg", "width": 1440, "height": 1800},
            ]}},
            {"image_versions2": {"candidates": [
                {"url": "https://cdn/s2_big.jpg", "width": 1440, "height": 1800},
            ]}},
        ],
    }
    video = {
        "media_type": 2,
        "image_versions2": {"candidates": [
            {"url": "https://cdn/cover.jpg", "width": 720, "height": 1280},
        ]},
        "additional_candidates": {},
    }
    video_no_cover = {
        "media_type": 2,
        "image_versions2": {"candidates": [],
                            "additional_candidates": {"first_frame": {
                                "url": "https://cdn/frame.jpg",
                                "width": 640, "height": 1138,
                            }}},
    }
    single = {"media_type": 1, "image_versions2": {"candidates": [
        {"url": "https://cdn/photo.jpg", "width": 1080, "height": 1350},
    ]}}

    assert ingest.collect_image_urls(carousel) == [
        "https://cdn/s1_big.jpg", "https://cdn/s2_big.jpg",
    ]
    assert ingest.collect_image_urls(video) == ["https://cdn/cover.jpg"]
    assert ingest.collect_image_urls(video_no_cover) == ["https://cdn/frame.jpg"]
    assert ingest.collect_image_urls(single) == ["https://cdn/photo.jpg"]


def test_ingest_stores_image_urls_roundtrip(tmp_cache):
    media = {
        "code": "abc123", "media_type": 8, "taken_at": None,
        "caption": {}, "user": {},
        "carousel_media": [
            {
                "image_versions2": {"candidates": [
                    {"url": f"https://cdn/s{i}.jpg", "width": 100},
                ]},
            }
            for i in range(3)
        ],
        "saved_collection_ids": [],
    }
    ingest.process_media(media)

    post = cache.cache_get("https://www.instagram.com/p/abc123/")
    assert post["image_urls"] == [
        "https://cdn/s0.jpg",
        "https://cdn/s1.jpg",
        "https://cdn/s2.jpg",
    ]


# ---------------------------------------------------------------------------
# Pipeline ordering and graceful degradation
# ---------------------------------------------------------------------------

def test_flagged_processed_first_and_content_updated(tmp_cache, monkeypatch):
    _insert_post(tmp_cache, "https://www.instagram.com/reel/aaa/",
                 transcript="talks about stuff")            # healthy reel
    _insert_post(tmp_cache, "https://www.instagram.com/p/bbb/",
                 slides="\x0c~@#%\x0c")                     # flagged: bad OCR
    _insert_post(tmp_cache, "https://www.instagram.com/reel/ccc/")  # flagged: nothing read

    seen_order = []
    monkeypatch.setattr(
        vision, "get_image_urls",
        lambda post: seen_order.append(post["url"]) or ["https://cdn/x.jpg"],
    )
    monkeypatch.setattr(
        vision, "describe_images", lambda urls, prompt=None: "ON SCREEN TEXT: hello"
    )

    result = vision.vision_pass()

    assert result["processed"] == 2
    assert result["flagged_total"] == 2
    assert seen_order == [
        "https://www.instagram.com/p/bbb/",   # flagged, inserted first
        "https://www.instagram.com/reel/ccc/",
    ]

    posts = {p["url"]: p for p in cache.cache_get_all()}
    assert "[Vision]" in posts["https://www.instagram.com/p/bbb/"]["content"]
    assert "[Vision]" not in posts["https://www.instagram.com/reel/aaa/"]["content"]

    # rerun skips already-processed posts
    result2 = vision.vision_pass()
    assert result2["processed"] == 0
    assert result2["skipped"] == 0


def test_unflagged_included_when_requested(tmp_cache, monkeypatch):
    _insert_post(tmp_cache, "https://www.instagram.com/reel/aaa/",
                 transcript="talks about stuff")
    _insert_post(tmp_cache, "https://www.instagram.com/p/bbb/")

    order = []
    monkeypatch.setattr(
        vision, "get_image_urls",
        lambda post: order.append(post["url"]) or ["https://cdn/x.jpg"],
    )
    monkeypatch.setattr(
        vision, "describe_images", lambda urls, prompt=None: "text"
    )

    result = vision.vision_pass(only_flagged=False)
    assert result["processed"] == 2
    assert order[0] == "https://www.instagram.com/p/bbb/"  # flagged first


def test_limit_respected(tmp_cache, monkeypatch):
    for i in range(5):
        _insert_post(tmp_cache, f"https://www.instagram.com/p/m{i}/")

    monkeypatch.setattr(
        vision, "get_image_urls", lambda post: ["https://cdn/x.jpg"]
    )
    monkeypatch.setattr(
        vision, "describe_images", lambda urls, prompt=None: "text"
    )
    result = vision.vision_pass(limit=3)
    assert result["processed"] == 3
    assert result["flagged_remaining"] == 2


def test_graceful_degradation_when_cli_missing(tmp_cache, monkeypatch):
    _insert_post(tmp_cache, "https://www.instagram.com/p/bbb/")

    monkeypatch.setattr(
        vision, "get_image_urls", lambda post: ["https://cdn/x.jpg"]
    )
    monkeypatch.setattr(vision.shutil, "which", lambda name: None)

    result = vision.vision_pass()  # must not raise
    assert result["processed"] == 0
    assert result["failed"] == 1
    assert "not found on PATH" in result["errors"][0]


def test_download_failure_does_not_crash_pass(tmp_cache, monkeypatch):
    _insert_post(tmp_cache, "https://www.instagram.com/p/bbb/")
    _insert_post(tmp_cache, "https://www.instagram.com/p/ccc/")

    def urls_or_blowup(post):
        if "bbb" in post["url"]:
            raise RuntimeError("scrape session expired")
        return ["https://cdn/x.jpg"]

    monkeypatch.setattr(vision, "get_image_urls", urls_or_blowup)
    monkeypatch.setattr(
        vision, "describe_images", lambda urls, prompt=None: "text"
    )
    result = vision.vision_pass()
    assert result["failed"] == 1
    assert result["processed"] == 1


def test_vision_text_is_fts_searchable(tmp_cache, monkeypatch):
    _insert_post(tmp_cache, "https://www.instagram.com/p/bbb/",
                 content="[Caption]\nsomething else")

    monkeypatch.setattr(
        vision, "get_image_urls", lambda post: ["https://cdn/x.jpg"]
    )
    monkeypatch.setattr(
        vision, "describe_images",
        lambda urls, prompt=None: "ON SCREEN TEXT: polymarket odds sheet",
    )
    vision.vision_pass()

    import search
    hits = search.search_cache("polymarket")
    assert any(h["url"] == "https://www.instagram.com/p/bbb/" for h in hits)
