"""Folder-level ingestion tests: name resolution, limits. No network."""

import pytest

import ingest


@pytest.fixture(autouse=True)
def temp_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))


def make_post(index):
    return {
        "pk": index,
        "code": f"CODE{index}",
        "media_type": 1,
        "taken_at": 1786744033,
        "caption": {"text": "c"},
        "user": {"username": "u"},
        "image_versions2": {
            "candidates": [{"url": "", "width": 1, "height": 1}]
        },
    }


@pytest.fixture
def fake_folder(monkeypatch):
    posts = [make_post(i) for i in range(5)]
    monkeypatch.setattr(
        ingest, "resolve_collection",
        lambda ref: {"id": "42", "name": "test", "count": 5},
    )
    monkeypatch.setattr(
        ingest.ig_api, "collection_posts", lambda cid: iter(posts)
    )
    # No OCR available in tests; slides stay empty but records are stored.
    monkeypatch.setattr(ingest, "ocr_image", lambda url: "")
    return posts


def test_ingests_whole_folder_by_default(fake_folder):
    summary = ingest.ingest_collection("42")

    assert summary["total"] == 5
    assert summary["new"] == 5
    assert summary["failed"] == 0


def test_limit_caps_processed_posts(fake_folder):
    summary = ingest.ingest_collection("42", limit=2)

    assert summary["total"] == 2
    assert summary["new"] == 2


def test_limit_zero_or_negative_means_no_limit(fake_folder):
    summary = ingest.ingest_collection("42", limit=0)

    assert summary["total"] == 5
