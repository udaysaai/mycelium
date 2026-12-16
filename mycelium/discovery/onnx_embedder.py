"""
ONNX Runtime INT8 Quantized Embedder for Mycelium v0.5.0.

Provides fast CPU inference using `onnxruntime.InferenceSession` and Rust
`tokenizers` with attention-masked mean pooling and L2 normalization,
without requiring PyTorch at inference time.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Sequence, Union

import numpy as np

try:
    import onnxruntime as ort
    from tokenizers import Tokenizer
    ONNX_AVAILABLE = True
except ImportError:
    ONNX_AVAILABLE = False


class ONNXEmbedder:
    """
    Drop-in replacement for SentenceTransformer using ONNX Runtime INT8 + Rust tokenizers.
    """

    DEFAULT_MODEL_PATH = Path("models/minilm_int8.onnx")
    DEFAULT_HF_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

    def __init__(
        self,
        model_path: str | Path = DEFAULT_MODEL_PATH,
        tokenizer_path: Optional[str | Path] = None,
        max_length: int = 256,
        intra_op_num_threads: int = 1,
    ):
        if not ONNX_AVAILABLE:
            raise ImportError("onnxruntime and tokenizers are required for ONNXEmbedder.")

        self.model_path = Path(model_path)
        if not self.model_path.exists():
            raise FileNotFoundError(f"ONNX model not found at {self.model_path}")

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = intra_op_num_threads
        sess_opts.inter_op_num_threads = 1
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.session = ort.InferenceSession(
            str(self.model_path),
            sess_options=sess_opts,
            providers=["CPUExecutionProvider"],
        )
        self._input_names = {inp.name for inp in self.session.get_inputs()}

        tok_file = Path(tokenizer_path) if tokenizer_path else self.model_path.parent / "tokenizer.json"
        if tok_file.exists():
            self.tokenizer = Tokenizer.from_file(str(tok_file))
        else:
            self.tokenizer = Tokenizer.from_pretrained(self.DEFAULT_HF_MODEL)

        self.tokenizer.enable_truncation(max_length=max_length)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")

    def encode(
        self,
        texts: Union[str, Sequence[str]],
        show_progress_bar: bool = False,
        batch_size: int = 128,
        normalize_embeddings: bool = True,
    ) -> np.ndarray:
        """
        Encode a string or sequence of strings into L2-normalized float32 embeddings.
        """
        single = isinstance(texts, str)
        items = [texts] if single else list(texts)
        if not items:
            return np.zeros((0, 384), dtype=np.float32)

        all_embeddings: list[np.ndarray] = []
        for start in range(0, len(items), batch_size):
            batch = items[start : start + batch_size]
            encodings = self.tokenizer.encode_batch(batch)

            input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
            attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)

            ort_inputs = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in self._input_names:
                ort_inputs["token_type_ids"] = np.array(
                    [e.type_ids for e in encodings], dtype=np.int64
                )

            token_embeddings = self.session.run(None, ort_inputs)[0]  # (B, T, H)

            mask_expanded = np.expand_dims(attention_mask, axis=-1).astype(np.float32)
            sum_embeddings = np.sum(token_embeddings * mask_expanded, axis=1)
            sum_mask = np.clip(np.sum(mask_expanded, axis=1), a_min=1e-9, a_max=None)
            pooled = (sum_embeddings / sum_mask).astype(np.float32)

            if normalize_embeddings:
                norms = np.linalg.norm(pooled, axis=1, keepdims=True)
                pooled = pooled / np.clip(norms, a_min=1e-12, a_max=None)

            all_embeddings.append(pooled)

        result = np.vstack(all_embeddings) if len(all_embeddings) > 1 else all_embeddings[0]
        return result[0] if single else result
