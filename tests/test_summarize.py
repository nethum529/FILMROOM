"""Summarizer tests. The claude CLI is always faked; no network."""

import json

import pytest

import cache
import summarize


@pytest.fixture
def temp_cache(monkeypatch, tmp_path):
    db_path = tmp_path / "transcripts.db"
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(db_path))
    return db_path


@pytest.fixture
def cli_calls(monkeypatch):
    """Fake the CLI, counting invocations, returning fixed JSON."""
    calls = {"n": 0}
    # Re-enable the CLI path (conftest forces it off) with a fake binary.
    monkeypatch.setenv("FILMROOM_SUMMARY_CLI", "1")
    monkeypatch.setattr(summarize.shutil, "which", lambda name: "/fake/claude")

    def fake_run_cli(prompt):
        calls["n"] += 1
        calls["prompt"] = prompt
        return json.dumps({
            "summary": "A creator explains how to bake sourdough.",
            "key_points": ["Mix flour and water", "Wait 24 hours",
                           "Bake at 230C", "Extra point",
                           "Point beyond the cap", "One more"],
            "quotes": ["Wait 24 hours", "NOT IN THE SOURCE TEXT"],
        })

    monkeypatch.setattr(summarize, "_run_cli", fake_run_cli)
    return calls


def test_extractive_fallback_marks_low_confidence(temp_cache):
    result, confidence = summarize.summarize_content(
        "caption with a sentence. And another one!",
        "[low confidence] mumbled transcript. Second sentence.",
    )
    assert confidence == "low"
    # The [low confidence] marker is stripped, not quoted as content.
    assert all("low confidence" not in q for q in result["quotes"])
    assert result["summary"]
    assert result["key_points"]


def test_cli_summary_high_confidence_and_structural_caps(cli_calls, temp_cache):
    result, confidence = summarize.summarize_content(
        "caption", "transcript saying Wait 24 hours")
    assert confidence == "high"
    assert len(result["key_points"]) == 5  # KEY_POINTS_MAX
    # Quotes are verbatim: the invented one is dropped.
    assert result["quotes"] == ["Wait 24 hours"]
    # Prompt travels through stdin with all three inputs present.
    assert "CAPTION:" in cli_calls["prompt"]


def test_unparseable_cli_output_falls_back(monkeypatch, temp_cache):
    monkeypatch.setattr(summarize, "_run_cli", lambda prompt: "no json here")
    result, confidence = summarize.summarize_content(
        "", "a real transcript sentence. Another follows.")
    assert confidence == "low"
    assert result["summary"].startswith("a real transcript sentence")


def test_missing_cli_binary_falls_back(monkeypatch, temp_cache):
    monkeypatch.setattr(summarize.shutil, "which", lambda name: None)
    result, confidence = summarize.summarize_content("", "words here.")
    assert confidence == "low" and result["summary"] == "words here."


def test_result_memoized_on_content_hash(cli_calls, temp_cache):
    first, conf1 = summarize.summarize_content("cap", "transcript", "vision")
    second, conf2 = summarize.summarize_content("cap", "transcript", "vision")
    assert cli_calls["n"] == 1
    assert (first, conf1) == (second, conf2)


def test_changed_content_resummarizes(cli_calls, temp_cache):
    summarize.summarize_content("cap", "one")
    summarize.summarize_content("cap", "two")
    assert cli_calls["n"] == 2


def test_empty_inputs_never_call_cli(cli_calls, temp_cache):
    result, confidence = summarize.summarize_content("", "", "")
    assert cli_calls["n"] == 0
    assert confidence == "low"
    assert result == {"summary": "", "key_points": [], "quotes": []}


def test_summarize_cached_post_stores_row_and_skips_unchanged(
    cli_calls, temp_cache
):
    cache.cache_set("u", content="c", caption="cap", transcript="tr")
    assert summarize.summarize_cached_post("u") is True

    post = cache.cache_get("u")
    assert post["confidence"] == "high"
    assert "sourdough" in post["summary"]
    assert post["key_points"][0] == "Mix flour and water"

    # Same content: no second CLI call even when forced through again.
    before = cli_calls["n"]
    assert summarize.summarize_cached_post("u") is True
    assert cli_calls["n"] == before


def test_summarize_cached_post_never_raises(monkeypatch, temp_cache):
    def boom(*args, **kwargs):
        raise RuntimeError("db gone")

    monkeypatch.setattr(cache, "update_summary", boom)
    cache.cache_set("u", content="c", caption="cap", transcript="tr")
    assert summarize.summarize_cached_post("u") is False
    # Missing row also lands here without raising.
    assert summarize.summarize_cached_post("missing") is False


def test_summary_cap_enforced_at_generation(monkeypatch, temp_cache):
    long_text = ". ".join(f"Sentence number {i} keeps going" for i in range(60))
    monkeypatch.setattr(summarize, "_run_cli",
                        lambda prompt: json.dumps({"summary": "x" * 5000}))
    result, _ = summarize.summarize_content("", long_text)
    assert len(result["summary"]) <= 600
