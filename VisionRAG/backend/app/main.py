"""
VisionRAG Production FastAPI Application
Multimodal Agentic AI Engine with PostgreSQL, Dedicated Simple DB Logging, ChromaDB, Redis, and YOLOv8
"""

import os
import time
from typing import Any, Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.agents.orchestrator import agent_orchestrator
from app.db.chroma_client import chroma_client
from app.db.redis_cache import redis_cache
from app.db.metadata_store import metadata_store
from app.db.postgres_db import postgres_manager
from app.db.log_db import log_database, app_logger
from app.storage.ethiopian_crawler import ethiopian_crawler
from app.vision.yolo_detector import yolo_detector
from app.vision.audio_transcriber import (
    audio_service,
    AudioTranscriptionError,
)

# Routers
from app.api.routes.auth import router as auth_router
from app.api.routes.uploads import router as uploads_router
from app.api.routes.chat import router as chat_router
from app.api.routes.progress import router as progress_router
from app.api.routes.agents import router as agents_router
from app.api.routes.students import router as students_router
from app.api.routes.logs import router as logs_router
from app.api.routes.map import router as map_router
from app.api.routes.websocket import router as websocket_router
from app.data.knowledge_seeder import knowledge_seeder

app = FastAPI(
    title="VRAG Multimodal Agentic AI API",
    description="Multimodal Educational RAG with PostgreSQL Student Management, Dedicated Simple DB Logging, and FDRE MOE Corpus",
    version="1.0.0"
)

# Enable CORS for frontend integration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Routers
app.include_router(auth_router)
app.include_router(uploads_router)
app.include_router(chat_router)
app.include_router(progress_router)
app.include_router(agents_router)
app.include_router(students_router)
app.include_router(logs_router)
app.include_router(map_router)
app.include_router(websocket_router)

from fastapi.staticfiles import StaticFiles
DATA_IMAGES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "raw", "images"))
if os.path.isdir(DATA_IMAGES_DIR):
    app.mount("/images", StaticFiles(directory=DATA_IMAGES_DIR), name="images")

UPLOAD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "storage", "uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)

class AudioSynthesizeRequest(BaseModel):
    text: str


async def _read_limited_audio(file: UploadFile) -> bytes:
    max_bytes = int(os.getenv("AUDIO_MAX_BYTES", str(25 * 1024 * 1024)))
    chunks = []
    bytes_read = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        bytes_read += len(chunk)
        if bytes_read > max_bytes:
            raise HTTPException(
                status_code=422,
                detail={"code": "AUDIO_VALIDATION_ERROR", "message": f"The uploaded audio exceeds the {max_bytes}-byte limit."},
            )
        chunks.append(chunk)
    return b"".join(chunks)

@app.on_event("shutdown")
def on_shutdown():
    try:
        redis_cache.close_quietly()
    except Exception:
        pass


@app.on_event("startup")
def on_startup():
    db_status = postgres_manager.get_status()
    app_logger.info(
        f"VisionRAG API Started. Primary Database: {db_status.get('db_type', 'unknown')}",
        extra={
            "event_type": "SERVER_STARTUP",
            "details": db_status
        }
    )
    # Automatically seed Ethiopian Education & Biological Knowledge into PostgreSQL and ChromaDB
    try:
        knowledge_seeder.seed_all(force=False)
    except Exception as e:
        app_logger.error(f"Failed to auto-seed knowledge: {e}")

@app.get("/")
def read_root():
    return {
        "system": "VisionRAG Multimodal Agentic AI",
        "status": "online",
        "version": "1.0.0",
        "docs_url": "/docs",
        "database": postgres_manager.get_status()
    }

@app.get("/health")
@app.get("/api/health")
def health_check():
    chroma_health = chroma_client.is_healthy()
    redis_health = redis_cache.is_healthy()
    yolo_health = yolo_detector.is_healthy()
    doc_count = metadata_store.count()
    db_status = postgres_manager.get_status()
    log_count = log_database.count()

    return {
        "status": "healthy",
        "timestamp": time.time(),
        "services": {
            "primary_database": {
                "type": db_status.get("db_type"),
                "is_postgres": db_status.get("is_postgres", False),
                "healthy": db_status.get("healthy", False),
                "users_count": db_status.get("user_count", 0),
                "sessions_count": db_status.get("session_count", 0),
                "uploaded_files_count": db_status.get("uploaded_files_count", 0),
                "conversations_count": db_status.get("conversations_count", 0),
                "messages_count": db_status.get("messages_count", 0),
                "task_progress_count": db_status.get("task_progress_count", 0)
            },
            "progress_logging_database": {
                "section": "separate_simple_db",
                "healthy": True,
                "total_logged_progress_events": log_count
            },
            "chromadb": {
                "status": "connected" if chroma_health else "local_fallback",
                "healthy": True
            },
            "redis_cache": {
                "status": "connected" if redis_health else "in_memory_ttl_fallback",
                "healthy": True
            },
            "yolo_vision": {
                "status": "ready" if yolo_health else "standby",
                "healthy": yolo_health
            },
            "metadata_store": {
                "status": "operational",
                "indexed_documents": doc_count
            }
        }
    }

@app.get("/api/db/status")
def get_db_status():
    """
    Returns current status of primary database (PostgreSQL vs SQLite)
    and count of accounts, sessions, files, conversations, messages, and progress stored.
    """
    return postgres_manager.get_status()

@app.get("/api/logs/progress")
def get_progress_logs(
    limit: int = Query(50, ge=1, le=200),
    level: Optional[str] = None,
    event_type: Optional[str] = None,
    user_id: Optional[str] = None
):
    """
    Retrieves progress and audit logs captured via Python's 'logging' library
    stored in the separate simple DB section.
    """
    logs = log_database.get_logs(
        limit=limit,
        level=level,
        event_type=event_type,
        user_id=user_id
    )
    return {
        "count": len(logs),
        "total_records": log_database.count(),
        "logs": logs
    }

@app.post("/api/ingest/ethiopia")
def trigger_ethiopian_crawl(background_tasks: BackgroundTasks):
    """
    Triggers web crawling, HTTP ETag/MD5 change detection, and multimodal ingestion
    for Ethiopian enterprise corpus.
    """
    def run_crawl():
        app_logger.info("Ethiopian crawl background task triggered.", extra={"event_type": "CRAWL_STARTED"})
        ethiopian_crawler.seed_ethiopian_corpus()
        app_logger.info("Ethiopian crawl background task finished.", extra={"event_type": "CRAWL_FINISHED"})

    background_tasks.add_task(run_crawl)
    return {
        "status": "crawl_initiated",
        "message": "Ethiopian enterprise multimodal crawler running in background"
    }

@app.post("/api/audio/transcribe")
async def transcribe_audio_endpoint(
    file: UploadFile = File(...),
    gemini_key: Optional[str] = Form(None)
):
    """
    Multimodal speech-to-text audio transcriber.
    """
    try:
        audio_bytes = await _read_limited_audio(file)
        mime_type = file.content_type or "audio/wav"
        result = audio_service.transcribe(audio_bytes, mime_type=mime_type, gemini_key=gemini_key)
        return {
            "success": True,
            "status": "completed",
            "transcription": {
                "text": result["text"],
                "language": result.get("language", "auto"),
                "confidence": result.get("confidence"),
                "source": result.get("source"),
            },
            "error": None,
        }
    except AudioTranscriptionError as exc:
        app_logger.warning(
            "Audio transcription rejected",
            extra={"event_type": exc.code, "details": {"status_code": exc.status_code}},
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        )
    except Exception as exc:
        app_logger.error(
            "Unexpected audio transcription failure",
            extra={"event_type": "TRANSCRIPTION_PROCESSING_ERROR"},
        )
        raise HTTPException(
            status_code=500,
            detail={
                "code": "TRANSCRIPTION_PROCESSING_ERROR",
                "message": "The transcription request could not be processed.",
            },
        ) from exc

@app.post("/api/audio/search")
async def audio_search_endpoint(
    file: UploadFile = File(...),
    gemini_key: Optional[str] = Form(None)
):
    """
    Multimodal Voice Search Pipeline:
    1. Transcribes voice audio into text using AudioTranscriber (Gemini Multimodal / Whisper).
    2. Feeds the transcribed text into Agent Orchestrator & LLM.
    3. Returns full synthesized answer with multimodal citations.
    """
    try:
        audio_bytes = await _read_limited_audio(file)
        mime_type = file.content_type or "audio/wav"
        transcription = audio_service.transcribe(audio_bytes, mime_type=mime_type, gemini_key=gemini_key)
        query_text = transcription.get("text", "").strip()

        if not query_text:
            raise HTTPException(
                status_code=422,
                detail={"code": "EMPTY_AUDIO", "message": "The recording produced no recognizable speech."},
            )

        rag_result = agent_orchestrator.plan_and_execute(
            prompt=query_text,
            settings={"geminiApiKey": gemini_key} if gemini_key else None
        )

        return {
            "success": True,
            "status": "completed",
            "transcription": {
                "text": transcription["text"],
                "language": transcription.get("language", "auto"),
                "confidence": transcription.get("confidence"),
                "source": transcription.get("source"),
            },
            "error": None,
            "transcribed_text": query_text,
            "query": query_text,
            "text": rag_result.get("text", ""),
            "multimodal": rag_result.get("multimodal", {}),
            "reasoning": rag_result.get("reasoning", ""),
        }
    except HTTPException:
        raise
    except AudioTranscriptionError as exc:
        app_logger.warning(
            "Audio search transcription rejected",
            extra={"event_type": exc.code, "details": {"status_code": exc.status_code}},
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        )
    except Exception as exc:
        app_logger.error(
            "Unexpected audio search failure",
            extra={"event_type": "TRANSCRIPTION_PROCESSING_ERROR"},
        )
        raise HTTPException(
            status_code=500,
            detail={
                "code": "TRANSCRIPTION_PROCESSING_ERROR",
                "message": "The transcription request could not be processed.",
            },
        ) from exc

@app.post("/api/audio/synthesize")
def synthesize_audio_endpoint(req: AudioSynthesizeRequest):
    """
    Speech synthesis (TTS) for voice answers.
    """
    result = audio_service.synthesize_speech(req.text)
    return result

@app.get("/api/cache/stats")
def get_cache_stats():
    """Returns semantic cache statistics and recent cached queries."""
    from app.db.semantic_cache import semantic_cache
    return {
        "stats": semantic_cache.get_stats(),
        "recent_queries": semantic_cache.list_cached_queries(limit=25)
    }

@app.get("/api/documents")
def list_documents():
    """
    List indexed documents in the reference metadata store.
    """
    docs = metadata_store.list_all(limit=50)
    return {
        "count": len(docs),
        "documents": docs
    }
