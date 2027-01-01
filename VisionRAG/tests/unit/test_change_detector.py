import hashlib
import sqlite3
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
import requests
from app.storage.change_detector import (
    ChangeDetector,
    DetectionResult,
    VerificationStatus,
)


class FakeResponse:
    def __init__(
        self,
        status_code=200,
        content=b"resource",
        headers=None,
        url="https://example.org/doc",
    ):
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        self.content = content
        self.closed = False

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        self.closed = True


def run_with_session(monkeypatch, responses, **detector_kwargs):
    session = FakeSession(responses)
    monkeypatch.setattr(requests, "Session", lambda: session)
    options = {"retries": 0, "backoff_factor": 0}
    options.update(detector_kwargs)
    detector = ChangeDetector(**options)
    monkeypatch.setattr(detector, "_validate_url", lambda url: None)
    return detector, session


def test_content_hash_is_sha256_of_actual_bytes(monkeypatch):
    body = b"actual document content"
    response = FakeResponse(content=body)
    detector, _ = run_with_session(monkeypatch, [response])

    result = detector.check_url_change("https://example.org/doc", "old-hash")

    assert result.status is VerificationStatus.CHANGED
    assert result.content_hash == hashlib.sha256(body).hexdigest()
    assert result.content == body
    assert result.metadata["content_length"] == len(body)
    assert response.closed


def test_actual_content_hash_detects_unchanged_and_changed_content(monkeypatch):
    body = b"same bytes"
    digest = hashlib.sha256(body).hexdigest()
    detector, _ = run_with_session(monkeypatch, [FakeResponse(content=body)])
    assert (
        detector.check_url_change("https://example.org/doc", digest).status
        is VerificationStatus.UNCHANGED
    )

    detector, _ = run_with_session(monkeypatch, [FakeResponse(content=b"different")])
    assert (
        detector.check_url_change("https://example.org/doc", digest).status
        is VerificationStatus.CHANGED
    )


@pytest.mark.parametrize(
    ("validator_args", "expected_header"),
    [
        ({"known_etag": '"v1"'}, "If-None-Match"),
        ({"known_last_modified": "Wed, 21 Oct 2015 07:28:00 GMT"}, "If-Modified-Since"),
    ],
)
def test_conditional_validator_304_is_unchanged(
    monkeypatch, validator_args, expected_header
):
    detector, session = run_with_session(
        monkeypatch, [FakeResponse(status_code=304, headers={})]
    )

    result = detector.check_url_change(
        "https://example.org/doc", "saved-hash", **validator_args
    )

    assert result.status is VerificationStatus.UNCHANGED
    assert result.content_hash == "saved-hash"
    assert expected_header in session.calls[0][1]["headers"]
    assert result.metadata["last_verified_at"]


def test_resource_without_validators_is_verified_by_download(monkeypatch):
    body = b"downloaded bytes"
    detector, session = run_with_session(
        monkeypatch, [FakeResponse(content=body, headers={})]
    )

    result = detector.check_url_change("https://example.org/doc", "old-hash")

    assert result.status is VerificationStatus.CHANGED
    assert result.content_hash == hashlib.sha256(body).hexdigest()
    assert "If-None-Match" not in session.calls[0][1]["headers"]
    assert "If-Modified-Since" not in session.calls[0][1]["headers"]


def test_resource_over_download_limit_is_unknown_not_unchanged(monkeypatch):
    detector, _ = run_with_session(
        monkeypatch,
        [FakeResponse(content=b"too large")],
        max_content_bytes=4,
    )

    result = detector.check_url_change(
        "https://example.org/doc",
        previous_metadata={
            "content_hash": "saved-hash",
            "last_verified_at": "saved-time",
        },
    )

    assert result.status is VerificationStatus.UNKNOWN
    assert result.has_changed is None
    assert result.content_hash == "saved-hash"
    assert result.metadata["last_verified_at"] == "saved-time"


def test_metadata_store_preserves_last_verified_values_after_failure(tmp_path):
    from app.db.metadata_store import MetadataReferenceStore

    db_path = tmp_path / "references.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE references_metadata (
                id TEXT PRIMARY KEY, url TEXT, title TEXT, category TEXT,
                content_hash TEXT, local_path TEXT, source_type TEXT,
                last_checked TIMESTAMP, created_at TIMESTAMP
            )
            """
        )
    store = MetadataReferenceStore(str(db_path))
    url = "https://example.org/metadata-test"
    store.record_verification(
        "resource-1",
        url,
        {
            "verification_status": "CHANGED",
            "content_hash": "verified-hash",
            "etag": '"verified-etag"',
            "last_modified": "verified-date",
            "content_length": 123,
            "last_verified_at": "verified-time",
        },
    )
    store.record_verification(
        "resource-1",
        url,
        {
            "verification_status": "UNAVAILABLE",
            "error_code": "REQUEST_TIMEOUT",
            "error": "The remote resource request timed out.",
        },
    )

    reference = store.get_reference_by_url(url)
    assert reference is not None
    assert reference["content_hash"] == "verified-hash"
    assert reference["etag"] == '"verified-etag"'
    assert reference["last_modified"] == "verified-date"
    assert reference["content_length"] == 123
    assert reference["last_verified_at"] == "verified-time"
    assert reference["verification_status"] == "UNAVAILABLE"
    assert reference["error_code"] == "REQUEST_TIMEOUT"


def test_http_error_is_unavailable_and_preserves_verified_metadata(monkeypatch):
    saved = {
        "content_hash": "previous-hash",
        "etag": '"saved-etag"',
        "last_modified": "saved-date",
        "last_verified_at": "previous-verification",
    }
    detector, _ = run_with_session(
        monkeypatch, [FakeResponse(status_code=503)], retries=0
    )

    result = detector.check_url_change(
        "https://example.org/doc", previous_metadata=saved
    )

    assert result.status is VerificationStatus.UNAVAILABLE
    assert result.metadata["content_hash"] == "previous-hash"
    assert result.metadata["etag"] == '"saved-etag"'
    assert result.metadata["last_modified"] == "saved-date"
    assert result.metadata["last_verified_at"] == "previous-verification"


def test_not_found_resource_is_unavailable(monkeypatch):
    detector, _ = run_with_session(monkeypatch, [FakeResponse(status_code=404)])
    result = detector.check_url_change("https://example.org/doc")
    assert result.status is VerificationStatus.UNAVAILABLE


def test_timeout_retries_then_reports_unavailable(monkeypatch):
    session = FakeSession([requests.Timeout(), requests.Timeout(), requests.Timeout()])
    monkeypatch.setattr(requests, "Session", lambda: session)
    delays = []
    monkeypatch.setattr("app.storage.change_detector.time.sleep", delays.append)
    detector = ChangeDetector(retries=2, backoff_factor=0.25)
    monkeypatch.setattr(detector, "_validate_url", lambda url: None)

    result = detector.check_url_change("https://example.org/doc")

    assert result.status is VerificationStatus.UNAVAILABLE
    assert result.metadata["error_code"] == "REQUEST_TIMEOUT"
    assert len(session.calls) == 3
    assert delays == [0.25, 0.5]


def test_server_error_retries_before_unavailable(monkeypatch):
    session = FakeSession(
        [
            FakeResponse(status_code=503),
            FakeResponse(status_code=503),
        ]
    )
    monkeypatch.setattr(requests, "Session", lambda: session)
    detector = ChangeDetector(retries=1, backoff_factor=0)
    monkeypatch.setattr(detector, "_validate_url", lambda url: None)

    result = detector.check_url_change("https://example.org/doc")

    assert result.status is VerificationStatus.UNAVAILABLE
    assert result.metadata["error_code"] == "REMOTE_SERVER_ERROR"
    assert len(session.calls) == 2


def test_content_download_failure_is_not_unchanged_and_keeps_prior_hash(monkeypatch):
    def failed_content():
        raise requests.ConnectionError("network failure")
        yield b""

    response = FakeResponse(content=b"")
    response.iter_content = lambda chunk_size: failed_content()
    detector, _ = run_with_session(monkeypatch, [response])

    result = detector.check_url_change(
        "https://example.org/doc",
        previous_metadata={"content_hash": "prior", "last_verified_at": "prior-time"},
    )

    assert result.status is VerificationStatus.UNAVAILABLE
    assert result.has_changed is None
    assert result.metadata["content_hash"] == "prior"
    assert result.metadata["last_verified_at"] == "prior-time"
    assert response.closed


def test_invalid_url_is_failed_without_http_request(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(requests, "Session", lambda: session)
    result = ChangeDetector(retries=0).check_url_change("file:///etc/passwd")
    assert result.status is VerificationStatus.FAILED
    assert result.metadata["error_code"] == "INVALID_URL"
    assert session.calls == []


def test_private_ip_destination_is_rejected(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(requests, "Session", lambda: session)
    result = ChangeDetector(retries=0).check_url_change("http://127.0.0.1/private")
    assert result.status is VerificationStatus.FAILED
    assert result.metadata["error_code"] == "UNSAFE_DESTINATION"
    assert session.calls == []


def test_dns_resolving_to_private_destination_is_rejected(monkeypatch):
    session = FakeSession([])
    monkeypatch.setattr(requests, "Session", lambda: session)
    monkeypatch.setattr(
        "app.storage.change_detector.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("10.0.0.8", 80))],
    )

    result = ChangeDetector(retries=0).check_url_change("http://internal.example/doc")

    assert result.status is VerificationStatus.FAILED
    assert result.metadata["error_code"] == "UNSAFE_DESTINATION"
    assert session.calls == []


def test_redirect_to_private_destination_is_rejected(monkeypatch):
    redirect = FakeResponse(
        status_code=302,
        headers={"Location": "http://127.0.0.1/private"},
    )
    session = FakeSession([redirect])
    monkeypatch.setattr(requests, "Session", lambda: session)
    detector = ChangeDetector(retries=0)
    monkeypatch.setattr(
        "app.storage.change_detector.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )

    result = detector.check_url_change("https://example.org/doc")

    assert result.status is VerificationStatus.FAILED
    assert result.metadata["error_code"] == "UNSAFE_DESTINATION"
    assert len(session.calls) == 1
    assert redirect.closed


class FakeQuery:
    def __init__(self, progress):
        self.progress = progress

    def filter(self, *args):
        return self

    def first(self):
        return self.progress


class FakeDbSession:
    def __init__(self):
        self.progress = None

    def add(self, entity):
        from app.models.postgres_models import TaskProgress

        if isinstance(entity, TaskProgress):
            self.progress = entity

    def query(self, _model):
        return FakeQuery(self.progress)


def setup_link_reader(monkeypatch, verification):
    from app.agents.specialized import link_book_reader_agent as module

    session = FakeDbSession()

    @contextmanager
    def session_scope():
        yield session

    monkeypatch.setattr(module.postgres_manager, "session_scope", session_scope)
    monkeypatch.setattr(module, "meta_store", Mock())
    monkeypatch.setattr(
        module.change_detector,
        "check_url_change",
        Mock(return_value=verification),
    )
    monkeypatch.setattr(
        module.embedding_service, "embed_query", Mock(return_value=[0.1])
    )
    monkeypatch.setattr(module.chroma_store, "upsert", Mock())
    return module, session


def test_link_ingestion_skips_unchanged_remote_content(monkeypatch):
    module, session = setup_link_reader(
        monkeypatch,
        DetectionResult(
            VerificationStatus.UNCHANGED,
            "saved-hash",
            {
                "verification_status": "UNCHANGED",
                "content_hash": "saved-hash",
                "last_verified_at": "now",
            },
        ),
    )

    result = module.LinkBookReaderAgent().read_and_ingest_link(
        "https://example.org/course"
    )

    assert result["success"] is True
    assert result["unchanged"] is True
    assert module.embedding_service.embed_query.call_count == 0
    assert module.chroma_store.upsert.call_count == 0
    assert session.progress.status == "completed"


def test_link_ingestion_does_not_index_failed_verification(monkeypatch):
    module, session = setup_link_reader(
        monkeypatch,
        DetectionResult(
            VerificationStatus.UNAVAILABLE,
            "previous-hash",
            {
                "verification_status": "UNAVAILABLE",
                "content_hash": "previous-hash",
                "error_code": "REQUEST_TIMEOUT",
                "error": "The remote resource request timed out.",
            },
        ),
    )

    result = module.LinkBookReaderAgent().read_and_ingest_link(
        "https://example.org/course"
    )

    assert result["success"] is False
    assert result["retryable"] is True
    assert result["status"] == "unavailable"
    assert module.embedding_service.embed_query.call_count == 0
    assert module.chroma_store.upsert.call_count == 0
    assert session.progress.status == "failed"


def test_link_ingestion_indexes_actual_changed_response(monkeypatch):
    body = (
        b"<html><head><title>Actual lesson</title></head><body>"
        b"<h1>Lesson</h1><p>This is actual remote educational content.</p>"
        b"</body></html>"
    )
    module, session = setup_link_reader(
        monkeypatch,
        DetectionResult(
            VerificationStatus.CHANGED,
            hashlib.sha256(body).hexdigest(),
            {
                "verification_status": "CHANGED",
                "content_hash": hashlib.sha256(body).hexdigest(),
                "content_type": "text/html",
                "content_length": len(body),
                "last_verified_at": "now",
            },
            body,
        ),
    )
    module.meta_store.get_reference_by_url.return_value = {
        "source_type": "ethiopia_corpus",
        "content_hash": "hash-of-curated-local-text",
    }

    result = module.LinkBookReaderAgent().read_and_ingest_link(
        "https://example.org/course"
    )

    assert result["success"] is True
    assert result["status"] == "changed"
    assert result["title"] == "Actual lesson"
    assert result["wordCount"] > 0
    module.change_detector.check_url_change.assert_called_once_with(
        "https://example.org/course",
        previous_metadata=None,
    )
    assert module.embedding_service.embed_query.call_count > 0
    assert module.chroma_store.upsert.call_count == 1
    assert session.progress.status == "completed"
