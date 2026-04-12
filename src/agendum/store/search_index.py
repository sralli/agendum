"""FTS5 search index — derived from markdown files, fully rebuildable."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agendum.models import SearchResult


class SearchIndex:
    SCHEMA_VERSION = 2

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
                topics TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                last_accessed TEXT NOT NULL DEFAULT '',
                access_count INTEGER NOT NULL DEFAULT 0,
                superseded INTEGER NOT NULL DEFAULT 0,
                event_at TEXT NOT NULL DEFAULT '',
                importance INTEGER NOT NULL DEFAULT 1,
                file_mtime REAL NOT NULL DEFAULT 0.0
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
                content, tags, topics,
                content=entries,
                content_rowid=rowid,
                tokenize='porter unicode61'
            );
            CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
                INSERT INTO entries_fts(rowid, content, tags, topics)
                VALUES (new.rowid, new.content, new.tags, new.topics);
            END;
            CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
                INSERT INTO entries_fts(entries_fts, rowid, content, tags, topics)
                VALUES ('delete', old.rowid, old.content, old.tags, old.topics);
            END;
            CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
                INSERT INTO entries_fts(entries_fts, rowid, content, tags, topics)
                VALUES ('delete', old.rowid, old.content, old.tags, old.topics);
                INSERT INTO entries_fts(rowid, content, tags, topics)
                VALUES (new.rowid, new.content, new.tags, new.topics);
            END;
            CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER);
            CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS entry_entities (
                entry_id TEXT NOT NULL REFERENCES entries(id),
                entity_id INTEGER NOT NULL REFERENCES entities(id),
                PRIMARY KEY (entry_id, entity_id)
            );
            CREATE INDEX IF NOT EXISTS idx_ee_entity ON entry_entities(entity_id);
            CREATE TABLE IF NOT EXISTS memory_links (
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                link_type TEXT NOT NULL DEFAULT 'related',
                weight REAL NOT NULL DEFAULT 1.0,
                created_at TEXT NOT NULL,
                PRIMARY KEY (source_id, target_id)
            );
            CREATE INDEX IF NOT EXISTS idx_links_target ON memory_links(target_id);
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

    @staticmethod
    def _importance_for(source_type: str, project: str, tags: list[str]) -> int:
        if source_type == "memory":
            if project == "decisions":
                return 3
            if project == "patterns":
                return 2
        elif source_type == "learning":
            return 3 if ("error" in tags or "bug" in tags) else 2
        return 1

    def _store_and_link_topics(
        self, entry_id: str, topics: list[str], tags: list[str], conn: sqlite3.Connection
    ) -> None:
        """Store LLM-provided topics + tags as entities; create links to entries sharing 2+ entities."""
        try:
            all_terms: set[str] = set()
            for t in topics + tags:
                normalized = t.strip().lower()
                if normalized and len(normalized) > 1:
                    all_terms.add(normalized)
            if not all_terms:
                return

            entity_ids: list[int] = []
            for term in all_terms:
                conn.execute("INSERT OR IGNORE INTO entities(name) VALUES (?)", (term,))
                row = conn.execute("SELECT id FROM entities WHERE name = ?", (term,)).fetchone()
                if row:
                    entity_ids.append(row[0])
                    conn.execute(
                        "INSERT OR IGNORE INTO entry_entities(entry_id, entity_id) VALUES (?, ?)",
                        (entry_id, row[0]),
                    )

            if not entity_ids:
                return

            placeholders = ",".join("?" * len(entity_ids))
            shared = conn.execute(
                f"""
                SELECT ee.entry_id, COUNT(*) as shared_count
                FROM entry_entities ee
                WHERE ee.entity_id IN ({placeholders})
                  AND ee.entry_id != ?
                GROUP BY ee.entry_id
                HAVING shared_count >= 2
                ORDER BY shared_count DESC
                LIMIT 5
            """,
                [*entity_ids, entry_id],
            ).fetchall()

            now = datetime.now(UTC).isoformat()
            for row in shared:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO memory_links(source_id, target_id, link_type, weight, created_at)
                    VALUES (?, ?, 'related', ?, ?)
                """,
                    (entry_id, row["entry_id"], float(row["shared_count"]), now),
                )
        except Exception:
            pass  # entity linking is best-effort; never break writes

    def _graph_search(self, seed_ids: list[str], limit: int = 5) -> list[SearchResult]:
        """1-hop bidirectional graph expansion from seed results, weighted by link strength."""
        if not seed_ids:
            return []
        conn = self._connect()
        placeholders = ",".join("?" * len(seed_ids))
        sql = f"""
            SELECT entries.*, ml.weight FROM memory_links ml
            JOIN entries ON entries.id = ml.target_id
            WHERE ml.source_id IN ({placeholders})
              AND entries.superseded = 0 AND entries.id NOT IN ({placeholders})
            UNION
            SELECT entries.*, ml.weight FROM memory_links ml
            JOIN entries ON entries.id = ml.source_id
            WHERE ml.target_id IN ({placeholders})
              AND entries.superseded = 0 AND entries.id NOT IN ({placeholders})
            ORDER BY weight DESC LIMIT ?
        """
        params = [*seed_ids, *seed_ids, *seed_ids, *seed_ids, limit]
        return [self._row_to_result(row, float(row["weight"])) for row in conn.execute(sql, params)]

    def _index_memory_scope(self, scope: str, content: str, mtime: float) -> None:
        """Delete old entries for this scope then re-insert one entry per non-empty bullet."""
        conn = self._connect()
        scope_pattern = f"memory:{scope}:%"
        conn.execute("DELETE FROM entry_entities WHERE entry_id LIKE ?", (scope_pattern,))
        conn.execute(
            "DELETE FROM memory_links WHERE source_id LIKE ? OR target_id LIKE ?",
            (scope_pattern, scope_pattern),
        )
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
            importance = self._importance_for("memory", scope, [scope])
            conn.execute(
                """INSERT OR REPLACE INTO entries
                   (id, source_type, source_id, project, content, tags, topics,
                    created_at, event_at, superseded, importance, file_mtime)
                   VALUES (?, 'memory', ?, ?, ?, '', '', '', '', 0, ?, ?)""",
                (entry_id, f"memory:{scope}", scope, stripped[2:], importance, mtime),
            )
            self._store_and_link_topics(entry_id, [], [scope], conn)
            self._try_upsert_vec(entry_id, stripped[2:], conn)

    def _index_learning_file(self, path: Path, project: str, mtime: float) -> None:
        """Upsert a single learning-*.md file (frontmatter format)."""
        import frontmatter

        post = frontmatter.load(str(path))
        meta = dict(post.metadata)
        learning_id = meta.get("id", path.stem)
        tags = meta.get("tags", [])
        topics_list = meta.get("topics", [])
        created_at = str(meta.get("created", ""))
        event_at = str(meta.get("event_at", ""))
        superseded = int(bool(meta.get("superseded", False)))
        importance = self._importance_for("learning", project, tags)
        entry_id = f"learning:{project}:{learning_id}" if project else f"learning:{learning_id}"
        conn = self._connect()
        conn.execute("DELETE FROM entry_entities WHERE entry_id = ?", (entry_id,))
        conn.execute("DELETE FROM memory_links WHERE source_id = ? OR target_id = ?", (entry_id, entry_id))
        conn.execute(
            """INSERT OR REPLACE INTO entries
               (id, source_type, source_id, project, content, tags, topics,
                created_at, event_at, superseded, importance, file_mtime)
               VALUES (?, 'learning', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            # source_id = entry_id (same as id) so _file_unchanged(entry_id, mtime) matches correctly
            (
                entry_id,
                entry_id,
                project,
                post.content,
                " ".join(tags),
                " ".join(str(t) for t in topics_list),
                created_at,
                event_at,
                superseded,
                importance,
                mtime,
            ),
        )
        self._store_and_link_topics(entry_id, [str(t) for t in topics_list], tags, conn)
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
            importance_boost = {1: 1.0, 2: 1.3, 3: 1.6}
            r.score *= recency * frequency * importance_boost.get(r.importance, 1.0)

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

    def get_links(self, entry_id: str) -> list[tuple[str, str]]:
        """Return [(linked_entry_id, link_type), ...] for the given entry (bidirectional)."""
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT target_id AS linked_id, link_type FROM memory_links WHERE source_id = ?
            UNION
            SELECT source_id AS linked_id, link_type FROM memory_links WHERE target_id = ?
        """,
            (entry_id, entry_id),
        ).fetchall()
        return [(row["linked_id"], row["link_type"]) for row in rows]

    def find_contradiction_candidates(self, min_shared: int = 3) -> list[tuple[str, str, int]]:
        """Find entry pairs sharing min_shared+ entities with different event_at timestamps.
        Returns [(entry_id_a, entry_id_b, shared_count), ...]."""
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT a.entry_id AS id_a, b.entry_id AS id_b, COUNT(*) AS shared
            FROM entry_entities a
            JOIN entry_entities b ON a.entity_id = b.entity_id AND a.entry_id < b.entry_id
            JOIN entries ea ON ea.id = a.entry_id
            JOIN entries eb ON eb.id = b.entry_id
            WHERE ea.event_at != '' AND eb.event_at != '' AND ea.event_at != eb.event_at
              AND ea.superseded = 0 AND eb.superseded = 0
            GROUP BY a.entry_id, b.entry_id
            HAVING shared >= ?
            ORDER BY shared DESC
            LIMIT 20
        """,
            (min_shared,),
        ).fetchall()
        return [(row["id_a"], row["id_b"], row["shared"]) for row in rows]

    @staticmethod
    def _row_to_result(row: sqlite3.Row, score: float = 0.0) -> SearchResult:
        from agendum.models import SearchResult

        keys = row.keys()
        return SearchResult(
            id=row["id"],
            source_type=row["source_type"],
            source_id=row["source_id"],
            project=row["project"],
            content=row["content"],
            tags=[t for t in row["tags"].split() if t],
            score=score,
            created_at=row["created_at"],
            last_accessed=row["last_accessed"],
            access_count=row["access_count"],
            event_at=row["event_at"] if "event_at" in keys else "",
            topics=[t for t in row["topics"].split() if t] if "topics" in keys else [],
            importance=row["importance"] if "importance" in keys else 1,
        )

    def _filter_clauses(self, source_type: str | None, project: str | None) -> tuple[list[str], list]:
        clauses = ["entries.superseded = 0"]
        params: list = []
        if source_type:
            clauses.append("entries.source_type = ?")
            params.append(source_type)
        if project is not None:
            clauses.append("entries.project = ?")
            params.append(project)
        return clauses, params

    def _fts_search(
        self,
        query: str,
        limit: int,
        source_type: str | None,
        project: str | None,
    ) -> list[SearchResult]:
        """BM25-ranked FTS5 search."""
        conn = self._connect()
        clauses, params = self._filter_clauses(source_type, project)
        clauses.insert(0, "entries_fts MATCH ?")
        params.insert(0, query)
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
        return [self._row_to_result(row, float(row["rank"])) for row in conn.execute(sql, params)]

    def _vec_search(
        self,
        query_vec: list[float],
        limit: int,
        source_type: str | None,
        project: str | None,
    ) -> list[SearchResult]:
        """Vector similarity search using sqlite-vec KNN."""
        import sqlite_vec

        conn = self._connect()
        clauses, params = self._filter_clauses(source_type, project)
        # vec0 doesn't support WHERE in MATCH — over-fetch then JOIN-filter
        all_params: list = [sqlite_vec.serialize_float32(query_vec), limit * 3, *params]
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
        all_params.append(limit)
        return [self._row_to_result(row, 0.0) for row in conn.execute(sql, all_params)]

    def _rrf_fuse_multi(self, result_lists: list[list[SearchResult]], k: int = 60) -> list[SearchResult]:
        """Reciprocal Rank Fusion over N result lists. Returns deduplicated results ordered by RRF score."""
        scores: dict[str, float] = {}
        by_id: dict[str, SearchResult] = {}
        for result_list in result_lists:
            for rank, r in enumerate(result_list):
                scores[r.id] = scores.get(r.id, 0) + 1 / (k + rank + 1)
                by_id.setdefault(r.id, r)
        ordered = sorted(by_id.values(), key=lambda r: scores[r.id], reverse=True)
        for r in ordered:
            r.score = scores[r.id]
        return ordered

    def _rrf_fuse(
        self,
        fts: list[SearchResult],
        vec: list[SearchResult],
        k: int = 60,
    ) -> list[SearchResult]:
        """Reciprocal Rank Fusion. Returns deduplicated results ordered by RRF score."""
        return self._rrf_fuse_multi([fts, vec], k=k)

    def search(
        self,
        query: str,
        limit: int = 10,
        source_type: str | None = None,
        project: str | None = None,
    ) -> list[SearchResult]:
        """3-signal hybrid: BM25 + optional vector + graph expansion, fused via RRF."""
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

        seed_ids = list({r.id for r in fts_results[:5]} | {r.id for r in vec_results[:5]})
        graph_results = self._graph_search(seed_ids, limit)

        fused = self._rrf_fuse_multi([fts_results, vec_results, graph_results], k=60)
        return self._temporal_rerank(fused[: limit * 2])[:limit]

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
