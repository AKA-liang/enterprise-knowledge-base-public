"""Original pixel/page coordinates, uncertain OCR retention and ruled-table fidelity."""

import io
import math

from PIL import Image

from app.restart.parsing import Block, ParseLimited, cell


def recognize(image, settings):
    if settings.ocr_mode == "spark":
        from app.restart.gpu_ocr import recognize as remote_recognize

        return remote_recognize(image, settings)
    raise ParseLimited("OCR_NOT_CONFIGURED")


def regions(image, settings, *, page=None, scale=1):
    raw, engine = recognize(image, settings)
    width, height = image.size
    normalized = []
    for r in raw:
        bbox = r.get("bbox")
        if (
            not bbox
            or len(bbox) != 4
            or not (0 <= bbox[0] < bbox[2] <= width and 0 <= bbox[1] < bbox[3] <= height)
        ):
            raise ParseLimited("OCR_POSITION_UNVERIFIED")
        score = r.get("confidence")
        if score is not None and (not math.isfinite(score) or not 0 <= score <= 1):
            score = None
        normalized.append({**r, "confidence": score})

    def block(text, box, confidence, table=None):
        position = {
            "kind": "pdf_page" if page else "image_region",
            "page": page,
            "image_ref": f"original:frame:{page or 1}",
            "image_width": width,
            "image_height": height,
            "bbox": box,
            "rotation": 0,
            "preview_scale": scale,
        }
        return Block(
            text,
            position,
            quality="reliable"
            if confidence is not None and confidence >= settings.ocr_reliable_threshold
            else "uncertain",
            confidence=confidence,
            table=table,
            provenance={
                "ocr_engine": engine,
                "quality_threshold": settings.ocr_reliable_threshold,
                "quality_profile": "development-v1",
            },
        )

    xs, ys = grid_lines(image)
    if len(xs) > 1 and len(ys) > 1:
        rows, used = [], set()
        for y1, y2 in zip(ys, ys[1:], strict=False):
            cells, scores = [], []
            for x1, x2 in zip(xs, xs[1:], strict=False):
                found = [
                    (n, r)
                    for n, r in enumerate(normalized)
                    if x1 <= (r["bbox"][0] + r["bbox"][2]) / 2 <= x2
                    and y1 <= (r["bbox"][1] + r["bbox"][3]) / 2 <= y2
                ]
                used.update(n for n, _ in found)
                found.sort(key=lambda item: (item[1]["bbox"][1], item[1]["bbox"][0]))
                text = " ".join(r["text"] for _, r in found)
                scores.extend(r["confidence"] for _, r in found)
                cells.append(cell(text, "ocr_text") | {"bbox": [x1, y1, x2, y2]})
            confidence = min(scores) if scores and all(s is not None for s in scores) else None
            rows.append(
                block(
                    "\t".join(c["display_text"] for c in cells),
                    [xs[0], y1, xs[-1], y2],
                    confidence,
                    {"cells": cells, "position_kind": "image_region"},
                )
            )
        rows.extend(
            block(r["text"], r["bbox"], r["confidence"])
            for n, r in enumerate(normalized)
            if n not in used
        )
        return rows
    return [block(r["text"], r["bbox"], r["confidence"]) for r in normalized if r["text"].strip()]


def grid_lines(image):
    """Only visible full ruled lines establish cells; unruled layouts stay regions."""
    grey = image.convert("L")
    width, height = grey.size
    pixels = grey.load()
    if width * height > 16000000:
        return [], []
    horizontal = [
        y for y in range(height) if sum(pixels[x, y] < 80 for x in range(width)) >= width * 0.7
    ]
    if len(horizontal) < 2:
        return [], []
    top, bottom = min(horizontal), max(horizontal)
    if bottom - top < 20:
        return [], []
    # A table may occupy only part of the image height, below a heading. Measure
    # vertical rulings over its actual horizontal extent, not the entire page.
    vertical = [
        x
        for x in range(width)
        if sum(pixels[x, y] < 80 for y in range(top, bottom + 1)) >= (bottom - top + 1) * 0.9
    ]

    def collapse(values):
        output = []
        for value in values:
            if not output or value > output[-1] + 5:
                output.append(value)
        return output

    return collapse(vertical), collapse(horizontal)


def images(data, suffix, settings):
    if suffix == ".pdf":
        import pymupdf

        result = []
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            if pdf.needs_pass or len(pdf) > min(2000, settings.parser_max_units):
                raise ParseLimited("PDF_UNAVAILABLE")
            for n, page in enumerate(pdf, 1):
                blocks = page.get_text("blocks")
                text_blocks = [b for b in blocks if b[6] == 0 and b[4].strip()]
                # Mixed pages with a raster still need OCR; never silently omit the scan.
                if page.get_images() or not text_blocks:
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                    if pix.width * pix.height > 16000000:
                        raise ParseLimited("PARSER_RESOURCE_LIMIT")
                    image = Image.open(io.BytesIO(pix.tobytes("png")))
                    located = regions(image, settings, page=n, scale=2)
                    for item in located:
                        item.position["rotation"] = page.rotation
                    result.extend(located)
                else:
                    for b in text_blocks:
                        # MuPDF text coordinates are unrotated; preview pixmaps
                        # include the page rotation. Store the displayed frame.
                        box = (pymupdf.Rect(b[:4]) * page.rotation_matrix) & page.rect
                        if box.is_empty:
                            continue
                        result.append(
                            Block(
                                b[4].strip(),
                                {
                                    "kind": "pdf_page",
                                    "page": n,
                                    "bbox": list(box),
                                    "rotation": page.rotation,
                                    "block_path": f"page/{n}/block/{b[5]}",
                                },
                            )
                        )
        return result
    result = []
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 16000000 or getattr(image, "n_frames", 1) > 100:
            raise ParseLimited("PARSER_RESOURCE_LIMIT")
        for n in range(getattr(image, "n_frames", 1)):
            image.seek(n)
            blocks = regions(image.convert("RGB"), settings)
            for b in blocks:
                b.position["image_ref"] = f"original:frame:{n + 1}"
            result.extend(blocks)
    return result
