"""Incremental BM25 index for documents stored in the vector collection."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re
import threading
import unicodedata
from typing import Any, Iterable


_TOKEN_PATTERN = re.compile(r"[\w]+(?:['’][\w]+)*(?:/[\w]+(?:['’][\w]+)*)*", re.UNICODE)


def tokenize(text: str) -> list[str]:
    """Normalize text consistently while preserving educational and technical terms."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    tokens: list[str] = []
    for match in _TOKEN_PATTERN.finditer(normalized):
        term = match.group(0).replace("’", "'")
        tokens.append(term)
        if "/" in term:
            tokens.extend(part for part in term.split("/") if part)
    return tokens


@dataclass(frozen=True)
class _IndexedDocument:
    document: str
    metadata: dict[str, Any]
    term_frequencies: Counter[str]
    length: int


class BM25Index:
    """Thread-safe incremental BM25 index with Okapi IDF and length normalization."""

    def __init__(self, k1: float = 1.2, b: float = 0.75):
        if k1 <= 0:
            raise ValueError("k1 must be positive")
        if not 0 <= b <= 1:
            raise ValueError("b must be between 0 and 1")
        self.k1 = k1
        self.b = b
        self._documents: dict[str, _IndexedDocument] = {}
        self._postings: dict[str, dict[str, int]] = defaultdict(dict)
        self._total_document_length = 0
        self._generation = 0
        self._lock = threading.RLock()

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def document_count(self) -> int:
        with self._lock:
            return len(self._documents)

    @property
    def average_document_length(self) -> float:
        with self._lock:
            if not self._documents:
                return 0.0
            return self._total_document_length / len(self._documents)

    @staticmethod
    def _prepare(record: dict[str, Any]) -> tuple[str, _IndexedDocument]:
        document_id = record.get("id")
        text = record.get("document", record.get("text", ""))
        metadata = record.get("metadata") or {}
        if not isinstance(document_id, str) or not document_id.strip():
            raise ValueError("indexed documents require a non-empty string id")
        if not isinstance(text, str):
            raise ValueError("indexed document text must be a string")
        if not isinstance(metadata, dict):
            raise ValueError("indexed document metadata must be a dictionary")
        frequencies = Counter(tokenize(text))
        return document_id, _IndexedDocument(
            text, dict(metadata), frequencies, sum(frequencies.values())
        )

    def _remove_locked(self, document_id: str) -> bool:
        old = self._documents.pop(document_id, None)
        if old is None:
            return False
        self._total_document_length -= old.length
        for term in old.term_frequencies:
            posting = self._postings[term]
            posting.pop(document_id, None)
            if not posting:
                del self._postings[term]
        return True

    def _upsert_locked(self, document_id: str, document: _IndexedDocument) -> None:
        self._remove_locked(document_id)
        self._documents[document_id] = document
        self._total_document_length += document.length
        for term, frequency in document.term_frequencies.items():
            self._postings[term][document_id] = frequency

    def upsert_many(self, records: Iterable[dict[str, Any]]) -> int:
        prepared = [self._prepare(record) for record in records]
        if not prepared:
            return 0
        with self._lock:
            for document_id, document in prepared:
                self._upsert_locked(document_id, document)
            self._generation += 1
        return len(prepared)

    def replace_all(self, records: Iterable[dict[str, Any]]) -> int:
        prepared = [self._prepare(record) for record in records]
        with self._lock:
            self._documents.clear()
            self._postings.clear()
            self._total_document_length = 0
            for document_id, document in prepared:
                self._upsert_locked(document_id, document)
            self._generation += 1
        return len(prepared)

    def delete(self, document_ids: Iterable[str]) -> int:
        removed = 0
        with self._lock:
            for document_id in set(document_ids):
                removed += int(self._remove_locked(document_id))
            if removed:
                self._generation += 1
        return removed

    @staticmethod
    def _matches_condition(actual: Any, condition: Any) -> bool:
        if not isinstance(condition, dict):
            return actual == condition
        for operator, operand in condition.items():
            if operator == "$eq":
                matched = actual == operand
            elif operator == "$ne":
                matched = actual != operand
            elif operator == "$in":
                matched = actual in operand
            elif operator == "$nin":
                matched = actual not in operand
            elif operator == "$gt":
                matched = actual is not None and actual > operand
            elif operator == "$gte":
                matched = actual is not None and actual >= operand
            elif operator == "$lt":
                matched = actual is not None and actual < operand
            elif operator == "$lte":
                matched = actual is not None and actual <= operand
            else:
                raise ValueError(f"Unsupported BM25 metadata filter operator: {operator}")
            if not matched:
                return False
        return True

    @classmethod
    def _matches_filter(
        cls, metadata: dict[str, Any], where_filter: dict[str, Any] | None
    ) -> bool:
        """Evaluate a Chroma-style `where` filter against document metadata.

        Supports equality shorthand, `$eq`, `$ne`, `$in`, `$nin`, `$gt`, `$gte`,
        `$lt`, `$lte`, and the logical `$and` / `$or` combinators. A filter object
        with several keys is an implicit logical AND, matching Chroma semantics.
        """
        if not where_filter:
            return True
        for key, condition in where_filter.items():
            if key == "$and":
                if not all(cls._matches_filter(metadata, clause) for clause in condition):
                    return False
            elif key == "$or":
                if not any(cls._matches_filter(metadata, clause) for clause in condition):
                    return False
            elif not cls._matches_condition(metadata.get(key), condition):
                return False
        return True

    def search(
        self,
        query: str,
        top_k: int = 10,
        where_filter: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(top_k, int) or top_k <= 0:
            raise ValueError("top_k must be a positive integer")
        query_terms = list(dict.fromkeys(tokenize(query)))
        if not query_terms:
            return []

        with self._lock:
            document_count = len(self._documents)
            if document_count == 0:
                return []
            average_length = self._total_document_length / document_count or 1.0
            scores: dict[str, float] = defaultdict(float)

            for term in query_terms:
                posting = self._postings.get(term)
                if not posting:
                    continue
                document_frequency = len(posting)
                inverse_document_frequency = math.log(
                    1.0
                    + (document_count - document_frequency + 0.5)
                    / (document_frequency + 0.5)
                )
                for document_id, term_frequency in posting.items():
                    document = self._documents[document_id]
                    if not self._matches_filter(document.metadata, where_filter):
                        continue
                    length_normalization = self.k1 * (
                        1.0 - self.b + self.b * document.length / average_length
                    )
                    scores[document_id] += (
                        inverse_document_frequency
                        * (term_frequency * (self.k1 + 1.0))
                        / (term_frequency + length_normalization)
                    )

            ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
            return [
                {
                    "id": document_id,
                    "document": self._documents[document_id].document,
                    "metadata": dict(self._documents[document_id].metadata),
                    "bm25_score": score,
                }
                for document_id, score in ranked[:top_k]
            ]
