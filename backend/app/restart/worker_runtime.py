"""Defer daemon polls while current authority cannot be verified."""

import logging
from time import sleep

from app.core.errors import ApiError


def guarded_poll(work, *args, once=False):
    try:
        return work(*args)
    except ApiError as exc:
        if once or exc.code != "CONTROL_FACTS_UNAVAILABLE":
            raise
        # The work transaction has unwound before waiting. Durable task leases,
        # unknown model results and current authority remain the next poll's gate.
        logging.warning("Worker poll deferred: %s", exc.code)
        sleep(5)
        return False
