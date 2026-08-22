"""Tests for the X GraphQL client. No network; fixtures recorded live."""

import json
import os
import time

import pytest

import x_api

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "x")


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return json.load(handle)


def load_text(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


class FakeResponse:
    def __init__(self, payload, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"status {self.status_code}")


class FakeSession:
    """Maps path fragments to canned JSON payloads by page order."""

    def __init__(self, pages_by_path):
        self.pages_by_path = pages_by_path
        self.calls = []

    def get(self, url, params=None, timeout=None):
        for path, pages in self.pages_by_path.items():
            if path in url:
                index = min(len(self.calls_for(path)), len(pages) - 1)
                self.calls.append((path, params))
                return FakeResponse(pages[index])
        raise AssertionError(f"unexpected URL {url}")

    def calls_for(self, path):
        return [c for c in self.calls if c[0] == path]


class RecordingSession(FakeSession):
    def get(self, url, params=None, timeout=None):
        self.urls = getattr(self, "urls", [])
        self.urls.append(url)
        return super().get(url, params=params, timeout=timeout)


def fake_ops():
    """Real queryIds and feature lists from the recorded bundle snippets."""
    operations = {}
    operations.update(x_api.parse_registry(load_text("x_chunk_registry_snippet.js")))
    operations.update(x_api.parse_registry(load_text("x_main_registry_snippet.js")))
    assert set(operations) == set(x_api.OPERATIONS)
    return {"fetched_at": int(time.time()), "bearer": "AAAAtest", "operations": operations}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(x_api.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        x_api, "get_ops", lambda refresh=False: fake_ops()
    )
    monkeypatch.setattr(x_api, "get_session", lambda: FakeSession({}))


def test_parse_registry_reads_real_bundle_entries():
    ops = x_api.parse_registry(load_text("x_chunk_registry_snippet.js"))
    assert ops["Bookmarks"]["query_id"] == "iblrFnKr6PZUR-dWpfXG6g"
    assert len(ops["Bookmarks"]["features"]) == 38
    assert ops["BookmarkFolderTimeline"]["query_id"] == "U16iHLDthyj_mXaEbCuaaQ"
    assert ops["BookmarkFoldersSlice"]["query_id"] == "i78YDd0Tza-dV4SYs58kRg"


def test_bookmark_chunk_urls_from_real_runtime():
    urls = x_api.bookmark_chunk_urls(load_text("x_runtime_snippet.js"))
    assert any(u.startswith("https://abs.twimg.com/responsive-web/client-web/bundle.Bookmarks.") for u in urls)
    assert all("Bookmark" in u for u in urls)


def test_extract_bearer():
    token = "A" * 13 + "%3D%3D" + "B" * 40 + "TnA"
    assert x_api.extract_bearer(f'"authorization","Bearer {token}"') == token


def test_bookmarks_paginates_with_real_cursors(monkeypatch):
    sleeps = []
    monkeypatch.setattr(x_api.time, "sleep", lambda s: sleeps.append(s))
    session = FakeSession(
        {
            "/Bookmarks": [
                load_fixture("x_bookmarks_page1.json"),
                load_fixture("x_bookmarks_page2.json"),
            ]
        }
    )

    tweets = list(x_api.bookmarks(session=session))

    ids = [t["rest_id"] for t in tweets]
    # Page 1 keeps a photo+grok tweet, a note_tweet quote with video, and a
    # 4-photo tweet; page 2 adds the text-only tweet and one more.
    assert ids[:3] == ["2089991507466162498", "2090125716767773120", "2090524780156043602"]
    assert "2085860820454719582" in ids
    # Second page request carries the real bottom cursor of page 1.
    assert session.calls[1][1]["variables"] and json.loads(
        session.calls[1][1]["variables"]
    )["cursor"] == "HBauwtrRt8qBgTQAAA=="
    # One sleep between pages, none after the final page.
    assert len(sleeps) == 1


def test_bookmarks_folder_timeline_sends_collection_id():
    session = FakeSession({"/BookmarkFolderTimeline": [{"data": {}}]})
    with pytest.raises(RuntimeError, match="no timeline"):
        list(x_api.bookmarks(folder_id="17", session=session))
    variables = json.loads(session.calls[0][1]["variables"])
    assert variables["bookmark_collection_id"] == "17"
    assert variables["includePromotedContent"] is False


def test_tweet_by_id_returns_full_result():
    session = FakeSession({"/TweetResultByRestId": [load_fixture("x_tweet_by_id.json")]})
    tweet = x_api.tweet_by_id("2089991507466162498", session)
    assert tweet["rest_id"] == "2089991507466162498"
    assert tweet["legacy"]["full_text"]


def test_list_bookmark_folders_surfaces_authorization_error():
    session = FakeSession({"/BookmarkFoldersSlice": [load_fixture("x_folders_unauthorized.json")]})
    with pytest.raises(RuntimeError, match="not authorized"):
        x_api.list_bookmark_folders(session)


def test_graphql_retries_once_after_validation_failure(monkeypatch):
    bad = {"errors": [{"message": "GRAPHQL_VALIDATION_FAILED: flags changed"}]}
    good = load_fixture("x_bookmarks_page1.json")
    session = RecordingSession({"/Bookmarks": [bad, good]})

    stale_ops = fake_ops()
    stale_ops["operations"]["Bookmarks"]["query_id"] = "STALEQUERYID00"
    good_ops = fake_ops()
    ops_state = {"call": 0}

    def fake_get_ops(refresh=False):
        ops_state["call"] += 1
        return stale_ops if ops_state["call"] == 1 else good_ops

    monkeypatch.setattr(x_api, "get_ops", fake_get_ops)
    invalidations = []
    monkeypatch.setattr(x_api, "invalidate_ops", lambda: invalidations.append(1))

    timeline = x_api._graphql_page("Bookmarks", {}, session)

    assert timeline is not None
    assert invalidations == [1]
    assert len(session.calls) == 2
    assert "STALEQUERYID00" in session.urls[0]
    assert "STALEQUERYID00" not in session.urls[1]


def test_graphql_sleeps_when_rate_limit_low(monkeypatch):
    slept = []
    monkeypatch.setattr(x_api.time, "sleep", lambda s: slept.append(s))
    page = load_fixture("x_bookmarks_page1.json")
    response_headers = {"x-rate-limit-remaining": "3"}

    class RateLimitedSession(FakeSession):
        def get(self, url, params=None, timeout=None):
            response = super().get(url, params=params, timeout=timeout)
            response.headers = dict(response_headers)
            return response

    session = RateLimitedSession({"/Bookmarks": [page]})
    x_api._graphql_page("Bookmarks", {}, session)
    assert len(slept) == 1


def test_ops_cache_stale_after_max_age(monkeypatch, tmp_path):
    cache_path = tmp_path / "x_ops.json"
    payload = fake_ops()
    payload["fetched_at"] = int(time.time()) - x_api.OPS_MAX_AGE_SECONDS - 10
    cache_path.write_text(json.dumps(payload))
    monkeypatch.setattr(x_api, "OPS_CACHE_PATH", str(cache_path))
    assert x_api.load_ops_cache() is None

    payload["fetched_at"] = int(time.time())
    cache_path.write_text(json.dumps(payload))
    assert x_api.load_ops_cache() is not None
