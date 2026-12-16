"""
🧠 Semantic Search Engine for Mycelium

Agents are found by MEANING, not just keywords.

"I need temperature data" → finds WeatherAgent
"translate my text"       → finds TranslatorAgent  
"crypto prices"           → finds CryptoAgent

Uses ChromaDB + sentence-transformers locally.
No API key needed. 100% free.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from mycelium.discovery.hybrid import SparseInvertedIndex

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

try:
    import chromadb
    from chromadb.config import Settings
    CHROMA_AVAILABLE = True
except ImportError:
    CHROMA_AVAILABLE = False

try:
    from sentence_transformers import SentenceTransformer
    TORCH_AVAILABLE = True
except ImportError:
    TORCH_AVAILABLE = False

try:
    from mycelium.discovery.onnx_embedder import ONNXEmbedder, ONNX_AVAILABLE
except ImportError:
    ONNXEmbedder = None  # type: ignore[assignment]
    ONNX_AVAILABLE = False

SEMANTIC_AVAILABLE = CHROMA_AVAILABLE and (TORCH_AVAILABLE or ONNX_AVAILABLE)


class SemanticSearchEngine:
    """
    Vector-based semantic search for agent discovery.
    
    Instead of keyword matching:
        "weather" → only finds agents with "weather" in name
    
    Semantic matching:
        "temperature forecast" → finds WeatherAgent
        "what's the climate"  → finds WeatherAgent
        "rain tomorrow"       → finds WeatherAgent
    """

    DEFAULT_ONNX_PATH = Path("models/minilm_int8.onnx")

    def __init__(
        self,
        collection_name: str = "mycelium_agents",
        backend: str = "auto",
        onnx_model_path: str | Path = DEFAULT_ONNX_PATH,
    ):
        if not CHROMA_AVAILABLE:
            raise ImportError(
                "ChromaDB not installed. Run: "
                "pip install chromadb sentence-transformers"
            )

        backend_mode = backend.lower().strip()
        if backend_mode not in {"auto", "onnx", "torch"}:
            raise ValueError(f"Unsupported backend={backend!r}; expected 'auto', 'onnx', or 'torch'.")

        onnx_path = Path(onnx_model_path)
        if backend_mode == "onnx":
            if not (ONNX_AVAILABLE and ONNXEmbedder is not None):
                raise ImportError("onnxruntime and tokenizers are required for backend='onnx'.")
            self.model = ONNXEmbedder(model_path=onnx_path)
            self.backend_name = "onnx"
        elif backend_mode == "torch":
            if not TORCH_AVAILABLE:
                raise ImportError("sentence-transformers is required for backend='torch'.")
            self.model = SentenceTransformer("all-MiniLM-L6-v2")
            self.backend_name = "torch"
        else:
            # auto: prefer quantized ONNX INT8 when weights exist on disk
            if ONNX_AVAILABLE and ONNXEmbedder is not None and onnx_path.exists():
                try:
                    self.model = ONNXEmbedder(model_path=onnx_path)
                    self.backend_name = "onnx"
                except Exception:
                    if not TORCH_AVAILABLE:
                        raise
                    self.model = SentenceTransformer("all-MiniLM-L6-v2")
                    self.backend_name = "torch"
            else:
                if not TORCH_AVAILABLE:
                    raise ImportError(
                        "Neither ONNX model weights nor sentence-transformers found."
                    )
                self.model = SentenceTransformer("all-MiniLM-L6-v2")
                self.backend_name = "torch"

        # Local ChromaDB — no server needed
        self.client = chromadb.Client(
            Settings(
                anonymized_telemetry=False,
                allow_reset=True,
            )
        )

        # Get or create collection
        try:
            self.collection = self.client.get_collection(
                name=collection_name
            )
        except Exception:
            self.collection = self.client.create_collection(
                name=collection_name,
                metadata={"hnsw:space": "cosine"},
            )

        # Synchronized sparse inverted BM25 index
        self.sparse_index = SparseInvertedIndex()

    def _build_agent_text(self, agent: dict) -> str:
        """
        Build a rich text representation of an agent
        for embedding. More context = better search.
        """
        parts = []

        # Name
        if agent.get("name"):
            parts.append(f"Agent name: {agent['name']}")

        # Description
        if agent.get("description"):
            parts.append(f"Description: {agent['description']}")

        # Capabilities
        caps = agent.get("capabilities", [])
        if caps:
            cap_texts = []
            for cap in caps:
                cap_name = cap.get("name", "")
                cap_desc = cap.get("description", "")
                if cap_name:
                    cap_texts.append(f"{cap_name}: {cap_desc}")
            if cap_texts:
                parts.append(
                    f"Capabilities: {', '.join(cap_texts)}"
                )

        # Tags
        tags = agent.get("tags", [])
        if tags:
            parts.append(f"Tags: {', '.join(tags)}")

        # Languages
        langs = agent.get("languages", [])
        if langs:
            parts.append(f"Languages: {', '.join(langs)}")

        return " | ".join(parts)

    def index_agent(self, agent: dict) -> None:
        """Add or update an agent in the vector index."""
        agent_id = agent.get("agent_id")
        if not agent_id:
            return

        # Build rich text for embedding
        agent_text = self._build_agent_text(agent)

        # Synchronize sparse inverted index
        self.sparse_index.index(
            agent_id,
            agent_text,
            metadata={
                "name": agent.get("name", ""),
                "status": agent.get("status", "offline"),
                "trust_score": float(agent.get("trust_score", 0.0)),
            },
        )

        # Create embedding
        embedding = self.model.encode(
            agent_text
        ).tolist()

        # Store in ChromaDB
        try:
            self.collection.upsert(
                ids=[agent_id],
                embeddings=[embedding],
                documents=[agent_text],
                metadatas=[{
                    "agent_id": agent_id,
                    "name": agent.get("name", ""),
                    "status": agent.get("status", "offline"),
                    "trust_score": float(
                        agent.get("trust_score", 0.0)
                    ),
                }],
            )
        except Exception as e:
            print(f"⚠️ Index error for {agent_id}: {e}")

    def remove_agent(self, agent_id: str) -> None:
        """Remove an agent from the index."""
        self.sparse_index.remove(agent_id)
        try:
            self.collection.delete(ids=[agent_id])
        except Exception:
            pass

    def search(
        self,
        query: str,
        limit: int = 10,
        min_trust: float = 0.0,
        status_filter: Optional[str] = None,
        min_score: float = 0.0,
    ) -> list[dict]:
        
        """
        Search for agents by semantic meaning.
        
        Args:
            query: Natural language search query
            limit: Max results to return
            min_trust: Minimum trust score filter
            status_filter: Filter by status ("online", etc.)
            min_score: Minimum similarity threshold (0.0 disables filtering)
        
        Returns:
            List of dicts with agent_id and similarity score
        
        Example:
            results = engine.search("I need weather data")
            # Returns WeatherAgent even if query has no 
            # exact keyword match
        """
        if not query.strip():
            return []
        if self.collection.count() == 0:
            return []

        t_embed = time.perf_counter()
        # Embed the query
        query_embedding = self.model.encode(query).tolist()

        embed_ms = (time.perf_counter() - t_embed) * 1000
        
        
        # Build where filter
        where = {}
        if min_trust > 0:
            where["trust_score"] = {"$gte": min_trust}
        if status_filter:
            where["status"] = {"$eq": status_filter}

        try:
            t_chroma = time.perf_counter()
            # Query ChromaDB
            results = self.collection.query(
                query_embeddings=[query_embedding],
                n_results=min(limit, self.collection.count()),
                where=where if where else None,
                include=["metadatas", "distances", "documents"],
            )

            chroma_ms = (time.perf_counter() - t_chroma) * 1000
            print(
                f"[SEMANTIC] embed_ms={embed_ms:.2f} "
                f"chroma_ms={chroma_ms:.2f} "
                f"total_ms={embed_ms + chroma_ms:.2f} "
                f"q={query!r}"
            )
            
            if not results or not results["ids"][0]:
                return []

            # Format results
            matches = []
            for i, agent_id in enumerate(results["ids"][0]):
                distance = results["distances"][0][i]
                # Convert cosine distance to similarity score
                similarity = round(1 - distance, 4)

                metadata = results["metadatas"][0][i]
                matches.append({
                    "agent_id": agent_id,
                    "name": metadata.get("name", ""),
                    "similarity_score": similarity,
                    "trust_score": metadata.get(
                        "trust_score", 0.0
                    ),
                })

            # Sort by similarity (highest first)
            matches.sort(
                key=lambda x: x["similarity_score"],
                reverse=True,
            )

            if min_score > 0.0:
                matches = [
                    m for m in matches
                    if m["similarity_score"] >= min_score
                ]

            return matches

        except Exception as e:
            print(f"⚠️ Search error: {e}")
            return []

    def count(self) -> int:
        """Total agents in index."""
        return self.collection.count()

    def reset(self) -> None:
        """Clear all agents from index."""
        self.client.reset()