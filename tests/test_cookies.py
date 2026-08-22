import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cookies
import x as x_module


def make_profile(root, name, rows=()):
    profile = Path(root) / name
    profile.mkdir(parents=True)
    conn = sqlite3.connect(profile / "cookies.sqlite")
    conn.execute(
        "CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, path TEXT)"
    )
    conn.executemany("INSERT INTO moz_cookies VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return profile


def clear_env(monkeypatch):
    monkeypatch.delenv(cookies.PROFILE_ENV, raising=False)
    monkeypatch.delenv(cookies.BROWSER_ENV, raising=False)


def test_env_profile_override_wins(monkeypatch, tmp_path):
    profile = make_profile(tmp_path, "prof.default", [])
    monkeypatch.setenv(cookies.PROFILE_ENV, str(profile))
    assert cookies.resolve_profile() == "firefox:" + str(profile)


def test_env_browser_passthrough(monkeypatch):
    clear_env(monkeypatch)
    monkeypatch.setenv(cookies.BROWSER_ENV, "librewolf")
    assert cookies.resolve_profile() == "librewolf"


def test_scan_prefers_profile_with_instagram_sessionid(monkeypatch, tmp_path):
    clear_env(monkeypatch)
    older = make_profile(
        tmp_path,
        "older.default",
        [("sessionid", "s1", ".instagram.com", "/")],
    )
    newer = make_profile(
        tmp_path,
        "newer.default",
        [("other", "v", ".example.com", "/")],
    )
    import os

    os.utime(newer / "cookies.sqlite", (2000000000, 2000000000))
    os.utime(older / "cookies.sqlite", (1000000000, 1000000000))
    monkeypatch.setattr(cookies, "_SCAN_ROOTS", (str(tmp_path),))

    spec = cookies.resolve_profile()
    assert spec == "firefox:" + str(older)


def test_scan_falls_back_to_most_recently_modified(monkeypatch, tmp_path):
    clear_env(monkeypatch)
    import os

    old = make_profile(
        tmp_path,
        "old.default",
        [("a", "1", ".example.com", "/")],
    )
    new = make_profile(
        tmp_path,
        "new.default",
        [("b", "2", ".example.org", "/")],
    )
    os.utime(old / "cookies.sqlite", (1000000000, 1000000000))
    os.utime(new / "cookies.sqlite", (2000000000, 2000000000))
    monkeypatch.setattr(cookies, "_SCAN_ROOTS", (str(tmp_path),))

    spec = cookies.resolve_profile()
    assert spec == "firefox:" + str(new)


def test_binary_fallback_when_no_profiles_found(monkeypatch, tmp_path):
    clear_env(monkeypatch)
    monkeypatch.setattr(cookies, "_SCAN_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(
        cookies.shutil,
        "which",
        lambda b: "/usr/bin/chromium" if b == "chromium" else None,
    )
    assert cookies.resolve_profile() == "chromium"


def test_returns_none_when_nothing_available(monkeypatch, tmp_path):
    clear_env(monkeypatch)
    monkeypatch.setattr(cookies, "_SCAN_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(cookies.shutil, "which", lambda b: None)
    assert cookies.resolve_profile() is None


def test_get_cookies_for_domain_reads_instagram_and_x(monkeypatch, tmp_path):
    profile = make_profile(
        tmp_path,
        "zen.default",
        [
            ("sessionid", "ig-secret", ".instagram.com", "/"),
            ("ds_user_id", "12345", ".instagram.com", "/"),
            ("auth_token", "x-secret", ".x.com", "/"),
            ("unrelated", "nope", ".example.com", "/"),
        ],
    )
    monkeypatch.setattr(
        cookies,
        "_STATE",
        {"spec": "firefox:" + str(profile), "profile_dir": str(profile)},
    )

    ig = {c["name"]: c for c in cookies.get_cookies_for_domain("instagram.com")}
    assert ig["sessionid"]["value"] == "ig-secret"
    assert ig["sessionid"]["domain"] == ".instagram.com"
    assert ig["sessionid"]["path"] == "/"
    assert set(ig) == {"sessionid", "ds_user_id"}

    x_cookies = {c["name"]: c for c in x_module.get_cookies()}
    assert x_cookies["auth_token"]["value"] == "x-secret"
    assert x_cookies["auth_token"]["domain"] == ".x.com"


def test_get_cookies_for_domain_raises_without_profile(monkeypatch):
    monkeypatch.setattr(cookies, "_STATE", {"spec": None, "profile_dir": None})
    with pytest.raises(RuntimeError, match="No Firefox-family profile"):
        cookies.get_cookies_for_domain("instagram.com")


def test_require_instagram_session_names_profile_when_cookie_missing(
    monkeypatch, tmp_path
):
    profile = make_profile(
        tmp_path,
        "logged-out.default",
        [("other", "v", ".example.com", "/")],
    )
    monkeypatch.setattr(
        cookies,
        "_STATE",
        {"spec": "firefox:" + str(profile), "profile_dir": str(profile)},
    )
    with pytest.raises(RuntimeError, match=re.escape(str(profile))):
        cookies.require_instagram_session()


def test_require_instagram_session_passes_with_sessionid(monkeypatch, tmp_path):
    profile = make_profile(
        tmp_path,
        "logged-in.default",
        [("sessionid", "s", ".instagram.com", "/")],
    )
    monkeypatch.setattr(
        cookies,
        "_STATE",
        {"spec": "firefox:" + str(profile), "profile_dir": str(profile)},
    )
    cookies.require_instagram_session()


def test_needs_cookies_matches_only_cookie_hosts():
    assert cookies.needs_cookies("https://www.instagram.com/reel/abc/")
    assert cookies.needs_cookies("https://instagram.com/reel/abc/")
    assert cookies.needs_cookies("https://x.com/user/status/1")
    assert cookies.needs_cookies("https://mobile.twitter.com/user/status/2")
    assert cookies.needs_cookies("https://www.tiktok.com/@user/video/123")
    assert not cookies.needs_cookies("https://www.youtube.com/watch?v=1")
    assert not cookies.needs_cookies("https://youtu.be/abc")
    assert not cookies.needs_cookies("https://netflix.com/watch/1")
    assert not cookies.needs_cookies("not a url")


def test_is_x_url_matches_hosts():
    assert x_module.is_x_url("https://x.com/user/status/1")
    assert x_module.is_x_url("https://www.twitter.com/user/status/2")
    assert x_module.is_x_url("https://mobile.x.com/user/status/3")
    assert not x_module.is_x_url("https://netflix.com/watch/1")
    assert not x_module.is_x_url("https://youtube.com/watch?v=1")
