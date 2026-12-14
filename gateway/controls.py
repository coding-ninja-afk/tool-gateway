from contextlib import contextmanager
from time import monotonic

import httpx


class Rejected(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


class ToolControl:
    """One instance per tool. State transitions have no awaits on the single event loop."""

    def __init__(self, limit, threshold=3, cooldown=5):
        self.limit = limit
        self.threshold = threshold
        self.cooldown = cooldown
        self.active = 0
        self.failures = 0
        self.state = "closed"
        self.probe_after = 0
        self.generation = 0

    def open(self):
        self.state = "open"
        self.generation += 1
        self.probe_after = monotonic() + self.cooldown

    @contextmanager
    def slot(self):
        if self.state == "half_open" or (self.state == "open" and monotonic() < self.probe_after):
            raise Rejected("circuit_open", "Tool circuit is open")
        if self.active >= self.limit:
            raise Rejected("tool_busy", "Tool is busy")

        probe = self.state == "open"
        if probe:
            self.state = "half_open"
        self.active += 1
        try:
            yield self.downstream(self.generation, probe)
        finally:
            self.active -= 1
            if probe and self.state == "half_open":
                # Admission rolled back or the probe was cancelled.
                self.state = "open"

    @contextmanager
    def downstream(self, generation, probe):
        # Only the HTTP exchange and response validation affect the breaker.
        try:
            yield
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            # A 4xx doesn't trip a closed circuit, but only success ends recovery.
            client_error = isinstance(exc, httpx.HTTPStatusError) and exc.response.is_client_error
            if probe:
                self.open()
            elif generation == self.generation and not client_error:
                self.failures += 1
                if self.failures >= self.threshold:
                    self.open()
            raise
        else:
            # Ignore stale successes from before the circuit opened.
            if generation == self.generation:
                self.failures = 0
                self.state = "closed"
