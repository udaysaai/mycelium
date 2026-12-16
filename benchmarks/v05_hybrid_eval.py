"""
Mycelium v0.5.0 Honest 100k Comparative Benchmark.

Evaluates four discovery configurations on the 100,000-agent synthetic corpus
(441 family-level queries from `queries_v2.json` + a 20-query exact-identifier
stress slice) inside isolated worker subprocesses for accurate Peak RSS memory:

  (a) torch_dense   : Baseline Torch MiniLM (`all-MiniLM-L6-v2`) + ChromaDB HNSW
  (b) onnx_dense    : ONNX INT8 MiniLM (`models/minilm_int8.onnx`) + ChromaDB HNSW
  (c) hybrid_rrf    : Hybrid Sparse BM25 + ONNX INT8 Dense with RRF (k=60)
  (d) hybrid_rerank : Hybrid RRF + Stage-2 TinyBERT Cross-Encoder Rerank (top-5)

Outputs raw measured metrics to `benchmarks/results/v05_hybrid_eval.json`.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mycelium.discovery.hybrid import HybridRetriever, SparseInvertedIndex  # noqa: E402
from mycelium.discovery.onnx_embedder import ONNXEmbedder  # noqa: E402
from mycelium.discovery.reranker import CrossEncoderReranker  # noqa: E402


FAMILY_KEYWORDS = {
    "weather": ["weather", "forecast", "temperature", "meteorolog", "climate"],
    "finance": [
        "finance", "forex", "currency", "exchange rate", "crypto",
        "bitcoin", "ethereum", "stock", "market", "invoice", "budget",
        "expense", "payroll", "accounting", "bookkeep",
    ],
    "translation": ["translat", "language pair", "multilingual", "localiz"],
    "knowledge": [
        "wiki", "encyclopedia", "knowledge", "factual", "research",
        "information retrieval", "question answering",
    ],
    "support": ["support", "ticket", "helpdesk", "customer service", "sentiment", "complaint"],
    "hiring": ["hiring", "recruit", "candidate", "resume", "interview", "talent", "screening"],
    "legal": ["legal", "contract", "law", "regulat", "clause"],
    "medical": ["medical", "health", "clinic", "patient", "prescription", "diagnos", "symptom", "eligibility"],
}

QUERY_FAMILY_MAP = {
    "weather": "weather", "finance": "finance", "translation": "translation",
    "knowledge": "knowledge", "support": "support", "hiring": "hiring",
    "legal": "legal", "medical": "medical", "wiki": "knowledge",
    "forex": "finance", "crypto": "finance", "stock": "finance", "market_summary": "finance",
    "ticket": "support", "reply": "support", "issue": "support", "sentiment": "support",
    "resume": "hiring", "interview": "hiring", "candidate": "hiring", "skills": "hiring",
    "risk": "medical", "prescription": "medical", "eligibility": "medical", "summary": "medical",
}


def build_agent_text(agent: dict) -> str:
    parts = []
    if agent.get("name"):
        parts.append(f"Agent name: {agent['name']}")
    if agent.get("description"):
        parts.append(f"Description: {agent['description']}")
    caps = agent.get("capabilities", [])
    if caps:
        cap_texts = [f"{c.get('name', '')}: {c.get('description', '')}" for c in caps]
        parts.append(f"Capabilities: {', '.join(cap_texts)}")
    tags = agent.get("tags", [])
    if tags:
        parts.append(f"Tags: {', '.join(tags)}")
    langs = agent.get("languages", [])
    if langs:
        parts.append(f"Languages: {', '.join(langs)}")
    return " | ".join(parts)


def derive_agent_family(agent: dict) -> str:
    tags = " ".join(agent.get("tags", [])).lower()
    caps = " ".join(
        f"{c.get('name', '')} {c.get('description', '')}"
        for c in agent.get("capabilities", [])
    ).lower()
    name = agent.get("name", "").lower()
    desc = agent.get("description", "").lower()
    for source in (tags, caps, name, desc):
        for family, keywords in FAMILY_KEYWORDS.items():
            if any(kw in source for kw in keywords):
                return family
    return "unknown"


def query_family(q: dict) -> str | None:
    cat = q.get("category")
    if cat and cat in QUERY_FAMILY_MAP:
        return QUERY_FAMILY_MAP[cat]
    return None


def p95(vals: list[float]) -> float:
    return sorted(vals)[int(0.95 * len(vals)) - 1]

DATA_DIR = ROOT / "benchmarks" / "data"
AGENTS_FILE = DATA_DIR / "synthetic" / "agent_cards_100k.json"
QUERIES_FILE = DATA_DIR / "queries_v2.json"
CACHE_DIR = ROOT / "benchmarks" / ".cache_v05"
RESULTS_FILE = ROOT / "benchmarks" / "results" / "v05_hybrid_eval.json"

EXACT_ID_STRESS_CASES = [
    ("error_code_403_wikimedia", "WikimediaAuthGate", "Resolves error_code_403_wikimedia User-Agent policy enforcement.", ["error_code_403_wikimedia", "http", "wikimedia"]),
    ("fx_usd_inr_v2", "IndiaForexFeedV2", "Publishes settlement feed fx_usd_inr_v2 for RBI reference conversion.", ["fx_usd_inr_v2", "forex", "inr"]),
    ("mcp_sqlite_wal_v4", "SQLiteWALAuditor", "Inspects mcp_sqlite_wal_v4 hash-chained journal frames.", ["mcp_sqlite_wal_v4", "sqlite", "audit"]),
    ("oauth2_pkce_rfc7636", "OAuthPKCEHelper", "Validates oauth2_pkce_rfc7636 code verifier challenges.", ["oauth2_pkce_rfc7636", "auth", "oauth"]),
    ("icd10_j45_asthma_v1", "ClinicalCoderJ45", "Maps icd10_j45_asthma_v1 encounter billing codes.", ["icd10_j45_asthma_v1", "medical", "icd10"]),
    ("gst_hsn_8471_slab", "TaxClassifier8471", "Resolves gst_hsn_8471_slab tariff schedule rates.", ["gst_hsn_8471_slab", "tax", "finance"]),
    ("k8s_oomkill_137_diag", "PodCrashAnalyzer", "Diagnoses k8s_oomkill_137_diag container cgroup memory limits.", ["k8s_oomkill_137_diag", "kubernetes", "ops"]),
    ("iso20022_pacs008_v9", "SWIFTSettlementParser", "Parses iso20022_pacs008_v9 interbank credit transfer XML.", ["iso20022_pacs008_v9", "finance", "swift"]),
    ("win32_job_512mb_cap", "EnclaveQuotaGuard", "Enforces win32_job_512mb_cap process memory boundary.", ["win32_job_512mb_cap", "windows", "sandbox"]),
    ("hmac_sha256_nonce_t1", "CapabilityTokenSigner", "Mints hmac_sha256_nonce_t1 one-shot capability authorizations.", ["hmac_sha256_nonce_t1", "auth", "hmac"]),
    ("cve_2026_1104_patch", "AdvisoryScanner1104", "Checks cve_2026_1104_patch dependency remediation status.", ["cve_2026_1104_patch", "security", "patch"]),
    ("sebi_kyc_ckyc_v3", "RegulatoryKycVerifierV3", "Validates sebi_kyc_ckyc_v3 investor identity records.", ["sebi_kyc_ckyc_v3", "finance", "kyc"]),
    ("prometheus_p95_hist_v2", "LatencyAggregatorV2", "Queries prometheus_p95_hist_v2 bucket quantiles.", ["prometheus_p95_hist_v2", "metrics", "observability"]),
    ("onnx_int8_matmul_cpu", "QuantizedInferenceDiag", "Profiles onnx_int8_matmul_cpu operator fusion latency.", ["onnx_int8_matmul_cpu", "onnx", "cpu"]),
    ("chromadb_hnsw_ef64", "VectorIndexTuner", "Tunes chromadb_hnsw_ef64 cosine recall parameters.", ["chromadb_hnsw_ef64", "vector", "hnsw"]),
    ("a2a_agentcard_v04", "ProtocolBridgeA2A", "Ingests a2a_agentcard_v04 external agent descriptors.", ["a2a_agentcard_v04", "a2a", "protocol"]),
    ("neft_utr_recon_v5", "BankVoucherMatcher", "Reconciles neft_utr_recon_v5 public ledger vouchers.", ["neft_utr_recon_v5", "banking", "ledger"]),
    ("devanagari_marathi_ocr", "RegionalLedgerOCR", "Extracts devanagari_marathi_ocr scanned cashbook rows.", ["devanagari_marathi_ocr", "ocr", "marathi"]),
    ("grpc_deadline_exceeded_4", "RPCTraceInspector", "Debugs grpc_deadline_exceeded_4 upstream timeout chains.", ["grpc_deadline_exceeded_4", "grpc", "trace"]),
    ("pg_lock_wait_timeout_55p03", "PostgresLockInspector", "Identifies pg_lock_wait_timeout_55p03 relation contention.", ["pg_lock_wait_timeout_55p03", "postgres", "sql"]),
]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_peak_rss_mb() -> float:
    """Return OS-reported peak working set / RSS memory in MB for the current process."""
    if os.name == "nt":
        import ctypes.wintypes as wt

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wt.HANDLE

        k32_get_mem = getattr(kernel32, "K32GetProcessMemoryInfo", None)
        if k32_get_mem is None:
            k32_get_mem = ctypes.windll.psapi.GetProcessMemoryInfo
        k32_get_mem.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD]
        k32_get_mem.restype = wt.BOOL

        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        handle = kernel32.GetCurrentProcess()
        if k32_get_mem(handle, ctypes.byref(pmc), pmc.cb):
            return round(pmc.PeakWorkingSetSize / (1024 * 1024), 2)
        return 0.0
    import resource  # POSIX fallback
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)


def load_corpus_and_queries():
    with open(AGENTS_FILE, encoding="utf-8") as f:
        agents = json.load(f)
    with open(QUERIES_FILE, encoding="utf-8") as f:
        qdata = json.load(f)

    stress_agents = []
    stress_queries = []
    for idx, (ident, name, desc, tags) in enumerate(EXACT_ID_STRESS_CASES):
        aid = f"stress-{idx:03d}-{ident}"
        stress_agents.append({
            "agent_id": aid,
            "name": name,
            "description": desc,
            "capabilities": [{"name": ident, "description": desc}],
            "tags": tags,
            "languages": ["english"],
            "trust_score": 0.95,
            "status": "online",
            "total_requests_served": 0,
        })
        stress_queries.append({"query": ident, "expected_agent_id": aid})

    all_agents = agents + stress_agents
    eval_queries, families = [], []
    for q in qdata:
        fam = query_family(q)
        if fam is not None:
            eval_queries.append(q)
            families.append(fam)

    return all_agents, eval_queries, families, stress_queries


def prepare_indexes() -> dict:
    import chromadb

    agents, _, _, _ = load_corpus_and_queries()
    ids = [a["agent_id"] for a in agents]
    rich_texts = [build_agent_text(a) for a in agents]
    total = len(agents)

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    build_stats = {}

    # 1. Torch Persistent Index
    torch_dir = CACHE_DIR / "chroma_torch"
    client_t = chromadb.PersistentClient(path=str(torch_dir))
    col_t = client_t.get_or_create_collection(name="bench_v05_torch", metadata={"hnsw:space": "cosine"})
    if col_t.count() != total:
        from sentence_transformers import SentenceTransformer

        if col_t.count() > 0:
            client_t.delete_collection("bench_v05_torch")
            col_t = client_t.create_collection(name="bench_v05_torch", metadata={"hnsw:space": "cosine"})

        print(f"[PREPARE] Building Torch 100k index ({total} agents)...")
        t0 = time.perf_counter()
        torch_model = SentenceTransformer("all-MiniLM-L6-v2")
        batch_size = 500
        for i in range(0, total, batch_size):
            b_ids = ids[i : i + batch_size]
            b_texts = rich_texts[i : i + batch_size]
            embs = torch_model.encode(b_texts, show_progress_bar=False, normalize_embeddings=True).tolist()
            col_t.upsert(ids=b_ids, embeddings=embs, documents=b_texts)
        build_stats["torch_index_build_s"] = round(time.perf_counter() - t0, 2)
        print(f"[PREPARE] Torch index ready in {build_stats['torch_index_build_s']}s")
    else:
        build_stats["torch_index_build_s"] = 0.0

    # 2. ONNX INT8 Persistent Index
    onnx_dir = CACHE_DIR / "chroma_onnx"
    client_o = chromadb.PersistentClient(path=str(onnx_dir))
    col_o = client_o.get_or_create_collection(name="bench_v05_onnx", metadata={"hnsw:space": "cosine"})
    if col_o.count() != total:
        if col_o.count() > 0:
            client_o.delete_collection("bench_v05_onnx")
            col_o = client_o.create_collection(name="bench_v05_onnx", metadata={"hnsw:space": "cosine"})

        print(f"[PREPARE] Building ONNX INT8 100k index ({total} agents)...")
        t0 = time.perf_counter()
        onnx_model = ONNXEmbedder(model_path=ROOT / "models" / "minilm_int8.onnx", intra_op_num_threads=4)
        batch_size = 500
        for i in range(0, total, batch_size):
            b_ids = ids[i : i + batch_size]
            b_texts = rich_texts[i : i + batch_size]
            embs = onnx_model.encode(b_texts, batch_size=256).tolist()
            col_o.upsert(ids=b_ids, embeddings=embs, documents=b_texts)
        build_stats["onnx_index_build_s"] = round(time.perf_counter() - t0, 2)
        print(f"[PREPARE] ONNX index ready in {build_stats['onnx_index_build_s']}s")
    else:
        build_stats["onnx_index_build_s"] = 0.0

    return build_stats


class _BenchDenseAdapter:
    """Thin adapter around a pre-built ChromaDB PersistentClient collection."""

    def __init__(self, collection, encoder, sparse_index: SparseInvertedIndex):
        self.collection = collection
        self.encoder = encoder
        self.sparse_index = sparse_index

    def search(
        self,
        query: str,
        limit: int = 10,
        min_trust: float = 0.0,
        status_filter=None,
        min_score: float = 0.0,
    ) -> list[dict]:
        vec = self.encoder.encode(query)
        vec_list = vec.tolist() if hasattr(vec, "tolist") else list(vec)
        res = self.collection.query(
            query_embeddings=[vec_list],
            n_results=limit,
            include=["distances", "documents"],
        )
        out = []
        for aid, dist, doc in zip(res["ids"][0], res["distances"][0], res["documents"][0]):
            sim = round(1.0 - float(dist), 4)
            out.append({
                "agent_id": aid,
                "name": aid,
                "similarity_score": sim,
                "description": doc,
                "trust_score": 0.9,
            })
        return out


def run_worker(mode: str) -> dict:
    import chromadb

    agents, eval_queries, families, stress_queries = load_corpus_and_queries()
    agent_family = {a["agent_id"]: derive_agent_family(a) for a in agents}
    agent_texts = {a["agent_id"]: build_agent_text(a) for a in agents}

    if mode == "torch_dense":
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("all-MiniLM-L6-v2")
        client = chromadb.PersistentClient(path=str(CACHE_DIR / "chroma_torch"))
        collection = client.get_collection("bench_v05_torch")

        def rank_fn(q: str) -> list[str]:
            vec = model.encode([q], show_progress_bar=False, normalize_embeddings=True)[0].tolist()
            res = collection.query(query_embeddings=[vec], n_results=5)
            return res["ids"][0]

    elif mode == "onnx_dense":
        model = ONNXEmbedder(model_path=ROOT / "models" / "minilm_int8.onnx", intra_op_num_threads=1)
        client = chromadb.PersistentClient(path=str(CACHE_DIR / "chroma_onnx"))
        collection = client.get_collection("bench_v05_onnx")

        def rank_fn(q: str) -> list[str]:
            vec = model.encode(q).tolist()
            res = collection.query(query_embeddings=[vec], n_results=5)
            return res["ids"][0]

    elif mode in {"hybrid_rrf", "hybrid_rerank"}:
        model = ONNXEmbedder(model_path=ROOT / "models" / "minilm_int8.onnx", intra_op_num_threads=1)
        client = chromadb.PersistentClient(path=str(CACHE_DIR / "chroma_onnx"))
        collection = client.get_collection("bench_v05_onnx")

        sparse = SparseInvertedIndex()
        for a in agents:
            sparse.index(
                a["agent_id"],
                agent_texts[a["agent_id"]],
                metadata={"name": a.get("name", ""), "trust_score": float(a.get("trust_score", 0.9))},
            )

        dense_adapter = _BenchDenseAdapter(collection, model, sparse)
        retriever = HybridRetriever(dense_engine=dense_adapter, sparse_index=sparse, candidate_k=20)
        reranker = CrossEncoderReranker(enabled=(mode == "hybrid_rerank"), rerank_k=5)
        if mode == "hybrid_rerank":
            reranker.load()

        def rank_fn(q: str) -> list[str]:
            cands = retriever.search(q, limit=5, min_score=0.0)
            if mode == "hybrid_rerank" and cands:
                for c in cands:
                    c["description"] = agent_texts.get(c["agent_id"], "")
                cands = reranker.rerank(q, cands, top_k=5)
            return [c["agent_id"] for c in cands]
    else:
        raise ValueError(f"Unknown mode: {mode}")

    # Warmup 3 queries (not counted in 441-query evaluation)
    for wq in ("weather forecast", "currency exchange", "medical symptom"):
        rank_fn(wq)

    # 1. Family-level evaluation (441 queries)
    fam_top1 = fam_top3 = 0
    fam_rr = []
    latencies = []

    for q, fam in zip(eval_queries, families):
        t0 = time.perf_counter()
        ranked = rank_fn(q["query"])
        latencies.append((time.perf_counter() - t0) * 1000)

        pred_fams = [agent_family.get(aid, "unknown") for aid in ranked[:3]]
        fam_rank = next((i + 1 for i, f in enumerate(pred_fams) if f == fam), None)
        if fam_rank == 1:
            fam_top1 += 1
        if fam_rank is not None:
            fam_top3 += 1
            fam_rr.append(1.0 / fam_rank)
        else:
            fam_rr.append(0.0)

    # 2. Exact-identifier stress slice (20 queries)
    stress_top1 = 0
    stress_lat = []
    for sq in stress_queries:
        t0 = time.perf_counter()
        ranked = rank_fn(sq["query"])
        stress_lat.append((time.perf_counter() - t0) * 1000)
        if ranked and ranked[0] == sq["expected_agent_id"]:
            stress_top1 += 1

    # 3. Concurrent Throughput (80 queries across 8 threads)
    burst_qs = [q["query"] for q in eval_queries[:80]]
    t_burst0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(rank_fn, burst_qs))
    burst_s = time.perf_counter() - t_burst0
    throughput_rps = round(len(burst_qs) / max(burst_s, 1e-6), 2)

    n = len(eval_queries)
    ns = len(stress_queries)
    return {
        "mode": mode,
        "corpus_size": len(agents),
        "family_queries": n,
        "top1_family_pct": round(100.0 * fam_top1 / n, 1),
        "top3_family_pct": round(100.0 * fam_top3 / n, 1),
        "family_mrr": round(mean(fam_rr), 3),
        "avg_cold_latency_ms": round(mean(latencies), 2),
        "p95_latency_ms": round(p95(latencies), 2),
        "exact_id_stress_queries": ns,
        "exact_id_top1_hits": stress_top1,
        "exact_id_top1_pct": round(100.0 * stress_top1 / ns, 1),
        "exact_id_avg_latency_ms": round(mean(stress_lat), 2),
        "concurrent_rps": throughput_rps,
        "peak_rss_mb": get_peak_rss_mb(),
    }


def main():
    parser = argparse.ArgumentParser(description="Mycelium v0.5.0 100k Comparative Benchmark")
    parser.add_argument("--worker", choices=["torch_dense", "onnx_dense", "hybrid_rrf", "hybrid_rerank"])
    parser.add_argument("--keep-cache", action="store_true")
    args = parser.parse_args()

    if args.worker:
        res = run_worker(args.worker)
        print("__WORKER_JSON__" + json.dumps(res))
        return

    print("=== Mycelium v0.5.0 100k Comparative Benchmark ===")
    build_stats = prepare_indexes()

    modes = ["torch_dense", "onnx_dense", "hybrid_rrf", "hybrid_rerank"]
    results = []

    for mode in modes:
        print(f"\n[RUN] Running isolated worker: {mode}...")
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", mode],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Worker {mode} failed (exit={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
        worker_json = None
        for line in proc.stdout.splitlines():
            if line.startswith("__WORKER_JSON__"):
                worker_json = json.loads(line[len("__WORKER_JSON__"):])
        if worker_json is None:
            raise RuntimeError(f"Worker {mode} failed to emit JSON:\n{proc.stdout}\n{proc.stderr}")
        results.append(worker_json)
        print(
            f"  Top-1 Fam: {worker_json['top1_family_pct']}% | "
            f"Exact-ID Top-1: {worker_json['exact_id_top1_hits']}/{worker_json['exact_id_stress_queries']} | "
            f"Avg: {worker_json['avg_cold_latency_ms']}ms | "
            f"P95: {worker_json['p95_latency_ms']}ms | "
            f"RPS: {worker_json['concurrent_rps']} | "
            f"Peak RSS: {worker_json['peak_rss_mb']} MB"
        )

    report = {
        "version": "0.5.0",
        "corpus_base_agents": 100000,
        "exact_id_stress_agents": len(EXACT_ID_STRESS_CASES),
        "family_queries_evaluated": 441,
        "exact_id_queries_evaluated": len(EXACT_ID_STRESS_CASES),
        "index_build_stats": build_stats,
        "results": results,
    }

    RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved raw report -> {RESULTS_FILE}")

    if not args.keep_cache and CACHE_DIR.exists():
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
        print("Cleaned up temporary Chroma cache directory.")


if __name__ == "__main__":
    main()
