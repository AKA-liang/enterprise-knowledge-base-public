"""Opt the existing local Docker profile into Spark; do not edit chat configuration."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.restart.private_files import restrict_new, verify_private

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=["tunnel", "direct"], default="tunnel")
    parser.add_argument("--refresh-credentials", action="store_true")
    args = parser.parse_args()
    target = ROOT / "data/restart-docker/local/gpu.env"
    verify_private(target.parent)
    existing = dotenv_values(target, interpolate=False)
    keys = {
        "ocr": existing.get("RESTART_OCR_API_KEY"),
        "retrieval": existing.get("RESTART_RETRIEVAL_API_KEY"),
    }
    if args.refresh_credentials or not all(keys.values()):
        keys = read_credentials()
    if any(
        not isinstance(k, str) or len(k) < 16 or any(c in k for c in "\n\r\0")
        for k in keys.values()
    ):
        raise RuntimeError("Invalid compute credential")
    if not target.exists():
        target.touch(exist_ok=False)
        restrict_new(target)
    verify_private(target)
    credentials = {
        **existing,
        "RESTART_OCR_API_KEY": keys["ocr"],
        "RESTART_RETRIEVAL_API_KEY": keys["retrieval"],
    }
    if credentials != existing:
        target.write_text(
            "".join(f"{k}={v}\n" for k, v in credentials.items()), encoding="utf-8"
        )
    if args.transport == "tunnel":
        # Verify the approved route before changing the active application URLs.
        # A failed tunnel must not replace an already working direct connection.
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/spark/tunnel.py"), "start"], check=True
        )
    values = {
        **existing,
        "RESTART_OCR_MODE": "spark",
        "RESTART_OCR_BASE_URL": "http://host.docker.internal:18778"
        if args.transport == "tunnel"
        else "http://192.0.2.22:8778",
        "RESTART_OCR_API_KEY": keys["ocr"],
        "RESTART_OCR_RESTRICTED_SERVICE": "false",
        "RESTART_RETRIEVAL_MODE": "spark",
        "RESTART_RETRIEVAL_BASE_URL": "http://host.docker.internal:18781"
        if args.transport == "tunnel"
        else "http://192.0.2.22:8781",
        "RESTART_RETRIEVAL_API_KEY": keys["retrieval"],
        "RESTART_RETRIEVAL_RESTRICTED_SERVICE": "false",
    }
    target.write_text(
        "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8"
    )
    verify_private(target)
    retire_local_runtime_config(target.parent / "runtime.env")
    print(
        f"Private GPU overlay set to {args.transport}. Existing chat/model configuration unchanged."
    )


def retire_local_runtime_config(path):
    if not path.exists():
        return
    verify_private(path)
    old = path.read_bytes()
    lines = []
    for line in old.splitlines(keepends=True):
        if line.startswith(
            (b"RESTART_OCR_MODEL_ROOT=", b"RESTART_OCR_PYTHON_EXECUTABLE=")
        ):
            continue
        if line.rstrip(b"\r\n") == b"RESTART_OCR_MODE=paddle":
            line = line.replace(b"=paddle", b"=unavailable", 1)
        lines.append(line)
    value = b"".join(lines)
    if value != old:
        path.write_bytes(value)


def read_credentials():
    return {
        "ocr": os.environ.get("RESTART_OCR_API_KEY"),
        "retrieval": os.environ.get("RESTART_RETRIEVAL_API_KEY"),
    }


if __name__ == "__main__":
    main()
