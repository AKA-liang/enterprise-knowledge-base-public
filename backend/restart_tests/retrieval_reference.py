"""Pre-optimization ranking oracle, retained for exact compatibility comparisons."""

import math
from collections import Counter

from app.restart.knowledge import tokens


def ranked(data, query, mode, *, reliable=False):
    query_terms = set(tokens(query))
    corpus = [
        Counter(tokens(row.body))
        for _, _, _, rows in data
        for row in rows
        if not reliable or row.quality == "reliable"
    ]
    frequencies = Counter(term for counts in corpus for term in counts)
    average_length = sum(sum(c.values()) for c in corpus) / max(1, len(corpus)) or 1
    candidates = []
    for doc, version, generation, rows in data:
        if mode == "filename":
            if (
                query.casefold() in (version.original_filename or "").casefold()
                or query.casefold() in (doc.title or "").casefold()
            ):
                candidates.append((1.0, doc, version, generation, None))
            continue
        for row in rows:
            if reliable and row.quality != "reliable":
                continue
            if mode == "keyword":
                score = float(row.body.casefold().count(query.casefold()))
            else:
                counts = Counter(tokens(row.body))
                length = sum(counts.values())
                score = sum(
                    math.log(1 + (len(corpus) - frequencies[t] + 0.5) / (frequencies[t] + 0.5))
                    * counts[t]
                    * 2.2
                    / (counts[t] + 1.2 * (0.25 + 0.75 * length / average_length))
                    for t in query_terms
                    if counts[t]
                )
            if score > 0:
                candidates.append((score, doc, version, generation, row))
    return sorted(candidates, key=lambda x: (-x[0], x[1].id, x[4].ordinal if x[4] else -1))


def dense_candidates(vectors, query_vector, limit=40):
    return sorted(
        (
            (sum(a * b for a, b in zip(query_vector, vector, strict=True)), *match[1:])
            for match, vector in vectors
        ),
        key=lambda match: (-match[0], match[4].id),
    )[:limit]
