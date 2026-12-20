"""Explicit TTL/cleanup worker; API startup never spawns a maintenance loop."""

import argparse
import json
from time import sleep

from app.restart.agent_cache import reconcile
from app.restart.config import RestartSettings
from app.restart.control import verify_current
from app.restart.database import create_database, lock_installation, sessions, verify_database
from app.restart.worker_runtime import guarded_poll


def run_one(factory, settings):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        reconcile(db, settings)


def main():
    parser = argparse.ArgumentParser(description="Account-bound agent cache cleanup")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    while True:
        guarded_poll(run_one, sessions(engine), settings, once=args.once)
        if args.once:
            print(json.dumps({"checked": True}))
            return
        sleep(1)


if __name__ == "__main__":
    main()
