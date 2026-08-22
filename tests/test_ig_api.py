"""Tests for the Instagram API client. No network."""

import json
import os

import pytest

import ig_api

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return json.load(handle)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"status {self.status_code}")


class FakeSession:
    """Maps (path prefix, params) to canned JSON payloads by page order."""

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


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(ig_api.time, "sleep", lambda s: None)


def test_code_to_pk_report_sample():
    assert ig_api.code_to_pk("BaAaAaAaAaA") == 3963817986500087847


def test_code_to_pk_round_trips_short_codes():
    # The alphabet is standard base64url; short codes must convert and
    # re-encode back to themselves.
    def pk_to_code(pk):
        chars = []
        while pk:
            chars.append(ig_api.ALPHABET[pk % 64])
            pk //= 64
        return "".join(reversed(chars)) or ig_api.ALPHABET[0]

    for code in ("B", "Zz9-_", "BaAaAaAaAaA"):
        assert pk_to_code(ig_api.code_to_pk(code)) == code


def test_extract_shortcode_handles_p_reel_and_tv():
    assert ig_api.extract_shortcode("https://www.instagram.com/p/BaAaAaAaAaA/") == "BaAaAaAaAaA"
    assert ig_api.extract_shortcode("https://www.instagram.com/reel/AbC123_-x/") == "AbC123_-x"
    assert ig_api.extract_shortcode("https://instagram.com/tv/QQQ/") == "QQQ"
    with pytest.raises(ValueError):
        ig_api.extract_shortcode("https://www.youtube.com/watch?v=x")


def test_list_collections_paginates_until_more_available_false(monkeypatch):
    sleeps = []
    monkeypatch.setattr(ig_api.time, "sleep", lambda s: sleeps.append(s))
    session = FakeSession(
        {
            "/api/v1/collections/list/": [
                load_fixture("collections_page1.json"),
                load_fixture("collections_page2.json"),
            ]
        }
    )

    collections = ig_api.list_collections(session)

    assert [c["id"] for c in collections] == ["17900000000000001", "222", "333"]
    assert collections[0] == {
        "id": "17900000000000001",
        "name": "Test Folder",
        "count": 47,
    }
    # One sleep between page 1 and page 2, none after the final page.
    assert len(session.calls) == 2
    assert session.calls[1][1] == {"max_id": "QVFBMk9xTg"}
    assert len(sleeps) == 1


def test_collection_posts_unwraps_media_and_walks_all_pages():
    session = FakeSession(
        {
            "/api/v1/feed/collection/42/posts/": [
                load_fixture("collection_posts_page1.json"),
                load_fixture("collection_posts_page2.json"),
            ]
        }
    )

    posts = list(ig_api.collection_posts("42", session))

    assert [p["code"] for p in posts] == ["AAA111AAA", "BBB222BBB", "CCC333CCC"]
    assert all("pk" in p for p in posts)  # items unwrapped from {"media": ...}
    assert session.calls[1][1] == {"max_id": "NEXTPAGETOKEN"}


def test_collection_posts_stops_when_more_available_missing():
    session = FakeSession(
        {"/api/v1/feed/collection/7/posts/": [{"items": [], "status": "ok"}]}
    )
    assert list(ig_api.collection_posts("7", session)) == []


def test_best_image_url_picks_largest_candidate():
    media = {
        "image_versions2": {
            "candidates": [
                {"url": "https://cdn/small.jpg", "width": 150, "height": 150},
                {"url": "https://cdn/big.jpg", "width": 1080, "height": 1350},
            ]
        }
    }
    assert ig_api.best_image_url(media) == "https://cdn/big.jpg"


class FlakyResponse(FakeResponse):
    def __init__(self, payload, status_code=200, body=b"data"):
        super().__init__(payload, status_code)
        self._body = body

    def iter_content(self, chunk_size):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_download_plain_get_writes_file(monkeypatch, tmp_path):
    seen_headers = []

    def fake_get(url, stream=False, timeout=None):
        seen_headers.append(url)
        return FlakyResponse({}, body=b"mp4bytes")

    monkeypatch.setattr(ig_api.requests, "get", fake_get)
    dest = tmp_path / "out.bin"
    ig_api.download("https://cdn.example/file.mp4", str(dest))
    assert dest.read_bytes() == b"mp4bytes"
    assert "cdn.example" in seen_headers[0]


def test_download_refetches_on_403_and_retries_once(monkeypatch, tmp_path):
    urls = []

    def fake_get(url, stream=False, timeout=None):
        urls.append(url)
        if len(urls) == 1:
            return FlakyResponse({}, status_code=403)
        return FlakyResponse({}, body=b"fresh")

    monkeypatch.setattr(ig_api.requests, "get", fake_get)
    refetched = []

    def refetch():
        refetched.append(True)
        return "https://cdn.example/fresh.mp4"

    dest = tmp_path / "video.mp4"
    ig_api.download("https://cdn.example/expired.mp4", str(dest), refetch=refetch)

    assert urls == [
        "https://cdn.example/expired.mp4",
        "https://cdn.example/fresh.mp4",
    ]
    assert len(refetched) == 1
    assert dest.read_bytes() == b"fresh"


def test_download_gives_up_after_one_retry(monkeypatch, tmp_path):
    urls = []

    def fake_get(url, stream=False, timeout=None):
        urls.append(url)
        return FlakyResponse({}, status_code=403)

    monkeypatch.setattr(ig_api.requests, "get", fake_get)
    dest = tmp_path / "video.mp4"

    import requests as requests_lib

    with pytest.raises(requests_lib.HTTPError):
        ig_api.download("https://cdn/x.mp4", str(dest))

    assert len(urls) == 2  # initial attempt plus exactly one retry
