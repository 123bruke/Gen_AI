"""Hybrid dense and BM25 retrieval with reciprocal-rank fusion."""

import hashlib
import json
import logging
import threading
import unicodedata
from typing import Any, Dict, List, Optional

from app.db.chroma_client import chroma_store
from app.db.redis_cache import cache_manager
from app.rag.bm25_index import BM25Index
from app.rag.embeddings import embedding_service
from app.rag.reranker import reranker

logger = logging.getLogger(__name__)


class RetrievalError(RuntimeError):
    """Raised when neither dense nor sparse retrieval can produce results."""


class HybridRetriever:
    """Blend independent dense and BM25 rankings, then rerank fused candidates."""

    def __init__(
        self,
        rrf_k: int = 60,
        candidate_multiplier: int = 4,
        max_candidates: int = 100,
        sparse_index: Optional[BM25Index] = None,
        cache: Any = None,
    ):
        if rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        if candidate_multiplier <= 0 or max_candidates <= 0:
            raise ValueError("candidate limits must be positive")
        self.rrf_k = rrf_k
        self.candidate_multiplier = candidate_multiplier
        self.max_candidates = max_candidates
        self.chroma = chroma_store
        self.embedder = embedding_service
        self.reranker = reranker
        self.sparse_index = sparse_index or BM25Index()
        self.cache = cache if cache is not None else cache_manager
        self._sparse_index_ready = False
        self._index_lock = threading.Lock()

    def _ensure_sparse_index(self) -> None:
        if self._sparse_index_ready:
            return
        with self._index_lock:
            if self._sparse_index_ready:
                return

            def records_from_payload(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
                ids = payload.get("ids", [])
                documents = payload.get("documents", [])
                metadatas = payload.get("metadatas", [])
                return [
                    {
                        "id": document_id,
                        "document": documents[index] if index < len(documents) else "",
                        "metadata": metadatas[index] if index < len(metadatas) else {},
                    }
                    for index, document_id in enumerate(ids)
                ]

            def index_upserts(payload: Dict[str, Any]) -> None:
                records = records_from_payload(payload)
                self.sparse_index.upsert_many(records)

            def replace_snapshot(payload: Dict[str, Any]) -> None:
                self.sparse_index.replace_all(records_from_payload(payload))

            self.chroma.register_document_listener(
                on_upsert=index_upserts,
                on_delete=self.sparse_index.delete,
                on_snapshot=replace_snapshot,
            )
            self._sparse_index_ready = True

    @staticmethod
    def _cache_key(
        query: str,
        top_k: int,
        where_filter: Optional[Dict[str, Any]],
        index_generation: int,
        rrf_k: int,
        candidate_limit: int,
    ) -> str:
        normalized_query = unicodedata.normalize("NFKC", query).casefold()
        key_data = json.dumps(
            {
                "query": normalized_query,
                "top_k": top_k,
                "where_filter": where_filter or {},
                "index_generation": index_generation,
                "rrf_k": rrf_k,
                "candidate_limit": candidate_limit,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(key_data.encode("utf-8")).hexdigest()
        return f"hybrid:{digest}"

    @staticmethod
    def _dense_candidates(result: Dict[str, Any]) -> List[Dict[str, Any]]:
        ids = result.get("ids", [[]])
        documents = result.get("documents", [[]])
        metadatas = result.get("metadatas", [[]])
        distances = result.get("distances", [[]])
        ids = ids[0] if ids else []
        documents = documents[0] if documents else []
        metadatas = metadatas[0] if metadatas else []
        distances = distances[0] if distances else []
        candidates = []
        for index, document_id in enumerate(ids):
            candidates.append(
                {
                    "id": document_id,
                    "document": documents[index] if index < len(documents) else "",
                    "metadata": metadatas[index] if index < len(metadatas) else {},
                    "dense_distance": distances[index]
                    if index < len(distances)
                    else None,
                }
            )
        return candidates

    def retrieve(
        self,
        query: str,
        top_k: int = 5,
        where_filter: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if not isinstance(top_k, int) or top_k <= 0:
            raise ValueError("top_k must be a positive integer")

        try:
            self._ensure_sparse_index()
            generation = self.sparse_index.generation
        except Exception as exc:
            generation = self.sparse_index.generation
            sparse_initialization_error: Optional[Exception] = exc
            logger.exception("BM25 index initialization failed")
        else:
            sparse_initialization_error = None

        candidate_limit = min(
            max(top_k * self.candidate_multiplier, top_k),
            self.max_candidates,
        )
        cache_key = self._cache_key(
            query,
            top_k,
            where_filter,
            generation,
            self.rrf_k,
            candidate_limit,
        )
        if sparse_initialization_error is None:
            try:
                cached = self.cache.get(cache_key)
                if cached is not None:
                    return cached
            except Exception:
                logger.exception("Hybrid retrieval cache lookup failed")
        dense_error: Optional[Exception] = None
        sparse_error = sparse_initialization_error
        dense_candidates: List[Dict[str, Any]] = []
        sparse_candidates: List[Dict[str, Any]] = []

        try:
            query_embedding = self.embedder.embed_query(query)
            dense_result = self.chroma.query(
                query_embedding=query_embedding,
                n_results=candidate_limit,
                where_filter=where_filter,
            )
            dense_candidates = self._dense_candidates(dense_result)
        except Exception as exc:
            dense_error = exc
            logger.exception("Dense retrieval failed")

        if sparse_error is None:
            try:
                sparse_candidates = self.sparse_index.search(
                    query,
                    top_k=candidate_limit,
                    where_filter=where_filter,
                )
            except Exception as exc:
                sparse_error = exc
                logger.exception("BM25 retrieval failed")

        if dense_error is not None and sparse_error is not None:
            raise RetrievalError(
                "Dense and BM25 retrieval both failed"
            ) from dense_error

        candidate_map: Dict[str, Dict[str, Any]] = {}
        rankings = (
            ("dense", dense_candidates),
            ("bm25", sparse_candidates),
        )
        rrf_scores: Dict[str, float] = {}
        for method, candidates in rankings:
            for rank, candidate in enumerate(candidates):
                document_id = candidate["id"]
                merged = candidate_map.setdefault(
                    document_id,
                    {
                        "id": document_id,
                        "document": candidate.get("document", ""),
                        "metadata": candidate.get("metadata") or {},
                        "retrieval_methods": [],
                    },
                )
                if method == "bm25" and candidate.get("document"):
                    merged["document"] = candidate["document"]
                    merged["metadata"] = candidate.get("metadata") or {}
                    merged["bm25_score"] = candidate.get("bm25_score")
                elif method == "dense":
                    merged["dense_distance"] = candidate.get("dense_distance")
                merged["retrieval_methods"].append(method)
                rrf_scores[document_id] = rrf_scores.get(document_id, 0.0) + (
                    1.0 / (self.rrf_k + rank + 1)
                )

        if not candidate_map:
            if dense_error is not None or sparse_error is not None:
                raise RetrievalError(
                    "Retrieval failed and produced no candidates"
                ) from (dense_error or sparse_error)
            return []

        degraded_retrievers = []
        if dense_error is not None:
            degraded_retrievers.append("dense")
        if sparse_error is not None:
            degraded_retrievers.append("bm25")
        fused = []
        for document_id, candidate in candidate_map.items():
            item = dict(candidate)
            item["retrieval_methods"] = list(dict.fromkeys(item["retrieval_methods"]))
            item["rrf_score"] = rrf_scores[document_id]
            item["retrieval_mode"] = (
                "degraded"
                if degraded_retrievers
                else "hybrid"
                if len(item["retrieval_methods"]) > 1
                else f"{item['retrieval_methods'][0]}_only"
            )
            item["degraded_retrievers"] = list(degraded_retrievers)
            fused.append(item)
        fused.sort(key=lambda item: (-item["rrf_score"], item["id"]))

        reranker_mode = "not_applied"
        try:
            reranked = self.reranker.rerank(
                query,
                fused[:candidate_limit],
                top_k=top_k,
            )
            if reranked:
                reranker_mode = reranked[0].get("reranker_mode", "unknown")
        except Exception:
            logger.exception("Reranking failed; returning fused retrieval results")
            reranked = fused[:top_k]
            reranker_mode = "failed"
        for item in reranked:
            item.setdefault("reranker_mode", reranker_mode)

        if dense_error is None and sparse_error is None:
            try:
                self.cache.set(cache_key, reranked, ttl_seconds=1800)
            except Exception:
                logger.exception("Hybrid retrieval cache write failed")
        return reranked


hybrid_retriever = HybridRetriever()
