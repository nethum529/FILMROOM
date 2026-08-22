"""X (Twitter) private web GraphQL client.

Primary ingestion path per x_api_report.md. All endpoints are GET on
https://x.com/i/api/graphql/<queryId>/<OperationName>. Auth comes from
the Zen browser profile via cookies.py plus the public web Bearer token.

queryIds and feature flag lists rotate with every X deploy, so they are
discovered from the live JS bundles at runtime and cached on disk for a
day. Operation names are stable across builds.
"""

import json
import os
import re
import sys
import time
from collections.abc import Iterator

import requests

import cookies

BASE_URL = "https://x.com"
BUNDLE_BASE = "https://abs.twimg.com/responsive-web/client-web"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
)

PAGE_SLEEP_SECONDS = 2.5

# Sleep when remaining calls in the current window drop below this.
RATE_LIMIT_FLOOR = 20
RATE_LIMIT_BACKOFF_SECONDS = 15.0

# Operations the ingestion path needs.
OPERATIONS = (
    "Bookmarks",
    "BookmarkFolderTimeline",
    "BookmarkFoldersSlice",
    "TweetResultByRestId",
)

OPS_CACHE_PATH = os.environ.get(
    "REEL_WATCHER_X_OPS",
    os.path.expanduser("~/.cache/reel-watcher/x_ops.json"),
)
OPS_MAX_AGE_SECONDS = 24 * 3600


def log(message: str) -> None:
    print(f"[reel-watcher] x_api: {message}", file=sys.stderr)


class OpsStaleError(RuntimeError):
    """X answered GRAPHQL_VALIDATION_FAILED; cached ops must refresh."""


# ---------------------------------------------------------------------------
# Bundle parsing (pure string functions so tests run without network)
# ---------------------------------------------------------------------------

_BEARER_RE = re.compile(r'"Bearer ([A-Za-z0-9%\-_]{50,})"')

_REGISTRY_ENTRY_RE = re.compile(
    r'\{queryId:"(?P<id>[^"]+)",operationName:"(?P<name>[^"]+)"'
    r',operationType:"(?P<type>[^"]+)",metadata:\{'
    r'featureSwitches:\[(?P<features>[^\]]*)\]'
    r',fieldToggles:\[(?P<toggles>[^\]]*)\]\}\}'
)

_RUNTIME_MAPS_RE = re.compile(
    r'""\+\(\(\{(?P<names>.*?)\}\)\[e\]\|\|e\)\+"\."\+\(\{(?P<hashes>.*?)\}\)\[e\]\+"a\.js"'
)

_INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S)

_SCRIPT_SRC_RE = re.compile(r'<script[^>]+src="([^"]+)"')


def extract_bearer(main_js: str) -> str:
    match = _BEARER_RE.search(main_js)
    if not match:
        raise RuntimeError("Bearer token not found in main bundle")
    return match.group(1)


def parse_registry(js_text: str) -> dict[str, dict]:
    """Extract {name: op info} GraphQL registry entries from one JS file."""
    ops: dict[str, dict] = {}
    for match in _REGISTRY_ENTRY_RE.finditer(js_text):
        features = re.findall(r'"([^"]+)"', match.group("features"))
        toggles = re.findall(r'"([^"]+)"', match.group("toggles"))
        ops[match.group("name")] = {
            "query_id": match.group("id"),
            "operation_type": match.group("type"),
            "features": features,
            "field_toggles": toggles,
        }
    return ops


def parse_chunk_urls(runtime_js: str) -> list[str]:
    """Chunk download URLs from the inline webpack runtime maps."""
    match = _RUNTIME_MAPS_RE.search(runtime_js)
    if not match:
        return []
    names = dict(re.findall(r'(\d+):"([^"]+)"', match.group("names")))
    hashes = dict(re.findall(r'(\d+):"([0-9a-f]{7})"', match.group("hashes")))
    urls = []
    for chunk_id, name in names.items():
        digest = hashes.get(chunk_id)
        if digest:
            urls.append(f"{BUNDLE_BASE}/{name}.{digest}a.js")
    return urls


def bookmark_chunk_urls(runtime_js: str) -> list[str]:
    """Chunk URLs whose names mention Bookmark, most specific first."""
    urls = [u for u in parse_chunk_urls(runtime_js) if "Bookmark" in u]
    # Shorter shared chunks hold the registry entries; try them first.
    return sorted(urls, key=len)


def extract_runtime(html: str) -> str:
    for block in _INLINE_SCRIPT_RE.findall(html):
        if "webpackChunk" in block:
            return block
    raise RuntimeError("inline webpack runtime not found in bookmarks HTML")


def main_bundle_url(html: str) -> str:
    for src in _SCRIPT_SRC_RE.findall(html):
        if "/main." in src and src.endswith(".js"):
            if src.startswith("//"):
                return "https:" + src
            if src.startswith("/"):
                return BASE_URL + src
            return src
    raise RuntimeError("main bundle script tag not found")


# ---------------------------------------------------------------------------
# Ops discovery + disk cache
# ---------------------------------------------------------------------------

_OPS_CACHE: dict | None = None


def discover_operations(session: requests.Session | None = None) -> dict:
    """Pull the current queryIds and feature flags from the live bundles.

    Fetches the logged-in bookmarks page to find the app shell, reads the
    Bearer token from main.js, then walks the webpack chunk map for the
    Bookmark route chunks that carry the bookmark operation registry.
    """
    session = session or cookie_session()
    response = session.get(BASE_URL + "/i/bookmarks", timeout=30)
    response.raise_for_status()
    html = response.text

    operations: dict[str, dict] = {}
    bearer = ""
    wanted = set(OPERATIONS)

    candidates = []
    runtime_url = ""
    try:
        runtime = extract_runtime(html)
        runtime_url = main_bundle_url(html)
        candidates = bookmark_chunk_urls(runtime)
    except RuntimeError as exc:
        log(f"bundle map extraction failed: {exc}")

    fetch_urls = ([runtime_url] if runtime_url else []) + candidates
    for index, url in enumerate(fetch_urls):
        if not wanted - set(operations):
            break
        bundle_response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
        if bundle_response.status_code != 200:
            continue
        text = bundle_response.text
        if not bearer and "/main." in url:
            try:
                bearer = extract_bearer(text)
            except RuntimeError:
                pass
        operations.update(parse_registry(text))
        if index < len(fetch_urls) - 1:
            time.sleep(PAGE_SLEEP_SECONDS)

    missing = wanted - set(operations)
    if missing or not bearer:
        raise RuntimeError(
            f"could not discover X operations (missing: {sorted(missing)}, "
            f"bearer: {bool(bearer)})"
        )

    payload = {
        "fetched_at": int(time.time()),
        "bearer": bearer,
        "operations": {name: operations[name] for name in OPERATIONS},
    }
    save_ops_cache(payload)
    return payload


def load_ops_cache() -> dict | None:
    try:
        with open(OPS_CACHE_PATH, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    fetched_at = payload.get("fetched_at") or 0
    if int(time.time()) - fetched_at > OPS_MAX_AGE_SECONDS:
        return None
    if set(payload.get("operations") or {}) < set(OPERATIONS):
        return None
    return payload


def save_ops_cache(payload: dict) -> None:
    path = os.path.expanduser(OPS_CACHE_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def get_ops(refresh: bool = False) -> dict:
    """Current operations, from cache when fresh enough."""
    global _OPS_CACHE
    if not refresh:
        if _OPS_CACHE is not None:
            return _OPS_CACHE
        cached = load_ops_cache()
        if cached is not None:
            _OPS_CACHE = cached
            return _OPS_CACHE
    _OPS_CACHE = discover_operations()
    return _OPS_CACHE


def invalidate_ops() -> None:
    """Forget cached ops after a validation failure; next call re-discovers."""
    global _OPS_CACHE
    _OPS_CACHE = None
    try:
        os.remove(os.path.expanduser(OPS_CACHE_PATH))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------

_SESSION: requests.Session | None = None


def extract_tweet_id(url: str) -> str:
    """Pull the numeric status id out of an x.com/twitter.com status URL."""
    match = re.search(
        r"(?:x|twitter)\.com/[^/]+/status(?:es)?/(\d+)", url
    )
    if not match:
        raise ValueError(f"Not an X status URL: {url}")
    return match.group(1)


def cookie_session() -> requests.Session:
    """Session with just the profile cookies and a browser UA.

    No Bearer header: discovery itself needs this, and make_session
    depends on discovery, so the two must not call each other.
    """
    session = requests.Session()
    raw_cookies = cookies.get_cookies_for_domain("x.com")
    for cookie in raw_cookies:
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie["domain"].lstrip("."),
            path=cookie["path"] or "/",
        )
    session.headers["User-Agent"] = USER_AGENT
    return session


def make_session() -> requests.Session:
    """Build a requests.Session with X cookies and GraphQL auth headers."""
    session = cookie_session()
    csrf = next(
        (c.value for c in session.cookies if c.name == "ct0"),
        "",
    )
    if not csrf:
        raise RuntimeError("no ct0 cookie found for x.com; log into X first")
    bearer = get_ops()["bearer"]
    session.headers.update(
        {
            "authorization": f"Bearer {bearer}",
            "x-csrf-token": csrf,
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-active-user": "yes",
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


# ---------------------------------------------------------------------------
# GraphQL calls
# ---------------------------------------------------------------------------

def _respect_rate_limit(response: requests.Response) -> None:
    remaining = response.headers.get("x-rate-limit-remaining")
    if remaining is None:
        return
    try:
        value = int(remaining)
    except ValueError:
        return
    if value < RATE_LIMIT_FLOOR:
        reset_in = response.headers.get("x-rate-limit-reset")
        wait = RATE_LIMIT_BACKOFF_SECONDS
        if reset_in and reset_in.isdigit():
            wait = max(wait, min(int(reset_in), 120))
        log(f"rate limit low ({value} left), sleeping {wait}s")
        time.sleep(wait)


def graphql(
    operation_name: str,
    variables: dict,
    session: requests.Session | None = None,
    _retry: bool = True,
) -> dict:
    """One authenticated GET against /i/api/graphql/<queryId>/<Operation>.

    Re-discovers operations once when X reports GRAPHQL_VALIDATION_FAILED
    (feature flags changed under us).
    """
    session = session or get_session()
    ops = get_ops()["operations"][operation_name]
    params = {
        "variables": json.dumps(variables),
        "features": json.dumps({flag: True for flag in ops["features"]}),
    }
    if ops["field_toggles"]:
        params["fieldToggles"] = json.dumps(
            {toggle: False for toggle in ops["field_toggles"]}
        )

    response = session.get(
        f"{BASE_URL}/i/api/graphql/{ops['query_id']}/{operation_name}",
        params=params,
        timeout=30,
    )

    if response.status_code == 429:
        if not _retry:
            response.raise_for_status()
        wait = int(response.headers.get("x-rate-limit-reset") or 30)
        wait = max(5, min(wait, 120))
        log(f"429 from {operation_name}, backing off {wait}s")
        time.sleep(wait)
        return graphql(operation_name, variables, session, _retry=False)
    response.raise_for_status()

    _respect_rate_limit(response)
    data = response.json()

    errors = data.get("errors") or []
    validation_failed = any(
        "GRAPHQL_VALIDATION_FAILED" in str(error.get("message", ""))
        for error in errors
    )
    if validation_failed and _retry:
        log(f"validation failed for {operation_name}, refreshing queryIds")
        invalidate_ops()
        return graphql(operation_name, variables, session, _retry=False)
    return data


# ---------------------------------------------------------------------------
# Timelines
# ---------------------------------------------------------------------------

_TIMELINE_KEYS = (
    ("bookmark_timeline_v2", "timeline"),
    ("bookmark_collection_timeline", "timeline"),
)


def _timeline_of(payload: dict) -> dict | None:
    data = payload.get("data") or {}
    for root_key, leaf in _TIMELINE_KEYS:
        timeline = ((data.get(root_key) or {}).get(leaf))
        if timeline:
            return timeline
    return None


def _entries_of(timeline: dict) -> list[dict]:
    entries: list[dict] = []
    for instruction in timeline.get("instructions") or []:
        if instruction.get("type") == "TimelineAddEntries":
            entries.extend(instruction.get("entries") or [])
    return entries


def _bottom_cursor(timeline: dict) -> str | None:
    for entry in _entries_of(timeline):
        if entry.get("entryId", "").startswith("cursor-bottom"):
            content = entry.get("content") or {}
            value = content.get("value")
            if value:
                return value
    return None


def _tweet_results(entry: dict) -> Iterator[dict]:
    content = entry.get("content") or {}
    item = content.get("itemContent") or {}
    result = ((item.get("tweet_results") or {}).get("result")) or {}
    if result:
        yield result


def _graphql_page(
    operation_name: str, variables: dict, session: requests.Session | None
) -> dict:
    payload = graphql(operation_name, variables, session)
    timeline = _timeline_of(payload)
    if timeline is None:
        raise RuntimeError(f"{operation_name} returned no timeline")
    return timeline


def bookmarks(
    folder_id: str | None = None,
    count: int = 20,
    session: requests.Session | None = None,
) -> Iterator[dict]:
    """Yield every tweet result in all bookmarks or one named folder.

    Pages by the cursor-bottom entry until it disappears. Sleeps
    PAGE_SLEEP_SECONDS between pages (not after the last one).
    """
    session = session or get_session()
    variables: dict = {"count": count, "includePromotedContent": False}
    if folder_id:
        operation_name = "BookmarkFolderTimeline"
        variables["bookmark_collection_id"] = folder_id
    else:
        operation_name = "Bookmarks"

    while True:
        timeline = _graphql_page(operation_name, variables, session)
        yielded = False
        for entry in _entries_of(timeline):
            for result in _tweet_results(entry):
                yielded = True
                yield result
        cursor = _bottom_cursor(timeline)
        # Stop on a missing cursor, or on a page with no tweets at all:
        # some responses keep a stale bottom cursor around after the
        # timeline is exhausted.
        if not cursor or not yielded:
            break
        variables["cursor"] = cursor
        time.sleep(PAGE_SLEEP_SECONDS)


def tweet_by_id(
    rest_id: str,
    session: requests.Session | None = None,
) -> dict:
    """Full Tweet object for one numeric status id."""
    session = session or get_session()
    payload = graphql(
        "TweetResultByRestId",
        {
            "tweetId": str(rest_id),
            "withCommunity": False,
            "includePromotedContent": False,
            "withVoice": False,
        },
        session,
    )
    result = ((payload.get("data") or {}).get("tweetResult") or {}).get("result")
    if not result:
        raise RuntimeError(f"TweetResultByRestId returned no result for {rest_id}")
    return result


def list_bookmark_folders(session: requests.Session | None = None) -> list[dict]:
    """Named bookmark folders as [{id, name}].

    Raises with X's own message when the account cannot use bookmark
    collections (observed on accounts without the feature).
    """
    session = session or get_session()
    payload = graphql("BookmarkFoldersSlice", {}, session)

    for error in payload.get("errors") or []:
        message = error.get("message") or ""
        if "not authorized" in message.lower():
            raise RuntimeError(f"X: {message}")

    result = (((payload.get("data") or {}).get("viewer") or {})
              .get("user_results") or {}).get("result") or {}
    slice_ = result.get("bookmark_collections_slice") or {}
    inner = slice_.get("slice") or slice_
    folders = []
    for item in inner.get("items") or []:
        folder_id = item.get("id") or item.get("rest_id") or ""
        name = item.get("name") or ""
        if folder_id:
            folders.append({"id": str(folder_id), "name": name})
    return folders
