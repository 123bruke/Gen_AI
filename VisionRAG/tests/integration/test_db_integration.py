"""
Integration tests for the VisionRAG database layer using temporary local
backends. No network services are required:
- vector storage uses the real JSON-backed Chroma fallback collection
- semantic cache uses SQLite plus that vector collection
- log database uses a real SQLite file
- Redis runs in fallback mode when no server is reachable
"""

import os
import tempfile

from app.db.chroma_client import ChromaVectorStore
from app.db.log_db import SimpleLogDatabase
from app.db.redis_cache import RedisCacheManager
from app.db.semantic_cache import SemanticCache
from app.rag.embeddings import embedding_service


def test_vector_store_and_log_db_roundtrip():
    tmp_dir = tempfile.mkdtemp()
    store = ChromaVectorStore(persist_dir=tmp_dir, collection_name="integration_vectors")
    logs = SimpleLogDatabase(os.path.join(tmp_dir, "logs.db"))

    doc_text = "Ethiopian Airlines operates a Boeing fleet from Bole International Airport."
    embedding = embedding_service.embed_query(doc_text)
    assert store.upsert(ids=["doc-1"], embeddings=[embedding], documents=[doc_text], metadatas=[{"topic": "aviation"}]) is True

    log_id = logs.record_event("VECTOR_UPSERT", stage="INGEST", status="INFO", message="doc-1 indexed", payload={"doc_id": "doc-1"})
    assert log_id > 0

    result = store.query(embedding, n_results=1, where_filter={"topic": "aviation"})
    assert result["ids"] == [["doc-1"]]
    assert store.get(ids=["doc-1"])["documents"] == [doc_text]
    assert logs.get_logs(event_type="VECTOR_UPSERT")[0]["details"]["doc_id"] == "doc-1"


def test_semantic_cache_uses_real_vector_collection_and_sqlite():
    tmp_dir = tempfile.mkdtemp()
    vector_store = ChromaVectorStore(persist_dir=tmp_dir, collection_name="integration_semantic")

    # Controlled embeddings make the threshold check deterministic while the
    # vector collection and SQLite remain real local backends.
    vectors = {
        "ethiopian airlines fleet size": [1.0, 0.0, 0.0],
        "fleet size of ethiopian airlines": [0.99, 0.1, 0.0],
        "ethiopian coffee ceremony": [0.0, 0.0, 1.0],
    }
    embed = lambda text: vectors.get(text.lower().strip(), [0.0, 1.0, 0.0])
    cache = SemanticCache(
        db_filename=os.path.join(tmp_dir, "semantic.db"),
        vector_store=vector_store,
        embed_fn=embed,
    )
    answer = (
        "Ethiopian Airlines operates more than 140 aircraft and uses Bole International "
        "Airport in Addis Ababa as its main hub."
    )

    assert cache.store("Ethiopian Airlines fleet size", answer, {"videos": []}, "integration") is True
    assert vector_store.count() == 1

    semantic_hit = cache.lookup("Fleet size of Ethiopian Airlines", threshold=0.9)
    assert semantic_hit is not None
    assert semantic_hit["text"] == answer
    assert semantic_hit["multimodal"] == {"videos": []}
    assert semantic_hit["similarity_score"] >= 0.9

    assert cache.lookup("Ethiopian coffee ceremony", threshold=0.9) is None
    assert cache.lookup("Ethiopian Airlines fleet size", namespace="other-tenant") is None

    reopened = SemanticCache(
        db_filename=os.path.join(tmp_dir, "semantic.db"),
        vector_store=ChromaVectorStore(persist_dir=tmp_dir, collection_name="integration_semantic"),
        embed_fn=embed,
    )
    assert reopened.lookup("Ethiopian Airlines fleet size")["text"] == answer


def test_redis_fallback_when_server_unavailable():
    # Port 1 on loopback is not a Redis server; the manager must fall back
    # to memory and report itself unhealthy instead of pretending to connect.
    manager = RedisCacheManager(host="127.0.0.1", port=1, fallback_enabled=True, connect_timeout_seconds=0.5)
    try:
        assert manager.is_healthy() is False
        assert manager.set("integration:key", {"ok": True}, ttl_seconds=30) is True
        assert manager.get("integration:key") == {"ok": True}
        assert manager.exists("integration:key") is True
        assert manager.delete("integration:key") == 1
        assert manager.get("integration:key") is None
    finally:
        manager.close_quietly()
