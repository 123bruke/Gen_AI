"""
Integration Tests for VisionRAG Autonomous Agentic AI Orchestrator
Validates Multi-Tool Execution, Geolocation Grounding, Math Calculation,
and Google-Style Divided Multimodal Response Synthesis.
"""

import os
import sqlite3

import pytest

from app.agents.orchestrator import agent_orchestrator


@pytest.fixture(autouse=True)
def _clear_semantic_cache():
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
    db_path = os.path.join(backend_dir, "storage", "visionrag_semantic_cache.db")
    try:
        if os.path.exists(db_path):
            with sqlite3.connect(db_path) as conn:
                conn.execute("DELETE FROM semantic_cache")
                conn.commit()
    except Exception:
        pass
    vector_path = os.path.join(backend_dir, "storage", "chromadb", "semantic_cache_vectors.json")
    try:
        if os.path.exists(vector_path):
            with open(vector_path, "w", encoding="utf-8") as handle:
                handle.write("{}")
    except Exception:
        pass
    yield

def test_agent_orchestrator_ethiopian_query(sample_ethiopian_query):
    response = agent_orchestrator.plan_and_execute(sample_ethiopian_query)

    assert "text" in response
    assert len(response["text"]) > 0

    # Verify agent metadata
    metadata = response.get("agent_metadata", {})
    executed_tools = metadata.get("executed_tools", [])
    assert "chromadb_hybrid_retriever" in executed_tools
    assert "map_searcher_agent" in executed_tools

    # Verify Google-style divided multimodal response structures
    multimodal = response.get("multimodal", {})
    assert "images" in multimodal
    assert "videos" in multimodal
    assert "news" in multimodal
    assert "maps" in multimodal
    assert "books" in multimodal

    # Verify items are populated
    assert len(multimodal["images"]) > 0
    assert len(multimodal["videos"]) > 0
    assert len(multimodal["maps"]) > 0

def test_agent_orchestrator_math_and_calculation(sample_math_query):
    response = agent_orchestrator.plan_and_execute(sample_math_query)

    metadata = response.get("agent_metadata", {})
    executed_tools = metadata.get("executed_tools", [])
    assert "calculator" in executed_tools
    assert "1725" in response["text"]

def test_agent_orchestrator_with_image_attachment():
    attachments = [{"name": "aircraft_engine.png", "type": "image/png"}]
    response = agent_orchestrator.plan_and_execute(
        prompt="Inspect this jet engine and detect salient components",
        attachments=attachments
    )

    metadata = response.get("agent_metadata", {})
    executed_tools = metadata.get("executed_tools", [])
    assert "image_processor_and_vision_agent" in executed_tools
    assert "Visual Intelligence" in response["text"]
