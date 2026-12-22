"""
Unit tests for the VisionRAG database layer:
- RedisCacheManager (fakeredis for real Redis command semantics)
- ChromaVectorStore (temporary local vector collection)
- SemanticCache (SQLite + temporary vector collection + controlled embeddings)
- SimpleLogDatabase (temporary SQLite file)
"""

import json
import os
import sqlite3
import tempfile

import fakeredis
import numpy as np
import pytest

from app.db.chroma_client import ChromaVectorStore, LocalVectorCollection, VectorValidationError
from app.db.log_db import SimpleLogDatabase
from app.db.redis_cache import RedisCacheManager, RedisCacheError
from app.db.semantic_cache import SemanticCache


# --------------------------------------------------------------------------- #
# Redis cache
# --------------------------------------------------------------------------- #
def _make_fake_redis_manager(monkeypatch):
    """Create a RedisCacheManager wired to a fakeredis server."""
    monkeypatch.setattr(RedisCacheManager, "_connect", lambda self: None)
    manager = RedisCacheManager(default_ttl_seconds=60)
    fake = fakeredis.FakeRedis(decode_responses=False)
    manager._redis = fake
    manager._last_health_result = True
    return manager, fake


def test_redis_set_get_exists_delete_and_ttl(monkeypatch):
    manager, fake = _make_fake_redis_manager(monkeypatch)

    assert manager.set("vision:key", {"answer": "Addis Ababa", "items": [1, 2, 3]}, ttl_seconds=120) is True
    assert manager.get("vision:key") == {"answer": "Addis Ababa", "items": [1, 2, 3]}
    assert manager.exists("vision:key") is True
    assert 0 < manager.ttl("vision:key") <= 120
    assert fake.exists("vision:key") == 1

    assert manager.delete("vision:key") == 1
    assert manager.get("vision:key") is None
    assert manager.exists("vision:key") is False


def test_redis_serializes_numpy_values(monkeypatch):
    manager, _ = _make_fake_redis_manager(monkeypatch)
    value = {"vector": np.array([0.1, 0.2, 0.3], dtype=np.float32)}
    assert manager.set("vision:vector", value, ttl_seconds=60) is True
    loaded = manager.get("vision:vector")
    assert np.allclose(loaded["vector"], value["vector"])


def test_redis_unserializable_value_is_reported(monkeypatch):
    manager, _ = _make_fake_redis_manager(monkeypatch)
    assert manager.set("vision:bad", lambda: 1, ttl_seconds=60) is False
    assert manager.get("vision:bad") is None


def test_redis_clear_with_pattern(monkeypatch):
    manager, _ = _make_fake_redis_manager(monkeypatch)
    manager.set("hybrid:a", 1, ttl_seconds=60)
    manager.set("hybrid:b", 2, ttl_seconds=60)
    manager.set("other:c", 3, ttl_seconds=60)

    removed = manager.clear(pattern="hybrid:*")

    assert removed == 2
    assert manager.get("hybrid:a") is None
    assert manager.get("hybrid:b") is None
    assert manager.get("other:c") == 3


def test_redis_health_and_empty_key_validation(monkeypatch):
    manager, _ = _make_fake_redis_manager(monkeypatch)
    assert manager.ping() is True
    assert manager.is_healthy() is True
    with pytest.raises(ValueError):
        manager.get("")
    with pytest.raises(ValueError):
        manager.set("", 1)


def test_redis_corrupted_payload_raises_serialization_error():
    with pytest.raises(RedisCacheError):
        RedisCacheManager._loads(b"not-a-pickle")


# --------------------------------------------------------------------------- #
# Vector store
# --------------------------------------------------------------------------- #
def _new_store():
    return ChromaVectorStore(persist_dir=tempfile.mkdtemp(), collection_name="unit_vectors")


def test_vector_store_upsert_query_and_ordering():
    store = _new_store()
    assert store._use_fallback is True
    assert store.is_healthy() is False

    assert store.upsert(
        ids=["doc-a", "doc-b"],
        embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        documents=["exact match", "orthogonal match"],
        metadatas=[{"topic": "a"}, {"topic": "b"}],
    ) is True
    assert store.count() == 2

    result = store.query([1.0, 0.0, 0.0], n_results=2)
    assert result["ids"] == [["doc-a", "doc-b"]]
    assert result["distances"][0][0] == pytest.approx(0.0)
    assert result["distances"][0][1] == pytest.approx(1.0)


def test_vector_store_where_filter_get_delete_and_persistence():
    tmp_dir = tempfile.mkdtemp()
    store = ChromaVectorStore(persist_dir=tmp_dir, collection_name="unit_vectors")
    store.upsert(
        ids=["x1", "y1"],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
        documents=["doc x", "doc y"],
        metadatas=[{"category": "x"}, {"category": "y"}],
    )

    filtered = store.query([1.0, 0.0], n_results=5, where_filter={"category": "y"})
    assert filtered["ids"] == [["y1"]]

    fetched = store.get(ids=["x1"])
    assert fetched["ids"] == ["x1"]
    assert fetched["documents"] == ["doc x"]
    assert fetched["metadatas"] == [{"category": "x"}]

    reopened = ChromaVectorStore(persist_dir=tmp_dir, collection_name="unit_vectors")
    assert reopened.count() == 2

    assert reopened.delete(ids=["x1"]) == 1
    assert reopened.count() == 1
    assert reopened.get(ids=["x1"])["ids"] == []
    with pytest.raises(VectorValidationError):
        reopened.delete()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ids": [], "embeddings": []},
        {"ids": ["a"], "embeddings": [[1.0], [2.0]]},
        {"ids": [""], "embeddings": [[1.0]]},
        {"ids": ["a"], "embeddings": [[float("nan")]]},
        {"ids": ["a"], "embeddings": [[1.0]], "documents": ["d1", "d2"]},
        {"ids": ["a"], "embeddings": [[1.0]], "metadatas": [{"topic": object()}]},
    ],
)
def test_vector_store_upsert_validation(kwargs):
    store = _new_store()
    with pytest.raises(VectorValidationError):
        store.upsert(**kwargs)


def test_vector_store_rejects_dimension_mismatch():
    store = _new_store()
    store.upsert(ids=["a"], embeddings=[[1.0, 0.0, 0.0]])
    with pytest.raises(VectorValidationError):
        store.upsert(ids=["b"], embeddings=[[1.0, 0.0]])
    with pytest.raises(VectorValidationError):
        store.query([1.0, 0.0], n_results=1)
    with pytest.raises(VectorValidationError):
        store.query([1.0, 0.0, 0.0], n_results=0)


def test_local_collection_skips_legacy_dimension_records():
    tmp_dir = tempfile.mkdtemp()
    storage_file = os.path.join(tmp_dir, "legacy.json")
    # Simulate an old storage file that holds records of two dimensions.
    with open(storage_file, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "old": {"id": "old", "embedding": [1.0, 0.0], "document": "legacy", "metadata": {}},
                "new": {"id": "new", "embedding": [1.0, 0.0, 0.0], "document": "current", "metadata": {}},
            },
            handle,
        )
    collection = LocalVectorCollection("legacy", storage_file)

    result = collection.query([[1.0, 0.0, 0.0]], n_results=5)
    assert result["ids"] == [["new"]]

    with pytest.raises(VectorValidationError):
        collection.query([[1.0, 0.0, 0.0, 0.0]], n_results=5)


# --------------------------------------------------------------------------- #
# Semantic cache
# --------------------------------------------------------------------------- #
LONG_ANSWER = (
    "Addis Ababa is the capital city of Ethiopia, the seat of the federal government, "
    "and the headquarters of the African Union."
)


def _new_semantic_cache(vector_store=None, embed_fn=None):
    tmp_dir = tempfile.mkdtemp()
    if vector_store is None:
        vector_store = ChromaVectorStore(persist_dir=tmp_dir, collection_name="unit_semantic")
    cache = SemanticCache(
        db_filename=os.path.join(tmp_dir, "semantic.db"),
        vector_store=vector_store,
        embed_fn=embed_fn,
    )
    return cache, tmp_dir


def test_semantic_cache_exact_lookup_increments_hits():
    cache, _ = _new_semantic_cache(embed_fn=lambda text: [1.0, 0.0])
    assert cache.store("What is the capital of Ethiopia?", LONG_ANSWER, {"books": []}, "test") is True

    hit = cache.lookup("what is the capital of ethiopia")
    assert hit is not None
    assert hit["text"] == LONG_ANSWER
    assert hit["multimodal"] == {"books": []}
    assert hit["hit_count"] == 2

    stats = cache.get_stats()
    assert stats["total_cached_queries"] == 1
    assert stats["total_hits"] == 2


def test_semantic_cache_vector_threshold_behaviour():
    vectors = {
        "what is the capital of ethiopia": [1.0, 0.0, 0.0],
        "capital city of ethiopia": [0.98, 0.2, 0.0],
        "best coffee in japan": [0.0, 0.0, 1.0],
    }
    embed = lambda text: vectors.get(text.lower().strip(), [0.0, 1.0, 0.0])
    cache, _ = _new_semantic_cache(embed_fn=embed)
    cache.store("What is the capital of Ethiopia", LONG_ANSWER)

    hit = cache.lookup("capital city of Ethiopia", threshold=0.9)
    assert hit is not None
    assert hit["similarity_score"] == pytest.approx(0.98, abs=0.01)
    assert "Semantic cache hit" in hit["reasoning"]

    assert cache.lookup("capital city of Ethiopia", threshold=0.999) is None
    assert cache.lookup("best coffee in japan", threshold=0.9) is None


def test_semantic_cache_namespace_isolation():
    cache, _ = _new_semantic_cache(embed_fn=lambda text: [1.0, 0.0])
    query = "What is the capital of Ethiopia?"
    cache.store(query, LONG_ANSWER, namespace="tenant-a")

    assert cache.lookup(query) is None
    assert cache.lookup(query, namespace="tenant-b") is None
    hit = cache.lookup(query, namespace="tenant-a")
    assert hit is not None and hit["text"] == LONG_ANSWER

    tenant_b_answer = (
        "Tenant B has its own private answer about the capital city and federal offices in detail."
    )
    cache.store(query, tenant_b_answer, namespace="tenant-b")
    assert cache.lookup(query, namespace="tenant-b")["text"] == tenant_b_answer
    assert cache.lookup(query, namespace="tenant-a")["text"] == LONG_ANSWER
    assert cache.get_stats("tenant-b")["total_cached_queries"] == 1
    assert len(cache.list_cached_queries(namespace="tenant-a")) == 1


def test_semantic_cache_migrates_legacy_table():
    tmp_dir = tempfile.mkdtemp()
    db_path = os.path.join(tmp_dir, "semantic.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE semantic_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                normalized_query TEXT UNIQUE NOT NULL,
                raw_query TEXT NOT NULL,
                answer_text TEXT NOT NULL,
                multimodal_json TEXT NOT NULL,
                reasoning TEXT,
                hit_count INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO semantic_cache (normalized_query, raw_query, answer_text, multimodal_json, reasoning) "
            "VALUES (?, ?, ?, ?, ?)",
            ("legacy query", "Legacy Query", LONG_ANSWER, "{}", "legacy"),
        )
        conn.commit()

    vector_store = ChromaVectorStore(persist_dir=tmp_dir, collection_name="unit_semantic")
    cache = SemanticCache(db_filename=db_path, vector_store=vector_store, embed_fn=lambda text: [1.0, 0.0])
    hit = cache.lookup("Legacy Query")
    assert hit is not None
    assert hit["text"] == LONG_ANSWER
    assert cache.get_stats()["total_cached_queries"] == 1


# --------------------------------------------------------------------------- #
# Log database
# --------------------------------------------------------------------------- #
def _new_log_db():
    return SimpleLogDatabase(os.path.join(tempfile.mkdtemp(), "logs.db"))


def test_log_db_insert_record_filter_and_persist():
    db_path = os.path.join(tempfile.mkdtemp(), "logs.db")
    db = SimpleLogDatabase(db_path)

    log_id = db.insert_log("WARNING", "tests.logger", "UPLOAD", "low disk space", user_id="u1", details={"mb": 5})
    assert log_id > 0
    assert db.record_event("UPLOAD", stage="UPLOAD", status="FAILED", message="upload failed", user_id="u1") > 0
    assert db.record_event("QUERY", stage="RAG", status="INFO", message="query answered", user_id="u2") > 0

    assert db.count() == 3
    assert db.count(level="WARNING") == 1
    assert db.count(event_type="UPLOAD") == 2
    assert db.count(user_id="u2") == 1

    warning = db.get_logs(level="WARNING")
    assert len(warning) == 1
    assert warning[0]["details"] == {"mb": 5}
    assert warning[0]["user_id"] == "u1"

    reopened = SimpleLogDatabase(db_path)
    assert reopened.count() == 3
    assert len(reopened.get_logs(limit=2)) == 2


def test_log_db_pagination_and_search():
    db = _new_log_db()
    for i in range(5):
        db.record_event("EVT", stage="UNIT", status="INFO", message=f"message number {i}", user_id="u1" if i % 2 == 0 else None)

    page1 = db.get_logs_paginated(page=1, page_size=2, event_type="EVT")
    assert page1["total"] == 5
    assert page1["total_pages"] == 3
    assert page1["has_next"] is True and page1["has_previous"] is False
    assert [item["message"] for item in page1["items"]] == ["message number 4", "message number 3"]

    page3 = db.get_logs_paginated(page=3, page_size=2, event_type="EVT")
    assert len(page3["items"]) == 1
    assert page3["has_next"] is False and page3["has_previous"] is True

    offset_items = db.get_logs(limit=2, offset=1, event_type="EVT")
    assert [item["message"] for item in offset_items] == ["message number 3", "message number 2"]

    found = db.get_logs(search="number 1")
    assert len(found) == 1 and found[0]["message"] == "message number 1"

    with pytest.raises(ValueError):
        db.get_logs(limit=0)
    with pytest.raises(ValueError):
        db.get_logs(offset=-1)
    with pytest.raises(ValueError):
        db.get_logs_paginated(page=0)
    with pytest.raises(ValueError):
        db.get_logs_paginated(page_size=0)


def test_log_db_details_fallback_for_unserializable_payload():
    db = _new_log_db()
    circular = {}
    circular["self"] = circular
    log_id = db.insert_log("INFO", "tests.logger", "EVT", "payload check", details=circular)
    assert log_id > 0
    stored = db.get_logs(event_type="EVT")[0]
    assert "serialization_error" in stored["details"]
