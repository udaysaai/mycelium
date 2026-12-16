"""
Stage-2 Cross-Encoder Reranker for Mycelium v0.5.0.

Applies `cross-encoder/ms-marco-TinyBERT-L-2-v2` strictly to the top-K
candidates surfaced by Stage-1 retrieval (Hybrid RRF or Dense) to refine
final ordering with minimal latency overhead.
"""

from __future__ import annotations

import os
from typing import Any, Optional

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

try:
    from sentence_transformers import CrossEncoder
    CROSS_ENCODER_AVAILABLE = True
except ImportError:
    CrossEncoder = None  # type: ignore[assignment]
    CROSS_ENCODER_AVAILABLE = False


def _candidate_to_text(candidate: dict[str, Any]) -> str:
    """Build concise passage text from an agent candidate dict."""
    parts = []
    if candidate.get("name"):
        parts.append(str(candidate["name"]))
    if candidate.get("description"):
        parts.append(str(candidate["description"]))
    caps = candidate.get("capabilities") or []
    if caps:
        cap_str = ", ".join(
            f"{c.get('name', '')}: {c.get('description', '')}"
            for c in caps
            if isinstance(c, dict)
        )
        if cap_str:
            parts.append(cap_str)
    tags = candidate.get("tags") or []
    if tags:
        parts.append(" ".join(str(t) for t in tags))
    return " | ".join(parts)


class CrossEncoderReranker:
    """
    Optional Stage-2 Cross-Encoder reranker over top-K retrieved candidates.
    """

    DEFAULT_MODEL = "cross-encoder/ms-marco-TinyBERT-L-2-v2"

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        enabled: bool = True,
        rerank_k: int = 5,
    ):
        self.model_name = model_name
        self.enabled = enabled
        self.rerank_k = rerank_k
        self._model: Optional[Any] = None
        self._load_failed = False

    @property
    def available(self) -> bool:
        return bool(self.enabled and CROSS_ENCODER_AVAILABLE and not self._load_failed)

    def _ensure_model(self) -> Optional[Any]:
        if not self.enabled or not CROSS_ENCODER_AVAILABLE or self._load_failed:
            return None
        if self._model is None:
            try:
                self._model = CrossEncoder(self.model_name)
            except Exception:
                self._load_failed = True
                self._model = None
        return self._model

    def load(self) -> bool:
        """Eagerly load the CrossEncoder model."""
        return self._ensure_model() is not None

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_k: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """
        Rerank ONLY the top `top_k` (default `self.rerank_k`) candidates.
        When disabled or unavailable, returns candidates unchanged.
        """
        if not candidates or not self.enabled or not query.strip():
            return list(candidates)

        model = self._ensure_model()
        if model is None:
            return list(candidates)

        k = min(len(candidates), top_k if top_k is not None else self.rerank_k)
        if k <= 0:
            return list(candidates)

        head = [dict(c) for c in candidates[:k]]
        tail = [dict(c) for c in candidates[k:]]

        pairs = [(query, _candidate_to_text(c)) for c in head]
        scores = model.predict(pairs, show_progress_bar=False)

        for item, score in zip(head, scores):
            item["rerank_score"] = round(float(score), 4)

        head.sort(key=lambda x: x["rerank_score"], reverse=True)
        return head + tail
