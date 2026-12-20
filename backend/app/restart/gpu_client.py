"""Bounded requests to explicitly configured compute services; never follow redirects."""

import hashlib
import json
import math
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

EMBED_PROFILE = "bge-m3-5617a9f-cls-norm-1024-v1"
RERANK_PROFILE = "bge-reranker-v2-m3-953dc6f-sigmoid-v1"
DIMENSIONS = 1024


class GPUUnavailable(ValueError):
    def __init__(self, code="GPU_UNAVAILABLE"):
        self.code = code
        super().__init__(code)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


def post(base_url, key, path, payload, timeout, *, max_bytes=4 * 1024 * 1024):
    parsed = urlsplit(base_url)
    secret = key.get_secret_value() if hasattr(key, "get_secret_value") else key
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not secret
    ):
        raise GPUUnavailable("GPU_NOT_CONFIGURED")
    try:
        started = monotonic()
        with (
            httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client,
            client.stream(
                "POST",
                base_url.rstrip("/") + path,
                json=payload,
                headers={"Authorization": "Bearer " + secret},
            ) as response,
        ):
            if response.status_code == 429:
                raise GPUUnavailable("GPU_BUSY")
            if response.status_code == 413:
                raise GPUUnavailable("GPU_INPUT_LIMIT")
            if response.status_code != 200:
                raise GPUUnavailable("GPU_UNAVAILABLE")
            data = bytearray()
            for part in response.iter_bytes():
                if monotonic() - started > timeout:
                    raise GPUUnavailable("GPU_TIMEOUT")
                data.extend(part)
                if len(data) > max_bytes:
                    raise GPUUnavailable("GPU_RESPONSE_INVALID")
            value = json.loads(data)
            if not isinstance(value, dict):
                raise GPUUnavailable("GPU_RESPONSE_INVALID")
            return value
    except httpx.TimeoutException:
        raise GPUUnavailable("GPU_TIMEOUT") from None
    except httpx.HTTPError:
        raise GPUUnavailable("GPU_UNAVAILABLE") from None
    except (ValueError, TypeError) as exc:
        if isinstance(exc, GPUUnavailable):
            raise
        raise GPUUnavailable("GPU_RESPONSE_INVALID") from None


def compute(settings, texts, *, query=None):
    identity = uuid4().hex
    basis = {"texts": texts, "query": query}
    payload = {"schema_version": 1, "request_id": identity, **basis}
    result = post(
        settings.retrieval_base_url,
        settings.retrieval_api_key,
        "/v1/rerank" if query is not None else "/v1/embeddings",
        payload,
        settings.retrieval_timeout_seconds,
    )
    profile = RERANK_PROFILE if query is not None else EMBED_PROFILE
    if (
        result.get("schema_version") != 1
        or result.get("request_id") != identity
        or result.get("profile") != profile
        or result.get("device") != "cuda:0"
        or result.get("input_sha256") != fingerprint(basis)
    ):
        raise GPUUnavailable("GPU_RESPONSE_INVALID")
    values = result.get("scores" if query is not None else "vectors")
    if not isinstance(values, list) or len(values) != len(texts):
        raise GPUUnavailable("GPU_RESPONSE_INVALID")

    def number(v):
        return type(v) in (float, int) and math.isfinite(v)

    if query is not None:
        if any(not number(v) or not 0 <= v <= 1 for v in values):
            raise GPUUnavailable("GPU_RESPONSE_INVALID")
    elif any(
        not isinstance(v, list)
        or len(v) != DIMENSIONS
        or any(not number(x) for x in v)
        or not 0.98 <= sum(x * x for x in v) <= 1.02
        for v in values
    ):
        raise GPUUnavailable("GPU_RESPONSE_INVALID")
    return values
