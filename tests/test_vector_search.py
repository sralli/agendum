"""Tests for optional vector search via fastembed + sqlite-vec.

Gated with pytest.importorskip — skipped (not failed) when deps not installed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastembed")
pytest.importorskip("sqlite_vec")

from agendum.store.learnings_store import LearningsStore  # noqa: E402
from agendum.store.search_index import SearchIndex  # noqa: E402


@pytest.fixture
def learnings_store(tmp_root: Path) -> LearningsStore:
    return LearningsStore(tmp_root)


def test_vec_available(tmp_root: Path) -> None:
    idx = SearchIndex(tmp_root)
    idx._connect()
    assert idx._vec_available is True


def test_semantic_search_finds_similar(tmp_root: Path, learnings_store: LearningsStore) -> None:
    """Semantic query 'database optimization' finds entry about query performance."""
    learnings_store.add_learning(
        "Use EXPLAIN ANALYZE to optimize slow SQL queries.", tags=["db"]
    )
    idx = SearchIndex(tmp_root)
    idx.rebuild(incremental=False)
    results = idx.search("database optimization")
    assert len(results) > 0
    contents = [r.content for r in results]
    assert any("SQL" in c or "query" in c.lower() for c in contents)


def test_close_resets_vec_available(tmp_root: Path) -> None:
    idx = SearchIndex(tmp_root)
    idx._connect()
    assert idx._vec_available is True
    idx.close()
    assert idx._vec_available is False


def test_rebuild_populates_vec_table(tmp_root: Path, learnings_store: LearningsStore) -> None:
    """rebuild() must populate entries_vec, not just upsert_learning()."""
    learnings_store.add_learning("Redis caching reduces DB load.", tags=["cache"])
    idx = SearchIndex(tmp_root)
    idx.rebuild(incremental=False)
    conn = idx._connect()
    count = conn.execute("SELECT count(*) FROM entries_vec").fetchone()[0]
    assert count > 0
