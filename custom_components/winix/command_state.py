"""Per-device command state machine (issue #35). Pure: no Home Assistant imports, no I/O, no clock.

One `Machine` value per device and one function, `step(machine, event, now_ms, params)`, which returns
the next value and the actions for the caller (the device wrapper) to carry out: trace records, a
resend, an extra poll. The wrapper turns command starts and ends, cloud requests, polls and the end of a
resend into events.

    idle ──command──▶ sending ──speed or Auto sent──▶ verifying ──report──▶ settled
                         │                              │  ▲
                         └──sent / failed──▶ settled    ▼  │ resent
                                                     resending ──failed──▶ settled
    verifying, resending ──a newer power, mode or speed command──▶ sending (superseded)

"Expected" is Manual at the speed sent, or Auto. A report is judged once, and only if it is fresh: made
after the command's last request started (and after the device's last request). What a wrong report
means depends on when the purifier made it: within DROP_WINDOW_S of the request, the command wasn't
applied (one resend, MAX_RESENDS); later, someone changed it (`changed`, never resent over).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

# Phases
IDLE = "idle"
SENDING = "sending"
VERIFYING = "verifying"
RESENDING = "resending"
SETTLED = "settled"
BUSY = (SENDING, VERIFYING, RESENDING)

# Outcomes (on the fan's command_outcome)
SENT = "sent"  # nothing to verify (off, PlasmaWave, sleep airflow)
CONFIRMED = "confirmed"  # a fresh report showed the expected state
CHANGED = (
    "changed"  # a fresh report made later than DROP_WINDOW_S showed something else
)
NOT_APPLIED = "not_applied"  # an early fresh report was wrong and couldn't (or no longer could) be resent
NO_REPORT = "no_report"  # no fresh report within VERIFY_WINDOW_S: unknown
FAILED = "failed"  # the speed or Auto request failed
OUTCOMES = (SENT, CONFIRMED, CHANGED, NOT_APPLIED, NO_REPORT, FAILED)

# Trace only
SUPERSEDED = "superseded"
RESENT = "resent"
RESEND_FAILED = "resend_failed"
UNLOADED = "unloaded"

# Purifier attributes and values (AirPurifierDriver)
POWER, MODE, AIRFLOW, PLASMA = "A02", "A03", "A04", "A07"
ON = "1"
MODE_AUTO, MODE_MANUAL = "01", "02"
AIRFLOW_SLEEP = "06"
STATE_ATTRS = (POWER, MODE, AIRFLOW)  # a request for one of these supersedes a verify


@dataclass(frozen=True)
class Params:
    """Timing and limits (names as in the design, docs/winix-command-state-machine.md)."""

    verify_window_s: float = 60  # how long a verify waits for a fresh report
    verify_poll_delay_s: float = 5  # the extra poll after a verified request
    drop_window_s: float = 10  # a wrong report made within this of the request is ours
    max_resends: int = 1  # the fork's resends per command


DEFAULT_PARAMS = Params()


@dataclass(frozen=True)
class Expected:
    """What a verified command should produce: Manual at a speed (its A04 code), or Auto."""

    kind: str  # "speed" or "auto"
    code: str | None = None  # A04 for a speed

    def matches(self, raw: Mapping[str, Any]) -> bool:
        """Return True if the report shows it."""
        if raw.get(POWER) != ON:
            return False
        if self.kind == "auto":
            return raw.get(MODE) == MODE_AUTO
        return raw.get(MODE) == MODE_MANUAL and raw.get(AIRFLOW) == self.code

    def as_text(self) -> str:
        """Return a short form for the trace: "auto" or "speed:02"."""
        return "auto" if self.kind == "auto" else f"speed:{self.code}"


# --- events --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandStart:
    """A command sequence starts (device lock taken). intends: it is meant to set power, mode or speed."""

    cmd: str | None
    intends: bool = True


@dataclass(frozen=True)
class Request:
    """One cloud request attempt (retries are separate events)."""

    cmd: str | None
    attr: str
    value: str
    t0: int
    ok: bool
    resend: bool = False
    code: str | None = None  # a failed attempt's code (http_<status>, timeout, rate_limited, ...)


@dataclass(frozen=True)
class CommandEnd:
    """The command sequence ended (still under the lock)."""

    cmd: str | None


@dataclass(frozen=True)
class Poll:
    """A poll: ok or failed; the report's own time and raw attributes."""

    ok: bool
    creation: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResendDone:
    """The resend task ended: sent (a request was made), ok (it succeeded), t0 (its start)."""

    sent: bool
    ok: bool = False
    t0: int | None = None


@dataclass(frozen=True)
class Unload:
    """The integration unloads, reloads or Home Assistant stops."""


Event = CommandStart | Request | CommandEnd | Poll | ResendDone | Unload


# --- actions -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    """Add a record to the command trace."""

    data: dict[str, Any]


@dataclass(frozen=True)
class QueueResend:
    """Send the expected speed (A04) or Auto (A03) once more, under the device lock."""

    cmd: str | None
    expected: Expected


@dataclass(frozen=True)
class PollAfter:
    """Poll this device once, after a delay."""

    seconds: float


@dataclass(frozen=True)
class CancelPoll:
    """Cancel a pending extra poll."""


@dataclass(frozen=True)
class CancelResend:
    """Drop a queued resend."""


Action = Record | QueueResend | PollAfter | CancelPoll | CancelResend


# --- the machine ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Machine:
    """One device's command state."""

    phase: str = IDLE
    cmd: str | None = None  # the context id of the command the state describes
    outcome: str | None = None  # set when settled
    sent: tuple[
        tuple[str, str, int, bool], ...
    ] = ()  # (attr, value, t0, ok) while sending
    expected: Expected | None = None
    since: int | None = None  # the verified request's start (epoch ms)
    resends_left: int = 0
    last_seen: int | None = None  # the last report judged
    busy_since: int | None = None  # when the command started (liveness)
    last_request_t0: int | None = None  # the device's last request, any kind
    reported: str | None = None  # what the report that led to a resend showed
    fail_code: str | None = None  # the last failed attempt's code while sending (the failed outcome's reason)


def _record(
    machine: Machine,
    new: Machine,
    now_ms: int,
    event: str,
    **extra: Any,
) -> Record:
    data: dict[str, Any] = {
        "type": "state",
        "t": now_ms,
        "cmd": new.cmd if new.cmd is not None else machine.cmd,
        "from": machine.phase,
        "to": new.phase,
        "event": event,
    }
    data.update({key: value for key, value in extra.items() if value is not None})
    return Record(data)


def _verify_record(
    cmd: str | None,
    now_ms: int,
    outcome: str,
    expected: Expected | None,
    reported: str | None = None,
) -> Record:
    """The beta.3/beta.4 "verify" record, kept for one release to compare versions."""
    data: dict[str, Any] = {
        "type": "verify",
        "cmd": cmd,
        "t": now_ms,
        "outcome": outcome,
        "speed": expected.as_text() if expected else None,
    }
    if reported is not None:
        data["reported"] = reported
    return Record(data)


def _settle(
    machine: Machine,
    now_ms: int,
    event: str,
    outcome: str,
    actions: list[Action],
    reported: str | None = None,
    made_ms: int | None = None,
    reason: str | None = None,
) -> Machine:
    new = replace(
        machine,
        phase=SETTLED,
        outcome=outcome,
        sent=(),
        busy_since=None,
        fail_code=None,
    )
    actions.append(
        _record(
            machine,
            new,
            now_ms,
            event,
            outcome=outcome,
            expected=machine.expected.as_text() if machine.expected else None,
            reported=reported,
            made_ms=made_ms,
            reason=reason,
        )
    )
    if machine.phase in (VERIFYING, RESENDING):
        actions.append(
            _verify_record(machine.cmd, now_ms, outcome, machine.expected, reported)
        )
    return new


def _supersede(machine: Machine, now_ms: int, actions: list[Action]) -> None:
    actions.append(_verify_record(machine.cmd, now_ms, SUPERSEDED, machine.expected))
    if machine.phase == RESENDING:
        actions.append(CancelResend())
    actions.append(CancelPoll())


def _start_sending(
    machine: Machine,
    now_ms: int,
    cmd: str | None,
    event: str,
    actions: list[Action],
    first: tuple[str, str, int, bool] | None = None,
    code: str | None = None,
) -> Machine:
    new = Machine(
        phase=SENDING,
        cmd=cmd,
        sent=(first,) if first else (),
        fail_code=code if first is not None and not first[3] else None,
        busy_since=now_ms,
        last_request_t0=machine.last_request_t0,
    )
    actions.append(_record(machine, new, now_ms, event))
    return new


def _expected_of(
    sent: tuple[tuple[str, str, int, bool], ...],
) -> tuple[Expected | None, bool]:
    """The expected state from a sequence's requests, and whether its defining request succeeded.

    The defining request is the last speed (A04, not sleep) or Auto (A03 01) request; its final
    attempt decides (an earlier 500 retried with success is ok).
    """
    defining: tuple[str, str] | None = None
    for attr, value, _t0, _ok in sent:
        if (attr == AIRFLOW and value != AIRFLOW_SLEEP) or (
            attr == MODE and value == MODE_AUTO
        ):
            defining = (attr, value)
        elif attr == AIRFLOW or (attr == MODE and value != MODE_AUTO):
            defining = None  # a later sleep airflow or Manual-only replaces it
    if defining is None:
        return None, False
    attr, value = defining
    ok = [o for a, v, _t, o in sent if a == attr and v == value][-1]
    expected = Expected("auto") if attr == MODE else Expected("speed", value)
    return expected, ok


def _is_fixable(raw: Mapping[str, Any]) -> bool:
    """On, Manual at a speed (not sleep): what one resend can fix."""
    airflow = raw.get(AIRFLOW)
    return (
        raw.get(POWER) == ON
        and raw.get(MODE) == MODE_MANUAL
        and airflow is not None
        and airflow != AIRFLOW_SLEEP
    )


def step(
    machine: Machine, event: Event, now_ms: int, params: Params = DEFAULT_PARAMS
) -> tuple[Machine, list[Action]]:
    """Return the next state and the actions for one event."""
    actions: list[Action] = []
    phase = machine.phase

    if isinstance(event, Unload):
        if phase in BUSY:
            actions.append(CancelResend())
            actions.append(CancelPoll())
            new = Machine(last_request_t0=machine.last_request_t0)
            actions.append(_record(machine, new, now_ms, UNLOADED))
            return new, actions
        return machine, actions

    if isinstance(event, CommandStart):
        if event.intends and phase in (VERIFYING, RESENDING):
            # a newer power, mode or speed command takes over, even if its guards send nothing
            _supersede(machine, now_ms, actions)
            return _start_sending(
                machine, now_ms, event.cmd, SUPERSEDED, actions
            ), actions
        # Otherwise a command takes over the state only with its first request: one that sends
        # nothing (guards) leaves command_id, the outcome and the recorder alone
        return machine, actions

    if isinstance(event, Request):
        machine = replace(machine, last_request_t0=event.t0)
        if event.resend:
            return machine, actions  # judged at ResendDone
        attempt = (event.attr, event.value, event.t0, event.ok)
        if phase == SENDING and event.cmd == machine.cmd:
            return replace(
                machine,
                sent=(*machine.sent, attempt),
                fail_code=machine.fail_code if event.ok else event.code,
            ), actions
        if phase in (VERIFYING, RESENDING):
            if event.attr not in STATE_ATTRS:
                return machine, actions  # PlasmaWave-only: the verify goes on
            _supersede(machine, now_ms, actions)
            return (
                _start_sending(
                    machine, now_ms, event.cmd, SUPERSEDED, actions, attempt, event.code
                ),
                actions,
            )
        # idle or settled (or another command's request): a command that wasn't announced as
        # intending a state change, now sending
        return _start_sending(
            machine, now_ms, event.cmd, "command", actions, attempt, event.code
        ), actions

    if isinstance(event, CommandEnd):
        if phase != SENDING or event.cmd != machine.cmd:
            return machine, actions
        expected, ok = _expected_of(machine.sent)
        finals: dict[tuple[str, str], bool] = {}
        for attr, value, _t0, attempt_ok in machine.sent:
            finals[(attr, value)] = attempt_ok  # the last attempt decides
        any_failed = not all(finals.values())
        if expected is None:
            outcome = FAILED if any_failed else SENT
            reason = machine.fail_code if any_failed else None
            return _settle(machine, now_ms, "end", outcome, actions, reason=reason), actions
        if not ok:
            return _settle(
                replace(machine, expected=expected), now_ms, "end", FAILED, actions,
                reason=machine.fail_code,
            ), actions
        since = max(t0 for _a, _v, t0, _o in machine.sent)
        new = replace(
            machine,
            phase=VERIFYING,
            sent=(),
            expected=expected,
            since=since,
            resends_left=params.max_resends,
            last_seen=None,
            outcome=None,
        )
        actions.append(
            _record(machine, new, now_ms, "end", expected=expected.as_text())
        )
        actions.append(PollAfter(params.verify_poll_delay_s))
        return new, actions

    if isinstance(event, ResendDone):
        if phase != RESENDING:
            return machine, actions
        if event.sent and event.ok and event.t0 is not None:
            new = replace(
                machine,
                phase=VERIFYING,
                since=event.t0,
                resends_left=machine.resends_left - 1,
            )
            actions.append(
                _verify_record(
                    machine.cmd, now_ms, RESENT, machine.expected, machine.reported
                )
            )
            actions.append(_record(machine, new, now_ms, RESENT))
            actions.append(PollAfter(params.verify_poll_delay_s))
            return new, actions
        actions.append(
            _verify_record(
                machine.cmd, now_ms, RESEND_FAILED, machine.expected, machine.reported
            )
        )
        return _settle(machine, now_ms, RESEND_FAILED, NOT_APPLIED, actions), actions

    if isinstance(event, Poll):
        if phase != VERIFYING:
            return machine, actions
        assert machine.since is not None and machine.expected is not None
        # The window first: a report first seen after it is no longer the fork's to judge
        if now_ms - machine.since > params.verify_window_s * 1000:
            return _settle(machine, now_ms, "window", NO_REPORT, actions), actions
        creation = event.creation
        if not event.ok or creation is None:
            return machine, actions
        reference = max(machine.since, machine.last_request_t0 or machine.since)
        if creation <= reference:
            return machine, actions  # stale: made before the request
        if machine.last_seen is not None and creation <= machine.last_seen:
            return machine, actions  # already judged
        machine = replace(machine, last_seen=creation)
        raw = event.raw
        reported = (
            raw.get(AIRFLOW) if machine.expected.kind == "speed" else raw.get(MODE)
        )
        made_ms = creation - machine.since
        if machine.expected.matches(raw):
            return _settle(
                machine, now_ms, "report", CONFIRMED, actions, reported, made_ms
            ), actions
        if made_ms > params.drop_window_s * 1000:
            return _settle(
                machine, now_ms, "report", CHANGED, actions, reported, made_ms
            ), actions
        if _is_fixable(raw) and machine.resends_left > 0:
            new = replace(machine, phase=RESENDING, reported=reported)
            actions.append(
                _record(
                    machine,
                    new,
                    now_ms,
                    "report",
                    expected=machine.expected.as_text(),
                    reported=reported,
                    made_ms=made_ms,
                )
            )
            actions.append(QueueResend(machine.cmd, machine.expected))
            return new, actions
        return _settle(
            machine, now_ms, "report", NOT_APPLIED, actions, reported, made_ms
        ), actions

    return machine, actions


def is_busy(machine: Machine) -> bool:
    """Return True while a command is being sent, verified or resent."""
    return machine.phase in BUSY
