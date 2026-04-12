"""Tests for LearningsStore."""

from __future__ import annotations

from pathlib import Path

import pytest

from agendum.store.learnings_store import LearningsStore


@pytest.fixture
def store(tmp_root: Path) -> LearningsStore:
    return LearningsStore(tmp_root)


def test_add_learning(store: LearningsStore):
    lid = store.add_learning("Always run tests before committing.", tags=["workflow"], source_project="myproj")
    assert lid == "learning-001"

    learnings = store.list_learnings()
    assert len(learnings) == 1
    assert learnings[0]["id"] == "learning-001"
    assert learnings[0]["content"] == "Always run tests before committing."
    assert learnings[0]["tags"] == ["workflow"]
    assert learnings[0]["source_project"] == "myproj"


def test_list_learnings(store: LearningsStore):
    store.add_learning("Learning A", tags=["a"])
    store.add_learning("Learning B", tags=["b"])
    store.add_learning("Learning C", tags=["a", "c"])

    all_learnings = store.list_learnings()
    assert len(all_learnings) == 3


def test_list_by_tag(store: LearningsStore):
    store.add_learning("Learning A", tags=["a"])
    store.add_learning("Learning B", tags=["b"])
    store.add_learning("Learning C", tags=["a", "c"])

    filtered = store.list_learnings(tag="a")
    assert len(filtered) == 2
    ids = {entry["id"] for entry in filtered}
    assert "learning-001" in ids
    assert "learning-003" in ids


def test_search_learnings(store: LearningsStore):
    store.add_learning("Use atomic writes for safety.", tags=["io"])
    store.add_learning("Pydantic v2 uses model_validate.", tags=["pydantic"])
    store.add_learning("Atomic operations prevent corruption.", tags=["io"])

    results = store.search_learnings("atomic")
    assert len(results) == 2

    results = store.search_learnings("pydantic")
    assert len(results) == 1  # matches content and tag of same learning


# ── Phase 2 additions ───────────────────────────────────────────────────


def test_touch_learning_increments_access_count(store: LearningsStore):
    lid = store.add_learning("Touch me.", tags=["test"])
    store.touch_learning(lid)
    store.touch_learning(lid)

    learnings = store.list_learnings()
    assert len(learnings) == 1
    assert learnings[0]["access_count"] == 2
    assert learnings[0]["last_accessed"] != ""


def test_touch_learning_sets_last_accessed(store: LearningsStore):
    lid = store.add_learning("Timestamps matter.", tags=[])
    store.touch_learning(lid)

    learnings = store.list_learnings()
    assert learnings[0]["last_accessed"] != ""


def test_touch_learning_nonexistent_is_noop(store: LearningsStore):
    # Should not raise
    store.touch_learning("learning-999")


def test_supersede_learning_sets_flag(store: LearningsStore):
    lid = store.add_learning("Old approach.", tags=["arch"])
    store.supersede_learning(lid)

    # Superseded entries excluded by default
    results = store.list_learnings()
    assert len(results) == 0


def test_supersede_learning_with_reason(store: LearningsStore):
    lid = store.add_learning("Old auth approach.", tags=["auth"])
    store.supersede_learning(lid, superseded_by="learning-002")

    # Reload with include_superseded=True
    results = store.list_learnings(include_superseded=True)
    assert len(results) == 1
    assert results[0]["superseded"] is True


def test_list_from_dir_filters_superseded_by_default(store: LearningsStore):
    store.add_learning("Active learning.", tags=[])
    lid2 = store.add_learning("Superseded learning.", tags=[])
    store.supersede_learning(lid2)

    active = store.list_learnings()
    assert len(active) == 1
    assert active[0]["content"] == "Active learning."


def test_list_from_dir_include_superseded(store: LearningsStore):
    store.add_learning("Active learning.", tags=[])
    lid2 = store.add_learning("Superseded learning.", tags=[])
    store.supersede_learning(lid2)

    all_results = store.list_learnings(include_superseded=True)
    assert len(all_results) == 2


def test_list_learnings_returns_temporal_fields(store: LearningsStore):
    store.add_learning("Field check.", tags=[])
    results = store.list_learnings()
    assert "last_accessed" in results[0]
    assert "access_count" in results[0]
    assert "superseded" in results[0]
