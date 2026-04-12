"""Tests for SearchIndex Phase 2: temporal reranking, superseded filtering."""

from __future__ import annotations

from pathlib import Path

import pytest

from agendum.store.learnings_store import LearningsStore
from agendum.store.search_index import SearchIndex


@pytest.fixture
def idx(tmp_root: Path) -> SearchIndex:
    index = SearchIndex(tmp_root)
    index.ensure_fresh()
    return index


@pytest.fixture
def learnings_store(tmp_root: Path) -> LearningsStore:
    return LearningsStore(tmp_root)


def test_temporal_rerank_scores_are_positive_after_flip(idx: SearchIndex, learnings_store: LearningsStore):
    """After temporal reranking, all scores must be positive (BM25 sign flip applied)."""
    learnings_store.add_learning("Python decorators are powerful tools for reuse.", tags=["python"])
    learnings_store.add_learning("Python context managers use dunder enter exit.", tags=["python"])
    idx.rebuild(incremental=False)

    results = idx.search("python decorators")
    assert len(results) > 0
    for r in results:
        assert r.score > 0, f"Expected positive score after rerank, got {r.score}"


def test_superseded_entry_excluded_from_search(idx: SearchIndex, learnings_store: LearningsStore):
    """Superseded entries must not appear in search results."""
    lid = learnings_store.add_learning("Deprecated caching strategy with memcached.", tags=["cache"])
    idx.rebuild(incremental=False)

    # Confirm it shows up before superseding
    results_before = idx.search("caching memcached")
    assert any(r.source_id == f"learning:{lid}" for r in results_before), "Entry should appear before superseding"

    # Supersede it
    learnings_store.supersede_learning(lid)
    idx.rebuild(incremental=False)

    results_after = idx.search("caching memcached")
    assert not any(r.source_id == f"learning:{lid}" for r in results_after), "Superseded entry should be absent"


def test_mark_superseded_sets_db_flag(idx: SearchIndex, learnings_store: LearningsStore):
    """_mark_superseded sets superseded=1 in the DB."""
    lid = learnings_store.add_learning("Old approach for database queries.", tags=["db"])
    idx.rebuild(incremental=False)

    entry_id = f"learning:{lid}"
    idx._mark_superseded(entry_id)

    conn = idx._connect()
    row = conn.execute("SELECT superseded FROM entries WHERE id = ?", (entry_id,)).fetchone()
    assert row is not None
    assert row[0] == 1


def test_brand_new_entry_no_timestamps_uses_365_fallback(idx: SearchIndex, learnings_store: LearningsStore):
    """Entries with no last_accessed and no created_at should use 365-day fallback without error."""
    # Add a learning (has created_at from frontmatter)
    lid = learnings_store.add_learning("Brand new learning with timestamps.", tags=["new"])
    idx.rebuild(incremental=False)

    # Manually wipe timestamps from DB to simulate missing data
    conn = idx._connect()
    entry_id = f"learning:{lid}"
    conn.execute("UPDATE entries SET last_accessed='', created_at='' WHERE id=?", (entry_id,))
    conn.commit()

    # Search should not raise and should return positive scores
    results = idx.search("brand new learning")
    assert len(results) > 0
    for r in results:
        assert r.score > 0


def test_recently_accessed_ranks_higher(idx: SearchIndex, learnings_store: LearningsStore):
    """A recently accessed entry should rank higher than a stale entry with identical BM25."""
    # Add two identical-content entries
    lid_fresh = learnings_store.add_learning("Unique phrase alpha bravo charlie.", tags=["test"])
    lid_stale = learnings_store.add_learning("Unique phrase alpha bravo charlie.", tags=["test"])
    idx.rebuild(incremental=False)

    # Touch the fresh entry to make it recently accessed
    idx.touch(f"learning:{lid_fresh}")
    # Wipe last_accessed on stale entry to make it cold
    conn = idx._connect()
    conn.execute(
        "UPDATE entries SET last_accessed='', created_at='' WHERE id=?",
        (f"learning:{lid_stale}",),
    )
    conn.commit()

    results = idx.search("unique phrase alpha bravo charlie")
    assert len(results) >= 2
    # Fresh (touched) entry should appear before stale one
    ids = [r.source_id for r in results]
    assert ids.index(f"learning:{lid_fresh}") < ids.index(f"learning:{lid_stale}"), (
        f"Fresh entry {lid_fresh} should rank before stale {lid_stale}, got order: {ids}"
    )


def test_rebuild_preserves_superseded_from_frontmatter(idx: SearchIndex, learnings_store: LearningsStore):
    """After a full rebuild, superseded=True in frontmatter is reflected in the DB."""
    lid = learnings_store.add_learning("Will be superseded before rebuild.", tags=["arch"])
    learnings_store.supersede_learning(lid)

    # Full rebuild reads frontmatter
    idx.rebuild(incremental=False)

    # Entry should be absent from search
    results = idx.search("superseded rebuild")
    assert not any(r.source_id == f"learning:{lid}" for r in results)

    # Confirm DB flag is set
    conn = idx._connect()
    row = conn.execute("SELECT superseded FROM entries WHERE id=?", (f"learning:{lid}",)).fetchone()
    assert row is not None
    assert row[0] == 1


# ── Phase 4 + 5 tests ────────────────────────────────────────────────────────


def test_topics_populate_entities_and_entry_entities(idx: SearchIndex, learnings_store: LearningsStore):
    """upsert_learning with topics should populate entities and entry_entities tables."""
    lid = learnings_store.add_learning(
        "Use JWT for auth.",
        tags=["auth"],
        topics=["JWT", "authentication", "session tokens"],
    )
    idx.rebuild(incremental=False)

    conn = idx._connect()
    entry_id = f"learning:{lid}"

    # All topics + tags should be entities
    entity_rows = conn.execute("SELECT name FROM entities ORDER BY name").fetchall()
    entity_names = {r[0] for r in entity_rows}
    assert "jwt" in entity_names
    assert "authentication" in entity_names
    assert "session tokens" in entity_names
    assert "auth" in entity_names

    # entry_entities rows should exist for this entry
    ee_count = conn.execute(
        "SELECT COUNT(*) FROM entry_entities WHERE entry_id = ?", (entry_id,)
    ).fetchone()[0]
    assert ee_count >= 4, f"Expected >=4 entity links, got {ee_count}"


def test_shared_topics_create_memory_link(idx: SearchIndex, learnings_store: LearningsStore):
    """Two learnings sharing 2+ topics should create a memory_links row with link_type='related'."""
    lid1 = learnings_store.add_learning(
        "Use JWT for auth in src/auth.py",
        tags=[],
        topics=["JWT", "authentication", "src/auth.py"],
    )
    lid2 = learnings_store.add_learning(
        "Switched from JWT to session cookies",
        tags=[],
        topics=["JWT", "authentication", "session cookies"],
    )
    idx.rebuild(incremental=False)

    conn = idx._connect()
    entry_id1 = f"learning:{lid1}"
    entry_id2 = f"learning:{lid2}"

    # At least one direction should have a link
    row = conn.execute("""
        SELECT source_id, target_id, link_type, weight FROM memory_links
        WHERE (source_id = ? AND target_id = ?) OR (source_id = ? AND target_id = ?)
    """, (entry_id1, entry_id2, entry_id2, entry_id1)).fetchone()
    assert row is not None, "Expected memory_links row for entries sharing 2+ topics"
    assert row["link_type"] == "related"
    assert row["weight"] >= 2.0


def test_graph_search_returns_linked_entries(idx: SearchIndex, learnings_store: LearningsStore):
    """_graph_search should return entries linked to seed IDs via memory_links."""
    lid1 = learnings_store.add_learning(
        "PostgreSQL connection pooling with asyncpg",
        tags=[],
        topics=["PostgreSQL", "asyncpg", "connection pooling"],
    )
    lid2 = learnings_store.add_learning(
        "asyncpg pool size should match CPU count",
        tags=[],
        topics=["asyncpg", "connection pooling", "performance"],
    )
    learnings_store.add_learning(
        "Completely unrelated topic about CSS styles",
        tags=["css"],
        topics=["css", "styles", "frontend"],
    )
    idx.rebuild(incremental=False)

    entry_id1 = f"learning:{lid1}"
    entry_id2 = f"learning:{lid2}"

    graph_results = idx._graph_search([entry_id1])
    result_ids = {r.id for r in graph_results}
    assert entry_id2 in result_ids, f"Expected {entry_id2} in graph expansion, got {result_ids}"


def test_event_at_preserved_through_upsert(idx: SearchIndex, learnings_store: LearningsStore):
    """event_at should be stored and returned in search results."""
    lid = learnings_store.add_learning(
        "Deploy to production on 2025-12-01",
        tags=["deploy"],
        event_at="2025-12-01T00:00:00+00:00",
    )
    idx.rebuild(incremental=False)

    conn = idx._connect()
    entry_id = f"learning:{lid}"
    row = conn.execute("SELECT event_at FROM entries WHERE id = ?", (entry_id,)).fetchone()
    assert row is not None
    assert row["event_at"] == "2025-12-01T00:00:00+00:00"

    results = idx.search("deploy production")
    matching = [r for r in results if r.id == entry_id]
    assert matching, "Entry with event_at should appear in search results"
    assert matching[0].event_at == "2025-12-01T00:00:00+00:00"


def test_importance_assigned_correctly(idx: SearchIndex, learnings_store: LearningsStore, tmp_root: Path):
    """Importance should be 3 for decisions, 2 for patterns, 2 for learning, 1 for board items."""
    # Write a memory decision
    memory_dir = tmp_root / "memory"
    memory_dir.mkdir(exist_ok=True)
    (memory_dir / "decisions.md").write_text("- Use PostgreSQL for persistence\n", encoding="utf-8")
    (memory_dir / "patterns.md").write_text("- Always pin dependency versions\n", encoding="utf-8")

    # Add a plain learning
    lid = learnings_store.add_learning("Some learning without error tags.", tags=["general"])
    # Add an error-tagged learning
    lid_error = learnings_store.add_learning("Caught null pointer in auth.", tags=["error", "auth"])

    idx.rebuild(incremental=False)

    conn = idx._connect()

    decision_row = conn.execute(
        "SELECT importance FROM entries WHERE source_type='memory' AND project='decisions' LIMIT 1"
    ).fetchone()
    assert decision_row is not None
    assert decision_row["importance"] == 3, f"decisions importance should be 3, got {decision_row['importance']}"

    pattern_row = conn.execute(
        "SELECT importance FROM entries WHERE source_type='memory' AND project='patterns' LIMIT 1"
    ).fetchone()
    assert pattern_row is not None
    assert pattern_row["importance"] == 2, f"patterns importance should be 2, got {pattern_row['importance']}"

    learning_row = conn.execute(
        "SELECT importance FROM entries WHERE id = ?", (f"learning:{lid}",)
    ).fetchone()
    assert learning_row is not None
    assert learning_row["importance"] == 2, f"plain learning importance should be 2, got {learning_row['importance']}"

    error_row = conn.execute(
        "SELECT importance FROM entries WHERE id = ?", (f"learning:{lid_error}",)
    ).fetchone()
    assert error_row is not None
    assert error_row["importance"] == 3, f"error-tagged learning importance should be 3, got {error_row['importance']}"


def test_importance_boost_affects_ranking(idx: SearchIndex, learnings_store: LearningsStore, tmp_root: Path):
    """A decision-level entry (importance=3) should rank above an equally-matched learning (importance=2)."""
    # Write a decision memory with the target phrase
    memory_dir = tmp_root / "memory"
    memory_dir.mkdir(exist_ok=True)
    (memory_dir / "decisions.md").write_text(
        "- cryptography key rotation policy for security\n", encoding="utf-8"
    )

    # Add a learning with the same phrase
    learnings_store.add_learning(
        "cryptography key rotation policy for security",
        tags=["security"],
    )

    idx.rebuild(incremental=False)

    # Wipe last_accessed + created_at on all entries to equalize recency
    conn = idx._connect()
    conn.execute("UPDATE entries SET last_accessed='', created_at=''")
    conn.commit()

    results = idx.search("cryptography key rotation")
    assert len(results) >= 2, f"Expected at least 2 results, got {len(results)}"

    # Find decision and learning in results
    decision_result = next((r for r in results if r.source_type == "memory" and r.project == "decisions"), None)
    learning_result = next((r for r in results if r.source_type == "learning"), None)
    assert decision_result is not None, "Decision entry should appear in results"
    assert learning_result is not None, "Learning entry should appear in results"
    assert results.index(decision_result) < results.index(learning_result), (
        f"Decision (importance=3) should rank above learning (importance=2), "
        f"decision at {results.index(decision_result)}, learning at {results.index(learning_result)}"
    )


# ── Phase 6: get_links, find_contradiction_candidates, structured formatting ──


def test_get_links_returns_linked_entries(idx: SearchIndex, learnings_store: LearningsStore):
    """get_links returns both directions of links created by shared topics."""
    learnings_store.add_learning("Use Redis for caching", tags=["infra"], topics=["redis", "caching", "performance"])
    learnings_store.add_learning("Redis cluster setup guide", tags=["infra"], topics=["redis", "caching", "cluster"])
    idx.rebuild(incremental=False)

    # Find the IDs
    conn = idx._connect()
    rows = conn.execute("SELECT id FROM entries WHERE source_type='learning'").fetchall()
    ids = [r["id"] for r in rows]
    assert len(ids) == 2

    links_a = idx.get_links(ids[0])
    links_b = idx.get_links(ids[1])
    # Both should link to each other
    assert any(lid == ids[1] for lid, _ in links_a), f"Entry A should link to B. Links: {links_a}"
    assert any(lid == ids[0] for lid, _ in links_b), f"Entry B should link to A. Links: {links_b}"
    # Link type should be 'related'
    assert all(lt == "related" for _, lt in links_a)


def test_find_contradiction_candidates(idx: SearchIndex, learnings_store: LearningsStore):
    """Entries sharing 3+ entities with different event_at should be flagged as contradictions."""
    learnings_store.add_learning(
        "Use JWT tokens for auth",
        topics=["jwt", "authentication", "tokens", "security"],
        event_at="2025-06-01",
    )
    learnings_store.add_learning(
        "Switch to session cookies for auth",
        topics=["session", "authentication", "tokens", "security"],
        event_at="2025-12-01",
    )
    idx.rebuild(incremental=False)

    candidates = idx.find_contradiction_candidates(min_shared=3)
    assert len(candidates) >= 1, f"Expected at least 1 contradiction candidate, got {candidates}"
    id_a, id_b, shared = candidates[0]
    assert shared >= 3


def test_find_contradiction_candidates_ignores_same_event_at(idx: SearchIndex, learnings_store: LearningsStore):
    """Entries with same event_at should NOT be flagged as contradictions."""
    learnings_store.add_learning(
        "Use JWT for API auth",
        topics=["jwt", "api", "authentication", "tokens"],
        event_at="2025-06-01",
    )
    learnings_store.add_learning(
        "JWT requires HTTPS for token security",
        topics=["jwt", "https", "authentication", "tokens"],
        event_at="2025-06-01",
    )
    idx.rebuild(incremental=False)

    candidates = idx.find_contradiction_candidates(min_shared=3)
    assert len(candidates) == 0, f"Same event_at should not be flagged: {candidates}"


def test_memory_links_cleanup_on_reindex(idx: SearchIndex, learnings_store: LearningsStore, tmp_root: Path):
    """Re-indexing a memory scope should clean up stale memory_links."""
    memory_dir = tmp_root / "memory"
    memory_dir.mkdir(exist_ok=True)
    (memory_dir / "decisions.md").write_text("- Use PostgreSQL for persistence\n- Use Redis for caching\n")
    idx.rebuild(incremental=False)

    # Now rewrite the file with different content
    (memory_dir / "decisions.md").write_text("- Use MySQL instead of PostgreSQL\n")
    idx.rebuild(incremental=False)

    conn = idx._connect()
    # Old memory:decisions:1 entry should not exist
    row = conn.execute("SELECT COUNT(*) as c FROM entries WHERE id = 'memory:decisions:1'").fetchone()
    assert row["c"] == 0
    # No orphaned entry_entities for old entries
    orphans = conn.execute("""
        SELECT COUNT(*) as c FROM entry_entities
        WHERE entry_id NOT IN (SELECT id FROM entries)
    """).fetchone()
    assert orphans["c"] == 0
