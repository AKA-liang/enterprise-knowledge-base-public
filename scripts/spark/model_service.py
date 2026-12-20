"""Stateless, authenticated CUDA embedding/reranking; no document persistence."""

import asyncio
import fcntl
import hashlib
import hmac
import json
import os
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

EMBED_PROFILE = "bge-m3-5617a9f-cls-norm-1024-v1"
RERANK_PROFILE = "bge-reranker-v2-m3-953dc6f-sigmoid-v1"
ROOT = Path(os.environ.get("RAG_GPU_ROOT", "/srv/rag-gpu"))
LOCK = Path(
    os.environ.get("RAG_GPU_LOCK", "/srv/vision/inference.lock")
)
LOCAL_LOCK = threading.Lock()
MODELS = {}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    texts: list[str] = Field(min_length=1, max_length=32)
    query: str | None = None


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


@contextmanager
def gate():
    if not LOCAL_LOCK.acquire(blocking=False):
        raise HTTPException(429, "GPU_BUSY")
    handle = None
    try:
        handle = LOCK.open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HTTPException(429, "GPU_BUSY") from None
        memory = {
            line.split(":")[0]: int(line.split()[1])
            for line in Path("/proc/meminfo").read_text().splitlines()
        }
        if memory["MemAvailable"] < 12 * 1024**2 or memory["MemFree"] < 2 * 1024**2:
            raise HTTPException(503, "GPU_MEMORY_PRESSURE")
        yield
    finally:
        if handle:
            handle.close()
        LOCAL_LOCK.release()


def load_models():
    import torch
    from transformers import (
        AutoModel,
        AutoModelForSequenceClassification,
        AutoTokenizer,
    )

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required; CPU fallback is disabled")
    torch.set_num_threads(4)
    torch.cuda.set_per_process_memory_fraction(0.10)
    with gate():
        for name, revision, loader in (
            ("bge-m3", "5617a9f61b028005a4858fdac845db406aefb181", AutoModel),
            (
                "bge-reranker-v2-m3",
                "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e",
                AutoModelForSequenceClassification,
            ),
        ):
            path = ROOT / "models" / name
            manifest = json.loads((path / "upstream.json").read_text())
            if manifest["sha"] != revision:
                raise RuntimeError("Unexpected model revision")
            from download_models import FILES, verified

            if not all(
                verified(path / f["rfilename"], f)
                for f in manifest["siblings"]
                if f["rfilename"] in FILES
            ):
                raise RuntimeError("Model integrity check failed")
            tokenizer = AutoTokenizer.from_pretrained(
                path, local_files_only=True, trust_remote_code=False
            )
            model = (
                loader.from_pretrained(
                    path,
                    local_files_only=True,
                    trust_remote_code=False,
                    weights_only=True,
                    dtype=torch.bfloat16,
                    attn_implementation="sdpa",
                )
                .eval()
                .to("cuda:0")
            )
            MODELS[name] = (tokenizer, model)


@asynccontextmanager
async def lifespan(app):
    key = os.environ.get("RAG_GPU_API_KEY", "")
    if len(key) < 32:
        raise RuntimeError("A dedicated API credential is required")
    await run_in_threadpool(load_models)
    yield
    MODELS.clear()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=3)


@app.middleware("http")
async def authenticated(request: Request, call_next):
    expected = "Bearer " + os.environ.get("RAG_GPU_API_KEY", "")
    if len(expected) < 39 or not hmac.compare_digest(
        request.headers.get("authorization", ""), expected
    ):
        return JSONResponse({"detail": "UNAUTHORIZED"}, status_code=401)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    return JSONResponse({"detail": "INVALID_REQUEST"}, status_code=422)


async def payload(request):
    if (
        request.headers.get("content-type", "").split(";")[0] != "application/json"
        or request.headers.get("content-encoding", "identity") != "identity"
    ):
        raise HTTPException(415, "INVALID_CONTENT_TYPE")
    body = bytearray()
    try:
        async with asyncio.timeout(10):
            async for block in request.stream():
                body.extend(block)
                if len(body) > 512 * 1024:
                    raise HTTPException(413, "INPUT_LIMIT")
        value = Input.model_validate_json(body)
    except (ValueError, TimeoutError):
        raise HTTPException(422, "INVALID_REQUEST") from None
    if (
        any(not t.strip() or len(t) > 8000 for t in value.texts)
        or value.query is not None
        and (not value.query.strip() or len(value.query) > 2000)
    ):
        raise HTTPException(413, "INPUT_LIMIT")
    return value


def infer(value, rerank):
    import torch

    if rerank != (value.query is not None):
        raise HTTPException(422, "INVALID_REQUEST")
    name = "bge-reranker-v2-m3" if rerank else "bge-m3"
    tokenizer, model = MODELS[name]
    outputs = []
    try:
        with gate(), torch.inference_mode():
            for start in range(0, len(value.texts), 16):
                texts = value.texts[start : start + 16]
                batch = (
                    tokenizer(
                        [value.query] * len(texts),
                        texts,
                        padding=True,
                        return_tensors="pt",
                        truncation=False,
                    )
                    if rerank
                    else tokenizer(
                        texts, padding=True, return_tensors="pt", truncation=False
                    )
                )
                if batch["input_ids"].shape[1] > 4096:
                    raise HTTPException(413, "TOKEN_LIMIT")
                length = batch["input_ids"].shape[1]
                size = 16 if length <= 512 else 4 if length <= 2048 else 2
                for offset in range(0, len(texts), size):
                    inputs = {
                        key: tensor[offset : offset + size].to("cuda:0")
                        for key, tensor in batch.items()
                    }
                    result = model(**inputs)
                    values = (
                        torch.sigmoid(result.logits.float().view(-1))
                        if rerank
                        else torch.nn.functional.normalize(
                            result.last_hidden_state[:, 0].float(), p=2, dim=1
                        )
                    )
                    if not torch.isfinite(values).all():
                        raise HTTPException(503, "INFERENCE_INVALID")
                    outputs.extend(values.cpu().tolist())
            torch.cuda.synchronize()
    except torch.OutOfMemoryError:
        torch.cuda.empty_cache()
        raise HTTPException(503, "GPU_MEMORY_PRESSURE") from None
    return {
        "schema_version": 1,
        "request_id": value.request_id,
        "device": "cuda:0",
        "profile": RERANK_PROFILE if rerank else EMBED_PROFILE,
        "input_sha256": fingerprint({"texts": value.texts, "query": value.query}),
        "scores" if rerank else "vectors": outputs,
    }


@app.get("/health")
def health():
    import torch

    return {
        "status": "ready",
        "device": "cuda:0",
        "models": sorted(MODELS),
        "embedding_profile": EMBED_PROFILE,
        "reranker_profile": RERANK_PROFILE,
        "allocated_bytes": torch.cuda.memory_allocated(),
        "reserved_bytes": torch.cuda.memory_reserved(),
    }


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    return await run_in_threadpool(infer, await payload(request), False)


@app.post("/v1/rerank")
async def rerank(request: Request):
    return await run_in_threadpool(infer, await payload(request), True)
