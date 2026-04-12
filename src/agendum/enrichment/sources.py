"""Concrete context sources for the enrichment pipeline."""

from __future__ import annotations

from pathlib import Path

from agendum.models import BoardItem, TaskStatus, WorkPackage
from agendum.store.search_index import SearchIndex


class ProjectRulesSource:
    """Reads CLAUDE.md or AGENTS.md from the project's git root."""

    name = "project_rules"

    def __init__(self, agendum_root: Path, max_chars: int = 3000):
        self._root = agendum_root
        self._max_chars = max_chars

    def enrich(self, package: WorkPackage, item: BoardItem, project: str) -> WorkPackage:
        git_root = _find_git_root(self._root)
        if not git_root:
            return package

        content = ""
        source_path = ""
        for filename in ("CLAUDE.md", "AGENTS.md"):
            path = git_root / filename
            if path.exists():
                with path.open(errors="replace") as f:
                    content = f.read(self._max_chars)
                source_path = str(path)
                break

        if not content:
            return package

        pointers = list(package.pointers)
        if source_path:
            pointers.append(f"Full file: {source_path}")

        return package.model_copy(
            update={
                "project_rules": content[: self._max_chars],
                "pointers": pointers,
            }
        )


class MemorySource:
    """Searches memory via FTS5 index for relevant decisions and patterns."""

    name = "memory"

    def __init__(self, search_index: SearchIndex):
        self._index = search_index

    def enrich(self, package: WorkPackage, item: BoardItem, project: str) -> WorkPackage:
        query_parts = [package.scope or item.title]
        query_parts += item.key_files[:3]
        query_parts += item.tags
        query = " ".join(q for q in query_parts if q).strip()
        if not query:
            return package

        results = self._index.search(query, source_type="memory", limit=10)
        if not results:
            return package

        lines = []
        pointers = list(package.pointers)
        seen_scopes: set[str] = set()
        for r in results:
            date = (r.event_at or r.created_at or "")[:10]
            scope = r.project or r.source_id
            header = (
                f"[{r.source_type} | {scope} | {date}]" if date else f"[{r.source_type} | {scope}]"
            )
            lines.append(f"- {header} {r.content}")
            if r.topics:
                lines.append(f"  Topics: {', '.join(r.topics)}")
            links = self._index.get_links(r.id)
            if links:
                lines.append(f"  Linked: {', '.join(f'{lid} ({lt})' for lid, lt in links)}")
            self._index.touch(r.id)
            if r.project not in seen_scopes:
                seen_scopes.add(r.project)
                pointers.append(f'pm_memory_read(scope="{r.project}")')

        return package.model_copy(update={"memory_context": "\n".join(lines), "pointers": pointers})


class DependencySource:
    """Loads decisions and notes from completed dependency items."""

    name = "dependencies"

    def __init__(self, board_store: object):
        """Accept any object with a get_item(project, item_id) method."""
        self._store = board_store

    def enrich(self, package: WorkPackage, item: BoardItem, project: str) -> WorkPackage:
        if not item.depends_on:
            return package

        lines = []
        pointers = list(package.pointers)
        for dep_id in item.depends_on:
            dep = self._store.get_item(project, dep_id)  # type: ignore[union-attr]
            if not dep or dep.status != TaskStatus.DONE:
                continue

            parts = [f"{dep_id} completed:"]
            if dep.decisions:
                parts.append(f"  decisions: {', '.join(dep.decisions[:5])}")
            if dep.notes:
                parts.append(f"  notes: {dep.notes[:200]}")
            lines.append("\n".join(parts))

            pointers.append(f'pm_task_get(project="{project}", task_id="{dep_id}")')

        if not lines:
            return package

        return package.model_copy(
            update={
                "dependency_context": "\n".join(lines),
                "pointers": pointers,
            }
        )


class LearningsSource:
    """Enriches work packages with both global and project learnings via FTS5 index."""

    name = "project_learnings"  # keep same name so enricher.unregister("project_learnings") still works

    def __init__(self, search_index: SearchIndex):
        self._index = search_index

    def enrich(self, package: WorkPackage, item: BoardItem, project: str) -> WorkPackage:
        query_parts = [item.title] + item.tags
        query = " ".join(q for q in query_parts if q).strip()
        if not query:
            return package

        results = self._index.search(query, source_type="learning", limit=10)
        if not results:
            return package

        lines = []
        seen_ids: set[str] = set()
        for r in results[:5]:
            if r.source_id in seen_ids:
                continue
            seen_ids.add(r.source_id)
            tag_str = ", ".join(r.tags)
            date = (r.event_at or r.created_at or "")[:10]
            proj_label = f"{r.project} | " if r.project else ""
            date_label = f" | {date}" if date else ""
            header = (
                f"[learning | {proj_label}{tag_str}{date_label}]"
                if tag_str
                else f"[learning | {proj_label}{date}]"
            )
            lines.append(f"- {header} {r.content}")
            if r.topics:
                lines.append(f"  Topics: {', '.join(r.topics)}")
            links = self._index.get_links(r.id)
            if links:
                lines.append(f"  Linked: {', '.join(f'{lid} ({lt})' for lid, lt in links)}")
            self._index.touch(r.id)

        if not lines:
            return package

        learnings_text = "\n".join(lines)
        existing = package.memory_context
        combined = (
            f"{existing}\n\n**Learnings:**\n{learnings_text}" if existing else f"**Learnings:**\n{learnings_text}"
        )
        pointers = list(package.pointers)
        pointers.append(f'pm_learn(project="{project}") for project-specific learnings')
        return package.model_copy(update={"memory_context": combined, "pointers": pointers})


# Backward compat alias — conftest.py and any external code that imports by the old name
ProjectLearningsSource = LearningsSource


def _find_git_root(start: Path, max_depth: int = 10) -> Path | None:
    """Walk up from start to find the nearest .git/ directory.

    Stops after max_depth levels to avoid traversing to filesystem root.
    """
    for i, parent in enumerate([start, *list(start.parents)]):
        if i >= max_depth:
            break
        if (parent / ".git").exists():
            return parent
    return None
