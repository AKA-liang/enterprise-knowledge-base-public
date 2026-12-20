"""Real GPU OCR, semantic retrieval, retained chat model and source-position check."""

import io
import json
import time

import pymupdf
from PIL import Image, ImageDraw, ImageFont
from verify_local_docker import PRIVATE, Trial


def main():
    trial = Trial()
    trial.path = PRIVATE / "gpu-integration.json"
    trial.result = (
        json.loads(trial.path.read_bytes()) if trial.path.exists() else {"uploads": {}}
    )
    trial.result["passed"] = False
    trial.save()
    trial.verify_existing()
    print(
        "Existing owners, original bytes, history and private access verified.",
        flush=True,
    )
    image = Image.new("RGB", (1200, 360), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 56)
    draw.text((45, 55), "GPU 验收编号 8246", font=font, fill="black")
    draw.text((45, 160), "苍鹭项目负责人 陈澄", font=font, fill="black")
    output = io.BytesIO()
    image.save(output, format="PNG")
    png = output.getvalue()
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=180)
        page.insert_image(page.rect, stream=png)
        scanned = pdf.tobytes()
    files = {
        "gpu-trial-8246.png": png,
        "gpu-trial-8246.pdf": scanned,
        "gpu-trial-8246.md": "合成 GPU 验收资料。\n苍鹭项目负责人是陈澄，验收编号为 8246。\n个人文件仅对上传员工可见。\n".encode(),
    }
    trial.result["gpu_search"] = {}
    for name, data in files.items():
        (PRIVATE / name).write_bytes(data)
        item = trial.upload(name, data)
        print(f"Real scan and processing passed: {name}", flush=True)
        until = time.monotonic() + 240
        while True:
            result = trial.request(
                "POST",
                "/api/v1/knowledge/search",
                body={
                    "query": "苍鹭项目由谁负责？",
                    "match_mode": "natural",
                    "selection": {
                        "mode": "documents",
                        "document_ids": [item["document_id"]],
                    },
                },
            ).json()
            if result["retrieval_status"] == "ready" or time.monotonic() >= until:
                break
            time.sleep(3)
        assert result["retrieval_status"] == "ready", result["retrieval_status"]
        hits = result["items"]
        assert hits and any("陈澄" in h["text"] for h in hits)
        for hit in hits:
            assert hit["version_id"] == item["version_id"] and hit["anchor"]
            preview = trial.request(
                "GET", f"/api/v1/knowledge/chunks/{hit['chunk_id']}"
            ).json()
            if name.endswith(("png", "pdf")):
                assert hit["anchor"]["bbox"] and preview["image_url"]
                assert (
                    trial.request("GET", preview["image_url"])
                    .headers["content-type"]
                    .startswith("image/")
                )
        trial.result["gpu_search"][name] = {
            "status": result["retrieval_status"],
            "profile": result["retrieval_profile"],
            "located_hits": len(hits),
        }
        trial.save()
        if name.endswith("md"):
            trial.ask(
                "gpu_grounded_answer",
                item["document_id"],
                "苍鹭项目的负责人是谁？",
                "陈澄",
            )
    trial.result["passed"] = True
    trial.save()
    print(
        "GPU OCR, semantic ranking, retained model answer and actual used citations passed.",
        flush=True,
    )


if __name__ == "__main__":
    main()
