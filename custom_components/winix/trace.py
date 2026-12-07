"""Command trace: what each command sent to the Winix cloud, and what the purifier reported after.

Per device, in memory only (no disk writes):
- a ring of the last RING_SIZE records: one per cloud request ("req"), one per poll during a command
  window, and outside windows one per poll whose state changed ("poll");
- a command window: opens at a command's first cloud request and closes WINDOW_MS after the last
  request (checked at each poll and before the next command), or when the integration unloads or
  Home Assistant stops. A closed window (the poll before it, its requests and its polls) is handed
  to on_window_closed, which fires the winix_command_trace event. Closing only queues the window;
  flush() builds and hands it over, and is never called under the device's command lock.
- reports_since_command: how many polled reports with a new creationTime came after the start of
  the device's last command request (capped at REPORTS_CAP; None before the first command). From
  the start, not the end: the purifier often reports before the cloud's HTTP reply returns
  (first fresh reports were made 0.1 s before to 0.2 s after the reply, 2026-12-06/07 traces).

The trace id is the Home Assistant context id of the service call that sent the command (a ULID,
which carries its own millisecond timestamp). Nothing secret is recorded: no tokens, account or
device ids; only attribute codes, values, times and HTTP results.
"""

from collections import deque
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
import json
import logging
import math
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

RING_SIZE = 200
WINDOW_MS = 5 * 60 * 1000  # a window closes 5 min after its last request
WINDOW_RECORDS_MAX = (
    200  # records kept in an open window (polls dropped from the middle)
)
EARLY_POLLS = 4  # polls right after each request, kept longest when a window is cut
EVENT_MAX_BYTES = (
    8192  # the event's JSON is cut to this (polls dropped from the middle)
)
EVENT_TYPE = "winix_command_trace"
MSG_MAX = 60  # longest resultMessage kept from a control response
REPORTS_CAP = 2
# A report counts as "since the command" if its creationTime is later than the start of the last
# request minus this margin (the 2026-12-06/07 traces showed no clock skew: no negative age_ms). The purifier's clock isn't Home Assistant's: check the skew in the
# first traces (age_ms below zero shows it) before allowing a margin.
REPORT_MARGIN_MS = 0

Record = dict[str, Any]


def parse_ms(value: Any) -> int | None:
    """Return an epoch time in ms from an int, float or numeric string; None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    return None


def iso_ms(epoch_ms: int | None) -> str | None:
    """Return an epoch time in ms as ISO 8601 UTC with milliseconds."""
    if epoch_ms is None:
        return None
    try:
        return datetime.fromtimestamp(epoch_ms / 1000, UTC).isoformat(
            timespec="milliseconds"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _drop_index(records: list[Record]) -> int:
    """Return the record to drop when a window is too long.

    Keeps longest what explains a command: its requests, the first EARLY_POLLS polls after each
    request and the last poll. Drops first the newest of the other polls (the middle of the window),
    then the newest early poll, then the last poll, then the oldest request.
    """
    early: list[int] = []
    middle: list[int] = []
    since_request: int | None = None
    for index, record in enumerate(records):
        if record["type"] != "poll":  # requests and verify outcomes are kept
            if record["type"] == "req":
                since_request = 0
            continue
        if since_request is not None:
            since_request += 1
        if since_request is not None and since_request <= EARLY_POLLS:
            early.append(index)
        else:
            middle.append(index)
    polls = sorted(early + middle)
    last = polls[-1] if polls else None
    for group in (middle, early):
        candidates = [i for i in group if i != last]
        if candidates:
            return candidates[-1]
    if last is not None:
        return last
    for index, record in enumerate(records):
        if record["type"] == "req":
            return index
    return 0


class CommandTrace:
    """The command trace of one device."""

    def __init__(
        self,
        state_keys: Iterable[str],
        context_keys: Iterable[str] = (),
        device: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Initialize.

        state_keys: raw attributes that make up the device's state (a change is recorded outside
        windows); context_keys: raw attributes recorded with each poll but not compared.
        """
        self._state_keys = tuple(state_keys)
        self._keys = self._state_keys + tuple(context_keys)
        # time.time looked up at call time (tests freeze it)
        self._clock = clock or (lambda: time.time())
        self.device = device
        self.version: str | None = None  # the integration's version, in every event
        self.entity_id: str | None = None
        self.on_window_closed: Callable[[Record], None] | None = None

        self.ring: deque[Record] = deque(maxlen=RING_SIZE)
        self.polls_ok = 0
        self.polls_failed = 0
        self.reports_new = (
            0  # successful polls whose creationTime differed from the previous one
        )
        self.last_creation_ms: int | None = None
        self.reports_since_command: int | None = None

        self._cmd: str | None = None
        self._seq = 0  # per device, never reset: (cmd, seq) and seq alone are unique
        self._cmd_start: int | None = None  # the last request's start (t0)
        self._resend = False
        self._last_counted: int | None = None
        self._last_poll: Record | None = None
        self._window: Record | None = None
        self._pending: list[tuple[Record, int, str]] = []

    def now_ms(self) -> int:
        """Return the current time in epoch ms."""
        return int(self._clock() * 1000)

    # --- commands ---------------------------------------------------------------------------

    def command_started(self, cmd: str | None, resend: bool = False) -> None:
        """A command sequence starts (under the device lock); cmd is its context id.

        resend: the integration's own verify-and-resend of a speed (records get "resend": 1).
        """
        self._cmd = cmd
        self._resend = resend

    def command_finished(self) -> None:
        """The command sequence ended."""
        self._cmd = None
        self._resend = False

    def request(
        self,
        attr: str,
        value: str,
        t0: int,
        ms: int,
        result: str,
        http: int | None,
        code: str | None = None,
        msg: str | None = None,
    ) -> None:
        """Record one cloud request (each retry is its own request)."""
        self._close_if_expired(t0)
        self._seq += 1
        record: Record = {
            "type": "req",
            "cmd": self._cmd,
            "seq": self._seq,
            "attr": attr,
            "value": value,
            "t0": t0,
            "ms": ms,
            "result": result,
            "http": http,
        }
        if self._resend:
            record["resend"] = 1
        if code:
            record["code"] = code
        if (
            msg and code != "S100"
        ):  # Winix's free text: only when it isn't plain success
            record["msg"] = str(msg)[:MSG_MAX]
        self.ring.append(record)

        window = self._window
        if window is None:
            window = self._window = {
                "cmds": [],
                "start": t0,
                "last_req": t0 + ms,
                "before": self._last_poll,
                "records": [],
                "dropped": 0,
            }
        if self._cmd not in window["cmds"]:
            window["cmds"].append(self._cmd)
        self._add_to_window(record)
        window["last_req"] = max(window["last_req"], t0 + ms)

        self.reports_since_command = 0
        self._cmd_start = t0
        self._last_counted = None

    def verify(
        self, cmd: str | None, outcome: str, speed: str, reported: str | None = None
    ) -> None:
        """Record how the check of a speed command ended (see WinixDeviceWrapper)."""
        record: Record = {
            "type": "verify",
            "cmd": cmd,
            "t": self.now_ms(),
            "outcome": outcome,
            "speed": speed,
        }
        if reported is not None:
            record["reported"] = reported
        self.ring.append(record)
        if self._window is not None:
            self._add_to_window(record)

    # --- polls ------------------------------------------------------------------------------

    def poll(
        self,
        raw: Mapping[str, Any],
        report: Mapping[str, Any],
        connected: bool,
        stale: bool = False,
    ) -> None:
        """Record a successful poll: the reported raw attributes and the report's own time.

        stale: the report was made before the device's last command request (recorded as
        "stale": true; an optimistic state isn't overwritten by it).
        """
        now = self.now_ms()
        self._close_if_expired(now)
        self.polls_ok += 1

        creation = parse_ms(report.get("creationTime"))
        record: Record = {
            "type": "poll",
            "t": now,
            "raw": {key: raw[key] for key in self._keys if key in raw},
            "creationTime": creation,
            "connected": connected,
            "age_ms": now - creation if creation is not None else None,
        }
        if report.get("rssi") is not None:
            record["rssi"] = report["rssi"]
        if stale:
            record["stale"] = True

        last = self._last_poll
        if creation is not None:
            if last is None or last.get("creationTime") != creation:
                self.reports_new += 1
            self.last_creation_ms = creation
            self._count_report(creation)

        changed = (
            last is None
            or last.get("connected") != connected
            or any(
                last.get("raw", {}).get(key) != record["raw"].get(key)
                for key in self._state_keys
            )
        )
        if self._window is not None:
            self._add_to_window(record)
            self.ring.append(record)
        elif changed:
            self.ring.append(record)
        self._last_poll = record
        self.flush()

    def poll_failed(self, error: str) -> None:
        """Record a failed poll (counted; recorded only during a window)."""
        now = self.now_ms()
        self._close_if_expired(now)
        self.polls_failed += 1
        if self._window is not None:
            record = {"type": "poll", "t": now, "error": error}
            self._add_to_window(record)
            self.ring.append(record)
        self.flush()

    def _count_report(self, creation: int) -> None:
        """Count a report made after the last command request (distinct creationTimes, capped)."""
        if self._cmd_start is None or self.reports_since_command is None:
            return
        if self.reports_since_command >= REPORTS_CAP:
            return
        if creation <= self._cmd_start - REPORT_MARGIN_MS:
            return
        if self._last_counted is not None and creation <= self._last_counted:
            return
        self._last_counted = creation
        self.reports_since_command += 1

    def _add_to_window(self, record: Record) -> None:
        records = self._window["records"]
        records.append(record)
        if len(records) > WINDOW_RECORDS_MAX:
            del records[_drop_index(records)]
            self._window["dropped"] += 1

    # --- windows ----------------------------------------------------------------------------

    def _close_if_expired(self, now: int) -> None:
        window = self._window
        if window is not None and now - window["last_req"] >= WINDOW_MS:
            self._window = None
            self._pending.append((window, now, "window"))

    def close_expired(self) -> None:
        """Close the window if its time is up (before a command, outside the device lock)."""
        self._close_if_expired(self.now_ms())
        self.flush()

    def close_now(self, closed_by: str) -> None:
        """Close an open window now (unload, stop) and hand it over."""
        if self._window is not None:
            self._pending.append((self._window, self.now_ms(), closed_by))
            self._window = None
        self.flush()

    def flush(self) -> None:
        """Hand closed windows to on_window_closed (never called under the command lock)."""
        pending, self._pending = self._pending, []
        for window, now, closed_by in pending:
            if self.on_window_closed is None:
                continue
            try:
                self.on_window_closed(self._event_data(window, now, closed_by))
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                _LOGGER.debug("Command trace event failed", exc_info=True)

    def _event_data(self, window: Record, now: int, closed_by: str) -> Record:
        """Return the event for a closed window, cut to EVENT_MAX_BYTES (middle polls first)."""
        records = list(window["records"])
        data: Record = {
            "v": self.version,
            "entity_id": self.entity_id,
            "device": self.device,
            "cmds": window["cmds"],
            "start": window["start"],
            "last_req": window["last_req"],
            "closed": now,
            "closed_by": closed_by,
            "before": window["before"],
            "records": records,
            "dropped": window["dropped"],
        }

        def size() -> int:
            return len(json.dumps(data, separators=(",", ":"), default=str))

        while records and size() > EVENT_MAX_BYTES:
            del records[_drop_index(records)]
            data["dropped"] += 1
        return data

    # --- diagnostics ------------------------------------------------------------------------

    def as_diagnostics(self) -> Record:
        """Return the trace for the diagnostics download."""
        window = self._window
        return {
            "entity_id": self.entity_id,
            "polls_ok": self.polls_ok,
            "polls_failed": self.polls_failed,
            "reports_new": self.reports_new,
            "reported_at": iso_ms(self.last_creation_ms),
            "reports_since_command": self.reports_since_command,
            "window": None
            if window is None
            else {
                "cmds": window["cmds"],
                "start": window["start"],
                "last_req": window["last_req"],
                "closes_after": window["last_req"] + WINDOW_MS,
                "records": len(window["records"]),
                "dropped": window["dropped"],
            },
            "last_poll": self._last_poll,
            "ring": list(self.ring),
        }
