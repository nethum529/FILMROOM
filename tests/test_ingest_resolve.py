"""Folder name resolution cache tests. No network."""

import json
import time

import pytest

import ingest


@pytest.fixture(autouse=True)
def temp_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    return tmp_path


@pytest.fixture
def folders(monkeypatch):
    data = [
        {"id": "17900000000000001", "name": "Test Folder Two", "count": 47},
        {"id": "222", "name": "recipes", "count": 12},
    ]
    calls = []

    def fake_list():
        calls.append(True)
        return list(data)

    monkeypatch.setattr(ingest.ig_api, "list_collections", fake_list)
    return {"calls": calls, "data": data}


def test_numeric_id_never_lists_folders(folders):
    result = ingest.resolve_collection("17900000000000001")

    assert result["id"] == "17900000000000001"
    assert folders["calls"] == []


def test_collection_url_never_lists_folders(folders):
    url = "https://www.instagram.com/saved/collection/999888/ai"

    assert ingest.resolve_collection(url) == {
        "id": "999888", "name": "", "count": 0,
    }
    assert folders["calls"] == []


def test_first_name_lookup_fetches_then_caches(folders, temp_cache):
    first = ingest.resolve_collection("Test Folder Two")
    second = ingest.resolve_collection("beat vibecoding")

    assert first == second == folders["data"][0]
    assert len(folders["calls"]) == 1

    cache_file = ingest._collections_cache_path()
    payload = json.loads(open(cache_file).read())
    assert payload["collections"][0]["name"] == "Test Folder Two"


def test_cached_lookup_used_within_ttl(folders, temp_cache):
    ingest.resolve_collection("recipes")
    # Age the cache but keep it inside the TTL.
    path = ingest._collections_cache_path()
    payload = json.loads(open(path).read())
    payload["fetched_at"] = time.time() - ingest.COLLECTION_CACHE_TTL_SECONDS - 1
    json.dump(payload, open(path, "w"))

    ingest.resolve_collection("recipes")

    assert len(folders["calls"]) == 2


def test_unknown_name_refreshes_once_then_raises(folders, temp_cache):
    ingest.resolve_collection("recipes")  # populate cache: call 1

    with pytest.raises(RuntimeError, match="No saved folder matching 'nope'"):
        ingest.resolve_collection("nope")

    assert len(folders["calls"]) == 2  # exactly one refresh
    # The refresh repopulated the disk cache.
    assert json.loads(open(ingest._collections_cache_path()).read())["collections"]


def test_no_cache_unknown_name_fetches_exactly_once(folders, temp_cache):
    with pytest.raises(RuntimeError):
        ingest.resolve_collection("nope")

    assert len(folders["calls"]) == 1


def test_new_folder_resolves_via_refresh_despite_fresh_cache(
    folders, temp_cache
):
    ingest.resolve_collection("recipes")
    assert len(folders["calls"]) == 1

    folders["data"].append({"id": "777", "name": "fresh folder", "count": 1})

    match = ingest.resolve_collection("Fresh Folder")
    assert match == {"id": "777", "name": "fresh folder", "count": 1}
    assert len(folders["calls"]) == 2


def test_corrupt_cache_file_is_ignored(folders, temp_cache):
    ingest.resolve_collection("recipes")
    open(ingest._collections_cache_path(), "w").write("{broken")

    match = ingest.resolve_collection("recipes")

    assert match["id"] == "222"
