"""Tests for SearchIndex Phase 2: temporal reranking, superseded filtering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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


def test_temporal_rerank_scores_are_positive_after_flip(idx: SearchIndex, tmp_root: Path, learnings_store: LearningsStore):
    """After temporal reranking, all scores must be positive (BM25 sign flip applied)."""
    learnings_store.add_learning("Python decorators are powerful tools for reuse.", tags=["python"])
    learnings_store.add_learning("Python context managers use dunder enter exit.", tags=["python"])
    idx.rebuild(incremental=False)

    results = idx.search("python decorators")
    assert len(results) > 0
    for r in results:
        assert r.score > 0, f"Expected positive score after rerank, got {r.score}"


def test_superseded_entry_excluded_from_search(idx: SearchIndex, tmp_root: Path, learnings_store: LearningsStore):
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


def test_mark_superseded_sets_db_flag(idx: SearchIndex, tmp_root: Path, learnings_store: LearningsStore):
    """_mark_superseded sets superseded=1 in the DB."""
    lid = learnings_store.add_learning("Old approach for database queries.", tags=["db"])
    idx.rebuild(incremental=False)

    entry_id = f"learning:{lid}"
    idx._mark_superseded(entry_id)

    conn = idx._connect()
    row = conn.execute("SELECT superseded FROM entries WHERE id = ?", (entry_id,)).fetchone()
    assert row is not None
    assert row[0] == 1


def test_brand_new_entry_no_timestamps_uses_365_fallback(idx: SearchIndex, tmp_root: Path, learnings_store: LearningsStore):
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


def test_recently_accessed_ranks_higher(idx: SearchIndex, tmp_root: Path, learnings_store: LearningsStore):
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


def test_rebuild_preserves_superseded_from_frontmatter(idx: SearchIndex, tmp_root: Path, learnings_store: LearningsStore):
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
    row = conn.execute(
        "SELECT superseded FROM entries WHERE id=?", (f"learning:{lid}",)
    ).fetchone()
    assert row is not None
    assert row[0] == 1
