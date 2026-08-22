import sys

import cache
import search


def test_chunk_text_short_input_is_single_chunk():
    assert search.chunk_text("hello world") == ["hello world"]
    assert search.chunk_text("   ") == []


def test_chunk_text_long_input_chunks_with_overlap():
    text = "".join(str(i % 10) for i in range(5000))
    chunks = search.chunk_text(text)
    assert len(chunks) >= 3
    for chunk in chunks[:-1]:
        assert len(chunk) == search.CHUNK_SIZE
    # overlap: the tail of one chunk reappears at the head of the next
    tail = chunks[0][-search.CHUNK_OVERLAP:]
    assert chunks[1].startswith(tail)


def test_trim_snippet_collapses_whitespace_and_cuts_on_word_boundary():
    assert search.trim_snippet("  a\n\tb  c ") == "a b c"
    long = " ".join(f"w{i}" for i in range(200))
    trimmed = search.trim_snippet(long, limit=50)
    assert trimmed.endswith("...")
    body = trimmed[: -len("...")]
    assert len(body) <= 50
    # no mid-word cut: the last kept word must be complete
    last_kept = body.rsplit(" ", 1)[-1]
    assert (" " + last_kept + " ") in (" " + long + " ")


def _seed_posts(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    cache.cache_set(
        "https://example.com/ai-tools",
        content="An AI coding assistant that edits whole repos.",
        source="youtube",
        creator="dev",
        tags=["ai", "coding"],
    )
    cache.cache_set(
        "https://example.com/garden",
        content="Tomato trellising tips for a small balcony garden.",
        source="instagram",
        creator="grower",
        tags=["plants"],
    )


def test_hybrid_search_merges_fts_and_semantic_with_rrf(monkeypatch, tmp_path):
    _seed_posts(monkeypatch, tmp_path)

    def fake_keyword(query, limit=20, folder_id=None):
        return [
            {
                "url": "https://example.com/ai-tools",
                "snippet": "<mark>AI</mark> <mark>coding</mark> assistant",
                "creator": "dev",
                "tags": ["ai", "coding"],
                "score": -1.5,
            },
            {
                "url": "https://example.com/garden",
                "snippet": "unrelated but token overlap",
                "creator": "grower",
                "tags": ["plants"],
                "score": -0.2,
            },
        ]

    def fake_semantic(query, limit=20, folder_id=None):
        return [
            {
                "url": "https://example.com/ai-tools",
                "source": "youtube",
                "creator": "dev",
                "tags": ["ai", "coding"],
                "score": 0.11,
                "snippet": "semantic chunk about ai coding",
            },
            {
                "url": "https://example.com/garden",
                "source": "instagram",
                "creator": "grower",
                "tags": ["plants"],
                "score": 0.42,
                "snippet": "garden chunk snippet",
            },
            {
                "url": "https://example.com/semantic-only",
                "source": "",
                "creator": "",
                "tags": [],
                "score": 0.5,
                "snippet": "only reachable through vector search",
            },
        ]

    monkeypatch.setattr(search, "keyword_search", fake_keyword)
    monkeypatch.setattr(search, "semantic_search", fake_semantic)
    monkeypatch.setattr(search, "semantic_ready", lambda: (True, ""))

    results = search.hybrid_search("anything", limit=10)

    # RRF: top in both lists beats top-in-one/rank-2-in-the-other.
    # ai-tools = 1/(60+1) + 1/(60+1), garden = 1/(60+2) + 1/(60+2)
    expected_ai = round(2 / 61, 6)
    expected_garden = round(2 / 62, 6)
    by_url = {r["url"]: r for r in results}
    assert by_url["https://example.com/ai-tools"]["score"] == expected_ai
    assert by_url["https://example.com/garden"]["score"] == expected_garden
    assert results[0]["url"] == "https://example.com/ai-tools"

    # FTS snippet wins over the semantic chunk snippet
    assert by_url["https://example.com/ai-tools"]["snippet"].startswith("<mark>")
    assert by_url["https://example.com/garden"]["snippet"] == \
        "unrelated but token overlap"
    # semantic-only hits surface with their chunk snippet
    assert by_url["https://example.com/semantic-only"]["snippet"] == \
        "only reachable through vector search"


def test_hybrid_search_degrades_to_fts_without_semantic(monkeypatch, tmp_path):
    _seed_posts(monkeypatch, tmp_path)

    def fail_semantic(query, limit=20):
        raise AssertionError("semantic path must not run when unavailable")

    monkeypatch.setattr(search, "keyword_search", search.keyword_search)
    monkeypatch.setattr(search, "semantic_search", fail_semantic)
    monkeypatch.setattr(search, "semantic_ready", lambda: (False, "no model"))

    results = search.hybrid_search("tomato", limit=5)
    assert [r["url"] for r in results] == ["https://example.com/garden"]
    assert "tomato" in results[0]["snippet"].lower()


def test_hybrid_search_empty_query_returns_empty_list(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    assert search.hybrid_search("   ") == []


def test_end_to_end_hybrid_with_fake_embeddings(monkeypatch, tmp_path, fake_embeddings):
    _seed_posts(monkeypatch, tmp_path)

    report = search.index_embeddings()
    assert report["available"] is True
    assert report["indexed"] == 2
    assert report["chunks"] == 2

    # unchanged rows are skipped on a second pass
    again = search.index_embeddings()
    assert again["indexed"] == 0
    assert again["skipped"] == 2

    sem = search.semantic_search("ai coding assistant", limit=5)
    assert sem, "expected semantic hits"
    assert sem[0]["url"] == "https://example.com/ai-tools"
    assert 0 <= sem[0]["score"] <= 2
    assert len(sem[0]["snippet"]) <= search.SNIPPET_CHARS
    assert sem[0]["source"] == "youtube"
    assert sem[0]["tags"] == ["ai", "coding"]

    hybrid = search.hybrid_search("ai coding", limit=5)
    urls = [r["url"] for r in hybrid]
    assert "https://example.com/ai-tools" in urls
    top = hybrid[0]
    assert set(top) == {
        "url", "source", "creator", "tags", "score", "snippet", "folders"
    }
    assert len(top["snippet"]) <= search.SNIPPET_CHARS + 3


def test_reindex_reports_degradation_when_sqlite_vec_missing(monkeypatch, tmp_path, fake_embeddings):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    cache.cache_set("https://example.com/x", content="some content")
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    # force table creation to retry under the patched import state
    cache.get_connection().close()

    report = search.reindex_search()
    assert report["semantic_available"] is False
    assert "sqlite-vec" in report["reason"]


def test_index_embeddings_reports_missing_model(monkeypatch, tmp_path):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    import embeddings

    cache.cache_set("https://example.com/x", content="some content")
    monkeypatch.setattr(embeddings, "embed_texts", lambda texts: None)
    monkeypatch.setattr(embeddings, "embed_query", lambda query: None)

    report = search.index_embeddings()
    assert report["available"] is False
    assert report["reason"]

    ready, reason = search.semantic_ready()
    assert ready is False
    assert reason


def test_semantic_stack_unavailable_when_sentence_transformers_missing(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("REEL_WATCHER_CACHE", str(tmp_path / "transcripts.db"))
    import embeddings

    embeddings.reset_model()
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    try:
        ready, reason = search.semantic_ready()
        assert ready is False
        assert reason
        assert search.semantic_search("anything") == []

        results = search.hybrid_search("anything")
        assert isinstance(results, list)
    finally:
        embeddings.reset_model()
