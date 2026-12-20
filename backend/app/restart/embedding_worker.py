"""Resumable backfill and ongoing vector indexing of current eligible generations."""

import argparse
import logging
from time import sleep

from app.core.errors import ApiError
from app.restart.config import RestartSettings
from app.restart.database import create_database, sessions, verify_database
from app.restart.embeddings import run_one
from app.restart.gpu_client import GPUUnavailable


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    factory = sessions(engine)
    while True:
        try:
            active = run_one(factory, settings)
        except (GPUUnavailable, ApiError) as exc:
            logging.warning("Embedding deferred: %s", exc.code)
            active = False
        if args.once:
            break
        sleep(0.1 if active else 10)


if __name__ == "__main__":
    main()
