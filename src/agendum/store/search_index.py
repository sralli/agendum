"""FTS5 search index — derived from markdown files, fully rebuildable."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agendum.models import SearchResult


class SearchIndex:
    SCHEMA_VERSION = 1

    def __init__(self, root: Path):
        self.root = root
        self.db_path = root / ".cache" / "search.db"
        self._conn: sqlite3.Connection | None = None
        self._vec_available: bool = False

    def _connect(self) -> sqlite3.Connection:
        """Lazy connect. Creates tables and FTS5 virtual table on first use."""
        if self._conn is not None:
            return self._conn
        if sqlite3.sqlite_version_info < (3, 9, 0):
            raise RuntimeError(f"FTS5 requires SQLite >= 3.9.0, found {sqlite3.sqlite_version}")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS entries (
                id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                source_id TEXT NOT NULL,
                project TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                last_accessed TEXT NOT NULL DEFAULT '',
                access_count INTEGER NOT NULL DEFAULT 0,
                superseded INTEGER NOT NULL DEFAULT 0,
                file_mtime REAL NOT NULL DEFAULT 0.0
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
                content, tags,
                content=entries,
                content_rowid=rowid,
                tokenize='porter unicode61'
            );
            CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
                INSERT INTO entries_fts(rowid, content, tags)
                VALUES (new.rowid, new.content, new.tags);
            END;
            CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
                INSERT INTO entries_fts(entries_fts, rowid, content, tags)
                VALUES ('delete', old.rowid, old.content, old.tags);
            END;
            CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
                INSERT INTO entries_fts(entries_fts, rowid, content, tags)
                VALUES ('delete', old.rowid, old.content, old.tags);
                INSERT INTO entries_fts(rowid, content, tags)
                VALUES (new.rowid, new.content, new.tags);
            END;
            CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER);
        """)
        row = conn.execute("SELECT version FROM schema_meta LIMIT 1").fetchone()
        if row is None:
            conn.execute("INSERT INTO schema_meta VALUES (?)", (self.SCHEMA_VERSION,))
            conn.commit()
        self._init_vec(conn)
        self._conn = conn
        return conn

    def _init_vec(self, conn: sqlite3.Connection) -> None:
        """Try to load sqlite-vec extension. Fails silently if unavailable."""
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS entries_vec USING vec0(
                    entry_id TEXT,
                    embedding float[384]
                )
            """)
            conn.commit()
            self._vec_available = True
        except Exception:
            self._vec_available = False

    def ensure_fresh(self) -> None:
        """Called on server init. Rebuilds DB if missing or schema mismatch; otherwise incremental."""
        if not self.db_path.exists():
            self.rebuild(incremental=False)
            return
        conn = self._connect()
        row = conn.execute("SELECT version FROM schema_meta LIMIT 1").fetchone()
        if row is None or row[0] != self.SCHEMA_VERSION:
            conn.close()
            self._conn = None
            self.db_path.unlink(missing_ok=True)
            self.rebuild(incremental=False)
            return
        self.rebuild(incremental=True)

    def rebuild(self, incremental: bool = True) -> int:
        """Index all markdown sources. Returns count of entries upserted."""
        count = 0
        root = self.root

        # Memory scopes: root/memory/{scope}.md
        memory_dir = root / "memory"
        if memory_dir.exists():
            for scope_path in memory_dir.glob("*.md"):
                scope = scope_path.stem
                mtime = scope_path.stat().st_mtime
                if incremental and self._file_unchanged(f"memory:{scope}", mtime):
                    continue
                content = scope_path.read_text(encoding="utf-8")
                self._index_memory_scope(scope, content, mtime)
                count += 1

        # Global learnings: root/learnings/learning-*.md
        learnings_dir = root / "learnings"
        if learnings_dir.exists():
            for lpath in learnings_dir.glob("learning-*.md"):
                mtime = lpath.stat().st_mtime
                if incremental and self._file_unchanged(f"learning:{lpath.stem}", mtime):
                    continue
                self._index_learning_file(lpath, project="", mtime=mtime)
                count += 1

        # Project learnings: root/projects/*/learnings/learning-*.md
        projects_dir = root / "projects"
        if projects_dir.exists():
            for proj_dir in projects_dir.iterdir():
                if not proj_dir.is_dir():
                    continue
                proj_name = proj_dir.name
                proj_learnings = proj_dir / "learnings"
                if not proj_learnings.exists():
                    continue
                for lpath in proj_learnings.glob("learning-*.md"):
                    mtime = lpath.stat().st_mtime
                    entry_id = f"learning:{proj_name}:{lpath.stem}"
                    if incremental and self._file_unchanged(entry_id, mtime):
                        continue
                    self._index_learning_file(lpath, project=proj_name, mtime=mtime)
                    count += 1

        conn = self._connect()
        conn.commit()
        return count

    def _file_unchanged(self, file_key: str, current_mtime: float) -> bool:
        """True if ANY entry with source_id matching file_key has stored mtime == current."""
        conn = self._connect()
        row = conn.execute("SELECT file_mtime FROM entries WHERE source_id = ? LIMIT 1", (file_key,)).fetchone()
        return row is not None and abs(row[0] - current_mtime) < 0.001

    def _index_memory_scope(self, scope: str, content: str, mtime: float) -> None:
        """Delete old entries for this scope then re-insert one entry per non-empty bullet."""
        conn = self._connect()
        conn.execute("DELETE FROM entries WHERE source_type='memory' AND project=?", (scope,))
        if self._vec_available:
            conn.execute(
                "DELETE FROM entries_vec WHERE entry_id LIKE ?",
                (f"memory:{scope}:%",),
            )
        for i, line in enumerate(content.splitlines()):
            stripped = line.strip()
            if not stripped or not stripped.startswith("- "):
                continue
            entry_id = f"memory:{scope}:{i}"
            conn.execute(
                """INSERT OR REPLACE INTO entries
                   (id, source_type, source_id, project, content, tags, file_mtime)
                   VALUES (?, 'memory', ?, ?, ?, '', ?)""",
                (entry_id, f"memory:{scope}", scope, stripped[2:], mtime),
            )
            self._try_upsert_vec(entry_id, stripped[2:], conn)

    def _index_learning_file(self, path: Path, project: str, mtime: float) -> None:
        """Upsert a single learning-*.md file (frontmatter format)."""
        import frontmatter

        post = frontmatter.load(str(path))
        meta = dict(post.metadata)
        learning_id = meta.get("id", path.stem)
        tags = meta.get("tags", [])
        created_at = str(meta.get("created", ""))
        superseded = int(bool(meta.get("superseded", False)))
        entry_id = f"learning:{project}:{learning_id}" if project else f"learning:{learning_id}"
        conn = self._connect()
        conn.execute(
            """INSERT OR REPLACE INTO entries
               (id, source_type, source_id, project, content, tags, created_at, superseded, file_mtime)
               VALUES (?, 'learning', ?, ?, ?, ?, ?, ?, ?)""",
            # source_id = entry_id (same as id) so _file_unchanged(entry_id, mtime) matches correctly
            (entry_id, entry_id, project, post.content, " ".join(tags), created_at, superseded, mtime),
        )
        self._try_upsert_vec(entry_id, post.content, conn)

    def upsert_memory(self, scope: str, content: str, file_mtime: float) -> None:
        """Re-index a single memory scope file after an append. Content is full file text."""
        self._index_memory_scope(scope, content, file_mtime)
        self._connect().commit()

    def upsert_learning(self, path: Path, project: str, file_mtime: float) -> None:
        """Upsert a single learning file by path after add_learning writes it."""
        self._index_learning_file(path, project, file_mtime)
        self._connect().commit()

    def _temporal_rerank(self, results: list[SearchResult]) -> list[SearchResult]:
        """Re-rank results by combining BM25 score with recency and access frequency."""
        from math import exp, log

        half_lives = {
            "memory:decisions": 120,
            "memory:patterns": 70,
            "learning": 70,
        }

        now = datetime.now(UTC)

        for r in results:
            # BM25 returns negative values — flip to positive so higher = better.
            # RRF-fused results already have positive scores; skip negation for those.
            if r.score < 0:
                r.score = -r.score

            # Determine age in days
            days: float | None = None
            for ts_str in (r.last_accessed, r.created_at):
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=UTC)
                        days = (now - ts).total_seconds() / 86400
                        break
                    except ValueError:
                        continue
            if days is None:
                days = 365.0

            # Select half-life based on source type + project (scope)
            key = f"{r.source_type}:{r.project}" if r.source_type == "memory" else r.source_type
            half_life = half_lives.get(key, 70)

            # Extend half-life for error/bug content
            if "error" in r.tags or "bug" in r.tags:
                half_life *= 2

            recency = exp(-0.693 * days / half_life)
            frequency = 1 + 0.3 * log(1 + r.access_count)
            r.score *= recency * frequency

        return sorted(results, key=lambda r: r.score, reverse=True)

    def _try_upsert_vec(self, entry_id: str, text: str, conn: sqlite3.Connection) -> None:
        """Embed and store vector. No-op if vec not available or fastembed not installed."""
        if not self._vec_available:
            return
        try:
            import sqlite_vec

            from agendum.store.embedding import EmbeddingModel

            model = EmbeddingModel.get()
            if model is None:
                return
            vec = model.encode(text)
            conn.execute(
                "INSERT OR REPLACE INTO entries_vec(entry_id, embedding) VALUES (?, ?)",
                (entry_id, sqlite_vec.serialize_float32(vec)),
            )
        except Exception:
            pass  # vector storage is best-effort; never break writes

    def _mark_superseded(self, entry_id: str) -> None:
        """Mark an entry as superseded in the DB."""
        conn = self._connect()
        conn.execute("UPDATE entries SET superseded = 1 WHERE id = ?", (entry_id,))
        conn.commit()

    def _fts_search(
        self,
        query: str,
        limit: int,
        source_type: str | None,
        project: str | None,
    ) -> list[SearchResult]:
        """BM25-ranked FTS5 search. Returns SearchResult list ordered best-first."""
        from agendum.models import SearchResult

        conn = self._connect()
        clauses = ["entries_fts MATCH ?"]
        params: list = [query]
        clauses.append("entries.superseded = 0")
        if source_type:
            clauses.append("entries.source_type = ?")
            params.append(source_type)
        if project is not None:
            clauses.append("entries.project = ?")
            params.append(project)
        where = " AND ".join(clauses)
        sql = f"""
            SELECT entries.*, bm25(entries_fts) AS rank
            FROM entries
            JOIN entries_fts ON entries.rowid = entries_fts.rowid
            WHERE {where}
            ORDER BY rank
            LIMIT ?
        """
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        results = []
        for row in rows:
            results.append(
                SearchResult(
                    id=row["id"],
                    source_type=row["source_type"],
                    source_id=row["source_id"],
                    project=row["project"],
                    content=row["content"],
                    tags=[t for t in row["tags"].split() if t],
                    score=float(row["rank"]),
                    created_at=row["created_at"],
                    last_accessed=row["last_accessed"],
                    access_count=row["access_count"],
                )
            )
        return results

    def _vec_search(
        self,
        query_vec: list[float],
        limit: int,
        source_type: str | None,
        project: str | None,
    ) -> list[SearchResult]:
        """Vector similarity search using sqlite-vec KNN. Returns SearchResult list."""
        import sqlite_vec

        from agendum.models import SearchResult

        conn = self._connect()

        # vec0 does NOT support WHERE clauses in the MATCH expression.
        # Strategy: over-fetch (limit * 3) from vec0, then filter via JOIN with entries.
        fetch_limit = limit * 3

        clauses = ["entries.superseded = 0"]
        params: list = [sqlite_vec.serialize_float32(query_vec), fetch_limit]
        if source_type:
            clauses.append("entries.source_type = ?")
            params.append(source_type)
        if project is not None:
            clauses.append("entries.project = ?")
            params.append(project)
        where = " AND ".join(clauses)

        sql = f"""
            SELECT entries.*, ev.distance
            FROM entries_vec ev
            JOIN entries ON entries.id = ev.entry_id
            WHERE ev.embedding MATCH ?
              AND K = ?
              AND {where}
            ORDER BY ev.distance
            LIMIT ?
        """
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        results = []
        for row in rows:
            results.append(
                SearchResult(
                    id=row["id"],
                    source_type=row["source_type"],
                    source_id=row["source_id"],
                    project=row["project"],
                    content=row["content"],
                    tags=[t for t in row["tags"].split() if t],
                    score=0.0,  # distance not used for scoring; RRF handles ranking
                    created_at=row["created_at"],
                    last_accessed=row["last_accessed"],
                    access_count=row["access_count"],
                )
            )
        return results

    def _rrf_fuse(
        self,
        fts: list[SearchResult],
        vec: list[SearchResult],
        k: int = 60,
    ) -> list[SearchResult]:
        """Reciprocal Rank Fusion. Returns deduplicated results ordered by RRF score."""
        scores: dict[str, float] = {}
        by_id: dict[str, SearchResult] = {}

        for rank, r in enumerate(fts):
            scores[r.id] = scores.get(r.id, 0) + 1 / (k + rank + 1)
            by_id[r.id] = r
        for rank, r in enumerate(vec):
            scores[r.id] = scores.get(r.id, 0) + 1 / (k + rank + 1)
            by_id.setdefault(r.id, r)

        ordered = sorted(by_id.values(), key=lambda r: scores[r.id], reverse=True)
        for r in ordered:
            r.score = scores[r.id]  # write RRF score back so _temporal_rerank uses it
        return ordered

    def search(
        self,
        query: str,
        limit: int = 10,
        source_type: str | None = None,
        project: str | None = None,
    ) -> list[SearchResult]:
        """Hybrid BM25 + optional vector search with RRF fusion."""
        fts_results = self._fts_search(query, limit * 2, source_type, project)

        vec_results: list[SearchResult] = []
        if self._vec_available:
            try:
                from agendum.store.embedding import EmbeddingModel

                model = EmbeddingModel.get()
                if model is not None:
                    vec_results = self._vec_search(model.encode(query), limit * 2, source_type, project)
            except Exception:
                pass  # vec path failure falls back to FTS-only

        if vec_results:
            fused = self._rrf_fuse(fts_results, vec_results, k=60)
        else:
            fused = fts_results

        return self._temporal_rerank(fused[:limit])

    def touch(self, entry_id: str) -> None:
        """Update last_accessed timestamp and increment access_count."""
        conn = self._connect()
        now = datetime.now(UTC).isoformat()
        conn.execute(
            "UPDATE entries SET last_accessed=?, access_count=access_count+1 WHERE id=?",
            (now, entry_id),
        )
        conn.commit()

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None
        self._vec_available = False
