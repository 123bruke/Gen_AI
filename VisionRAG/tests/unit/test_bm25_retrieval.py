from typing import Any, Dict, List, Optional

import pytest

from app.rag.bm25_index import BM25Index
from app.rag.hybrid_retriever import HybridRetriever, RetrievalError
from app.db.chroma_client import ChromaVectorStore


class FakeVectorStore:
    def __init__(
        self, records: List[Dict[str, Any]], dense_ids: Optional[List[str]] = None
    ):
        self.records = {record["id"]: record for record in records}
        self.dense_ids = dense_ids if dense_ids is not None else list(self.records)
        self.listeners = []
        self.query_error: Optional[Exception] = None

    @staticmethod
    def _payload(records: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "ids": [record["id"] for record in records],
            "documents": [record["document"] for record in records],
            "metadatas": [record["metadata"] for record in records],
        }

    def register_document_listener(self, on_upsert, on_delete, on_snapshot=None):
        self.listeners.append((on_upsert, on_delete))
        payload = self._payload(list(self.records.values()))
        (on_snapshot or on_upsert)(payload)

    def query(self, query_embedding, n_results, where_filter=None):
        if self.query_error:
            raise self.query_error
        records = [
            self.records[document_id]
            for document_id in self.dense_ids
            if document_id in self.records
            and all(
                self.records[document_id]["metadata"].get(key) == value
                for key, value in (where_filter or {}).items()
            )
        ][:n_results]
        return {
            "ids": [[record["id"] for record in records]],
            "documents": [[record["document"] for record in records]],
            "metadatas": [[record["metadata"] for record in records]],
            "distances": [[0.1 for _ in records]],
        }

    def upsert(self, record: Dict[str, Any]) -> None:
        self.records[record["id"]] = record
        payload = self._payload([record])
        for on_upsert, _ in self.listeners:
            on_upsert(payload)

    def delete(self, document_id: str) -> None:
        self.records.pop(document_id, None)
        for _, on_delete in self.listeners:
            on_delete([document_id])


class FakeEmbedder:
    def embed_query(self, query: str) -> List[float]:
        return [1.0]


class FakeCache:
    def get(self, key: str):
        return None

    def set(self, key: str, value, ttl_seconds: int):
        return None


class FakeReranker:
    def rerank(self, query: str, candidates: List[Dict[str, Any]], top_k: int):
        results = candidates[:top_k]
        for result in results:
            result["reranker_mode"] = "test"
        return results


def _record(document_id: str, document: str, category: str = "science"):
    return {
        "id": document_id,
        "document": document,
        "metadata": {"category": category},
    }


def _retriever(store: FakeVectorStore, sparse_index=None) -> HybridRetriever:
    retriever = HybridRetriever(sparse_index=sparse_index, cache=FakeCache())
    retriever.chroma = store
    retriever.embedder = FakeEmbedder()
    retriever.reranker = FakeReranker()
    return retriever


def test_bm25_uses_term_frequency_length_and_metadata_filter():
    index = BM25Index()
    index.replace_all(
        [
            _record("short", "volcano volcano ash"),
            _record("long", "volcano ash " + "unrelated " * 30),
            _record("other-category", "volcano volcano ash", "history"),
        ]
    )

    results = index.search("volcano", top_k=3, where_filter={"category": "science"})

    assert {item["id"] for item in results} == {"short", "long"}
    assert results[0]["id"] == "short"
    assert all(item["bm25_score"] > 0 for item in results)


def test_bm25_upsert_and_delete_update_postings_and_generation():
    index = BM25Index()
    generation = index.generation
    index.upsert_many([_record("doc", "biology cell")])
    assert index.search("biology")[0]["id"] == "doc"
    assert index.generation == generation + 1

    index.upsert_many([_record("doc", "geology basalt")])
    assert index.search("biology") == []
    assert index.search("basalt")[0]["id"] == "doc"

    assert index.delete(["doc"]) == 1
    assert index.search("basalt") == []


def test_hybrid_search_includes_independent_sparse_candidates_and_fuses_ranks():
    records = [
        _record("dense", "unrelated astronomy material"),
        _record("sparse", "volcano geology eruption"),
        _record("both", "volcano eruption and geology"),
    ]
    store = FakeVectorStore(records, dense_ids=["both", "dense"])
    retriever = _retriever(store)

    results = retriever.retrieve("volcano geology", top_k=3)

    assert {item["id"] for item in results} == {"dense", "sparse", "both"}
    both = next(item for item in results if item["id"] == "both")
    sparse = next(item for item in results if item["id"] == "sparse")
    assert both["retrieval_methods"] == ["dense", "bm25"]
    assert both["rrf_score"] == pytest.approx((1 / 61) + (1 / 62))
    assert sparse["retrieval_methods"] == ["bm25"]
    assert sparse["retrieval_mode"] == "bm25_only"


def test_chroma_upserts_and_deletes_keep_bm25_index_in_sync():
    store = FakeVectorStore([_record("first", "water cycle")])
    retriever = _retriever(store)
    retriever._ensure_sparse_index()

    store.upsert(_record("second", "photosynthesis chlorophyll"))
    assert [item["id"] for item in retriever.sparse_index.search("photosynthesis")] == [
        "second"
    ]

    store.delete("first")
    assert retriever.sparse_index.search("water") == []


def test_local_chroma_writes_and_deletes_notify_sparse_index(tmp_path):
    store = ChromaVectorStore(
        persist_dir=str(tmp_path),
        host="127.0.0.1",
        port=1,
        collection_name="bm25-listener-test",
    )
    index = BM25Index()
    store.register_document_listener(
        on_upsert=lambda payload: index.upsert_many(
            [
                {
                    "id": document_id,
                    "document": payload["documents"][position],
                    "metadata": payload["metadatas"][position],
                }
                for position, document_id in enumerate(payload["ids"])
            ]
        ),
        on_delete=index.delete,
        on_snapshot=lambda payload: index.replace_all(
            [
                {
                    "id": document_id,
                    "document": payload["documents"][position],
                    "metadata": payload["metadatas"][position],
                }
                for position, document_id in enumerate(payload["ids"])
            ]
        ),
    )
    store.upsert(
        ids=["chroma-doc"],
        embeddings=[[1.0, 0.0]],
        documents=["water cycle evaporation"],
        metadatas=[{"subject": "science"}],
    )
    assert index.search("evaporation")[0]["id"] == "chroma-doc"

    assert store.delete(ids=["chroma-doc"]) == 1
    assert index.search("evaporation") == []


def test_sparse_retrieval_survives_dense_failure():
    store = FakeVectorStore([_record("sparse", "tectonic plate movement")])
    store.query_error = RuntimeError("dense unavailable")
    retriever = _retriever(store)

    results = retriever.retrieve("tectonic plate", top_k=2)

    assert [item["id"] for item in results] == ["sparse"]
    assert results[0]["retrieval_mode"] == "degraded"
    assert results[0]["degraded_retrievers"] == ["dense"]


def test_dense_retrieval_survives_sparse_failure():
    store = FakeVectorStore([_record("dense", "tectonic plate movement")])
    retriever = _retriever(store)
    retriever.sparse_index.search = lambda *args, **kwargs: (_ for _ in ()).throw(
        RuntimeError("BM25 unavailable")
    )

    results = retriever.retrieve("tectonic plate", top_k=2)

    assert [item["id"] for item in results] == ["dense"]
    assert results[0]["degraded_retrievers"] == ["bm25"]


def test_retrieval_raises_when_both_retrievers_fail():
    store = FakeVectorStore([_record("doc", "tectonic plate movement")])
    store.query_error = RuntimeError("dense unavailable")
    retriever = _retriever(store)
    retriever.sparse_index.search = lambda *args, **kwargs: (_ for _ in ()).throw(
        RuntimeError("BM25 unavailable")
    )

    with pytest.raises(RetrievalError, match="both failed"):
        retriever.retrieve("tectonic plate")


def test_cache_key_includes_filters_and_index_generation():
    first = HybridRetriever._cache_key("Query", 3, {"subject": "biology"}, 4, 60, 12)
    other_filter = HybridRetriever._cache_key(
        "Query", 3, {"subject": "history"}, 4, 60, 12
    )
    other_generation = HybridRetriever._cache_key(
        "Query", 3, {"subject": "biology"}, 5, 60, 12
    )
    other_fusion = HybridRetriever._cache_key(
        "Query", 3, {"subject": "biology"}, 4, 50, 12
    )

    assert first != other_filter
    assert first != other_generation
    assert first != other_fusion
