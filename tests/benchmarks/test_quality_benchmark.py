"""Pytest gate for the offline quality benchmark."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

try:
    from tests.benchmarks.quality_benchmark import run_benchmark
except ModuleNotFoundError:
    from quality_benchmark import run_benchmark


@pytest.mark.asyncio
async def test_quality_benchmark_gates() -> None:
    """Run the offline benchmark against fixtures and assert 98% gates."""
    cache_dir = Path(__file__).resolve().parent / ".bench_cache"
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    agg, results = await run_benchmark(cache_dir=cache_dir)

    extraction_cases = [r for r in results if r.category == "extraction"]
    search_cases = [r for r in results if r.category == "search"]
    research_cases = [r for r in results if r.category == "research"]

    extraction_token_f1 = (
        sum(r.metrics.get("token_f1", 0.0) for r in extraction_cases) / len(extraction_cases)
        if extraction_cases
        else 0.0
    )
    search_mrr = (
        sum(r.metrics.get("mrr", 0.0) for r in search_cases) / len(search_cases)
        if search_cases
        else 0.0
    )
    research_status = (
        sum(r.metrics.get("status_accuracy", 0.0) for r in research_cases) / len(research_cases)
        if research_cases
        else 0.0
    )

    assert extraction_token_f1 >= 0.98, f"extraction_token_f1 {extraction_token_f1} below gate"
    assert search_mrr >= 0.98, f"search_mrr {search_mrr} below gate"
    assert research_status >= 0.98, f"research_status {research_status} below gate"
