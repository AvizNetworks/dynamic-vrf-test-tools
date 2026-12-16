"""Waiting for something a leaf or a host does on its own.

Nothing in this suite sleeps for a fixed time. A host logs in when it logs in, and a leaf
converges when it converges; both are polled. Measured durations on a four-leaf fabric, which is
where the default timeouts come from:

    config apply, scope change, delete   13 - 17 s
    allocation                           58 - 60 s
    release                              26 s
    a host binds after the RADIUS restart 12 - 40 s
"""

import time


class Timeout(AssertionError):
    """A condition did not come true in time."""


def wait_until(condition, timeout=60, interval=2, description=""):
    """Polls `condition` until it is true. Returns True, or False on timeout.

    Exceptions from `condition` are not caught: a leaf that stops answering is a result, not
    something to poll through. Wrap the call yourself if you want otherwise.
    """
    deadline = time.monotonic() + timeout
    while True:
        if condition():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))


def wait_for(condition, timeout=60, interval=2, description="condition"):
    """As `wait_until`, but fails the test with a readable message instead of returning False."""
    if not wait_until(condition, timeout=timeout, interval=interval):
        raise Timeout("{} was still not true after {}s".format(description, timeout))
    return True


def poll_until(produce, accept, timeout=60, interval=2, description="value"):
    """Calls `produce` until `accept(value)`; returns that value, or fails with the last one."""
    last = [None]

    def ready():
        last[0] = produce()
        return accept(last[0])

    if not wait_until(ready, timeout=timeout, interval=interval):
        raise Timeout("{} was still {!r} after {}s".format(description, last[0], timeout))
    return last[0]
