"""Generate only the implemented restart contract; no runtime env or DB reads."""

import argparse
import hashlib
from pathlib import Path

import yaml

from app.restart.application import create_app
from app.restart.config import RestartSettings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings(
        _env_file=None,
        environment="test",
        database_url="sqlite+pysqlite:///:memory:",
        command_hmac_secret=hashlib.sha256(
            b"Schema generation only; never runtime identity"
        ).hexdigest(),
    )
    schema = create_app(settings).openapi()
    content = yaml.safe_dump(schema, allow_unicode=True, sort_keys=False)
    target = Path(__file__).resolve().parents[2] / "docs" / "api" / "restart-openapi.yaml"
    if args.check:
        if not target.exists() or target.read_text(encoding="utf-8") != content:
            raise SystemExit("Restart OpenAPI differs from implemented routes.")
    else:
        target.write_text(content, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
