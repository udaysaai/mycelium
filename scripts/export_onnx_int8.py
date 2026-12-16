"""
Export `all-MiniLM-L6-v2` to ONNX and apply dynamic INT8 quantization.

Outputs:
    models/minilm_int8.onnx  (quantized INT8 inference graph)
    models/tokenizer.json    (Rust tokenizers JSON for zero-torch runtime)
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
import torch
from onnxruntime.quantization import QuantType, quantize_dynamic
from transformers import AutoModel, AutoTokenizer


def export_and_quantize(
    model_name: str = "sentence-transformers/all-MiniLM-L6-v2",
    output_dir: str | Path = "models",
    keep_fp32: bool = False,
) -> Path:
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    fp32_path = out_dir / "minilm_fp32.onnx"
    int8_path = out_dir / "minilm_int8.onnx"
    tokenizer_path = out_dir / "tokenizer.json"

    print(f"[EXPORT] Loading {model_name}...")
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModel.from_pretrained(model_name)
    model.eval()

    # Save Rust fast tokenizer JSON
    if hasattr(tokenizer, "backend_tokenizer"):
        tokenizer.backend_tokenizer.save(str(tokenizer_path))
    else:
        tokenizer.save_pretrained(str(out_dir))
    print(f"[EXPORT] Saved tokenizer -> {tokenizer_path}")

    sample = tokenizer(
        ["Mycelium semantic edge routing benchmark query"],
        padding=True,
        truncation=True,
        max_length=128,
        return_tensors="pt",
    )

    input_names = ["input_ids", "attention_mask"]
    inputs = (sample["input_ids"], sample["attention_mask"])
    dynamic_axes = {
        "input_ids": {0: "batch_size", 1: "seq_len"},
        "attention_mask": {0: "batch_size", 1: "seq_len"},
        "last_hidden_state": {0: "batch_size", 1: "seq_len"},
    }
    if "token_type_ids" in sample:
        input_names.append("token_type_ids")
        inputs = (sample["input_ids"], sample["attention_mask"], sample["token_type_ids"])
        dynamic_axes["token_type_ids"] = {0: "batch_size", 1: "seq_len"}

    print(f"[EXPORT] Exporting FP32 ONNX -> {fp32_path}...")
    with torch.no_grad():
        export_kwargs = dict(
            f=str(fp32_path),
            input_names=input_names,
            output_names=["last_hidden_state"],
            dynamic_axes=dynamic_axes,
            opset_version=17,
            do_constant_folding=True,
        )
        # Prefer legacy TorchScript exporter for broad onnxruntime dynamic quantization compatibility
        try:
            torch.onnx.export(model, inputs, dynamo=False, **export_kwargs)
        except TypeError:
            torch.onnx.export(model, inputs, **export_kwargs)

    print(f"[QUANTIZE] Applying dynamic INT8 quantization -> {int8_path}...")
    quantize_dynamic(
        model_input=str(fp32_path),
        model_output=str(int8_path),
        weight_type=QuantType.QUInt8,
        op_types_to_quantize=["MatMul", "Gemm"],
    )

    fp32_mb = fp32_path.stat().st_size / (1024 * 1024)
    int8_mb = int8_path.stat().st_size / (1024 * 1024)
    print(f"[DONE] FP32={fp32_mb:.2f} MB -> INT8={int8_mb:.2f} MB ({int8_path})")

    if not keep_fp32:
        for leftover in (fp32_path, Path(f"{fp32_path}.data")):
            if leftover.exists():
                leftover.unlink()

    # Quick parity check
    from mycelium.discovery.onnx_embedder import ONNXEmbedder

    onnx_emb = ONNXEmbedder(model_path=int8_path, tokenizer_path=tokenizer_path)
    test_texts = [
        "What is the weather forecast for Mumbai?",
        "Convert dollars to euros",
    ]
    v_onnx = onnx_emb.encode(test_texts)
    with torch.no_grad():
        enc = tokenizer(test_texts, padding=True, truncation=True, return_tensors="pt")
        out = model(**enc).last_hidden_state
        mask = enc["attention_mask"].unsqueeze(-1).float()
        pooled = (out * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
        v_torch = torch.nn.functional.normalize(pooled, p=2, dim=1).numpy()

    for txt, vo, vt in zip(test_texts, v_onnx, v_torch):
        print(f"[PARITY] cos={float(np.dot(vo, vt)):.4f} | {txt!r}")

    return int8_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export and INT8-quantize MiniLM for Mycelium")
    parser.add_argument("--model", default="sentence-transformers/all-MiniLM-L6-v2")
    parser.add_argument("--output-dir", default="models")
    parser.add_argument("--keep-fp32", action="store_true")
    args = parser.parse_args()
    export_and_quantize(args.model, args.output_dir, args.keep_fp32)
