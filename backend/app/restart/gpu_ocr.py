"""PP-OCRv6 protocol adapter preserving the original image coordinate frame."""

import base64
import hashlib
import io
import math
from time import sleep
from uuid import uuid4

from app.restart.gpu_client import GPUUnavailable, post
from app.restart.parsing import ParseLimited

MODELS = {
    "PaddlePaddle/PP-OCRv6_medium_det_safetensors": "4236c2b61741a259c091fd879dcc4edc339e916c",
    "PaddlePaddle/PP-OCRv6_medium_rec_safetensors": "024cad6a831de75c2c3c26e711ba8c4a82ccd24b",
}


def guard(settings):
    authority = getattr(settings, "ocr_authority", None)
    if authority is None:
        raise ParseLimited("OCR_CONTEXT_REQUIRED")
    from app.core.errors import ApiError
    from app.restart import documents
    from app.restart.config import RestartSettings
    from app.restart.control import verify_current
    from app.restart.database import create_database, sessions
    from app.restart.file_worker import active_candidate, current_job
    from app.restart.models import Document, DocumentVersion, ProcessingPolicy, VersionCandidate

    runtime = RestartSettings(_env_file=None, **authority["settings"])
    engine = create_database(runtime)
    try:
        with sessions(engine)() as db:
            verify_current(db, runtime)
            job = current_job(db, authority["identity"])
            if job is None:
                raise ParseLimited("OCR_CONTEXT_CHANGED")
            candidate = db.get(VersionCandidate, job.candidate_id)
            version = db.get(DocumentVersion, candidate.version_id)
            doc = db.get(Document, candidate.document_id)
            active_candidate(db, candidate, doc)
            policy = db.get(ProcessingPolicy, doc.id)
            if (
                policy is None
                or policy.revision != authority["policy_revision"]
                or (policy.external_processing_forbidden and not settings.ocr_restricted_service)
                or not documents.safe_version(db, runtime, version)
            ):
                raise ParseLimited("OCR_CONTEXT_CHANGED")
    except ApiError:
        raise ParseLimited("OCR_CONTEXT_CHANGED") from None
    finally:
        engine.dispose()


def recognize(image, settings):
    width, height = image.size
    # The existing OCR API caps dimensions and pixels. Coordinates are scaled back
    # before table reconstruction or source previews consume them.
    ratio = min(1.0, 4096 / width, 4096 / height, math.sqrt(8294400 / (width * height)))
    scaled = image.convert("RGB")
    if ratio < 1:
        from PIL import Image

        scaled = scaled.resize(
            (max(1, int(width * ratio)), max(1, int(height * ratio))), Image.Resampling.LANCZOS
        )
    output = io.BytesIO()
    scaled.save(output, format="PNG")
    data = output.getvalue()
    if len(data) > 12 * 1024 * 1024:
        raise ParseLimited("OCR_INPUT_LIMIT")
    identity = uuid4().hex
    image_ref = {
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": scaled.width,
        "height": scaled.height,
    }
    try:
        payload = {
            "schema_version": 1,
            "request_id": identity,
            "image": {
                **image_ref,
                "encoding": "base64",
                "mime_type": "image/png",
                "data": base64.b64encode(data).decode(),
            },
        }
        for attempt in range(6):
            guard(settings)
            try:
                result = post(
                    settings.ocr_base_url,
                    settings.ocr_api_key,
                    "/v1/ocr",
                    payload,
                    settings.ocr_timeout_seconds,
                )
                break
            except GPUUnavailable as exc:
                # 429 explicitly means inference was not admitted. Retrying only
                # this response avoids competing with the background indexer.
                if exc.code != "GPU_BUSY" or attempt == 5:
                    raise
                sleep(0.5)
        guard(settings)
        if (
            result.get("schema_version") != 1
            or result.get("request_id") != identity
            or result.get("image") != image_ref
            or result.get("component") != "ocr"
            or result.get("coordinate_space") != "image_pixels"
        ):
            raise GPUUnavailable("GPU_RESPONSE_INVALID")
        details = result["result"]
        if details.get("truncated") is not False:
            raise GPUUnavailable("GPU_INPUT_LIMIT")
        if {m["repository"]: m["revision"] for m in details["models"]} != MODELS or any(
            m.get("device") != "cuda:0" for m in details["models"]
        ):
            raise GPUUnavailable("GPU_RESPONSE_INVALID")
        raw = details["texts"]
        if not isinstance(raw, list) or len(raw) > settings.parser_max_units:
            raise GPUUnavailable("GPU_RESPONSE_INVALID")
        regions = []
        for item in raw:
            box, score, text = item["bbox"], item["score"], item["text"]
            if (
                not isinstance(text, str)
                or len(text) > settings.parser_max_text_chars
                or len(box) != 4
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)
                or not (
                    0 <= box[0] < box[2] <= scaled.width and 0 <= box[1] < box[3] <= scaled.height
                )
                or type(score) not in (int, float)
                or not math.isfinite(score)
                or not 0 <= score <= 1
            ):
                raise GPUUnavailable("GPU_RESPONSE_INVALID")
            regions.append(
                {
                    "text": text,
                    "confidence": score,
                    "bbox": [
                        box[0] * width / scaled.width,
                        box[1] * height / scaled.height,
                        box[2] * width / scaled.width,
                        box[3] * height / scaled.height,
                    ],
                }
            )
        return regions, "spark-pp-ocrv6-cuda-4236c2b-024cad6"
    except (GPUUnavailable, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ParseLimited):
            raise
        raise ParseLimited(
            exc.code.replace("GPU_", "OCR_")
            if isinstance(exc, GPUUnavailable)
            else "OCR_RESPONSE_INVALID"
        ) from None
