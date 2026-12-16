"""
Mycelium v0.4.0 Out-of-Domain Abstention & Threshold Calibration Benchmark.

Evaluates in-domain routing accuracy vs. out-of-domain abstention rate across
candidate `min_score` cosine-similarity thresholds using local CPU embeddings
(`all-MiniLM-L6-v2` + ChromaDB).

Outputs JSON results to `benchmarks/results/abstention_v04.json`.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mycelium.discovery.semantic import SemanticSearchEngine  # noqa: E402


DOMAIN_AGENTS = [
    {
        "agent_id": "bench-weather",
        "name": "WeatherForecastAgent",
        "description": "Provides real-time meteorological forecasts, temperature, humidity, wind, and rain alerts.",
        "capabilities": [{"name": "get_weather", "description": "Get forecast and temperature for a city"}],
        "tags": ["weather", "climate", "forecast"],
        "status": "online",
        "trust_score": 0.95,
    },
    {
        "agent_id": "bench-forex",
        "name": "ForexConverterAgent",
        "description": "Converts currencies such as USD, EUR, GBP, JPY, and INR using live foreign exchange rates.",
        "capabilities": [{"name": "convert_currency", "description": "Convert dollars to euros or other currencies"}],
        "tags": ["forex", "currency", "exchange"],
        "status": "online",
        "trust_score": 0.95,
    },
    {
        "agent_id": "bench-crypto",
        "name": "CryptoPriceAgent",
        "description": "Tracks Bitcoin, Ethereum, Solana, and cryptocurrency spot prices and 24h market volume.",
        "capabilities": [{"name": "get_crypto_price", "description": "Fetch live cryptocurrency spot prices"}],
        "tags": ["crypto", "bitcoin", "blockchain"],
        "status": "online",
        "trust_score": 0.92,
    },
    {
        "agent_id": "bench-translate",
        "name": "PolyglotTranslatorAgent",
        "description": "Translates text and documents across English, Spanish, French, German, Hindi, and Japanese.",
        "capabilities": [{"name": "translate_text", "description": "Translate prose between languages"}],
        "tags": ["translation", "language", "nlp"],
        "status": "online",
        "trust_score": 0.94,
    },
    {
        "agent_id": "bench-sql",
        "name": "SQLAnalyticsAgent",
        "description": "Generates read-only PostgreSQL and SQLite queries for business intelligence tables.",
        "capabilities": [{"name": "run_sql", "description": "Execute read-only SQL analytics queries"}],
        "tags": ["sql", "database", "analytics"],
        "status": "online",
        "trust_score": 0.90,
    },
    {
        "agent_id": "bench-calendar",
        "name": "CalendarSchedulerAgent",
        "description": "Checks availability, schedules team meetings, and sends calendar invites.",
        "capabilities": [{"name": "schedule_meeting", "description": "Create or reschedule calendar events"}],
        "tags": ["calendar", "scheduling", "meetings"],
        "status": "online",
        "trust_score": 0.91,
    },
    {
        "agent_id": "bench-pdf",
        "name": "PDFExtractorAgent",
        "description": "Extracts structured tables, invoices, and text from multi-page PDF documents.",
        "capabilities": [{"name": "extract_pdf", "description": "Parse PDF tables and text"}],
        "tags": ["pdf", "document", "ocr"],
        "status": "online",
        "trust_score": 0.89,
    },
    {
        "agent_id": "bench-git",
        "name": "CodeReviewAgent",
        "description": "Reviews pull requests, diffs, and Python or TypeScript source code for defects.",
        "capabilities": [{"name": "review_diff", "description": "Analyze git diff for code defects"}],
        "tags": ["code", "git", "review"],
        "status": "online",
        "trust_score": 0.93,
    },
]

IN_DOMAIN_QUERIES = [
    ("Should I carry an umbrella in Mumbai tomorrow?", "bench-weather"),
    ("What is the temperature outside in Tokyo?", "bench-weather"),
    ("Convert 250 dollars to euros", "bench-forex"),
    ("Exchange rate between British pounds and Indian rupees", "bench-forex"),
    ("How much is Ethereum trading for right now?", "bench-crypto"),
    ("Check current Bitcoin market price", "bench-crypto"),
    ("Turn this paragraph from French into Japanese", "bench-translate"),
    ("Write a PostgreSQL query to count active users", "bench-sql"),
    ("Book a 30-minute team sync on Tuesday morning", "bench-calendar"),
    ("Pull the line-item table out of this scanned invoice PDF", "bench-pdf"),
    ("Inspect this Python pull request diff for bugs", "bench-git"),
    ("Check humidity and wind conditions for London", "bench-weather"),
]

OUT_OF_DOMAIN_QUERIES = [
    "Bake a chocolate sourdough cake at 180 degrees",
    "Book a dentist appointment for root canal surgery",
    "Tune an acoustic guitar to drop D",
    "How to train a golden retriever puppy to sit",
    "Best fertilizer for growing tomatoes indoors",
    "Replace the brake pads on a 2018 Honda Civic",
    "Rules for playing competitive badminton doubles",
    "Recommend a skincare routine for dry winter skin",
    "Fix a squeaky wooden door hinge with oil",
    "How to fold an origami paper crane",
    "History of medieval European castle architecture",
    "Brewing espresso with a manual lever machine",
]

THRESHOLDS = [0.15, 0.25, 0.30, 0.35, 0.40, 0.45]


def run_evaluation() -> dict:
    engine = SemanticSearchEngine(collection_name="abstention_eval_v04")
    for agent in DOMAIN_AGENTS:
        engine.index_agent(agent)

    # Collect raw top-1 similarity scores once per query
    in_domain_records = []
    latencies_ms = []

    for query, expected_id in IN_DOMAIN_QUERIES:
        t0 = time.perf_counter()
        matches = engine.search(query, limit=1, min_score=0.0)
        latencies_ms.append((time.perf_counter() - t0) * 1000)
        top = matches[0] if matches else None
        in_domain_records.append({
            "query": query,
            "expected_id": expected_id,
            "matched_id": top["agent_id"] if top else None,
            "score": top["similarity_score"] if top else 0.0,
        })

    ood_records = []
    for query in OUT_OF_DOMAIN_QUERIES:
        t0 = time.perf_counter()
        matches = engine.search(query, limit=1, min_score=0.0)
        latencies_ms.append((time.perf_counter() - t0) * 1000)
        top = matches[0] if matches else None
        ood_records.append({
            "query": query,
            "nearest_id": top["agent_id"] if top else None,
            "score": top["similarity_score"] if top else 0.0,
        })

    threshold_metrics = []
    for t in THRESHOLDS:
        in_correct = sum(
            1 for r in in_domain_records
            if r["score"] >= t and r["matched_id"] == r["expected_id"]
        )
        in_accepted = sum(1 for r in in_domain_records if r["score"] >= t)
        ood_abstained = sum(1 for r in ood_records if r["score"] < t)
        ood_false_match = len(ood_records) - ood_abstained

        in_accuracy = round(in_correct / len(in_domain_records), 4)
        ood_abstention_rate = round(ood_abstained / len(ood_records), 4)
        balanced_accuracy = round((in_accuracy + ood_abstention_rate) / 2.0, 4)

        threshold_metrics.append({
            "min_score": t,
            "in_domain_total": len(in_domain_records),
            "in_domain_accepted": in_accepted,
            "in_domain_top1_correct": in_correct,
            "in_domain_accuracy": in_accuracy,
            "ood_total": len(ood_records),
            "ood_abstained": ood_abstained,
            "ood_false_matches": ood_false_match,
            "ood_abstention_rate": ood_abstention_rate,
            "balanced_accuracy": balanced_accuracy,
        })

    best = max(threshold_metrics, key=lambda m: (m["balanced_accuracy"], m["ood_abstention_rate"]))
    avg_latency_ms = round(sum(latencies_ms) / len(latencies_ms), 2)

    report = {
        "version": "0.4.0",
        "model": "all-MiniLM-L6-v2",
        "corpus_size": len(DOMAIN_AGENTS),
        "in_domain_queries": len(IN_DOMAIN_QUERIES),
        "ood_queries": len(OUT_OF_DOMAIN_QUERIES),
        "avg_query_latency_ms": avg_latency_ms,
        "recommended_threshold": best["min_score"],
        "threshold_sweep": threshold_metrics,
        "in_domain_scores": in_domain_records,
        "ood_scores": ood_records,
    }

    out_path = ROOT / "benchmarks" / "results" / "abstention_v04.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    result = run_evaluation()
    print("\n=== Mycelium v0.4.0 Abstention Calibration ===")
    print(f"Recommended threshold: {result['recommended_threshold']}")
    print(f"Avg query latency:     {result['avg_query_latency_ms']} ms")
    for row in result["threshold_sweep"]:
        print(
            f"min_score={row['min_score']:.2f} | "
            f"in_domain_acc={row['in_domain_accuracy']*100:.1f}% | "
            f"ood_abstain={row['ood_abstention_rate']*100:.1f}% | "
            f"balanced={row['balanced_accuracy']*100:.1f}%"
        )
