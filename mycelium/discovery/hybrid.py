"""
Hybrid Sparse + Dense Reciprocal Rank Fusion (RRF) Engine for Mycelium v0.5.0.

Combines an inverted Okapi BM25 sparse index with ChromaDB HNSW dense retrieval
to preserve exact identifier matching (error codes, API symbols, versioned IDs)
alongside zero-keyword-overlap semantic intent matching.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any, Optional


_TOKEN_RE = re.compile(r"[a-z0-9_.-]+")
_COMPOUND_ID_RE = re.compile(r"[a-z0-9]+(?:[_-][a-z0-9]+)+")


def extract_compound_identifiers(text: str) -> list[str]:
    """Extract literal compound identifiers containing `_` or `-` (e.g., `fx_usd_inr_v2`)."""
    if not text:
        return []
    return list(dict.fromkeys(_COMPOUND_ID_RE.findall(text.lower())))


def tokenize_for_sparse(text: str) -> list[str]:
    """
    Tokenize text into lowercase lexical terms, preserving compound identifiers
    (e.g., `error_code_403_wikimedia`, `fx_usd_inr_v2`) alongside their sub-tokens.
    """
    if not text:
        return []
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        cleaned = raw.strip("._-")
        if len(cleaned) < 2:
            continue
        tokens.append(cleaned)
        if "_" in cleaned or "-" in cleaned or "." in cleaned:
            for part in re.split(r"[_.-]+", cleaned):
                if len(part) >= 2 and part != cleaned:
                    tokens.append(part)
    return tokens


class SparseInvertedIndex:
    """
    Lightweight in-memory inverted BM25 index synchronized with agent registration.
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.docs: dict[str, dict[str, Any]] = {}
        self.postings: dict[str, set[str]] = defaultdict(set)
        self.total_length: int = 0

    def index(self, agent_id: str, text: str, metadata: Optional[dict[str, Any]] = None) -> None:
        """Insert or update an agent document in the inverted index."""
        if not agent_id:
            return
        if agent_id in self.docs:
            self.remove(agent_id)

        tokens = tokenize_for_sparse(text)
        tf = Counter(tokens)
        doc_len = len(tokens)
        compounds = set(extract_compound_identifiers(text))

        self.docs[agent_id] = {
            "tf": tf,
            "length": doc_len,
            "compounds": compounds,
            "metadata": dict(metadata or {}),
        }
        self.total_length += doc_len
        for term in tf:
            self.postings[term].add(agent_id)

    def remove(self, agent_id: str) -> None:
        """Remove an agent document from the inverted index."""
        doc = self.docs.pop(agent_id, None)
        if not doc:
            return
        self.total_length -= doc["length"]
        for term in doc["tf"]:
            posting = self.postings.get(term)
            if posting is not None:
                posting.discard(agent_id)
                if not posting:
                    del self.postings[term]

    def count(self) -> int:
        return len(self.docs)

    def search(
        self,
        query: str,
        limit: int = 20,
        min_trust: float = 0.0,
        status_filter: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Return top-K sparse BM25 matches with raw BM25 and normalized [0, 1] score.
        """
        n_docs = len(self.docs)
        if n_docs == 0 or not query.strip():
            return []

        q_tokens = tokenize_for_sparse(query)
        if not q_tokens:
            return []

        unique_q = list(dict.fromkeys(q_tokens))
        q_compounds = set(extract_compound_identifiers(query))
        avgdl = self.total_length / max(n_docs, 1)

        candidate_ids: set[str] = set()
        term_idf: dict[str, float] = {}
        for term in unique_q:
            posting = self.postings.get(term)
            if not posting:
                # Even non-matching query terms contribute to ideal denominator
                term_idf[term] = math.log((n_docs + 0.5) / 0.5 + 1.0)
                continue
            df = len(posting)
            term_idf[term] = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            candidate_ids.update(posting)

        if not candidate_ids:
            return []

        # Reference denominator: every unique query term appearing once in an avg-length doc
        sum_idf = sum(term_idf.values()) or 1.0

        scored: list[dict[str, Any]] = []
        k1 = self.k1
        b = self.b
        for aid in candidate_ids:
            doc = self.docs[aid]
            meta = doc["metadata"]
            trust = float(meta.get("trust_score", 0.0))
            if min_trust > 0.0 and trust < min_trust:
                continue
            if status_filter and meta.get("status") != status_filter:
                continue

            tf_map: Counter[str] = doc["tf"]
            dl = doc["length"]
            norm_dl = 1.0 - b + b * (dl / max(avgdl, 1.0))

            bm25 = 0.0
            for term in unique_q:
                tf = tf_map.get(term, 0)
                if tf > 0:
                    idf = term_idf[term]
                    bm25 += idf * (tf * (k1 + 1.0)) / (tf + k1 * norm_dl)

            if bm25 > 0.0:
                sparse_norm = round(min(1.0, bm25 / sum_idf), 4)
                exact_hits = len(q_compounds & doc.get("compounds", set())) if q_compounds else 0
                scored.append({
                    "agent_id": aid,
                    "name": meta.get("name", ""),
                    "sparse_score": round(bm25, 4),
                    "sparse_norm": sparse_norm,
                    "exact_id_hits": exact_hits,
                    "trust_score": trust,
                })

        scored.sort(key=lambda x: x["sparse_score"], reverse=True)
        return scored[:limit]


class HybridRetriever:
    """
    Fuses ChromaDB dense semantic search with an inverted BM25 sparse index
    using weighted Reciprocal Rank Fusion (RRF).
    """

    def __init__(
        self,
        dense_engine: Any,
        sparse_index: Optional[SparseInvertedIndex] = None,
        dense_weight: float = 1.0,
        sparse_weight: float = 1.0,
        rrf_k: int = 60,
        candidate_k: int = 20,
    ):
        self.dense_engine = dense_engine
        if sparse_index is not None:
            self.sparse_index = sparse_index
        elif hasattr(dense_engine, "sparse_index") and isinstance(
            dense_engine.sparse_index, SparseInvertedIndex
        ):
            self.sparse_index = dense_engine.sparse_index
        else:
            self.sparse_index = SparseInvertedIndex()

        self.dense_weight = dense_weight
        self.sparse_weight = sparse_weight
        self.rrf_k = rrf_k
        self.candidate_k = candidate_k

    def index_agent(self, agent: dict[str, Any]) -> None:
        """Index or update an agent in both dense and sparse stores."""
        self.dense_engine.index_agent(agent)
        # If dense_engine did not share/update our sparse_index instance, update directly
        if getattr(self.dense_engine, "sparse_index", None) is not self.sparse_index:
            aid = agent.get("agent_id")
            if aid:
                text_fn = getattr(self.dense_engine, "_build_agent_text", None)
                text = text_fn(agent) if callable(text_fn) else f"{agent.get('name', '')} {agent.get('description', '')}"
                self.sparse_index.index(
                    aid,
                    text,
                    metadata={
                        "name": agent.get("name", ""),
                        "status": agent.get("status", "offline"),
                        "trust_score": float(agent.get("trust_score", 0.0)),
                    },
                )

    def remove_agent(self, agent_id: str) -> None:
        """Remove an agent from both dense and sparse stores."""
        self.dense_engine.remove_agent(agent_id)
        if getattr(self.dense_engine, "sparse_index", None) is not self.sparse_index:
            self.sparse_index.remove(agent_id)

    def search(
        self,
        query: str,
        limit: int = 10,
        min_trust: float = 0.0,
        status_filter: Optional[str] = None,
        min_score: float = 0.0,
        dense_weight: Optional[float] = None,
        sparse_weight: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        """
        Execute hybrid retrieval and return fused results sorted by RRF score.
        Abstains (`[]`) when both dense and sparse scores fall below `min_score`.
        """
        if not query or not query.strip():
            return []

        dw = self.dense_weight if dense_weight is None else dense_weight
        sw = self.sparse_weight if sparse_weight is None else sparse_weight
        k_fetch = max(self.candidate_k, limit)

        dense_hits = self.dense_engine.search(
            query=query,
            limit=k_fetch,
            min_trust=min_trust,
            status_filter=status_filter,
            min_score=0.0,
        )
        sparse_hits = self.sparse_index.search(
            query=query,
            limit=k_fetch,
            min_trust=min_trust,
            status_filter=status_filter,
        )

        fused: dict[str, dict[str, Any]] = {}

        for rank, item in enumerate(dense_hits, start=1):
            aid = item["agent_id"]
            entry = fused.setdefault(
                aid,
                {
                    "agent_id": aid,
                    "name": item.get("name", ""),
                    "trust_score": item.get("trust_score", 0.0),
                    "dense_score": 0.0,
                    "sparse_score": 0.0,
                    "sparse_norm": 0.0,
                    "rrf_score": 0.0,
                },
            )
            entry["dense_score"] = float(item.get("similarity_score", 0.0))
            entry["rrf_score"] += dw / (self.rrf_k + rank)

        for rank, item in enumerate(sparse_hits, start=1):
            aid = item["agent_id"]
            entry = fused.setdefault(
                aid,
                {
                    "agent_id": aid,
                    "name": item.get("name", ""),
                    "trust_score": item.get("trust_score", 0.0),
                    "dense_score": 0.0,
                    "sparse_score": 0.0,
                    "sparse_norm": 0.0,
                    "rrf_score": 0.0,
                },
            )
            entry["sparse_score"] = float(item.get("sparse_score", 0.0))
            entry["sparse_norm"] = float(item.get("sparse_norm", 0.0))
            entry["rrf_score"] += sw / (self.rrf_k + rank)

        # Third RRF signal for literal compound identifier matches (when present in query)
        exact_ranked = sorted(
            [item for item in sparse_hits if item.get("exact_id_hits", 0) > 0],
            key=lambda x: (x["exact_id_hits"], x["sparse_score"]),
            reverse=True,
        )
        for rank, item in enumerate(exact_ranked, start=1):
            aid = item["agent_id"]
            fused[aid]["rrf_score"] += 1.0 / (self.rrf_k + rank)

        if not fused:
            return []

        results = list(fused.values())
        for r in results:
            r["rrf_score"] = round(r["rrf_score"], 6)
            r["similarity_score"] = round(max(r["dense_score"], r["sparse_norm"]), 4)

        results.sort(
            key=lambda x: (x["rrf_score"], x["similarity_score"]),
            reverse=True,
        )

        if min_score > 0.0:
            max_conf = max(r["similarity_score"] for r in results)
            if max_conf < min_score:
                return []
            results = [r for r in results if r["similarity_score"] >= min_score]

        return results[:limit]
