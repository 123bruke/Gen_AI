"""Small, manually judged educational retrieval benchmark."""

import json
import math
from pathlib import Path
import sys
import time
from typing import Any, Dict, List

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


CASES = [
    {
        "subject": "Mathematics",
        "query": "How can the roots of a quadratic equation be found using its discriminant?",
        "relevant": ["math-discriminant", "math-roots"],
    },
    {
        "subject": "Physics",
        "query": "Explain how force, mass, and acceleration are related by Newton's second law.",
        "relevant": ["physics-newton", "physics-force"],
    },
    {
        "subject": "Chemistry",
        "query": "How do atoms share electron pairs when they form covalent bonds?",
        "relevant": ["chemistry-covalent", "chemistry-electrons"],
    },
    {
        "subject": "Biology",
        "query": "What is the role of mitochondria in cellular respiration and ATP production?",
        "relevant": ["biology-mitochondria", "biology-respiration"],
    },
    {
        "subject": "Geography",
        "query": "How do seasonal monsoon winds influence rainfall in the Ethiopian highlands?",
        "relevant": ["geography-monsoon", "geography-rainfall"],
    },
    {
        "subject": "History",
        "query": "What factors contributed to Ethiopia's victory over Italy at the Battle of Adwa?",
        "relevant": ["history-adwa", "history-victory"],
    },
]

DOCUMENTS = [
    (
        "math-discriminant",
        "Mathematics",
        "The quadratic formula uses the discriminant b squared minus four ac to determine the number and nature of roots.",
    ),
    (
        "math-roots",
        "Mathematics",
        "A quadratic equation can be solved by factoring, completing the square, or applying the quadratic formula to find its roots.",
    ),
    (
        "physics-newton",
        "Physics",
        "Newton's second law states that the net force on an object equals its mass multiplied by its acceleration.",
    ),
    (
        "physics-force",
        "Physics",
        "Acceleration increases with applied force and decreases as the mass of an object increases.",
    ),
    (
        "chemistry-covalent",
        "Chemistry",
        "A covalent chemical bond forms when atoms share one or more pairs of valence electrons.",
    ),
    (
        "chemistry-electrons",
        "Chemistry",
        "Shared electron pairs hold bonded atoms together in molecules such as water and methane.",
    ),
    (
        "biology-mitochondria",
        "Biology",
        "Mitochondria convert energy from nutrients into ATP through aerobic cellular respiration.",
    ),
    (
        "biology-respiration",
        "Biology",
        "Cellular respiration breaks down glucose and transfers usable energy to ATP, primarily in mitochondria.",
    ),
    (
        "geography-monsoon",
        "Geography",
        "Seasonal monsoon wind patterns transport moist air and shape rainfall across the Ethiopian highlands.",
    ),
    (
        "geography-rainfall",
        "Geography",
        "The Ethiopian highlands receive seasonal precipitation influenced by shifting winds and regional topography.",
    ),
    (
        "history-adwa",
        "History",
        "At the Battle of Adwa in 1896, Ethiopian forces defeated the invading Italian army.",
    ),
    (
        "history-victory",
        "History",
        "Ethiopia's victory at Adwa preserved its sovereignty through coordinated leadership and military resistance.",
    ),
]


class _DenseFixture:
    """Cosine-search fixture using the same embeddings as the application."""

    def __init__(self, records: List[Dict[str, Any]]):
        self.records = {record["id"]: record for record in records}

    def register_document_listener(self, on_upsert, on_delete, on_snapshot=None):
        payload = {
            "ids": list(self.records),
            "documents": [record["document"] for record in self.records.values()],
            "metadatas": [record["metadata"] for record in self.records.values()],
        }
        (on_snapshot or on_upsert)(payload)

    def query(self, query_embedding, n_results, where_filter=None):
        query = np.asarray(query_embedding, dtype=np.float32)
        ranked = []
        for record in self.records.values():
            metadata = record["metadata"]
            if where_filter and any(
                metadata.get(key) != value for key, value in where_filter.items()
            ):
                continue
            vector = np.asarray(record["embedding"], dtype=np.float32)
            denom = float(np.linalg.norm(query) * np.linalg.norm(vector))
            similarity = float(np.dot(query, vector) / denom) if denom else 0.0
            ranked.append((1.0 - similarity, record))
        ranked.sort(key=lambda pair: (pair[0], pair[1]["id"]))
        selected = ranked[:n_results]
        return {
            "ids": [[record["id"] for _, record in selected]],
            "documents": [[record["document"] for _, record in selected]],
            "metadatas": [[record["metadata"] for _, record in selected]],
            "distances": [[distance for distance, _ in selected]],
        }


class _Cache:
    def get(self, key):
        return None

    def set(self, key, value, ttl_seconds):
        return None


class _IdentityReranker:
    def rerank(self, query, candidates, top_k):
        return candidates[:top_k]


def _metrics(ranking: List[str], relevant: set[str], k: int) -> Dict[str, float]:
    top = ranking[:k]
    hits = [int(document_id in relevant) for document_id in top]
    dcg = sum(hit / math.log2(index + 2) for index, hit in enumerate(hits))
    ideal = sum(1.0 / math.log2(index + 2) for index in range(min(k, len(relevant))))
    first_relevant_rank = next(
        (index + 1 for index, document_id in enumerate(top) if document_id in relevant),
        None,
    )
    return {
        f"precision@{k}": sum(hits) / k,
        f"recall@{k}": sum(hits) / len(relevant),
        "mrr": 1.0 / first_relevant_rank if first_relevant_rank else 0.0,
        f"ndcg@{k}": dcg / ideal if ideal else 0.0,
    }


def _percentile(values: List[float], percentile: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percentile * len(ordered)) - 1)]


def main() -> None:
    from app.rag.bm25_index import BM25Index
    from app.rag.embeddings import embedding_service
    from app.rag.hybrid_retriever import HybridRetriever
    from app.rag.reranker import CrossEncoderReranker

    document_texts = [document for _, _, document in DOCUMENTS]
    query_texts = [case["query"] for case in CASES]
    started = time.perf_counter()
    embeddings = embedding_service.embed_documents(document_texts + query_texts)
    embedding_seconds = time.perf_counter() - started

    records = [
        {
            "id": document_id,
            "document": text,
            "metadata": {"subject": subject},
            "embedding": embeddings[index],
        }
        for index, (document_id, subject, text) in enumerate(DOCUMENTS)
    ]
    vector_store = _DenseFixture(records)
    sparse_index = BM25Index()
    sparse_index.replace_all(records)
    hybrid = HybridRetriever(sparse_index=sparse_index, cache=_Cache())
    hybrid.chroma = vector_store
    hybrid.embedder = type(
        "MappedEmbedder",
        (),
        {
            "embed_query": lambda self, query: embeddings[
                len(DOCUMENTS) + query_texts.index(query)
            ]
        },
    )()
    hybrid.reranker = _IdentityReranker()
    index_started = time.perf_counter()
    hybrid._ensure_sparse_index()
    index_initialization_seconds = time.perf_counter() - index_started
    production_reranker = CrossEncoderReranker()
    reranker_started = time.perf_counter()
    production_reranker._load_model()
    reranker_initialization_seconds = time.perf_counter() - reranker_started

    methods: Dict[str, List[Dict[str, Any]]] = {
        "sparse": [],
        "dense": [],
        "hybrid": [],
        "reranked": [],
    }
    latencies: Dict[str, List[float]] = {name: [] for name in methods}
    observed_reranker_modes = set()
    subject_results = []
    k = 3
    for case in CASES:
        query = case["query"]
        query_vector = embeddings[len(DOCUMENTS) + query_texts.index(query)]

        start = time.perf_counter()
        sparse = sparse_index.search(query, top_k=len(DOCUMENTS))
        latencies["sparse"].append(time.perf_counter() - start)
        methods["sparse"].append([item["id"] for item in sparse])

        start = time.perf_counter()
        dense = vector_store.query(query_vector, n_results=len(DOCUMENTS))
        latencies["dense"].append(time.perf_counter() - start)
        methods["dense"].append(dense["ids"][0])

        start = time.perf_counter()
        fused = hybrid.retrieve(query, top_k=k)
        latencies["hybrid"].append(time.perf_counter() - start)
        methods["hybrid"].append([item["id"] for item in fused])

        hybrid.reranker = production_reranker
        start = time.perf_counter()
        reranked = hybrid.retrieve(query, top_k=k)
        latencies["reranked"].append(time.perf_counter() - start)
        methods["reranked"].append([item["id"] for item in reranked])
        observed_reranker_modes.update(
            item.get("reranker_mode", "unknown") for item in reranked
        )
        hybrid.reranker = _IdentityReranker()

        relevant = set(case["relevant"])
        subject_results.append(
            {
                "subject": case["subject"],
                "metrics": {
                    method: _metrics(methods[method][-1], relevant, k)
                    for method in methods
                },
            }
        )

    report = {
        "dataset": {
            "description": "Manually authored educational retrieval cases; two relevant chunks per query.",
            "subjects": [case["subject"] for case in CASES],
            "document_count": len(DOCUMENTS),
            "query_count": len(CASES),
            "k": k,
            "relevance_labels": "Exact-match judgments curated in this script; not a representative production corpus.",
        },
        "embedding_model": getattr(
            embedding_service.encoder, "model_name", "configured encoder"
        ),
        "embedding_preparation_seconds": round(embedding_seconds, 4),
        "bm25_index_initialization_seconds": round(index_initialization_seconds, 4),
        "reranker_initialization_seconds": round(reranker_initialization_seconds, 4),
        "latency_note": "Per-query retrieval latency excludes the batched embedding preparation reported above.",
        "metrics": {},
        "per_subject": subject_results,
        "reranker_modes": sorted(observed_reranker_modes),
    }
    metric_names = list(_metrics([], {"relevant"}, k))
    for method in methods:
        report["metrics"][method] = {
            metric: round(
                sum(
                    _metrics(ranking, set(case["relevant"]), k)[metric]
                    for ranking, case in zip(methods[method], CASES)
                )
                / len(CASES),
                4,
            )
            for metric in metric_names
        }
        report["metrics"][method]["mean_latency_ms"] = round(
            1000 * sum(latencies[method]) / len(latencies[method]),
            3,
        )
        report["metrics"][method]["p95_latency_ms"] = round(
            1000 * _percentile(latencies[method], 0.95),
            3,
        )

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
