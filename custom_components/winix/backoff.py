"""Account-wide back-off for Winix's cloud (2.0.3-bd.8).

Winix rate-limits an account as a whole (HTTP 429 on every device's requests). Polling on through
it keeps the limit in place, so one gate per Winix account (kept across set-up attempts and
reloads, in hass.data) decides whether a request may go out:

- HTTP 429 starts a back-off at once; 5xx answers and timeouts start one after
  FAILURES_BEFORE_BACKOFF in a row (any device, any request).
- The wait doubles with each back-off in a row: 1, 2, 4 ... min, capped at MAX_BACKOFF_S. A
  Retry-After longer than that is honoured (kept within RETRY_AFTER_MAX_S); a shorter one never
  shortens it, and no wait is shorter than MIN_BACKOFF_S.
- While waiting nothing is sent: polls, extra (verify) polls, resends, commands and the set-up's
  device list are refused without a request (commands fail with the code ``rate_limited``).
- Once the wait is over, exactly one request goes out (the probe). Only the probe's success ends
  the back-off (a request already in flight when it began can't); any probe failure (an error, a
  body that isn't JSON) waits again, longer. A probe that ends without an answer (cancelled) frees
  the slot without escalating; one with no outcome after PROBE_MAX_S is given up.
- After the back-off ends, the level steps down by one (and to 0 after an hour without one), so a
  limit that returns at once doesn't start again at 1 min.

Every request holds a Ticket from enter() and ends with ok(), failed() or, in any case, leave()
(the driver calls it in a ``finally``). The gate logs only its changes of state ("backing off N
min", "answering again"), never per request. It knows nothing of Home Assistant; the clocks are
injectable for tests.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import logging
import time
from typing import Any

FIRST_BACKOFF_S = 60
MIN_BACKOFF_S = 60
MAX_BACKOFF_S = 15 * 60
RETRY_AFTER_MAX_S = 60 * 60
FAILURES_BEFORE_BACKOFF = 3  # 5xx answers or timeouts in a row
PROBE_MAX_S = 60  # a probe with no outcome after this is given up (its slot freed)
LEVEL_DECAY_S = 60 * 60  # an hour without a back-off: the next one starts at 1 min again
RATE_LIMITED = "rate_limited"  # the code of a request refused by the gate

_LOGGER = logging.getLogger(__package__)


def is_overload(code: str) -> bool:
    """Return True for a failure that counts towards a back-off: 429, 5xx, timeout."""
    return code == "http_429" or code == "timeout" or code.startswith("http_5")


def parse_retry_after(value: str | None, now_wall: float) -> float | None:
    """Return Retry-After in seconds (delta-seconds or an HTTP date), or None."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - now_wall)


@dataclass(eq=False)
class Ticket:
    """One request let through: probe = it is the back-off's one test request."""

    probe: bool = False
    done: bool = False


class CloudGate:
    """Whether a request to Winix's cloud may go out now (one per Winix account)."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        wall: Callable[[], float] | None = None,
        logger: logging.Logger = _LOGGER,
    ) -> None:
        """Initialize: not backing off. clock: monotonic seconds; wall: epoch seconds (looked up at
        each call, so a patched time module is seen)."""
        self._clock = clock or (lambda: time.monotonic())
        self._wall = wall or (lambda: time.time())
        self._logger = logger
        self.until: float | None = None  # backing off until (monotonic); None: normal
        self.level = 0  # back-offs in a row (the next wait doubles)
        self.reason: str | None = None  # what started it: http_429, http_5xx, timeout
        self.since: float | None = None  # when it started (epoch s)
        self.next_try: float | None = None  # when the probe may go out (epoch s)
        self.probe: Ticket | None = None  # the one probe request in flight
        self._probe_at: float | None = None
        self.in_a_row = 0  # overload failures in a row (5xx / timeouts) while normal
        self._ended_at: float | None = None  # when the last back-off ended (monotonic)
        self.on_change: Callable[[], None] | None = None  # called when backing off starts or ends
        # The manager's adaptive poll interval, kept here so it outlives a reload (manager.py) and
        # saved so it outlives a restart (backoff_store.py). Times are epoch seconds.
        self.slow_level = 0
        self.clean_since: float | None = None  # since when no back-off
        self.safe_level: int | None = None  # the last level that stayed clean for CLEAN_STEP_DOWN_S
        self.floor_level = 0  # never step below this (a clean level whose next step down was limited)
        self.floor_at: float | None = None  # when the floor was set (retried after FLOOR_RETRY_S)

    def to_store(self) -> dict[str, Any]:
        """The state worth keeping across a restart: the learned interval and any back-off."""
        left = self.wait_left() if self.until is not None else None
        return {
            "slow_level": self.slow_level,
            "clean_since": self.clean_since,
            "safe_level": self.safe_level,
            "floor_level": self.floor_level,
            "floor_at": self.floor_at,
            "level": self.level,
            "reason": self.reason,
            "since": self.since,
            "until": self._wall() + left if left is not None else None,
            "saved": self._wall(),
        }

    def from_store(self, data: dict[str, Any]) -> None:
        """Restore what to_store() kept; a back-off still running goes on until its end."""
        self.slow_level = int(data.get("slow_level") or 0)
        self.clean_since = data.get("clean_since")
        self.safe_level = data.get("safe_level")
        self.floor_level = int(data.get("floor_level") or 0)
        self.floor_at = data.get("floor_at")
        self.level = int(data.get("level") or 0)
        until = data.get("until")
        if isinstance(until, (int, float)) and until > self._wall():
            wait = until - self._wall()
            self.until = self._clock() + wait
            self.next_try = until
            self.reason = data.get("reason") or "http_429"
            self.since = data.get("since")

    @property
    def backing_off(self) -> bool:
        """Return True while backing off (including the probe in flight)."""
        return self.until is not None

    @property
    def probing(self) -> bool:
        """Return True while the probe is in flight (given up after PROBE_MAX_S)."""
        if self.probe is not None and self._probe_at is not None and self._clock() - self._probe_at > PROBE_MAX_S:
            self.probe = None  # never answered either way: free the slot
        return self.probe is not None

    def can_probe(self) -> bool:
        """Return True if backing off, the wait is over and no probe is in flight."""
        return self.until is not None and not self.probing and self._clock() >= self.until

    def wait_left(self) -> float:
        """Seconds until the probe may go out (0 when not backing off or already due)."""
        return 0.0 if self.until is None else max(0.0, self.until - self._clock())

    def enter(self) -> Ticket | None:
        """A request wants to go out: a Ticket, or None (refused: backing off, or the probe is out)."""
        if self.until is None:
            return Ticket()
        if not self.can_probe():
            return None
        self.probe = Ticket(probe=True)
        self._probe_at = self._clock()
        return self.probe

    def allow(self) -> bool:
        """enter() for callers that keep no ticket (tests, simple checks)."""
        return self.enter() is not None

    def ok(self, ticket: Ticket | None = None) -> None:
        """A request was answered."""
        if ticket is not None:
            ticket.done = True
        self.in_a_row = 0
        if self.until is None:
            return
        if ticket is None or not ticket.probe or ticket is not self.probe:
            return  # only the probe's answer ends a back-off
        self._logger.warning(
            "Winix answering again after %d min; polling resumes",
            round((self._wall() - (self.since or self._wall())) / 60),
        )
        self.until = self.reason = self.since = self.next_try = None
        self.probe = self._probe_at = None
        self.level = max(0, self.level - 1)
        self._ended_at = self._clock()
        self._changed()

    def failed(self, code: str, retry_after: float | None = None, ticket: Ticket | None = None) -> None:
        """A request failed with code (http_<status>, timeout, connection, bad_body, ...)."""
        if ticket is not None:
            ticket.done = True
        if self.until is not None:
            if ticket is not None and ticket.probe and ticket is self.probe:
                # the probe failed, however: wait again, longer
                self._back_off(code if is_overload(code) else self.reason or code, retry_after)
            return
        if not is_overload(code):
            return
        if code != "http_429":
            self.in_a_row += 1
            if self.in_a_row < FAILURES_BEFORE_BACKOFF:
                return
        self._back_off(code, retry_after)

    def leave(self, ticket: Ticket | None) -> None:
        """A request ended (always called, in a finally): one that got no outcome (cancelled) frees
        the probe slot without escalating."""
        if ticket is None or ticket.done:
            return
        ticket.done = True
        if ticket.probe and ticket is self.probe:
            self.probe = self._probe_at = None

    def _back_off(self, code: str, retry_after: float | None) -> None:
        first = self.until is None
        now = self._clock()
        if first and self._ended_at is not None and now - self._ended_at > LEVEL_DECAY_S:
            self.level = 0
        step = min(FIRST_BACKOFF_S * 2**self.level, MAX_BACKOFF_S)
        wait = max(step, MIN_BACKOFF_S, min(retry_after or 0.0, RETRY_AFTER_MAX_S))
        self.level += 1
        self.until = now + wait
        self.next_try = self._wall() + wait
        self.probe = self._probe_at = None
        self.in_a_row = 0
        if first:
            self.reason = "http_5xx" if code.startswith("http_5") else code
            self.since = self._wall()
            self._logger.warning(
                "Winix %s; backing off %s, then one test request (no polls or commands until then)",
                "rate-limited us (HTTP 429)" if code == "http_429" else f"failing ({code} {FAILURES_BEFORE_BACKOFF} times in a row)",
                _minutes(wait),
            )
            self._changed()
        else:
            self._logger.debug("Winix still not answering (%s); next test request in %s", code, _minutes(wait))

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                self._logger.debug("Back-off listener failed", exc_info=True)

    def as_diagnostics(self) -> dict[str, Any]:
        """Return the gate's state for diagnostics."""
        return {
            "rate_limited": self.backing_off,
            "backoff_reason": self.reason,
            "backoff_since": self.since,
            "backoff_next_try": self.next_try,
            "backoff_level": self.level,
        }


def _minutes(seconds: float) -> str:
    return f"{round(seconds)} s" if seconds < 60 else f"{round(seconds / 60)} min"
