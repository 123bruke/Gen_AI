"""
Link Data Reader & Continuous Online Book Ingestion Specialized Agent.
Reads massive data continuously from online book links, PDFs, and web articles,
updates task execution progress in PostgreSQL in real time, and persists chunks
into PostgreSQL (BYTEA) and ChromaDB vector store.
"""

import datetime
import hashlib
import uuid
from typing import Any, Dict, Optional

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    import fitz  # PyMuPDF for online PDF books

    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

from app.db.chroma_client import chroma_store
from app.db.log_db import app_logger
from app.db.metadata_store import meta_store
from app.db.postgres_db import postgres_manager
from app.models.postgres_models import TaskProgress, UploadedFile
from app.rag.embeddings import embedding_service
from app.storage.change_detector import VerificationStatus, change_detector


class LinkBookReaderAgent:
    """Continuously ingests online books, articles, and documentation from external links into PostgreSQL & RAG."""

    def read_and_ingest_link(
        self,
        url: str,
        custom_title: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Continuously streams, parses, chunks, and stores online books/articles in PostgreSQL and ChromaDB.
        Logs stage-by-stage progress to PostgreSQL task_progress.
        """
        task_id = f"read_{uuid.uuid4().hex[:10]}"
        now = datetime.datetime.now(datetime.timezone.utc)

        # 1. Create PostgreSQL Task Progress record (Stage 1: Initializing)
        with postgres_manager.session_scope() as session:
            prog = TaskProgress(
                id=f"prog_{uuid.uuid4().hex[:12]}",
                task_id=task_id,
                user_id=user_id,
                task_type="continuous_link_data_reader",
                status="in_progress",
                progress_percent=15,
                stage=f"Connecting to remote resource: {url[:60]}...",
                metadata_={"url": url, "started_at": now.isoformat()},
            )
            session.add(prog)

        try:
            resource_id = uuid.uuid5(uuid.NAMESPACE_URL, url).hex
            previous = meta_store.get_reference(resource_id)
            if previous and (
                previous.get("source_type") != "remote_resource"
                or not previous.get("content_hash")
            ):
                previous = None
            verification = change_detector.check_url_change(
                url,
                previous_metadata=previous,
            )

            if verification.status == VerificationStatus.UNCHANGED:
                meta_store.record_verification(resource_id, url, verification.metadata)
                with postgres_manager.session_scope() as session:
                    prog = (
                        session.query(TaskProgress)
                        .filter(TaskProgress.task_id == task_id)
                        .first()
                    )
                    if prog:
                        prog.progress_percent = 100
                        prog.status = "completed"
                        prog.stage = "Remote resource unchanged; skipped reprocessing."
                        prog.message = "Remote resource verified unchanged."
                        prog.metadata_ = {
                            "url": url,
                            "verification_status": verification.status.value,
                            "last_verified_at": verification.metadata.get(
                                "last_verified_at"
                            ),
                        }
                return {
                    "success": True,
                    "status": verification.status.value.lower(),
                    "unchanged": True,
                    "taskId": task_id,
                    "url": url,
                    "message": "The resource is unchanged; no reprocessing was required.",
                }

            if (
                verification.status != VerificationStatus.CHANGED
                or verification.content is None
            ):
                meta_store.record_verification(resource_id, url, verification.metadata)
                with postgres_manager.session_scope() as session:
                    prog = (
                        session.query(TaskProgress)
                        .filter(TaskProgress.task_id == task_id)
                        .first()
                    )
                    if prog:
                        prog.progress_percent = 15
                        prog.status = "failed"
                        prog.stage = (
                            f"Remote verification {verification.status.value.lower()}."
                        )
                        prog.message = verification.metadata.get(
                            "error", "No changed resource content was available."
                        )
                        prog.metadata_ = {
                            "url": url,
                            "verification_status": verification.status.value,
                            "error_code": verification.metadata.get("error_code"),
                        }
                return {
                    "success": False,
                    "status": verification.status.value.lower(),
                    "retryable": verification.status
                    in {
                        VerificationStatus.UNAVAILABLE,
                        VerificationStatus.UNKNOWN,
                    },
                    "taskId": task_id,
                    "url": url,
                    "error": verification.metadata.get(
                        "error", "Remote verification did not provide changed content."
                    ),
                    "errorCode": verification.metadata.get("error_code"),
                }

            raw_bytes = verification.content
            content_type = (verification.metadata.get("content_type") or "").lower()

            extracted_title = custom_title
            clean_text = ""
            chapters = []

            # Update Progress (Stage 2: Parsing & Cleaning)
            with postgres_manager.session_scope() as session:
                prog = (
                    session.query(TaskProgress)
                    .filter(TaskProgress.task_id == task_id)
                    .first()
                )
                if prog:
                    prog.progress_percent = 40
                    prog.stage = f"Downloaded {len(raw_bytes) / 1024:.1f} KB. Extracting and parsing text structure."

            # Case A: PDF Document
            if "pdf" in content_type or url.lower().endswith(".pdf"):
                if HAS_PYMUPDF:
                    doc = fitz.open(stream=raw_bytes, filetype="pdf")
                    extracted_title = (
                        extracted_title
                        or doc.metadata.get("title")
                        or "Digital PDF Publication"
                    )
                    text_pages = []
                    for page_idx in range(min(len(doc), 50)):  # Read up to 50 pages
                        page = doc[page_idx]
                        p_text = page.get_text()
                        if len(p_text.strip()) > 30:
                            text_pages.append(f"--- Page {page_idx + 1} ---\n{p_text}")
                    clean_text = "\n\n".join(text_pages)
                else:
                    raise RuntimeError(
                        "PDF extraction is unavailable because PyMuPDF is not installed."
                    )

            # Case B: HTML Web Page or Online Book (e.g. Project Gutenberg / Wikibooks / Web archive)
            else:
                soup = BeautifulSoup(raw_bytes, "html.parser")
                for s in soup(["script", "style", "nav", "footer", "aside"]):
                    s.decompose()

                if not extracted_title:
                    extracted_title = (
                        soup.title.string.strip()
                        if soup.title and soup.title.string
                        else "Online Literature"
                    )

                # Parse headings and sections
                sections = soup.find_all(["h1", "h2", "h3", "p"])
                cur_chapter = "Overview"
                cur_lines = []

                for tag in sections:
                    if tag.name in ["h1", "h2", "h3"]:
                        if cur_lines:
                            chapters.append(
                                {"chapter": cur_chapter, "text": " ".join(cur_lines)}
                            )
                            cur_lines = []
                        cur_chapter = tag.get_text(strip=True)
                    elif tag.name == "p":
                        p_txt = tag.get_text(strip=True)
                        if len(p_txt) > 25:
                            cur_lines.append(p_txt)

                if cur_lines:
                    chapters.append(
                        {"chapter": cur_chapter, "text": " ".join(cur_lines)}
                    )

                clean_text = "\n\n".join(
                    [f"## {c['chapter']}\n{c['text']}" for c in chapters]
                )
                if not clean_text:
                    clean_text = soup.get_text(separator="\n", strip=True)

            if not clean_text.strip():
                raise ValueError("The remote resource contained no extractable text.")

            # Update Progress (Stage 3: Chunking & Embedding)
            with postgres_manager.session_scope() as session:
                prog = (
                    session.query(TaskProgress)
                    .filter(TaskProgress.task_id == task_id)
                    .first()
                )
                if prog:
                    prog.progress_percent = 70
                    prog.stage = (
                        "Chunking text and calculating vector embeddings for ChromaDB."
                    )

            # Segment into semantic chunks (~600 chars)
            paragraphs = [
                p.strip() for p in clean_text.split("\n\n") if len(p.strip()) > 40
            ]
            if not paragraphs:
                paragraphs = [clean_text[:1000]]

            file_id = f"link_{uuid.uuid4().hex[:12]}"
            doc_bytes = clean_text.encode("utf-8")

            # 3. Store in PostgreSQL uploaded_files with BYTEA binary storage
            with postgres_manager.session_scope() as session:
                uf = UploadedFile(
                    id=file_id,
                    user_id=user_id or "link_reader_agent",
                    original_filename=f"{extracted_title[:40].replace(' ', '_')}.txt",
                    stored_filename=f"pg_link_{file_id}.txt",
                    file_path=url,
                    file_type="text/plain; kind=online_book_ingestion",
                    file_size_bytes=len(doc_bytes),
                    file_size_display=f"{len(doc_bytes) / 1024:.1f} KB",
                    checksum_md5=hashlib.md5(doc_bytes).hexdigest(),
                    status="ingested_in_postgres",
                    progress_percent=100,
                    has_binary=True,
                    file_blob=doc_bytes,
                    metadata_={
                        "sourceUrl": url,
                        "title": extracted_title,
                        "wordCount": len(clean_text.split()),
                        "chunksCount": len(paragraphs),
                        "ingestedAt": now.isoformat(),
                    },
                )
                session.add(uf)

            # 4. Store Chunks in ChromaDB
            chunk_ids = []
            chunk_docs = []
            chunk_embs = []
            chunk_metas = []

            for idx, p in enumerate(paragraphs[:25]):  # Index up to top 25 chunks
                cid = f"{file_id}_c{idx}"
                emb = embedding_service.embed_query(p)
                chunk_ids.append(cid)
                chunk_docs.append(p)
                chunk_embs.append(emb)
                chunk_metas.append(
                    {
                        "source": "online_book_reader",
                        "fileId": file_id,
                        "title": extracted_title,
                        "url": url,
                        "chunkIndex": idx,
                    }
                )

            if chunk_ids:
                chroma_store.upsert(
                    ids=chunk_ids,
                    embeddings=chunk_embs,
                    documents=chunk_docs,
                    metadatas=chunk_metas,
                )

            meta_store.record_verification(
                resource_id,
                url,
                verification.metadata,
            )

            # Update Progress (Stage 4: Completed 100%)
            complete_time = datetime.datetime.now(datetime.timezone.utc)
            with postgres_manager.session_scope() as session:
                prog = (
                    session.query(TaskProgress)
                    .filter(TaskProgress.task_id == task_id)
                    .first()
                )
                if prog:
                    prog.progress_percent = 100
                    prog.status = "completed"
                    prog.stage = f"Completed: Ingested {len(clean_text.split())} words into PostgreSQL BYTEA & ChromaDB."
                    prog.message = (
                        f"Successfully parsed and ingested '{extracted_title}'."
                    )
                    prog.metadata_ = {
                        "fileId": file_id,
                        "title": extracted_title,
                        "totalWords": len(clean_text.split()),
                        "totalChunks": len(paragraphs),
                        "completedAt": complete_time.isoformat(),
                    }

            app_logger.info(
                f"Link Book Reader Ingested: {extracted_title} ({url})",
                extra={
                    "event_type": "LINK_BOOK_INGESTION",
                    "details": {"fileId": file_id, "words": len(clean_text.split())},
                },
            )

            # Generate quick synopsis
            synopsis = (
                f"Resource Synopsis: '{extracted_title}' was successfully crawled and structured from {url}. "
                f"Extracted {len(clean_text.split())} words and {len(paragraphs)} semantic paragraphs. "
                "Content has been permanently preserved in PostgreSQL 16 (BYTEA blob) and indexed for instant AI retrieval."
            )

            return {
                "success": True,
                "status": verification.status.value.lower(),
                "taskId": task_id,
                "fileId": file_id,
                "title": extracted_title,
                "url": url,
                "contentHash": verification.content_hash,
                "wordCount": len(clean_text.split()),
                "chunksCount": len(paragraphs),
                "synopsis": synopsis,
                "preview": clean_text[:1200] + "...",
                "storedInPostgres": True,
            }

        except Exception as e:
            with postgres_manager.session_scope() as session:
                prog = (
                    session.query(TaskProgress)
                    .filter(TaskProgress.task_id == task_id)
                    .first()
                )
                if prog:
                    prog.status = "failed"
                    prog.message = str(e)
                    prog.stage = f"Failed to ingest link: {str(e)[:70]}"
            return {
                "success": False,
                "retryable": True,
                "taskId": task_id,
                "error": str(e),
                "url": url,
            }


link_book_reader_agent = LinkBookReaderAgent()
