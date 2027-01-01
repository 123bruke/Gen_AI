"""
Relational & Reference Metadata Store for VisionRAG
Maintains ingestion references, website links, content hashes, and change timestamps using SQLite.
"""

import datetime
import os
import sqlite3
from typing import Any, Dict, List, Optional


class MetadataReferenceStore:
    """Relational reference store for website links, downloaded media, and change-detection checksums."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            project_root = os.path.abspath(
                os.path.join(os.path.dirname(__file__), "..", "..")
            )
            self.db_path = os.path.join(project_root, "storage", "metadata.db")
        else:
            self.db_path = db_path
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS references_metadata (
                    id TEXT PRIMARY KEY,
                    url TEXT,
                    title TEXT,
                    category TEXT,
                    content_hash TEXT,
                    local_path TEXT,
                    source_type TEXT,
                    last_checked TIMESTAMP,
                    created_at TIMESTAMP
                )
            """)
            existing_columns = {
                row[1]
                for row in cursor.execute("PRAGMA table_info(references_metadata)")
            }
            for name, column_type in (
                ("etag", "TEXT"),
                ("last_modified", "TEXT"),
                ("content_length", "INTEGER"),
                ("verification_status", "TEXT"),
                ("last_verified_at", "TEXT"),
                ("error_code", "TEXT"),
                ("verification_error", "TEXT"),
            ):
                if name not in existing_columns:
                    cursor.execute(
                        f"ALTER TABLE references_metadata ADD COLUMN {name} {column_type}"
                    )
            conn.commit()

    def record_reference(
        self,
        item_id: str,
        url: str,
        title: str,
        category: str,
        content_hash: str,
        local_path: Optional[str] = None,
        source_type: str = "web",
    ) -> bool:
        """Upsert a reference metadata record."""
        now = datetime.datetime.utcnow().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO references_metadata (id, url, title, category, content_hash, local_path, source_type, last_checked, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    url = excluded.url,
                    title = excluded.title,
                    category = excluded.category,
                    content_hash = excluded.content_hash,
                    local_path = excluded.local_path,
                    source_type = excluded.source_type,
                    last_checked = excluded.last_checked
            """,
                (
                    item_id,
                    url,
                    title,
                    category,
                    content_hash,
                    local_path,
                    source_type,
                    now,
                    now,
                ),
            )
            conn.commit()
            return True

    def get_reference(self, item_id: str) -> Optional[Dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM references_metadata WHERE id = ?", (item_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_reference_by_url(self, url: str) -> Optional[Dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM references_metadata WHERE url = ? ORDER BY last_checked DESC LIMIT 1",
                (url,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def record_verification(
        self,
        item_id: str,
        url: str,
        metadata: Dict[str, Any],
    ) -> bool:
        """Persist verification state without replacing a verified hash on failures."""
        status = metadata.get("verification_status", "FAILED")
        verified = status in ("CHANGED", "UNCHANGED")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        last_verified_at = metadata.get("last_verified_at") if verified else None
        content_hash = metadata.get("content_hash") if verified else None
        etag = metadata.get("etag") if verified else None
        last_modified = metadata.get("last_modified") if verified else None
        content_length = metadata.get("content_length") if verified else None
        error_code = None if verified else metadata.get("error_code")
        error = None if verified else metadata.get("error")

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO references_metadata (
                    id, url, content_hash, source_type, last_checked, created_at,
                    etag, last_modified, content_length, verification_status,
                    last_verified_at, error_code, verification_error
                ) VALUES (?, ?, ?, 'remote_resource', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    url = excluded.url,
                    content_hash = COALESCE(excluded.content_hash, references_metadata.content_hash),
                    etag = COALESCE(excluded.etag, references_metadata.etag),
                    last_modified = COALESCE(excluded.last_modified, references_metadata.last_modified),
                    content_length = COALESCE(excluded.content_length, references_metadata.content_length),
                    verification_status = excluded.verification_status,
                    last_checked = excluded.last_checked,
                    last_verified_at = COALESCE(excluded.last_verified_at, references_metadata.last_verified_at),
                    error_code = excluded.error_code,
                    verification_error = excluded.verification_error
                """,
                (
                    item_id,
                    url,
                    content_hash,
                    now,
                    now,
                    etag,
                    last_modified,
                    content_length,
                    status,
                    last_verified_at,
                    error_code,
                    error,
                ),
            )
            conn.commit()
        return True

    def list_all(self, limit: int = 50) -> List[Dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM references_metadata ORDER BY last_checked DESC LIMIT ?",
                (limit,),
            )
            return [dict(r) for r in cursor.fetchall()]

    def count(self) -> int:
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM references_metadata")
            return cursor.fetchone()[0]


meta_store = MetadataReferenceStore()
metadata_store = meta_store
