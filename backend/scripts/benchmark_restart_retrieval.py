"""Offline synthetic comparison against the previous retrieval arithmetic.

Does not use the database, network, model or private corpus. Both sides verify
every independently signed chunk. Timings describe this process, not live SLA.
"""

# ruff: noqa: E402 -- standalone invocation installs the repository import paths first.

import argparse
import json
import statistics
import sys
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace as Record

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend/restart_tests")]

import retrieval_reference
from pydantic import SecretStr
from test_retrieval_performance import corpus, signed_vector

from app.restart import embeddings, gpu_retrieval, knowledge


def timed(function, repetitions):
    elapsed, result = [], None
    for _ in range(repetitions):
        started = perf_counter()
        result = function()
        elapsed.append(perf_counter() - started)
    return result, statistics.median(elapsed)


def compare(chunks, unique, repetitions):
    data = corpus(chunks, unique)
    query = "青松 LIN_XIAO 任务缓存"
    old_rank, before_rank = timed(
        lambda: retrieval_reference.ranked(data, query, "natural"), repetitions
    )
    new_rank, after_rank = timed(lambda: knowledge.ranked(data, query, "natural"), repetitions)
    assert old_rank == new_rank

    settings = Record(command_hmac_secret=SecretStr("synthetic-benchmark-key"))
    vectors = [tuple([1.0] + [0.0] * 1023), tuple([0.0, 1.0] + [0.0] * 1022)]
    signed = []
    for d, v, g, rows in data:
        g.version_id, g.manifest_ref = "synthetic-v1", "synthetic-manifest"
        for row in rows:
            stored = signed_vector(settings, row, g, vectors[row.ordinal % 2])
            signed.append(((0, d, v, g, row), stored))

    def load(reuse):
        decoded = {} if reuse else None
        return [
            (match, embeddings.verified(settings, stored, match[4], match[3], decoded=decoded))
            for match, stored in signed
        ]

    previous, before_decode = timed(lambda: load(False), repetitions)
    current, after_decode = timed(lambda: load(True), repetitions)
    assert previous == current
    expected, before_dense = timed(
        lambda: retrieval_reference.dense_candidates(previous, vectors[0]), repetitions
    )
    actual, after_dense = timed(
        lambda: gpu_retrieval.dense_candidates(current, vectors[0]), repetitions
    )
    assert expected == actual
    rows = {}
    for name, before, after in (
        ("bm25", before_rank, after_rank),
        ("signed_vector_verification", before_decode, after_decode),
        ("dense_top40", before_dense, after_dense),
    ):
        rows[name] = {
            "before_seconds": round(before, 4),
            "after_seconds": round(after, 4),
            "speedup": round(before / max(after, 1e-9), 2),
        }
    return {
        "kind": "synthetic_arithmetic_not_live_capacity",
        "chunks": chunks,
        "distinct_texts": len({m[4].body for m, _ in signed}),
        "distinct_vectors": 2,
        "median_runs": repetitions,
        "exact_scores_order_and_bindings_equal": True,
        "measurements": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=int, default=23326)
    parser.add_argument("--unique", type=int, default=512)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.chunks <= 100000 or not 1 <= args.unique <= args.chunks or args.runs < 1:
        parser.error("Use a bounded positive corpus and repetitions.")
    value = compare(args.chunks, args.unique, args.runs)
    rendered = json.dumps(value, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
