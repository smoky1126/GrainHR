"""Sub-step timers. Printed only when GRAINHR_TIMING=1."""

import os
import time
from contextlib import contextmanager


def enabled():
    return os.environ.get("GRAINHR_TIMING") == "1"


@contextmanager
def step(name):
    if not enabled():
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - started
        print(f"GRAINHR_TIMING step {name} {elapsed:.3f}", flush=True)
