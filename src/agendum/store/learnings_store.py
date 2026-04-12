"""Learnings store: global and project-scoped learnings stored as Markdown files."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import frontmatter

from agendum.store import sanitize_name
from agendum.store.locking import atomic_write, get_lock, next_sequential_id


class LearningsStore:
    """File-based learnings storage.

    Global: .agendum/learnings/
    Project-scoped: .agendum/projects/<project>/learnings/
    """

    def __init__(self, root: Path):
        self.root = root
        self.learnings_dir = root / "learnings"

    def _ensure_dir(self) -> None:
        self.learnings_dir.mkdir(parents=True, exist_ok=True)

    def _next_id(self) -> str:
        return next_sequential_id(self.learnings_dir, "learning", "md")

    def _project_learnings_dir(self, project: str) -> Path:
        return self.root / "projects" / sanitize_name(project) / "learnings"

    def add_learning(
        self,
        content: str,
        tags: list[str] | None = None,
        source_project: str | None = None,
        project: str | None = None,
        topics: list[str] | None = None,
        event_at: str = "",
    ) -> str:
        """Add a new learning. If project is given, store project-scoped. Otherwise global."""
        if project:
            target_dir = self._project_learnings_dir(project)
        else:
            target_dir = self.learnings_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        learning_id = next_sequential_id(target_dir, "learning", "md")
        path = target_dir / f"{learning_id}.md"

        meta: dict = {
            "id": learning_id,
            "tags": tags or [],
            "created": datetime.now(UTC).isoformat(),
        }
        if source_project:
            meta["source_project"] = source_project
        topics_list = topics or []
        if topics_list:
            meta["topics"] = topics_list
        if event_at:
            meta["event_at"] = event_at

        post = frontmatter.Post(content, **meta)
        text = frontmatter.dumps(post)

        with get_lock(path):
            atomic_write(path, text)

        return learning_id

    def touch_learning(self, learning_id: str, project: str | None = None) -> None:
        """Update last_accessed timestamp and increment access_count in frontmatter."""
        target_dir = self._project_learnings_dir(project) if project else self.learnings_dir
        path = target_dir / f"{learning_id}.md"
        if not path.exists():
            return
        post = frontmatter.load(str(path))
        post.metadata["last_accessed"] = datetime.now(UTC).isoformat()
        post.metadata["access_count"] = post.metadata.get("access_count", 0) + 1
        text = frontmatter.dumps(post)
        with get_lock(path):
            atomic_write(path, text)

    def supersede_learning(
        self,
        learning_id: str,
        project: str | None = None,
        superseded_by: str | None = None,
    ) -> None:
        """Mark a learning as superseded in its frontmatter."""
        target_dir = self._project_learnings_dir(project) if project else self.learnings_dir
        path = target_dir / f"{learning_id}.md"
        if not path.exists():
            return
        post = frontmatter.load(str(path))
        post.metadata["superseded"] = True
        if superseded_by is not None:
            post.metadata["superseded_by"] = superseded_by
        text = frontmatter.dumps(post)
        with get_lock(path):
            atomic_write(path, text)

    @staticmethod
    def _list_from_dir(
        directory: Path,
        tag: str | None = None,
        include_superseded: bool = False,
    ) -> list[dict]:
        """List learnings from a given directory, optionally filtered by tag."""
        if not directory.exists():
            return []

        results = []
        for path in sorted(directory.glob("learning-*.md")):
            post = frontmatter.load(str(path))
            meta = dict(post.metadata)
            if not include_superseded and meta.get("superseded", False):
                continue
            tags = meta.get("tags", [])
            if tag and tag not in tags:
                continue
            results.append(
                {
                    "id": meta.get("id", path.stem),
                    "tags": tags,
                    "source_project": meta.get("source_project"),
                    "created": meta.get("created"),
                    "content": post.content,
                    "last_accessed": meta.get("last_accessed", ""),
                    "access_count": meta.get("access_count", 0),
                    "superseded": meta.get("superseded", False),
                }
            )
        return results

    def list_learnings(self, tag: str | None = None, include_superseded: bool = False) -> list[dict]:
        """List all global learnings, optionally filtered by tag."""
        return self._list_from_dir(self.learnings_dir, tag, include_superseded=include_superseded)

    def search_learnings(self, query: str) -> list[dict]:
        """Search global learnings by content substring (case-insensitive)."""
        query_lower = query.lower()
        results = []
        for learning in self.list_learnings():
            content = learning.get("content", "")
            tags_str = " ".join(learning.get("tags", []))
            if query_lower in content.lower() or query_lower in tags_str.lower():
                results.append(learning)
        return results

    def list_project_learnings(
        self, project: str, tag: str | None = None, include_superseded: bool = False
    ) -> list[dict]:
        """List learnings for a specific project."""
        proj_dir = self._project_learnings_dir(project)
        return self._list_from_dir(proj_dir, tag, include_superseded=include_superseded)

    def search_project_learnings(self, project: str, query: str) -> list[dict]:
        """Search project-specific learnings by content substring (case-insensitive)."""
        query_lower = query.lower()
        results = []
        for learning in self.list_project_learnings(project):
            content = learning.get("content", "")
            tags_str = " ".join(learning.get("tags", []))
            if query_lower in content.lower() or query_lower in tags_str.lower():
                results.append(learning)
        return results
