"""Instagram private web API client.

Primary ingestion path per ig_api_report.md. All endpoints are GET on
https://www.instagram.com/api/v1/ and return JSON with "status": "ok".
Auth comes from the Zen browser profile via cookies.py. CDN media URLs
are pre-signed and need no cookies at all.
"""

import re
import time
from collections.abc import Iterator

import requests

import cookies

BASE_URL = "https://www.instagram.com"
IG_APP_ID = "936619743392459"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
)

PAGE_SLEEP_SECONDS = 2.5

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

_SESSION: requests.Session | None = None


def code_to_pk(shortcode: str) -> int:
    """Convert a post shortcode (e.g. DcCT3UfpFAn) to its numeric pk."""
    code = shortcode.strip().rstrip("/")
    pk = 0
    for char in code:
        index = ALPHABET.index(char)
        pk = pk * 64 + index
    return pk


def extract_shortcode(url: str) -> str:
    """Pull the shortcode out of instagram.com/p/<code>/ or /reel/<code>/."""
    match = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
    if not match:
        raise ValueError(f"Not an Instagram post/reel URL: {url}")
    return match.group(1)


def make_session() -> requests.Session:
    """Build a requests.Session with IG cookies and web API headers."""
    session = requests.Session()
    raw_cookies = cookies.get_cookies_for_domain("instagram.com")
    for cookie in raw_cookies:
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie["domain"].lstrip("."),
            path=cookie["path"] or "/",
        )
    csrf = session.cookies.get("csrftoken", domain="instagram.com") or ""
    if not csrf:
        csrf = next(
            (
                c["value"]
                for c in raw_cookies
                if c["name"] == "csrftoken"
            ),
            "",
        )
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "x-ig-app-id": IG_APP_ID,
            "x-csrftoken": csrf,
            "x-requested-with": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
    )
    return session


def get_session() -> requests.Session:
    """Session built once per process, refreshed on auth errors by callers."""
    global _SESSION
    if _SESSION is None:
        _SESSION = make_session()
    return _SESSION


def reset_session() -> requests.Session:
    """Drop the cached session so the next call rebuilds it from cookies."""
    global _SESSION
    _SESSION = None
    return get_session()


def _get_json(session: requests.Session, path: str, params: dict | None = None):
    response = session.get(BASE_URL + path, params=params or {}, timeout=30)
    response.raise_for_status()
    return response.json()


def list_collections(session: requests.Session | None = None) -> list[dict]:
    """All saved folders: [{id, name, count}], paginating max_id until done."""
    session = session or get_session()
    collections: list[dict] = []
    params: dict = {}
    while True:
        data = _get_json(session, "/api/v1/collections/list/", params)
        items = data.get("items") or []
        for item in items:
            collection_id = item.get("collection_id") or item.get("id")
            name = item.get("collection_name") or item.get("name") or ""
            count = (
                item.get("collection_media_count")
                or item.get("media_count")
                or item.get("count")
                or 0
            )
            collections.append(
                {"id": str(collection_id), "name": name, "count": int(count or 0)}
            )
        if not data.get("more_available") or not data.get("next_max_id"):
            break
        params = {"max_id": data["next_max_id"]}
        time.sleep(PAGE_SLEEP_SECONDS)
    return collections


def _unwrap_media(item: dict) -> dict:
    """Feed responses wrap each media dict as {"media": {...}}."""
    if isinstance(item, dict) and isinstance(item.get("media"), dict):
        return item["media"]
    return item


def collection_posts(
    collection_id: str,
    session: requests.Session | None = None,
) -> Iterator[dict]:
    """Yield every media dict in a saved folder, page by page.

    Sleeps PAGE_SLEEP_SECONDS between pages (not after the last one).
    """
    session = session or get_session()
    params: dict = {}
    while True:
        data = _get_json(
            session,
            f"/api/v1/feed/collection/{collection_id}/posts/",
            params,
        )
        items = data.get("items") or []
        media_items = [_unwrap_media(item) for item in items]
        more = bool(data.get("more_available"))
        yield from media_items
        next_max_id = data.get("next_max_id")
        if not more or not next_max_id:
            break
        params = {"max_id": next_max_id}
        time.sleep(PAGE_SLEEP_SECONDS)


def saved_posts(session: requests.Session | None = None) -> Iterator[dict]:
    """Every saved post without folder scoping, same shape as collection_posts."""
    session = session or get_session()
    params: dict = {}
    while True:
        data = _get_json(session, "/api/v1/feed/saved/posts/", params)
        items = data.get("items") or []
        media_items = [_unwrap_media(item) for item in items]
        more = bool(data.get("more_available"))
        yield from media_items
        next_max_id = data.get("next_max_id")
        if not more or not next_max_id:
            break
        params = {"max_id": next_max_id}
        time.sleep(PAGE_SLEEP_SECONDS)


def media_info(pk: str | int, session: requests.Session | None = None) -> dict:
    """Full media dict for one post. Richer than feed items (carousel alt text)."""
    session = session or get_session()
    data = _get_json(session, f"/api/v1/media/{pk}/info/")
    items = data.get("items") or []
    if not items:
        raise RuntimeError(f"media/{pk}/info returned no items")
    return items[0]


def download(url: str, dest: str, refetch=None) -> None:
    """Plain GET of a signed CDN URL. No cookies, no special headers.

    Signed URLs expire; on 403 call refetch() to get a fresh URL (by
    re-fetching the JSON that contained it) and retry exactly once.
    refetch is a zero-arg callable returning the new URL, or None.
    """
    attempts = 0
    current = url
    while True:
        attempts += 1
        with requests.get(current, stream=True, timeout=120) as response:
            if response.status_code == 403 and attempts < 2:
                if refetch is not None:
                    fresh = refetch()
                    if fresh:
                        current = fresh
                        continue
                continue  # plain retry once even without a refetch callback
            response.raise_for_status()
            with open(dest, "wb") as handle:
                for chunk in response.iter_content(chunk_size=1 << 16):
                    if chunk:
                        handle.write(chunk)
        return


def best_image_url(media: dict) -> str:
    """Highest resolution candidate from image_versions2."""
    versions = media.get("image_versions2") or {}
    candidates = versions.get("candidates") or []
    keyed = [c for c in candidates if c.get("url")]
    if not keyed:
        return ""
    return max(
        keyed,
        key=lambda c: (c.get("width") or 0) * (c.get("height") or 0),
    )["url"]
