"""
Semantic Cache for VisionRAG.
Provides question-and-answer semantic caching backed by real embeddings.

Features:
1. Exact match on the normalized query (in-memory LRU + SQLite).
2. Semantic match with real encoder embeddings stored in a vector collection.
   A hit requires cosine similarity >= threshold.
3. Namespace (tenant/access) isolation: entries are stored and queried per
   namespace so one tenant cannot read another tenant's cached answers.
4. Caches full multimodal divided answers (books, videos, images, maps, news).
5. Stores question history, timestamps, and access metrics in SQLite.
"""

from typing import Callable, Dict, Any, List, Optional
import hashlib
import json
import logging
import os
import re
import sqlite3
import time

from app.db.log_db import app_logger

logger = logging.getLogger("visionrag.cache.semantic")

STOP_WORDS = {
    "what", "is", "the", "a", "an", "of", "and", "in", "to", "for", "on", "with",
    "can", "you", "tell", "me", "about", "please", "give", "show", "how", "why",
    "where", "who", "when", "which", "are", "do", "does", "was", "were", "be",
    "been", "being", "explain", "describe", "detail"
}

DEFAULT_NAMESPACE = "global"
MIN_ANSWER_LENGTH = 50
DEFAULT_THRESHOLD = 0.78

_CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS semantic_cache (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL DEFAULT 'global',
        normalized_query TEXT NOT NULL,
        raw_query TEXT NOT NULL,
        answer_text TEXT NOT NULL,
        multimodal_json TEXT NOT NULL,
        reasoning TEXT,
        hit_count INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(namespace, normalized_query)
    )
"""


class SemanticCache:
    """Semantic cache with real embedding search, namespace isolation, and SQLite storage."""

    def __init__(
        self,
        db_filename: str = "visionrag_semantic_cache.db",
        max_memory_items: int = 500,
        vector_store: Optional[Any] = None,
        threshold: float = DEFAULT_THRESHOLD,
        embed_fn: Optional[Callable[[str], List[float]]] = None,
    ):
        self.max_memory_items = max_memory_items
        self.default_threshold = threshold
        self._memory_cache: Dict[str, Dict[str, Any]] = {}
        self._vector_store: Optional[Any] = vector_store
        self._embed_fn = embed_fn

        # Persistent SQLite path
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        storage_dir = os.path.join(project_root, "storage")
        os.makedirs(storage_dir, exist_ok=True)
        self.db_path = os.path.join(storage_dir, db_filename)

        self._init_sqlite()
        self._warm_up_cache()

    # ------------------------------------------------------------------ #
    # Vector store (lazy) and embeddings
    # ------------------------------------------------------------------ #
    def _get_vector_store(self) -> Any:
        """Return the vector collection used for semantic matching (lazy)."""
        if self._vector_store is None:
            from app.db.chroma_client import ChromaVectorStore

            project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
            persist_dir = os.path.join(project_root, "storage", "chromadb")
            self._vector_store = ChromaVectorStore(
                persist_dir=persist_dir,
                collection_name="semantic_cache_vectors",
            )
        return self._vector_store

    def _embed(self, text: str) -> List[float]:
        if self._embed_fn is not None:
            return self._embed_fn(text)
        from app.rag.embeddings import embedding_service

        return embedding_service.embed_query(text)

    @staticmethod
    def _namespace_key(namespace: Optional[str]) -> str:
        ns = (namespace or DEFAULT_NAMESPACE).strip()
        return ns or DEFAULT_NAMESPACE

    @staticmethod
    def _memory_key(namespace: str, normalized_query: str) -> str:
        return f"{namespace}\x00{normalized_query}"

    @staticmethod
    def _vector_id(namespace: str, normalized_query: str) -> str:
        digest = hashlib.sha1(f"{namespace}\x00{normalized_query}".encode("utf-8")).hexdigest()
        return f"semcache:{digest}"

    # ------------------------------------------------------------------ #
    # SQLite
    # ------------------------------------------------------------------ #
    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_sqlite(self) -> None:
        try:
            with self._get_connection() as conn:
                conn.execute(_CREATE_TABLE_SQL)
                columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(semantic_cache)").fetchall()
                }
                if "namespace" not in columns:
                    # Migrate an older table that lacked namespace isolation.
                    self._migrate_legacy_table(conn)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cache_ns_norm ON semantic_cache(namespace, normalized_query)"
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001 - keep app running, log loudly
            logger.warning("SemanticCache SQLite init failed: %s", exc)

    def _migrate_legacy_table(self, conn: sqlite3.Connection) -> None:
        logger.info("Migrating semantic_cache table to add namespace isolation")
        conn.execute("ALTER TABLE semantic_cache RENAME TO semantic_cache_legacy")
        conn.execute(_CREATE_TABLE_SQL)
        conn.execute(
            """
            INSERT INTO semantic_cache
                (namespace, normalized_query, raw_query, answer_text, multimodal_json,
                 reasoning, hit_count, created_at, last_accessed_at)
            SELECT 'global', normalized_query, raw_query, answer_text, multimodal_json,
                   reasoning, hit_count, created_at, last_accessed_at
            FROM semantic_cache_legacy
            """
        )
        conn.execute("DROP TABLE semantic_cache_legacy")

    def normalize_query(self, query: str) -> str:
        """Lowercase, strip punctuation, and collapse whitespace."""
        q = (query or "").lower().strip()
        q = re.sub(r'[^\w\s]', ' ', q)
        q = re.sub(r'\s+', ' ', q).strip()
        return q

    def get_semantic_tokens(self, query: str) -> set[str]:
        """Extract content words for lexical similarity fallback."""
        norm = self.normalize_query(query)
        words = norm.split()
        tokens = {w for w in words if w not in STOP_WORDS and len(w) > 1}
        return tokens or set(words)

    def _calculate_similarity(self, tokens_a: set[str], tokens_b: set[str], norm_a: str, norm_b: str) -> float:
        """Lexical similarity (token Jaccard + sequence ratio). Used only as a fallback."""
        import difflib

        if norm_a == norm_b:
            return 1.0
        intersection = tokens_a.intersection(tokens_b)
        union = tokens_a.union(tokens_b)
        jaccard = len(intersection) / len(union) if union else 0.0
        seq_ratio = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
        return 0.6 * jaccard + 0.4 * seq_ratio

    def _warm_up_cache(self) -> None:
        """Load recently accessed items into the in-memory cache on startup."""
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT namespace, normalized_query, raw_query, answer_text, multimodal_json, reasoning, hit_count "
                    "FROM semantic_cache ORDER BY last_accessed_at DESC LIMIT ?",
                    (self.max_memory_items,),
                ).fetchall()
                for row in rows:
                    try:
                        multimodal = json.loads(row["multimodal_json"])
                    except Exception:
                        multimodal = {}
                    namespace = row["namespace"] or DEFAULT_NAMESPACE
                    key = self._memory_key(namespace, row["normalized_query"])
                    self._memory_cache[key] = {
                        "namespace": namespace,
                        "normalized_query": row["normalized_query"],
                        "raw_query": row["raw_query"],
                        "text": row["answer_text"],
                        "multimodal": multimodal,
                        "reasoning": row["reasoning"],
                        "hit_count": row["hit_count"],
                        "tokens": self.get_semantic_tokens(row["normalized_query"]),
                    }
        except Exception as exc:  # noqa: BLE001
            logger.info("SemanticCache warm up note: %s", exc)

    # ------------------------------------------------------------------ #
    # Internal hit helpers
    # ------------------------------------------------------------------ #
    def _build_hit(self, item: Dict[str, Any], similarity: float, source: str, query: str) -> Dict[str, Any]:
        base_reasoning = item.get("reasoning") or ""
        similarity_text = f"{int(round(similarity * 100))}% match to '{item.get('raw_query', '')}'"
        return {
            "text": item["text"],
            "multimodal": item.get("multimodal", {}),
            "reasoning": f"{base_reasoning} ({source}: {similarity_text})",
            "cached": True,
            "similarity_score": round(float(similarity), 2),
            "hit_count": item.get("hit_count", 1),
        }

    def _record_hit(self, namespace: str, normalized_query: str, item: Dict[str, Any]) -> None:
        item["hit_count"] = int(item.get("hit_count", 0)) + 1
        self._update_sqlite_hit(namespace, normalized_query)

    def _load_entry(self, namespace: str, normalized_query: str) -> Optional[Dict[str, Any]]:
        """Load one entry from SQLite and place it in memory."""
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT namespace, normalized_query, raw_query, answer_text, multimodal_json, reasoning, hit_count "
                    "FROM semantic_cache WHERE namespace = ? AND normalized_query = ?",
                    (namespace, normalized_query),
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            logger.warning("SemanticCache lookup by key failed: %s", exc)
            return None
        if row is None:
            return None
        try:
            multimodal = json.loads(row["multimodal_json"])
        except Exception:
            multimodal = {}
        item = {
            "namespace": namespace,
            "normalized_query": normalized_query,
            "raw_query": row["raw_query"],
            "text": row["answer_text"],
            "multimodal": multimodal,
            "reasoning": row["reasoning"],
            "hit_count": row["hit_count"],
            "tokens": self.get_semantic_tokens(normalized_query),
        }
        self._memory_cache[self._memory_key(namespace, normalized_query)] = item
        return item

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def lookup(
        self,
        query: str,
        threshold: float = DEFAULT_THRESHOLD,
        namespace: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find a cached answer.

        Order:
        1. Exact match on the normalized query within the namespace.
        2. Nearest stored embedding within the namespace, when its cosine
           similarity is at least `threshold`.
        """
        norm_query = self.normalize_query(query)
        if not norm_query:
            return None
        ns = self._namespace_key(namespace)
        key = self._memory_key(ns, norm_query)

        # 1a. Exact match in memory
        item = self._memory_cache.get(key)
        if item is not None:
            if not item.get("text") or len(item["text"].strip()) < MIN_ANSWER_LENGTH:
                return None
            self._record_hit(ns, norm_query, item)
            app_logger.info("SemanticCache HIT (Exact) for: '%s'", query[:40])
            return self._build_hit(item, 1.0, "Exact semantic cache hit", query)

        # 1b. Exact match in SQLite (memory may have been evicted)
        item = self._load_entry(ns, norm_query)
        if item is not None:
            if not item.get("text") or len(item["text"].strip()) < MIN_ANSWER_LENGTH:
                return None
            self._record_hit(ns, norm_query, item)
            app_logger.info("SemanticCache HIT (Exact/SQLite) for: '%s'", query[:40])
            return self._build_hit(item, 1.0, "Exact semantic cache hit", query)

        # 2. Semantic match with real embeddings
        vector_hit = self._semantic_vector_lookup(query, norm_query, ns, threshold)
        if vector_hit is not None:
            similarity, cached_item = vector_hit
            self._record_hit(ns, cached_item["normalized_query"], cached_item)
            app_logger.info(
                "SemanticCache HIT (Vector %.2f) for: '%s'",
                similarity,
                query[:40],
            )
            return self._build_hit(cached_item, similarity, "Semantic cache hit", query)

        return None

    def _semantic_vector_lookup(
        self,
        query: str,
        norm_query: str,
        namespace: str,
        threshold: float,
    ) -> Optional[tuple[float, Dict[str, Any]]]:
        """Query the vector collection for the nearest cached question in a namespace."""
        try:
            embedding = self._embed(query)
            store = self._get_vector_store()
            results = store.query(
                query_embedding=embedding,
                n_results=5,
                where_filter={"namespace": namespace},
            )
            ids = results.get("ids", [[]])[0]
            distances = results.get("distances", [[]])[0]
        except Exception as exc:  # noqa: BLE001 - log and use lexical fallback below
            logger.warning("SemanticCache vector lookup failed: %s", exc)
            return self._lexical_fallback(query, norm_query, namespace, threshold)

        best: Optional[tuple[float, Dict[str, Any]]] = None
        for item_id, distance in zip(ids, distances):
            # Cosine distance = 1 - cosine similarity for both Chroma cosine
            # collections and the local cosine fallback.
            similarity = 1.0 - float(distance)
            if similarity < threshold:
                continue
            if best is not None and similarity <= best[0]:
                continue
            cached_item = self._entry_from_vector_metadata(item_id, namespace)
            if cached_item is not None and len(cached_item.get("text", "").strip()) >= MIN_ANSWER_LENGTH:
                best = (similarity, cached_item)
        return best

    def _entry_from_vector_metadata(self, item_id: str, namespace: str) -> Optional[Dict[str, Any]]:
        """Resolve a vector hit back to its full cached answer."""
        normalised = None
        try:
            store = self._get_vector_store()
            fetched = store.get(ids=[item_id])
            metadatas = fetched.get("metadatas") or []
            if metadatas and isinstance(metadatas[0], dict):
                normalised = metadatas[0].get("normalized_query")
                if metadatas[0].get("namespace") != namespace:
                    return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("SemanticCache vector metadata fetch failed: %s", exc)
            return None
        if not normalised:
            return None
        return self._load_entry(namespace, normalised)

    def _lexical_fallback(
        self,
        query: str,
        norm_query: str,
        namespace: str,
        threshold: float,
    ) -> Optional[tuple[float, Dict[str, Any]]]:
        """Token similarity fallback used only when embeddings cannot be computed."""
        query_tokens = self.get_semantic_tokens(query)
        best_key = None
        best_score = 0.0
        for key, cached in self._memory_cache.items():
            if cached.get("namespace", DEFAULT_NAMESPACE) != namespace:
                continue
            score = self._calculate_similarity(
                query_tokens,
                cached.get("tokens", set()),
                norm_query,
                cached.get("normalized_query", self.normalize_query(cached.get("raw_query", ""))),
            )
            if score > best_score:
                best_score = score
                best_key = key
        if best_key is not None and best_score >= threshold:
            return best_score, self._memory_cache[best_key]
        return None

    def store(
        self,
        query: str,
        answer_text: str,
        multimodal: Optional[Dict[str, Any]] = None,
        reasoning: Optional[str] = None,
        namespace: Optional[str] = None,
    ) -> bool:
        """Store a question and answer in SQLite, memory, and the vector collection."""
        norm_query = self.normalize_query(query)
        if not norm_query or not answer_text:
            return False
        ns = self._namespace_key(namespace)
        mm_safe = multimodal or {}
        mm_str = json.dumps(mm_safe, default=str)
        reasoning_str = reasoning or "Multi-Agent Multimodal Verification"

        # 1. In-memory (approximate LRU by insertion order)
        key = self._memory_key(ns, norm_query)
        if key not in self._memory_cache and len(self._memory_cache) >= self.max_memory_items:
            oldest_key = next(iter(self._memory_cache))
            del self._memory_cache[oldest_key]
        self._memory_cache[key] = {
            "namespace": ns,
            "normalized_query": norm_query,
            "raw_query": query,
            "text": answer_text,
            "multimodal": mm_safe,
            "reasoning": reasoning_str,
            "hit_count": 1,
            "tokens": self.get_semantic_tokens(query),
        }

        # 2. SQLite
        sqlite_ok = True
        try:
            with self._get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO semantic_cache
                        (namespace, normalized_query, raw_query, answer_text, multimodal_json, reasoning, hit_count, last_accessed_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(namespace, normalized_query) DO UPDATE SET
                        raw_query = excluded.raw_query,
                        answer_text = excluded.answer_text,
                        multimodal_json = excluded.multimodal_json,
                        reasoning = excluded.reasoning,
                        last_accessed_at = CURRENT_TIMESTAMP
                    """,
                    (ns, norm_query, query, answer_text, mm_str, reasoning_str),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            sqlite_ok = False
            logger.warning("SemanticCache SQLite store failed: %s", exc)

        # 3. Embedding vector store (enables semantic lookup)
        vector_ok = True
        try:
            embedding = self._embed(query)
            store = self._get_vector_store()
            store.upsert(
                ids=[self._vector_id(ns, norm_query)],
                embeddings=[embedding],
                documents=[query],
                metadatas=[{
                    "namespace": ns,
                    "normalized_query": norm_query,
                    "raw_query": query[:500],
                }],
            )
        except Exception as exc:  # noqa: BLE001
            vector_ok = False
            logger.warning("SemanticCache vector store failed: %s", exc)

        return bool(sqlite_ok or vector_ok)

    def _update_sqlite_hit(self, namespace: str, normalized_query: str) -> None:
        try:
            with self._get_connection() as conn:
                conn.execute(
                    "UPDATE semantic_cache SET hit_count = hit_count + 1, last_accessed_at = CURRENT_TIMESTAMP "
                    "WHERE namespace = ? AND normalized_query = ?",
                    (namespace, normalized_query),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("SemanticCache hit update failed: %s", exc)

    def list_cached_queries(self, limit: int = 50, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return recent questions saved in the cache."""
        try:
            with self._get_connection() as conn:
                if namespace is None:
                    rows = conn.execute(
                        "SELECT id, namespace, raw_query, hit_count, created_at, last_accessed_at "
                        "FROM semantic_cache ORDER BY last_accessed_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, namespace, raw_query, hit_count, created_at, last_accessed_at "
                        "FROM semantic_cache WHERE namespace = ? ORDER BY last_accessed_at DESC LIMIT ?",
                        (self._namespace_key(namespace), limit),
                    ).fetchall()
                return [dict(row) for row in rows]
        except Exception as exc:  # noqa: BLE001
            logger.warning("SemanticCache list failed: %s", exc)
            return []

    def get_stats(self, namespace: Optional[str] = None) -> Dict[str, Any]:
        """Return cache telemetry."""
        try:
            with self._get_connection() as conn:
                if namespace is None:
                    row = conn.execute(
                        "SELECT COUNT(*) AS total_entries, SUM(hit_count) AS total_hits FROM semantic_cache"
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT COUNT(*) AS total_entries, SUM(hit_count) AS total_hits "
                        "FROM semantic_cache WHERE namespace = ?",
                        (self._namespace_key(namespace),),
                    ).fetchone()
                entries = row["total_entries"] if row else 0
                hits = row["total_hits"] if row and row["total_hits"] else 0
            if namespace is None:
                memory_items = len(self._memory_cache)
            else:
                ns = self._namespace_key(namespace)
                memory_items = sum(
                    1 for item in self._memory_cache.values() if item.get("namespace") == ns
                )
            return {
                "total_cached_queries": entries,
                "total_hits": hits,
                "in_memory_items": memory_items,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("SemanticCache stats failed: %s", exc)
            return {
                "total_cached_queries": len(self._memory_cache),
                "total_hits": 0,
                "in_memory_items": len(self._memory_cache),
            }


semantic_cache = SemanticCache()