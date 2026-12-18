"""Limit on failed logins (T-0031).

`POST /auth/login` takes a username and a 6-digit TOTP code and nothing else, so
without a limit a stranger can guess codes against a known username. This module
counts failures per IP and per username in a sliding window and says when a
login attempt must be refused.

Two limits:

* **Per IP** (default 5 failures in 15 minutes): always applies.
* **Per username** (default 20 failures in 24 hours, from any IP): skipped for a
  *known IP*, one from which that same username already logged in since the
  platform started. Without that exception a single stranger could keep the
  owner out of the account from the owner's own IP.

Everything is in memory and resets on restart: no database, and one uvicorn
process is assumed. The limiter is not thread-safe. It is called from an
`async def` handler that never awaits between `check` and `record_failure`, so on
the one event loop the pair is atomic.

The module has no FastAPI or database import, so the rules are unit-testable on
their own. Pattern: `auth/dev_bypass.py`.
"""
from __future__ import annotations

import math
import time
from collections import OrderedDict, deque
from typing import Callable, Deque, Dict, NamedTuple, Optional, Tuple

# Each of the three tables (IPs, usernames, known IPs) keeps at most this many
# keys; the least recently updated one is dropped first.
MAX_KEYS = 10_000


class Block(NamedTuple):
    """Why a login attempt is refused and for how long.

    `reason` is "ip" or "user". `retry_after` is whole seconds, at least 1, until
    the failure count drops below the maximum.
    """
    reason: str
    retry_after: int


class LoginLimiter:
    def __init__(self, *, ip_max_failures: int, ip_window_seconds: float,
                 user_max_failures: int, user_window_seconds: float,
                 clock: Callable[[], float] = time.monotonic):
        self._ip_max = ip_max_failures
        self._ip_window = ip_window_seconds
        self._user_max = user_max_failures
        self._user_window = user_window_seconds
        self._clock = clock
        # key -> the last `max` failure timestamps, oldest first. Both tables are
        # ordered by last failure, so the front is always the oldest key.
        self._ip_failures: "OrderedDict[str, Deque[float]]" = OrderedDict()
        self._user_failures: "OrderedDict[str, Deque[float]]" = OrderedDict()
        # (username, ip) of every successful login or setup, oldest first.
        self._known: "OrderedDict[Tuple[str, str], None]" = OrderedDict()

    @classmethod
    def from_config(cls, auth_config, clock: Callable[[], float] = time.monotonic):
        """Build from an `AuthConfig` (minutes and hours become seconds)."""
        return cls(
            ip_max_failures=auth_config.login_ip_max_failures,
            ip_window_seconds=auth_config.login_ip_window_minutes * 60,
            user_max_failures=auth_config.login_user_max_failures,
            user_window_seconds=auth_config.login_user_window_hours * 3600,
            clock=clock,
        )

    # ------------------------------------------------------------------

    def check(self, ip: str, username: str) -> Optional[Block]:
        """None when the attempt may go on, else the `Block` to answer with.

        When both limits block, the one with the longer wait is returned (the
        IP limit on a tie).
        """
        now = self._clock()
        blocks = []
        wait = self._wait(self._ip_failures, ip, self._ip_max, self._ip_window, now)
        if wait is not None:
            blocks.append(Block("ip", wait))
        if (username, ip) not in self._known:
            wait = self._wait(self._user_failures, username, self._user_max,
                              self._user_window, now)
            if wait is not None:
                blocks.append(Block("user", wait))
        if not blocks:
            return None
        return max(blocks, key=lambda b: b.retry_after)

    def record_failure(self, ip: str, username: str) -> None:
        """Count a rejected login for the IP and for the username, also when the
        IP is known."""
        now = self._clock()
        self._add(self._ip_failures, ip, self._ip_max, self._ip_window, now)
        self._add(self._user_failures, username, self._user_max,
                  self._user_window, now)

    def record_success(self, ip: str, username: str) -> None:
        """Mark the IP as known for this username. Resets no counter."""
        key = (username, ip)
        self._known.pop(key, None)
        self._known[key] = None
        while len(self._known) > MAX_KEYS:
            self._known.popitem(last=False)

    # ------------------------------------------------------------------

    @staticmethod
    def _live(table, key, window, now) -> Optional[Deque[float]]:
        """The key's failures inside the window, expired ones dropped. A key
        left with none is removed from the table."""
        failures = table.get(key)
        if failures is None:
            return None
        while failures and failures[0] <= now - window:
            failures.popleft()
        if not failures:
            del table[key]
            return None
        return failures

    def _wait(self, table, key, maximum, window, now) -> Optional[int]:
        """Seconds until the key's count drops below `maximum`, or None when it
        is below it already."""
        failures = self._live(table, key, window, now)
        if failures is None or len(failures) < maximum:
            return None
        # `failures` holds at most `maximum` entries, so it is full: the count
        # drops below the maximum when the oldest one leaves the window.
        return max(1, math.ceil(failures[0] + window - now))

    def _add(self, table: "Dict[str, Deque[float]]", key, maximum, window, now) -> None:
        failures = self._live(table, key, window, now)
        if failures is None:
            failures = deque(maxlen=maximum)
        failures.append(now)
        table.pop(key, None)
        table[key] = failures
        # Oldest out first: keys whose last failure left the window, then the
        # cap.
        while table:
            oldest = next(iter(table))
            if len(table) > MAX_KEYS or table[oldest][-1] <= now - window:
                del table[oldest]
            else:
                break
