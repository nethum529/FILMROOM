"""Carousel/image slide pipeline tests plus schema migration checks."""

import json
import os
import sqlite3

import pytest

import cache
import ingest
import ig_api

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture(autouse=True)
def temp_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return json.load(handle)


def make_carousel_feed_item():
    # Feed responses omit accessibility_caption on children.
    return {
        "pk": 1002,
        "id": "1002_1",
        "code": "BBB222BBB",
        "media_type": 8,
        "product_type": "carousel_container",
        "taken_at": 1786744033,
        "caption": {"text": "carousel caption"},
        "user": {"username": "creator"},
        "saved_collection_ids": ["17900000000000001"],
    }


def test_collect_slides_fetches_media_info_for_alt_text(monkeypatch):
    full = load_fixture("media_info_carousel.json")["items"][0]
    monkeypatch.setattr(ig_api, "media_info", lambda pk: full)
    monkeypatch.setattr(
        ingest, "ocr_image",
        lambda url: f"ocr of {url.rsplit('/', 1)[-1]}",
    )

    slides = ingest.collect_slides(make_carousel_feed_item())

    assert [s["alt"] for s in slides] == [
        "Photo of a screen with code on it",
        "Blueprint drawing on paper",
    ]
    assert slides[0]["ocr"] == "ocr of slide1_big.jpg"  # largest candidate


def test_process_media_stores_slides_text(monkeypatch):
    full = load_fixture("media_info_carousel.json")["items"][0]
    monkeypatch.setattr(ig_api, "media_info", lambda pk: full)
    monkeypatch.setattr(ingest, "ocr_image", lambda url: "slide text")

    record = ingest.process_media(make_carousel_feed_item())

    assert record["status"] == "new"
    post = cache.cache_get(record["url"])
    assert "[Slide 1]" in post["slides"]
    assert "Photo of a screen with code on it" in post["slides"]
    assert "[Slide 2]" in post["slides"]
    assert post["needs_vision"] is False
    assert "[Slides]" in post["content"]
    assert post["transcript"] == ""


def test_process_media_single_image_same_as_one_slide(monkeypatch):
    media = {
        "pk": 1003,
        "code": "CCC333CCC",
        "media_type": 1,
        "taken_at": 1786744033,
        "caption": {"text": "pic"},
        "user": {"username": "u"},
        "image_versions2": {
            "candidates": [{"url": "https://cdn/x.jpg", "width": 10, "height": 10}]
        },
        "accessibility_caption": "single alt text",
    }
    monkeypatch.setattr(ingest, "ocr_image", lambda url: "pic words")

    record = ingest.process_media(media)

    post = cache.cache_get(record["url"])
    assert post["slides"] == "[Slide 1]\nsingle alt text\npic words"


# ---------------------------------------------------------------------------
# Schema migration
# ---------------------------------------------------------------------------

def _create_old_schema(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE transcripts (
            url TEXT PRIMARY KEY,
            id TEXT,
            source TEXT,
            caption TEXT,
            transcript TEXT,
            slides TEXT,
            content TEXT NOT NULL,
            creator TEXT,
            posted_at TEXT,
            view_count INTEGER,
            tags TEXT,
            fetched_at INTEGER NOT NULL,
            ttl_days INTEGER DEFAULT 30
        )
        """
    )
    conn.commit()
    conn.close()


def test_migration_adds_new_columns_to_old_database(tmp_path, monkeypatch):
    db_path = str(tmp_path / "transcripts.db")
    _create_old_schema(db_path)
    monkeypatch.setenv("REEL_WATCHER_CACHE", db_path)

    cache.get_connection()

    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(transcripts)")}

    for name in (
        "needs_vision", "like_count", "play_count",
        "saved_collection_ids", "media_type", "code",
    ):
        assert name in columns, name


def test_migrated_database_round_trips_new_fields(tmp_path, monkeypatch):
    db_path = str(tmp_path / "transcripts.db")
    _create_old_schema(db_path)
    monkeypatch.setenv("REEL_WATCHER_CACHE", db_path)

    cache.cache_set(
        "https://www.instagram.com/reel/ABC/",
        content="c",
        needs_vision=1,
        like_count=5,
        play_count=50,
        saved_collection_ids=["17900000000000001"],
        media_type=2,
        code="ABC",
    )

    post = cache.cache_get("https://www.instagram.com/reel/ABC/")

    assert post["needs_vision"] is True
    assert post["like_count"] == 5
    assert post["play_count"] == 50
    assert post["saved_collection_ids"] == ["17900000000000001"]
    assert post["media_type"] == 2
    assert post["code"] == "ABC"
