"""Safe remote resource change detection using HTTP validators and content hashes."""

import hashlib
import ipaddress
import logging
import socket
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

logger = logging.getLogger("visionrag.change_detector")


class VerificationStatus(str, Enum):
    UNCHANGED = "UNCHANGED"
    CHANGED = "CHANGED"
    UNAVAILABLE = "UNAVAILABLE"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


@dataclass
class DetectionResult:
    """Verification result with compatibility for historical tuple unpacking."""

    status: VerificationStatus
    content_hash: str | None
    metadata: dict[str, Any]
    content: bytes | None = field(default=None, repr=False, compare=False)

    @property
    def has_changed(self) -> bool | None:
        if self.status == VerificationStatus.CHANGED:
            return True
        if self.status == VerificationStatus.UNCHANGED:
            return False
        return None

    def __iter__(self) -> Iterator[Any]:
        # Keep existing callers that unpacked (has_changed, hash, metadata) working.
        yield self.has_changed
        yield self.content_hash
        yield self.metadata


class _VerificationError(Exception):
    def __init__(self, status: VerificationStatus, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class ChangeDetector:
    """Checks public HTTP(S) resources without treating failed checks as success."""

    def __init__(
        self,
        timeout: float = 5.0,
        retries: int = 2,
        backoff_factor: float = 0.25,
        max_redirects: int = 5,
        max_content_bytes: int = 25 * 1024 * 1024,
        chunk_size: int = 64 * 1024,
    ):
        self.timeout = timeout
        self.retries = max(0, retries)
        self.backoff_factor = max(0.0, backoff_factor)
        self.max_redirects = max(0, max_redirects)
        self.max_content_bytes = max_content_bytes
        self.chunk_size = chunk_size

    @staticmethod
    def compute_hash(content: bytes) -> str:
        """Return SHA-256 for the supplied actual resource bytes."""
        return hashlib.sha256(content).hexdigest()

    def _validate_url(self, url: str) -> None:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise _VerificationError(
                VerificationStatus.FAILED,
                "INVALID_URL",
                "Only absolute HTTP(S) URLs are supported.",
            )
        if parsed.username is not None or parsed.password is not None:
            raise _VerificationError(
                VerificationStatus.FAILED,
                "INVALID_URL",
                "URLs containing credentials are not allowed.",
            )

        host = parsed.hostname.rstrip(".").lower()
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            try:
                addresses = [
                    ipaddress.ip_address(result[4][0])
                    for result in socket.getaddrinfo(
                        host, parsed.port or (443 if parsed.scheme == "https" else 80)
                    )
                ]
            except (OSError, ValueError) as exc:
                raise _VerificationError(
                    VerificationStatus.UNAVAILABLE,
                    "HOST_UNAVAILABLE",
                    "The remote host could not be resolved.",
                ) from exc
        if not addresses or any(not address.is_global for address in addresses):
            raise _VerificationError(
                VerificationStatus.FAILED,
                "UNSAFE_DESTINATION",
                "Private or non-public network destinations are not allowed.",
            )

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int | None]:
        parsed = urlsplit(url)
        return parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port

    def _request(
        self,
        session: requests.Session,
        url: str,
        headers: dict[str, str],
    ) -> requests.Response:
        current_url = url
        request_headers = dict(headers)
        for redirect_count in range(self.max_redirects + 1):
            self._validate_url(current_url)
            response = session.get(
                current_url,
                headers=request_headers,
                timeout=(self.timeout, self.timeout),
                stream=True,
                allow_redirects=False,
            )
            if response.status_code not in {301, 302, 303, 307, 308}:
                return response

            location = response.headers.get("Location")
            response.close()
            if not location:
                raise _VerificationError(
                    VerificationStatus.FAILED,
                    "INVALID_REDIRECT",
                    "The remote server returned a redirect without a location.",
                )
            if redirect_count >= self.max_redirects:
                raise _VerificationError(
                    VerificationStatus.FAILED,
                    "TOO_MANY_REDIRECTS",
                    "The remote resource exceeded the redirect limit.",
                )
            next_url = urljoin(current_url, location)
            if self._origin(current_url) != self._origin(next_url):
                request_headers.pop("If-None-Match", None)
                request_headers.pop("If-Modified-Since", None)
            current_url = next_url
        raise _VerificationError(
            VerificationStatus.FAILED,
            "TOO_MANY_REDIRECTS",
            "The remote resource exceeded the redirect limit.",
        )

    def _read_content(self, response: requests.Response) -> bytes:
        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > self.max_content_bytes:
                    raise _VerificationError(
                        VerificationStatus.UNKNOWN,
                        "CONTENT_TOO_LARGE",
                        "The resource exceeds the verification download limit.",
                    )
            except ValueError:
                pass

        body = bytearray()
        for chunk in response.iter_content(chunk_size=self.chunk_size):
            if not chunk:
                continue
            body.extend(chunk)
            if len(body) > self.max_content_bytes:
                raise _VerificationError(
                    VerificationStatus.UNKNOWN,
                    "CONTENT_TOO_LARGE",
                    "The resource exceeds the verification download limit.",
                )
        return bytes(body)

    @staticmethod
    def _metadata_base(
        url: str,
        previous_metadata: dict[str, Any] | None,
        known_hash: str,
        known_etag: str | None,
        known_last_modified: str | None,
    ) -> dict[str, Any]:
        metadata = dict(previous_metadata or {})
        metadata.update(
            {
                "url": url,
                "content_hash": known_hash or metadata.get("content_hash"),
                "etag": known_etag or metadata.get("etag"),
                "last_modified": known_last_modified or metadata.get("last_modified"),
            }
        )
        return metadata

    def check_url_change(
        self,
        url: str,
        known_hash: str = "",
        *,
        known_etag: str | None = None,
        known_last_modified: str | None = None,
        previous_metadata: dict[str, Any] | None = None,
    ) -> DetectionResult:
        """Verify URL content using conditional GETs or a bounded actual download."""
        metadata = self._metadata_base(
            url, previous_metadata, known_hash, known_etag, known_last_modified
        )
        known_hash = known_hash or metadata.get("content_hash") or ""
        known_etag = known_etag or metadata.get("etag")
        known_last_modified = known_last_modified or metadata.get("last_modified")
        headers: dict[str, str] = {"User-Agent": "VisionRAG-ChangeDetector/1.0"}
        if known_etag:
            headers["If-None-Match"] = known_etag
        if known_last_modified:
            headers["If-Modified-Since"] = known_last_modified

        session = requests.Session()
        try:
            for attempt in range(self.retries + 1):
                response = None
                try:
                    response = self._request(session, url, headers)
                    if response.status_code == 304 and (
                        known_etag or known_last_modified
                    ):
                        metadata.update(
                            {
                                "verification_status": VerificationStatus.UNCHANGED.value,
                                "last_verified_at": datetime.now(
                                    timezone.utc
                                ).isoformat(),
                                "http_status": 304,
                            }
                        )
                        return DetectionResult(
                            VerificationStatus.UNCHANGED, known_hash or None, metadata
                        )

                    if response.status_code in {404, 410, 401, 403}:
                        raise _VerificationError(
                            VerificationStatus.UNAVAILABLE,
                            "RESOURCE_UNAVAILABLE",
                            f"The remote server returned HTTP {response.status_code}.",
                        )
                    if response.status_code == 429 or response.status_code >= 500:
                        if attempt < self.retries:
                            time.sleep(self.backoff_factor * (2**attempt))
                            continue
                        raise _VerificationError(
                            VerificationStatus.UNAVAILABLE,
                            "REMOTE_SERVER_ERROR",
                            f"The remote server returned HTTP {response.status_code}.",
                        )
                    if response.status_code < 200 or response.status_code >= 300:
                        raise _VerificationError(
                            VerificationStatus.FAILED,
                            "HTTP_ERROR",
                            f"The remote server returned HTTP {response.status_code}.",
                        )

                    content = self._read_content(response)
                    content_hash = self.compute_hash(content)
                    status = (
                        VerificationStatus.CHANGED
                        if not known_hash or content_hash != known_hash
                        else VerificationStatus.UNCHANGED
                    )
                    response_headers = response.headers
                    metadata.update(
                        {
                            "final_url": response.url or url,
                            "content_hash": content_hash,
                            "etag": response_headers.get("ETag")
                            or metadata.get("etag"),
                            "last_modified": response_headers.get("Last-Modified")
                            or metadata.get("last_modified"),
                            "content_type": response_headers.get("Content-Type"),
                            "content_length": len(content),
                            "last_verified_at": datetime.now(timezone.utc).isoformat(),
                            "verification_status": status.value,
                            "http_status": response.status_code,
                        }
                    )
                    return DetectionResult(status, content_hash, metadata, content)
                except requests.Timeout as exc:
                    if attempt < self.retries:
                        time.sleep(self.backoff_factor * (2**attempt))
                        continue
                    raise _VerificationError(
                        VerificationStatus.UNAVAILABLE,
                        "REQUEST_TIMEOUT",
                        "The remote resource request timed out.",
                    ) from exc
                except requests.ConnectionError as exc:
                    if attempt < self.retries:
                        time.sleep(self.backoff_factor * (2**attempt))
                        continue
                    raise _VerificationError(
                        VerificationStatus.UNAVAILABLE,
                        "CONNECTION_FAILED",
                        "The remote resource could not be reached.",
                    ) from exc
                except requests.RequestException as exc:
                    raise _VerificationError(
                        VerificationStatus.UNAVAILABLE,
                        "CONTENT_DOWNLOAD_FAILED",
                        "The remote resource download failed.",
                    ) from exc
                finally:
                    if response is not None:
                        response.close()
        except _VerificationError as exc:
            metadata.update(
                {
                    "verification_status": exc.status.value,
                    "error_code": exc.code,
                    "error": str(exc),
                }
            )
            logger.warning(
                "Remote resource verification did not complete",
                extra={
                    "event_type": "REMOTE_VERIFICATION_" + exc.status.value,
                    "details": {"host": urlsplit(url).hostname, "error_code": exc.code},
                },
            )
            return DetectionResult(exc.status, known_hash or None, metadata)
        except requests.RequestException as exc:
            metadata.update(
                {
                    "verification_status": VerificationStatus.UNAVAILABLE.value,
                    "error_code": "REQUEST_FAILED",
                    "error": "The remote resource request failed.",
                }
            )
            logger.warning(
                "Remote resource request failed",
                extra={
                    "event_type": "REMOTE_VERIFICATION_UNAVAILABLE",
                    "details": {
                        "host": urlsplit(url).hostname,
                        "error_type": type(exc).__name__,
                    },
                },
            )
            return DetectionResult(
                VerificationStatus.UNAVAILABLE, known_hash or None, metadata
            )
        except Exception as exc:
            metadata.update(
                {
                    "verification_status": VerificationStatus.FAILED.value,
                    "error_code": "VERIFICATION_FAILED",
                    "error": "Remote resource verification failed unexpectedly.",
                }
            )
            logger.exception(
                "Unexpected remote resource verification error",
                extra={
                    "event_type": "REMOTE_VERIFICATION_FAILED",
                    "details": {
                        "host": urlsplit(url).hostname,
                        "error_type": type(exc).__name__,
                    },
                },
            )
            return DetectionResult(
                VerificationStatus.FAILED, known_hash or None, metadata
            )
        finally:
            session.close()


change_detector = ChangeDetector()
