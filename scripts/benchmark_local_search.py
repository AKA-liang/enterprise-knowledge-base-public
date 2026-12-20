"""Compare the same read-only local library queries before and after a change."""

import argparse
import hashlib
import json
from pathlib import Path
from time import perf_counter

from verify_local_docker import Trial

QUERIES = [
    ("gpu_fact", "苍鹭项目由谁负责？", "natural"),
    ("task_policy", "智能体任务最长保留多久？", "natural"),
    ("keyword", "30 分钟", "keyword"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    trial = Trial()
    results = []
    for name, query, mode in QUERIES:
        for attempt in range(3):
            started = perf_counter()
            page = trial.request(
                "POST",
                "/api/v1/knowledge/search",
                body={
                    "query": query,
                    "match_mode": mode,
                    "selection": {"mode": "authorized", "document_ids": []},
                },
            ).json()
            items = [
                {
                    k: hit.get(k)
                    for k in ("document_id", "version_id", "chunk_id", "text", "anchor")
                }
                for hit in page["items"]
            ]
            row = {
                "case": name,
                "attempt": attempt + 1,
                "seconds": round(perf_counter() - started, 3),
                "status": page["retrieval_status"],
                "count": len(items),
                "result_sha256": hashlib.sha256(
                    json.dumps(
                        items,
                        sort_keys=True,
                        ensure_ascii=True,
                    ).encode()
                ).hexdigest(),
            }
            results.append(row)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps({"results": results}, indent=2), encoding="utf-8"
            )
            print(json.dumps(row), flush=True)
    if args.compare:
        before = json.loads(args.compare.read_bytes())["results"]
        assert len(before) == len(results)
        assert all(
            a["status"] == b["status"] and a["result_sha256"] == b["result_sha256"]
            for a, b in zip(before, results, strict=True)
        ), "Search results changed"
        print(
            "Identical ordered results, versions, text and source positions.",
            flush=True,
        )


if __name__ == "__main__":
    main()
