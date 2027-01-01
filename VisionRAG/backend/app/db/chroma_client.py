"""
ChromaDB Vector Store Client for VisionRAG
Supports ChromaDB HTTP client, a persistent local Chroma client, and a
JSON-backed local vector fallback that computes real cosine similarity.

All write and read methods validate inputs and report failures through
exceptions and structured logs instead of returning empty results silently.
"""

from typing import Any, Callable, Dict, List, Optional, Sequence
import json
import logging
import math
import os
import tempfile
import threading
import time

import numpy as np

logger = logging.getLogger("visionrag.cache.chroma")

DEFAULT_COLLECTION_NAME = "ethiopia_multimodal_knowledge"
DEFAULT_CHROMA_HOST = "127.0.0.1"
DEFAULT_CHROMA_PORT = 8001
_EMPTY_QUERY_RESULT = {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}


class VectorValidationError(ValueError):
    """Raised when vector data fails validation before reaching the store."""


def _as_float_vector(vector: Sequence[float], name: str = "embedding") -> List[float]:
    if vector is None or isinstance(vector, (str, bytes)):
        raise VectorValidationError(f"{name} must be a sequence of numbers")
    try:
        values = [float(v) for v in vector]
    except (TypeError, ValueError) as exc:
        raise VectorValidationError(f"{name} contains non-numeric values") from exc
    if not values:
        raise VectorValidationError(f"{name} must not be empty")
    if not all(math.isfinite(v) for v in values):
        raise VectorValidationError(f"{name} contains NaN or infinite values")
    return values


def _validate_batch(
    ids: Sequence[str],
    embeddings: Sequence[Sequence[float]],
    documents: Optional[Sequence[str]] = None,
    metadatas: Optional[Sequence[Dict[str, Any]]] = None,
) -> tuple[List[str], List[List[float]], List[str], List[Dict[str, Any]]]:
    ids_list = list(ids)
    embeddings_list = list(embeddings)
    if not ids_list:
        raise VectorValidationError("ids must not be empty")
    if len(ids_list) != len(embeddings_list):
        raise VectorValidationError("ids and embeddings must have the same length")
    for item_id in ids_list:
        if not isinstance(item_id, str) or not item_id.strip():
            raise VectorValidationError("every id must be a non-empty string")

    clean_embeddings = [
        _as_float_vector(emb, f"embedding for id '{item_id}'")
        for item_id, emb in zip(ids_list, embeddings_list)
    ]
    dims = {len(e) for e in clean_embeddings}
    if len(dims) != 1:
        raise VectorValidationError(f"all embeddings must share one dimension, got {sorted(dims)}")

    if documents is None:
        clean_documents = [""] * len(ids_list)
    else:
        clean_documents = list(documents)
        if len(clean_documents) != len(ids_list):
            raise VectorValidationError("ids and documents must have the same length")
        for doc in clean_documents:
            if not isinstance(doc, str):
                raise VectorValidationError("every document must be a string")

    if metadatas is None:
        clean_metadatas = [{} for _ in ids_list]
    else:
        clean_metadatas = list(metadatas)
        if len(clean_metadatas) != len(ids_list):
            raise VectorValidationError("ids and metadatas must have the same length")
        for meta in clean_metadatas:
            if meta is None:
                meta = {}
            if not isinstance(meta, dict):
                raise VectorValidationError("every metadata entry must be a dict")
            for key, value in meta.items():
                if not isinstance(key, str):
                    raise VectorValidationError("metadata keys must be strings")
                if value is not None and not isinstance(value, (str, int, float, bool)):
                    raise VectorValidationError(
                        f"metadata value for '{key}' must be a string, number, boolean, or null"
                    )
                if isinstance(value, float) and not math.isfinite(value):
                    raise VectorValidationError(f"metadata value for '{key}' contains NaN or infinity")

    return ids_list, clean_embeddings, clean_documents, clean_metadatas


def _cosine_distance(query: np.ndarray, item: np.ndarray) -> float:
    query_norm = float(np.linalg.norm(query))
    item_norm = float(np.linalg.norm(item))
    if query_norm == 0.0 or item_norm == 0.0:
        return 1.0
    similarity = float(np.dot(query / query_norm, item / item_norm))
    # Clamp float rounding so distance stays in [0, 2] for cosine space.
    similarity = max(-1.0, min(1.0, similarity))
    return round(1.0 - similarity, 6)


class LocalVectorCollection:
    """Persistent embedded vector collection with real cosine similarity.

    Records are stored as JSON: id, embedding, document, metadata.
    """

    def __init__(self, name: str, storage_file: str):
        self.name = name
        self.storage_file = storage_file
        self.records: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.storage_file):
            return
        try:
            with open(self.storage_file, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("storage root must be a JSON object")
            self.records = data
        except Exception as exc:
            logger.error("Could not load vector storage %s: %s", self.storage_file, exc)
            self.records = {}

    def _save(self) -> None:
        directory = os.path.dirname(self.storage_file) or "."
        os.makedirs(directory, exist_ok=True)
        # Atomic replace avoids a half-written file if the process stops.
        fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".json.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.records, handle, indent=2)
            # On Windows the destination can be briefly locked by another
            # process or a file scanner; retry the replace a few times.
            last_exc: Optional[Exception] = None
            for attempt in range(5):
                try:
                    os.replace(tmp_path, self.storage_file)
                    last_exc = None
                    break
                except PermissionError as exc:
                    last_exc = exc
                    time.sleep(0.1 * (attempt + 1))
            if last_exc is not None:
                raise last_exc
        except Exception as exc:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            logger.error("Could not save vector storage %s: %s", self.storage_file, exc)
            raise

    def upsert(
        self,
        ids: List[str],
        embeddings: List[List[float]],
        documents: Optional[List[str]] = None,
        metadatas: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        ids, embeddings, documents, metadatas = _validate_batch(ids, embeddings, documents, metadatas)
        expected_dim = len(embeddings[0])
        if self.records:
            existing_dim = len(next(iter(self.records.values()))["embedding"])
            if existing_dim != expected_dim:
                raise VectorValidationError(
                    f"embedding dimension {expected_dim} does not match existing collection dimension {existing_dim}"
                )
        for item_id, emb, doc, meta in zip(ids, embeddings, documents, metadatas):
            self.records[item_id] = {
                "id": item_id,
                "embedding": emb,
                "document": doc,
                "metadata": meta,
            }
        self._save()
        return len(ids)

    def _matches_where(self, metadata: Dict[str, Any], where: Optional[Dict[str, Any]]) -> bool:
        if not where:
            return True
        for key, expected in where.items():
            if isinstance(expected, dict):
                raise VectorValidationError(
                    "local fallback supports only top-level equality filters in 'where'"
                )
            if metadata.get(key) != expected:
                return False
        return True

    def query(
        self,
        query_embeddings: List[List[float]],
        n_results: int = 5,
        where: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not query_embeddings:
            raise VectorValidationError("query_embeddings must not be empty")
        if not isinstance(n_results, int) or n_results <= 0:
            raise VectorValidationError("n_results must be a positive integer")
        if not self.records:
            return {k: [[] for _ in v] if isinstance(v, list) else v for k, v in _EMPTY_QUERY_RESULT.items()}

        queries = [_as_float_vector(q, "query embedding") for q in query_embeddings]

        all_ids: List[List[str]] = []
        all_docs: List[List[str]] = []
        all_metas: List[List[Dict[str, Any]]] = []
        all_dists: List[List[float]] = []

        for query in queries:
            query_vec = np.asarray(query, dtype=np.float32)
            scored = []
            skipped_dimension = 0
            for data in self.records.values():
                if not self._matches_where(data.get("metadata", {}), where):
                    continue
                if len(data["embedding"]) != len(query):
                    # Legacy or foreign-dimension record: it cannot be
                    # compared with this query. Skip it and report below.
                    skipped_dimension += 1
                    continue
                item_vec = np.asarray(data["embedding"], dtype=np.float32)
                distance = _cosine_distance(query_vec, item_vec)
                scored.append((distance, data))
            if skipped_dimension:
                logger.warning(
                    "Skipped %d stored vector(s) whose dimension differs from query dimension %d",
                    skipped_dimension,
                    len(query),
                )
            if not scored and skipped_dimension:
                existing = {len(r["embedding"]) for r in self.records.values()}
                raise VectorValidationError(
                    f"query embedding dimension {len(query)} does not match any stored vector dimension "
                    f"(stored: {sorted(existing)})"
                )
            scored.sort(key=lambda pair: pair[0])
            top = scored[:n_results]
            all_ids.append([item[1]["id"] for item in top])
            all_docs.append([item[1]["document"] for item in top])
            all_metas.append([item[1]["metadata"] for item in top])
            all_dists.append([item[0] for item in top])

        return {
            "ids": all_ids,
            "documents": all_docs,
            "metadatas": all_metas,
            "distances": all_dists,
        }

    def get(
        self,
        ids: Optional[List[str]] = None,
        where: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
        include_embeddings: bool = False,
    ) -> Dict[str, Any]:
        selected: List[Dict[str, Any]] = []
        if ids is not None:
            for item_id in ids:
                record = self.records.get(item_id)
                if record is not None and self._matches_where(record.get("metadata", {}), where):
                    selected.append(record)
        else:
            for record in self.records.values():
                if self._matches_where(record.get("metadata", {}), where):
                    selected.append(record)
        if limit is not None:
            selected = selected[: max(0, int(limit))]
        result: Dict[str, Any] = {
            "ids": [r["id"] for r in selected],
            "documents": [r["document"] for r in selected],
            "metadatas": [r["metadata"] for r in selected],
        }
        if include_embeddings:
            result["embeddings"] = [r["embedding"] for r in selected]
        return result

    def delete(
        self,
        ids: Optional[List[str]] = None,
        where: Optional[Dict[str, Any]] = None,
    ) -> int:
        if not ids and not where:
            raise VectorValidationError("delete requires 'ids' or 'where'")
        to_remove = [item_id for item_id, r in self.records.items() if self._matches_where(r.get("metadata", {}), where)]
        if ids:
            to_remove = [item_id for item_id in to_remove if item_id in set(ids)]
        elif where is None:
            to_remove = [item_id for item_id in ids if item_id in self.records]
        for item_id in to_remove:
            self.records.pop(item_id, None)
        if to_remove:
            self._save()
        return len(to_remove)

    def count(self) -> int:
        return len(self.records)

    def peek(self, limit: int = 10) -> Dict[str, Any]:
        return self.get(limit=limit)


class ChromaVectorStore:
    """Manages persistent multimodal vector collections in ChromaDB with local fallback."""

    def __init__(
        self,
        persist_dir: Optional[str] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        collection_name: Optional[str] = None,
    ):
        if persist_dir is None:
            configured = os.getenv("CHROMADB_PERSIST_DIR")
            if configured:
                self.persist_dir = configured
            else:
                project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
                self.persist_dir = os.path.join(project_root, "storage", "chromadb")
        else:
            self.persist_dir = persist_dir
        os.makedirs(self.persist_dir, exist_ok=True)
        self.host = host or os.getenv("CHROMADB_HOST", DEFAULT_CHROMA_HOST)
        self.port = int(port or os.getenv("CHROMADB_PORT", str(DEFAULT_CHROMA_PORT)))
        self.collection_name = collection_name or os.getenv("CHROMADB_COLLECTION", DEFAULT_COLLECTION_NAME)
        self.client = None
        self.collection = None
        self._use_fallback = False
        self._write_lock = threading.RLock()
        self._document_listeners: list[
            tuple[Callable[[Dict[str, Any]], None], Callable[[List[str]], None]]
        ] = []
        self._init_client()

    def _init_client(self) -> None:
        if self.collection_name == DEFAULT_COLLECTION_NAME:
            storage_filename = "ethiopia_vectors.json"
        else:
            storage_filename = f"{self.collection_name}_vectors.json"
        storage_file = os.path.join(self.persist_dir, storage_filename)

        # 1. Dedicated ChromaDB HTTP server (heartbeat probe first).
        try:
            import urllib.request

            req = urllib.request.Request(f"http://{self.host}:{self.port}/api/v1/heartbeat")
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                if resp.status == 200:
                    import chromadb

                    client = chromadb.HttpClient(host=self.host, port=self.port)
                    self.collection = client.get_or_create_collection(
                        name=self.collection_name,
                        metadata={
                            "description": "Multimodal RAG layer for Ethiopian enterprises and media",
                            "hnsw:space": "cosine",
                        },
                    )
                    self.client = client
                    logger.info("Connected to ChromaDB HTTP server at %s:%s", self.host, self.port)
                    return
        except Exception as exc:
            logger.debug("ChromaDB HTTP probe at %s:%s did not succeed: %s", self.host, self.port, exc)

        # 2. Persistent embedded Chroma client, when the build supports it.
        try:
            import chromadb

            client = chromadb.PersistentClient(path=self.persist_dir)
            self.collection = client.get_or_create_collection(
                name=self.collection_name,
                metadata={"hnsw:space": "cosine"},
            )
            self.client = client
            logger.info("Using persistent ChromaDB client at %s", self.persist_dir)
            return
        except Exception as exc:
            logger.warning(
                "Persistent ChromaDB client is unavailable (%s). Using local vector fallback at %s",
                exc,
                storage_file,
            )

        # 3. JSON-backed vector collection with real cosine similarity.
        self.collection = LocalVectorCollection(self.collection_name, storage_file)
        self._use_fallback = True
        logger.warning("Vector store running on local JSON fallback (%s)", storage_file)

    # ------------------------------------------------------------------ #
    # Write / read API
    # ------------------------------------------------------------------ #
    def upsert(
        self,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        documents: Optional[Sequence[str]] = None,
        metadatas: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> bool:
        """Insert or replace vectors. Raises VectorValidationError on bad input."""
        ids, embeddings, documents, metadatas = _validate_batch(ids, embeddings, documents, metadatas)
        try:
            with self._write_lock:
                self.collection.upsert(
                    ids=ids,
                    embeddings=embeddings,
                    documents=documents,
                    metadatas=metadatas,
                )
                payload = {
                    "ids": ids,
                    "documents": documents,
                    "metadatas": metadatas,
                }
                for on_upsert, _ in self._document_listeners:
                    on_upsert(payload)
            return True
        except VectorValidationError:
            raise
        except Exception as exc:
            logger.error("Vector upsert failed for %d item(s): %s", len(ids), exc)
            raise

    def add_item(
        self,
        item_id: str,
        embedding: List[float],
        document: str,
        metadata: Dict[str, Any],
    ) -> bool:
        """Add a single vector entry with document text and reference metadata."""
        return self.upsert(
            ids=[item_id],
            embeddings=[embedding],
            documents=[document],
            metadatas=[metadata or {}],
        )

    def query(
        self,
        query_embedding: Sequence[float],
        n_results: int = 5,
        where_filter: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Query nearest neighbors. Returns Chroma-shaped result dicts."""
        if not isinstance(n_results, int) or n_results <= 0:
            raise VectorValidationError("n_results must be a positive integer")
        clean_query = _as_float_vector(query_embedding, "query_embedding")
        if not self.collection.count():
            return {k: [list(inner) for inner in v] for k, v in _EMPTY_QUERY_RESULT.items()}
        query_kwargs: Dict[str, Any] = {
            "query_embeddings": [clean_query],
            "n_results": n_results,
        }
        if where_filter:
            query_kwargs["where"] = where_filter
        try:
            result = self.collection.query(**query_kwargs)
        except VectorValidationError:
            raise
        except Exception as exc:
            logger.error("Vector query failed: %s", exc)
            raise
        return result

    def get(
        self,
        ids: Optional[List[str]] = None,
        where_filter: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fetch stored items by id and/or metadata filter."""
        try:
            if self._use_fallback:
                return self.collection.get(ids=ids, where=where_filter, limit=limit)
            kwargs: Dict[str, Any] = {}
            if ids:
                kwargs["ids"] = ids
            if where_filter:
                kwargs["where"] = where_filter
            if limit is not None:
                kwargs["limit"] = int(limit)
            result = self.collection.get(**kwargs)
            return {
                "ids": result.get("ids", []),
                "documents": result.get("documents", []),
                "metadatas": result.get("metadatas", []),
            }
        except VectorValidationError:
            raise
        except Exception as exc:
            logger.error("Vector get failed: %s", exc)
            raise

    def delete(
        self,
        ids: Optional[List[str]] = None,
        where_filter: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Delete by ids and/or metadata filter. Returns the number removed."""
        if not ids and not where_filter:
            raise VectorValidationError("delete requires 'ids' or 'where_filter'")
        try:
            with self._write_lock:
                ids_to_delete = self.get(ids=ids, where_filter=where_filter).get("ids", [])
                if not ids_to_delete:
                    return 0
                if self._use_fallback:
                    removed = self.collection.delete(ids=ids_to_delete)
                else:
                    kwargs: Dict[str, Any] = {}
                    if ids_to_delete:
                        kwargs["ids"] = ids_to_delete
                    if where_filter and not ids:
                        kwargs["where"] = where_filter
                    before = self.collection.count()
                    self.collection.delete(**kwargs)
                    removed = max(0, before - self.collection.count())
                if ids_to_delete:
                    for _, on_delete in self._document_listeners:
                        on_delete(ids_to_delete)
                return removed
        except VectorValidationError:
            raise
        except Exception as exc:
            logger.error("Vector delete failed: %s", exc)
            raise

    def count(self) -> int:
        """Number of vectors in the active collection."""
        try:
            return int(self.collection.count())
        except Exception as exc:
            logger.error("Vector count failed: %s", exc)
            raise

    def register_document_listener(
        self,
        on_upsert: Callable[[Dict[str, Any]], None],
        on_delete: Callable[[List[str]], None],
        on_snapshot: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        """Subscribe an auxiliary index and initialize it from one consistent snapshot."""
        with self._write_lock:
            listener = (on_upsert, on_delete)
            self._document_listeners.append(listener)
            try:
                snapshot = self.get()
                (on_snapshot or on_upsert)(snapshot)
            except Exception:
                self._document_listeners.remove(listener)
                raise

    def is_healthy(self) -> bool:
        """True when a real ChromaDB client is connected (not the local fallback)."""
        return not self._use_fallback and self.client is not None

    def list_collections(self) -> List[str]:
        if self.client is None:
            return [self.collection_name]
        try:
            return [c.name for c in self.client.list_collections()]
        except Exception as exc:
            logger.error("Could not list Chroma collections: %s", exc)
            raise


chroma_store = ChromaVectorStore()
chroma_client = chroma_store