from types import SimpleNamespace
from unittest.mock import patch

import cache
import server


def _completed(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


def test_get_post_info_returns_structured_metadata_from_ytdlp():
    url = "https://www.instagram.com/reel/metadata/"
    stdout = (
        "creator_name\t20260703\t1840000\t53000\t42\t"
        "https://www.instagram.com/reel/canonical/\n"
    )

    with patch.object(server.subprocess, "run", return_value=_completed(stdout)) as run:
        assert server.get_post_info(url) == {
            "url": url,
            "canonical_url": "https://www.instagram.com/reel/canonical/",
            "creator": "creator_name",
            "posted": "2026-07-03",
            "views": 1840000,
            "likes": 53000,
            "duration_seconds": 42,
        }

    cmd = run.call_args.args[0]
    assert cmd[-3:] == ["--print", server._POST_INFO_FORMAT, url]


def test_get_post_info_returns_empty_dict_when_ytdlp_fails():
    with patch.object(
        server.subprocess,
        "run",
        return_value=_completed(stderr="download failed", returncode=1),
    ):
        assert server.get_post_info("https://example.com/post") == {}


def test_get_post_info_returns_empty_dict_when_ytdlp_is_unavailable():
    with patch.object(server.subprocess, "run", side_effect=OSError("missing")):
        assert server.get_post_info("https://example.com/post") == {}


def test_get_post_info_converts_missing_numeric_fields_to_none():
    stdout = "creator\tNA\tNA\t\tNone\tNA\n"

    with patch.object(server.subprocess, "run", return_value=_completed(stdout)):
        assert server.get_post_info("https://example.com/post") == {
            "url": "https://example.com/post",
            "canonical_url": None,
            "creator": "creator",
            "posted": None,
            "views": None,
            "likes": None,
            "duration_seconds": None,
        }


def test_get_post_info_returns_empty_dict_for_malformed_output():
    with patch.object(
        server.subprocess,
        "run",
        return_value=_completed("creator\t20260703\n"),
    ):
        assert server.get_post_info("https://example.com/post") == {}


def test_get_transcripts_from_page_adds_metadata_to_each_result(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    urls = ["https://example.com/one", "https://example.com/two"]
    monkeypatch.setattr(server, "_list_videos_from_page", lambda url: urls)
    monkeypatch.setattr(
        server,
        "get_transcript",
        lambda url, lang="en": f"content for {url.rsplit('/', 1)[-1]}",
    )

    post_info = {
        "https://example.com/one": {
            "url": "https://example.com/one",
            "canonical_url": "https://example.com/canonical-one",
            "creator": "one_creator",
            "posted": "2026-07-03",
            "views": 100,
            "likes": 10,
            "duration_seconds": 30,
        },
        "https://example.com/two": {
            "url": "https://example.com/two",
            "canonical_url": "https://example.com/canonical-two",
            "creator": "two_creator",
            "posted": "2026-07-02",
            "views": 200,
            "likes": 20,
            "duration_seconds": 60,
        },
    }
    monkeypatch.setattr(server, "_get_post_info", lambda url: post_info[url])

    assert server.get_transcripts_from_page("https://example.com/page") == [
        {
            "url": "https://example.com/one",
            "content": "content for one",
            "canonical_url": "https://example.com/canonical-one",
            "creator": "one_creator",
            "posted": "2026-07-03",
            "views": 100,
            "likes": 10,
            "duration_seconds": 30,
        },
        {
            "url": "https://example.com/two",
            "content": "content for two",
            "canonical_url": "https://example.com/canonical-two",
            "creator": "two_creator",
            "posted": "2026-07-02",
            "views": 200,
            "likes": 20,
            "duration_seconds": 60,
        },
    ]


def test_get_transcripts_from_page_prefers_cached_metadata(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    url = "https://example.com/cached"
    cache.cache_set(
        url,
        content="cached content",
        creator="cached_creator",
        posted_at="2026-07-03",
        view_count=111,
        like_count=22,
        duration_seconds=33,
        canonical_url="https://example.com/canonical-cached",
    )
    monkeypatch.setattr(server, "_list_videos_from_page", lambda _url: [url])
    monkeypatch.setattr(server, "get_transcript", lambda _url, lang="en": "cached content")

    with patch.object(server, "_get_post_info") as get_post_info:
        assert server.get_transcripts_from_page("https://example.com/page") == [
            {
                "url": url,
                "content": "cached content",
                "canonical_url": "https://example.com/canonical-cached",
                "creator": "cached_creator",
                "posted": "2026-07-03",
                "views": 111,
                "likes": 22,
                "duration_seconds": 33,
            }
        ]

    get_post_info.assert_not_called()


def test_get_transcripts_from_page_keeps_metadata_when_transcript_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    url = "https://example.com/bad-transcript"
    monkeypatch.setattr(server, "_list_videos_from_page", lambda _url: [url])

    def fail_transcript(_url, lang="en"):
        raise RuntimeError("transcript failed")

    monkeypatch.setattr(server, "get_transcript", fail_transcript)
    monkeypatch.setattr(
        server,
        "_get_post_info",
        lambda _url: {
            "url": url,
            "canonical_url": "https://example.com/canonical",
            "creator": "creator",
            "posted": "2026-07-03",
            "views": 123,
            "likes": 45,
            "duration_seconds": 67,
        },
    )

    assert server.get_transcripts_from_page("https://example.com/page") == [
        {
            "url": url,
            "content": "[error: transcript failed]",
            "canonical_url": "https://example.com/canonical",
            "creator": "creator",
            "posted": "2026-07-03",
            "views": 123,
            "likes": 45,
            "duration_seconds": 67,
        }
    ]
