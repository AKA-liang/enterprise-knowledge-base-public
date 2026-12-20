"""Download the selected BAAI files; verify against the pinned upstream manifest."""

import hashlib
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

FILES = {
    "config.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "sentencepiece.bpe.model",
    "pytorch_model.bin",
    "model.safetensors",
}


def verified(path, entry):
    if not path.exists() or path.stat().st_size != entry["size"]:
        return False
    algorithm = (
        hashlib.sha256()
        if "lfs" in entry
        else hashlib.sha1(f"blob {entry['size']}\0".encode())
    )
    with path.open("rb") as source:
        for block in iter(lambda: source.read(4 * 1024 * 1024), b""):
            algorithm.update(block)
    return algorithm.hexdigest() == (
        entry["lfs"]["sha256"] if "lfs" in entry else entry["blobId"]
    )


def main(root):
    for name in ("bge-m3", "bge-reranker-v2-m3"):
        manifest = json.loads((root / f"manifest-{name}.json").read_text())
        target = root / name
        target.mkdir(mode=0o700, exist_ok=True)
        mirror = f"https://modelscope.cn/api/v1/models/BAAI/{name}/repo/files?Revision=master&Recursive=true"
        with urllib.request.urlopen(mirror, timeout=30) as response:
            remote = {f["Path"]: f for f in json.load(response)["Data"]["Files"]}
        for entry in manifest["siblings"]:
            filename = entry["rfilename"]
            if filename not in FILES:
                continue
            path = target / filename
            if verified(path, entry):
                continue
            item = remote[filename]
            if item["Size"] != entry["size"] or (
                "lfs" in entry and item["Sha256"] != entry["lfs"]["sha256"]
            ):
                raise RuntimeError("Domestic mirror differs from pinned upstream")
            url = (
                f"https://modelscope.cn/api/v1/models/BAAI/{name}/repo?"
                + urllib.parse.urlencode(
                    {"Revision": item["Revision"], "FilePath": filename}
                )
            )
            pending = path.with_suffix(path.suffix + ".partial")
            print(f"Downloading {name}/{filename} ({entry['size']} bytes)", flush=True)
            with (
                urllib.request.urlopen(url, timeout=60) as response,
                pending.open("wb") as output,
            ):
                for block in iter(lambda: response.read(4 * 1024 * 1024), b""):
                    output.write(block)
            if not verified(pending, entry):
                raise RuntimeError(f"Upstream checksum mismatch: {name}/{filename}")
            pending.replace(path)
        (target / "upstream.json").write_text(json.dumps(manifest), encoding="utf-8")
        print(f"Verified {manifest['id']} at {manifest['sha']}", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
