"""Atomic file replace that tolerates transient Windows file locks."""

import os
import time

ATTEMPTS = 8
FIRST_DELAY = 0.05
MAX_DELAY = 0.5


def replace(source, destination, *, attempts=None, first_delay=None, sleep=time.sleep):
    """os.replace with short retries on PermissionError (total wait ~2 s max).

    Only PermissionError is retried; other errors propagate immediately and the
    original PermissionError is re-raised after the last attempt.
    """
    attempts = ATTEMPTS if attempts is None else attempts
    delay = FIRST_DELAY if first_delay is None else first_delay
    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            sleep(delay)
            delay = min(delay * 2, MAX_DELAY)
