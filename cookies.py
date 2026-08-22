"""Cookie sourcing for yt-dlp and direct sqlite session reads.

Resolves one cookie source at import time:

1. REEL_WATCHER_COOKIE_PROFILE: path to a Firefox-family profile dir
2. REEL_WATCHER_BROWSER: raw yt-dlp --cookies-from-browser value, passed through
3. Scan known Firefox-family roots. Prefer the profile whose cookies.sqlite
   holds an instagram.com sessionid cookie. Fall back to the most recently
   modified profile.
4. Last resort: detect an installed browser binary (old behavior).

Firefox-family cookie stores live in a moz_cookies table keyed by host.
The browser may hold locks on the database, so every read goes through a
temp copy of cookies.sqlite (plus its wal sidecar when present).
"""

import glob
import os
import shutil
import sqlite3
import sys
import tempfile
from urllib.parse import urlparse

PROFILE_ENV = "REEL_WATCHER_COOKIE_PROFILE"
BROWSER_ENV = "REEL_WATCHER_BROWSER"

# Scanned in order when no env override is set.
_SCAN_ROOTS = (
    "~/.config/zen",
    "~/.zen",
    "~/.config/mozilla/firefox",
    "~/.mozilla/firefox",
    "~/Library/Application Support/zen/Profiles",
    "~/Library/Application Support/Firefox/Profiles",
)

# Old binary fallback order, kept from server.py.
_BINARY_CANDIDATES = {
    "chrome": ["google-chrome", "google-chrome-stable", "chrome"],
    "chromium": ["chromium", "chromium-browser"],
    "firefox": ["firefox", "firefox-esr"],
    "edge": ["microsoft-edge", "msedge"],
}


def _log(message: str) -> None:
    print(f"[reel-watcher] cookies: {message}", file=sys.stderr)


def _detect_browser() -> str | None:
    for browser, bins in _BINARY_CANDIDATES.items():
        if any(shutil.which(b) for b in bins):
            return browser
    return None


# Hosts whose yt-dlp extraction needs the browser session. Cookies break
# YouTube ("The page needs to be reloaded"), so other hosts get none.
_COOKIE_DOMAINS = ("instagram.com", "x.com", "twitter.com", "tiktok.com")


def needs_cookies(url: str) -> bool:
    """True when yt-dlp should receive cookie args for this URL."""
    host = urlparse(url).netloc.lower().split(":", 1)[0]
    return any(
        host == domain or host.endswith("." + domain)
        for domain in _COOKIE_DOMAINS
    )


def _scan_roots() -> list[str]:
    return [os.path.expanduser(root) for root in _SCAN_ROOTS]


def _candidate_profiles() -> list[str]:
    """Profile dirs that directly contain a cookies.sqlite."""
    found = []
    for root in _scan_roots():
        pattern = os.path.join(root, "*", "cookies.sqlite")
        found.extend(sorted(glob.glob(pattern)))
    return [os.path.dirname(path) for path in found]


def _copy_cookies_db(profile_dir: str) -> str:
    """Copy cookies.sqlite to a temp file and return its path.

    Copies the wal sidecar too so recent writes are not missed.
    Raises FileNotFoundError if the profile has no cookies.sqlite.
    """
    src = os.path.join(profile_dir, "cookies.sqlite")
    tmpdir = tempfile.mkdtemp(prefix="reel-watcher-cookies-")
    dst = os.path.join(tmpdir, "cookies.sqlite")
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        sidecar = src + suffix
        if os.path.isfile(sidecar):
            try:
                shutil.copy2(sidecar, dst + suffix)
            except OSError:
                pass
    return dst


def _drop_cookies_db(db_copy: str) -> None:
    try:
        shutil.rmtree(os.path.dirname(db_copy))
    except OSError:
        pass


def _matches_domain(host: str, domain: str) -> bool:
    host = (host or "").lower()
    domain = domain.lower()
    return host == domain or host == "." + domain or host.endswith("." + domain)


def _read_rows(db_copy: str) -> list[dict]:
    conn = sqlite3.connect(db_copy)
    try:
        rows = conn.execute(
            "SELECT name, value, host, path FROM moz_cookies"
        ).fetchall()
    finally:
        conn.close()
    return [
        {"name": name, "value": value, "host": host, "path": path}
        for name, value, host, path in rows
    ]


def _has_instagram_sessionid(profile_dir: str) -> bool:
    db_copy = _copy_cookies_db(profile_dir)
    try:
        rows = _read_rows(db_copy)
    finally:
        _drop_cookies_db(db_copy)
    return any(
        row["name"] == "sessionid" and _matches_domain(row["host"], "instagram.com")
        for row in rows
    )


def resolve_profile() -> str | None:
    """Pick the cookie source and return the yt-dlp spec for it.

    Returns e.g. "firefox:<profile dir>" or a bare browser name like
    "chrome", or None when nothing usable is found.
    """
    env_profile = os.environ.get(PROFILE_ENV)
    if env_profile:
        profile_dir = os.path.abspath(os.path.expanduser(env_profile))
        if os.path.isdir(profile_dir):
            return "firefox:" + profile_dir
        _log(f"warning: {PROFILE_ENV}={env_profile!r} is not a directory, ignoring")

    env_browser = os.environ.get(BROWSER_ENV)
    if env_browser:
        return env_browser

    candidates = _candidate_profiles()

    # Prefer a profile with a live instagram.com session.
    for profile_dir in candidates:
        try:
            if _has_instagram_sessionid(profile_dir):
                return "firefox:" + profile_dir
        except Exception:
            continue

    # Otherwise take the most recently modified store.
    def mtime(profile_dir: str) -> float:
        try:
            return os.path.getmtime(os.path.join(profile_dir, "cookies.sqlite"))
        except OSError:
            return 0.0

    if candidates:
        newest = max(candidates, key=mtime)
        return "firefox:" + newest

    return _detect_browser()


def _init_state() -> dict:
    spec = resolve_profile()
    if spec and spec.startswith("firefox:"):
        profile_dir = spec[len("firefox:"):]
    else:
        profile_dir = None
    return {"spec": spec, "profile_dir": profile_dir}


# Resolved once at import, cached here.
_STATE = _init_state()

if _STATE["spec"]:
    _log(f"using --cookies-from-browser {_STATE['spec']}")
else:
    _log("no cookie source found, running without cookies")


def ytdlp_cookie_args() -> list[str]:
    """Args for yt-dlp commands, empty when no cookie source was found."""
    spec = _STATE["spec"]
    if not spec:
        return []
    return ["--cookies-from-browser", spec]


def get_cookies_for_domain(domain: str) -> list[dict]:
    """Read cookies for domain from the resolved Firefox-family profile.

    Returns dicts with name, value, domain, path. Raises RuntimeError when
    there is no readable profile-backed cookie store.
    """
    profile_dir = _STATE.get("profile_dir")
    if not profile_dir:
        raise RuntimeError(
            "No Firefox-family profile with cookies found "
            f"(checked: {', '.join(_SCAN_ROOTS)}). "
            f"Set {PROFILE_ENV} to your browser profile directory."
        )
    try:
        db_copy = _copy_cookies_db(profile_dir)
    except FileNotFoundError:
        raise RuntimeError(f"No cookies.sqlite in {profile_dir}")
    except OSError as exc:
        raise RuntimeError(f"Could not copy cookies.sqlite in {profile_dir}: {exc}")
    try:
        rows = _read_rows(db_copy)
    finally:
        _drop_cookies_db(db_copy)
    return [
        {"name": row["name"], "value": row["value"], "domain": row["host"], "path": row["path"]}
        for row in rows
        if _matches_domain(row["host"], domain)
    ]


def cookie_source() -> dict:
    """The resolved cookie source, without private state details.

    Returns {"spec": <yt-dlp --cookies-from-browser value or None>,
    "profile_dir": <Firefox-family profile dir or None>}.
    """
    return {"spec": _STATE["spec"], "profile_dir": _STATE["profile_dir"]}


def has_instagram_session() -> bool:
    """True when the resolved profile holds an instagram.com sessionid."""
    profile_dir = _STATE.get("profile_dir")
    if not profile_dir:
        return False
    try:
        return _has_instagram_sessionid(profile_dir)
    except Exception:
        return False


def require_instagram_session() -> None:
    """Raise RuntimeError unless the picked profile has an instagram session."""
    profile_dir = _STATE.get("profile_dir")
    if not profile_dir:
        raise RuntimeError(
            f"No Firefox-family profile with cookies found. "
            f"Log into instagram.com in a supported browser or set {PROFILE_ENV}."
        )
    try:
        has_session = _has_instagram_sessionid(profile_dir)
    except Exception:
        has_session = False
    if not has_session:
        raise RuntimeError(
            f"No instagram.com sessionid cookie in {profile_dir}. "
            "Log into Instagram with that browser profile first."
        )
