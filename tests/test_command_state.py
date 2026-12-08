"""The command state machine's transition table (command_state.py), one case per row, for a speed
and for Auto. Pure: no Home Assistant."""

from dataclasses import replace

import pytest

from custom_components.winix import command_state as cs

P = cs.Params(
    verify_window_s=60, verify_poll_delay_s=5, drop_window_s=10, max_resends=1
)
T = 1_000_000  # an arbitrary start time (ms)

SPEED = [("A03", "02"), ("A04", "02")]  # Manual, medium
AUTO = [("A03", "01"), ("A07", "0")]  # Auto (PlasmaWave off)
MEDIUM = {"A02": "1", "A03": "02", "A04": "02"}
LOW = {"A02": "1", "A03": "02", "A04": "01"}
AUTO_SLEEP = {"A02": "1", "A03": "01", "A04": "06"}
MANUAL_SLEEP = {"A02": "1", "A03": "02", "A04": "06"}
OFF = {"A02": "0", "A03": "02", "A04": "02"}
EXPECTED_OF = {"speed": MEDIUM, "auto": AUTO_SLEEP}
REQUESTS_OF = {"speed": SPEED, "auto": AUTO}


def run(machine, events, now=T):
    """Step through events (each (event, now)); return the machine and all actions."""
    actions = []
    for event, at in events:
        machine, new = cs.step(machine, event, at, P)
        actions += new
    return machine, actions


def send(cmd, requests, at=T, ok=True, intends=True, fail_last=False):
    """The events of one command sequence: start, its requests (100 ms apart), end."""
    events = [(cs.CommandStart(cmd, intends), at)]
    for index, (attr, value) in enumerate(requests):
        good = ok and not (fail_last and index == len(requests) - 1)
        events.append(
            (cs.Request(cmd, attr, value, at + 100 * index, good), at + 100 * index)
        )
    events.append((cs.CommandEnd(cmd), at + 100 * len(requests)))
    return events


def verifying(kind="speed", cmd="c1"):
    """A machine verifying a command of this kind; and the last request's start."""
    machine, _ = run(cs.Machine(), send(cmd, REQUESTS_OF[kind]))
    assert machine.phase == cs.VERIFYING
    return machine, machine.since


def outcomes(actions):
    return [
        a.data["outcome"]
        for a in actions
        if isinstance(a, cs.Record)
        and "outcome" in a.data
        and a.data["type"] == "state"
    ]


def verify_records(actions):
    return [
        a.data["outcome"]
        for a in actions
        if isinstance(a, cs.Record) and a.data["type"] == "verify"
    ]


# --- Idle / Settled + command; polls outside Verifying ------------------------------------------


@pytest.mark.parametrize("phase", [cs.IDLE, cs.SETTLED])
def test_command_takes_over_at_its_first_request(phase) -> None:
    """In Idle or Settled a command takes the state (and command_id) only with its first request."""
    start = cs.Machine(
        phase=phase, cmd="old", outcome=cs.CONFIRMED if phase == cs.SETTLED else None
    )
    machine, actions = cs.step(start, cs.CommandStart("c1"), T, P)
    assert (machine, actions) == (start, [])
    machine, actions = cs.step(
        machine, cs.Request("c1", "A03", "02", T, True), T + 200, P
    )
    assert (machine.phase, machine.cmd) == (cs.SENDING, "c1")
    assert actions[0].data["to"] == cs.SENDING


@pytest.mark.parametrize("phase", [cs.IDLE, cs.SETTLED])
def test_command_that_sends_nothing_changes_nothing(phase) -> None:
    """A fan action whose guards skip every request: no new command_id, no `sent`, no row."""
    start = cs.Machine(
        phase=phase, cmd="old", outcome=cs.CONFIRMED if phase == cs.SETTLED else None
    )
    machine, actions = run(
        start, [(cs.CommandStart("c1"), T), (cs.CommandEnd("c1"), T + 10)]
    )
    assert (machine, actions) == (start, [])


@pytest.mark.parametrize("phase", [cs.IDLE, cs.SETTLED, cs.SENDING])
def test_polls_outside_verifying_change_nothing(phase) -> None:
    machine = cs.Machine(phase=phase, cmd="c1")
    assert cs.step(machine, cs.Poll(True, T, MEDIUM), T, P) == (machine, [])


def test_resending_poll_changes_nothing() -> None:
    machine = cs.Machine(
        phase=cs.RESENDING, cmd="c1", expected=cs.Expected("speed", "02"), since=T
    )
    assert cs.step(machine, cs.Poll(True, T + 500, LOW), T + 1000, P) == (machine, [])


# --- Sending + end ------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_sent_ok_goes_verifying_with_an_extra_poll(kind) -> None:
    machine, actions = run(cs.Machine(), send("c1", REQUESTS_OF[kind]))
    assert machine.phase == cs.VERIFYING
    assert machine.expected == (
        cs.Expected("speed", "02") if kind == "speed" else cs.Expected("auto")
    )
    assert machine.since == T + 100  # the last request's start
    assert machine.resends_left == 1
    assert cs.PollAfter(5) in actions


def test_speed_ok_then_later_request_failed_still_verifies() -> None:
    requests = [*SPEED, ("A07", "0")]
    machine, _ = run(cs.Machine(), send("c1", requests, fail_last=True))
    assert machine.phase == cs.VERIFYING


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_defining_request_failed(kind) -> None:
    requests = SPEED if kind == "speed" else [("A03", "01")]
    machine, _ = run(cs.Machine(), send("c1", requests, fail_last=True))
    assert (machine.phase, machine.outcome) == (cs.SETTLED, cs.FAILED)


def test_retried_request_that_succeeded_is_ok() -> None:
    events = [
        (cs.CommandStart("c1"), T),
        (cs.Request("c1", "A03", "02", T, True), T),
        (cs.Request("c1", "A04", "02", T + 100, False), T + 100),  # 503
        (cs.Request("c1", "A04", "02", T + 1200, True), T + 1200),  # retried: ok
        (cs.CommandEnd("c1"), T + 1500),
    ]
    machine, _ = run(cs.Machine(), events)
    assert machine.phase == cs.VERIFYING
    assert machine.since == T + 1200


@pytest.mark.parametrize(
    "requests",
    [
        [("A02", "0")],  # off
        [("A07", "0")],  # PlasmaWave
        [("A04", "06")],  # sleep airflow
        [("A03", "02"), ("A04", "06")],  # Manual + sleep
        [("A03", "02")],  # Manual only
    ],
)
def test_nothing_to_verify_is_sent(requests) -> None:
    machine, actions = run(cs.Machine(), send("c1", requests))
    assert (machine.phase, machine.outcome) == (cs.SETTLED, cs.SENT)
    assert not any(isinstance(a, cs.PollAfter) for a in actions)


def test_earlier_request_failed_is_failed() -> None:
    machine, _ = run(cs.Machine(), send("c1", [("A03", "02")], ok=False))
    assert machine.outcome == cs.FAILED


# --- superseding --------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["speed", "auto"])
@pytest.mark.parametrize("same_context", [True, False])
def test_newer_state_command_supersedes(kind, same_context) -> None:
    machine, _ = verifying(kind)
    cmd = "c1" if same_context else "c2"
    machine, actions = cs.step(machine, cs.CommandStart(cmd, True), T + 2000, P)
    assert (machine.phase, machine.cmd) == (cs.SENDING, cmd)
    assert verify_records(actions) == [cs.SUPERSEDED]
    assert cs.CancelPoll() in actions


def test_superseding_a_resend_drops_it() -> None:
    machine = cs.Machine(
        phase=cs.RESENDING, cmd="c1", expected=cs.Expected("speed", "02"), since=T
    )
    machine, actions = cs.step(machine, cs.CommandStart("c2", True), T + 2000, P)
    assert machine.phase == cs.SENDING
    assert cs.CancelResend() in actions


@pytest.mark.parametrize("attr", ["A02", "A03", "A04"])
def test_state_request_supersedes(attr) -> None:
    machine, _ = verifying()
    machine, actions = cs.step(
        machine, cs.Request("c9", attr, "01", T + 3000, True), T + 3000, P
    )
    assert (machine.phase, machine.cmd) == (cs.SENDING, "c9")
    assert verify_records(actions) == [cs.SUPERSEDED]


@pytest.mark.parametrize("same_context", [True, False])
def test_plasmawave_only_command_keeps_the_verify(same_context) -> None:
    """The fix for the beta.4 superseded verifies: a PlasmaWave-only command (even one that
    sends nothing, from another context) doesn't cancel the check."""
    machine, _ = verifying()
    cmd = "c1" if same_context else "c2"
    events = [
        (cs.CommandStart(cmd, intends=False), T + 2000),
        (cs.CommandEnd(cmd), T + 2010),
    ]
    after, actions = run(machine, events)
    assert after == machine
    assert actions == []
    # ... also when it does send PlasmaWave
    events = send(cmd, [("A07", "0")], at=T + 2000, intends=False)
    after, actions = run(machine, events)
    assert after.phase == cs.VERIFYING
    assert verify_records(actions) == []


# --- Verifying + poll ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_window_passed_is_no_report_before_reading(kind) -> None:
    machine, since = verifying(kind)
    # a fresh report showing the expected state, but first seen after the window
    machine, _ = cs.step(
        machine, cs.Poll(True, since + 1000, EXPECTED_OF[kind]), since + 60_001, P
    )
    assert machine.outcome == cs.NO_REPORT


def test_failed_poll_after_the_window_is_no_report() -> None:
    machine, since = verifying()
    machine, _ = cs.step(machine, cs.Poll(False), since + 61_000, P)
    assert machine.outcome == cs.NO_REPORT


@pytest.mark.parametrize(
    "poll",
    [
        cs.Poll(False),  # failed
        cs.Poll(True, T - 5000, LOW),  # stale: made before the request
        cs.Poll(True, None, LOW),  # no report time
    ],
)
def test_unusable_polls_change_nothing(poll) -> None:
    machine, since = verifying()
    assert cs.step(machine, poll, since + 5000, P) == (machine, [])


def test_report_judged_once() -> None:
    machine, since = verifying()
    machine, _ = cs.step(machine, cs.Poll(True, since + 500, LOW), since + 5000, P)
    assert machine.phase == cs.RESENDING
    machine = replace(machine, phase=cs.VERIFYING)  # as if back, same report seen again
    assert cs.step(machine, cs.Poll(True, since + 500, LOW), since + 6000, P)[1] == []


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_fresh_expected_is_confirmed(kind) -> None:
    machine, since = verifying(kind)
    machine, actions = cs.step(
        machine, cs.Poll(True, since + 800, EXPECTED_OF[kind]), since + 5000, P
    )
    assert machine.outcome == cs.CONFIRMED
    assert verify_records(actions) == [cs.CONFIRMED]


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_fresh_wrong_made_late_is_changed(kind) -> None:
    machine, since = verifying(kind)
    machine, actions = cs.step(
        machine,
        cs.Poll(True, since + 10_001, LOW if kind == "auto" else MANUAL_SLEEP),
        since + 30_000,
        P,
    )
    assert machine.outcome == cs.CHANGED
    assert not any(isinstance(a, cs.QueueResend) for a in actions)


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_fresh_wrong_early_fixable_queues_a_resend(kind) -> None:
    machine, since = verifying(kind)
    report = LOW if kind == "speed" else MEDIUM  # Manual at another speed
    machine, actions = cs.step(
        machine, cs.Poll(True, since + 500, report), since + 5000, P
    )
    assert machine.phase == cs.RESENDING
    assert cs.QueueResend("c1", machine.expected) in actions


@pytest.mark.parametrize(
    ("kind", "report"),
    [
        ("speed", OFF),
        ("speed", MANUAL_SLEEP),
        ("speed", AUTO_SLEEP),  # Auto after a speed
        ("auto", OFF),
        ("auto", MANUAL_SLEEP),
    ],
)
def test_fresh_wrong_early_not_fixable_is_not_applied(kind, report) -> None:
    machine, since = verifying(kind)
    machine, actions = cs.step(
        machine, cs.Poll(True, since + 500, report), since + 5000, P
    )
    assert machine.outcome == cs.NOT_APPLIED
    assert not any(isinstance(a, cs.QueueResend) for a in actions)


def test_wrong_early_with_no_resend_left_is_not_applied() -> None:
    machine, since = verifying()
    machine = replace(machine, resends_left=0)
    machine, _ = cs.step(machine, cs.Poll(True, since + 500, LOW), since + 5000, P)
    assert machine.outcome == cs.NOT_APPLIED


# --- Resending ----------------------------------------------------------------------------------


def resending(kind="speed"):
    machine, since = verifying(kind)
    report = LOW if kind == "speed" else MEDIUM
    machine, _ = cs.step(machine, cs.Poll(True, since + 500, report), since + 5000, P)
    return machine, since


@pytest.mark.parametrize("kind", ["speed", "auto"])
def test_resend_ok_verifies_once_more(kind) -> None:
    machine, since = resending(kind)
    machine, actions = cs.step(
        machine, cs.ResendDone(True, True, since + 6000), since + 6300, P
    )
    assert machine.phase == cs.VERIFYING
    assert machine.resends_left == 0
    assert machine.since == since + 6000
    assert cs.PollAfter(5) in actions
    assert verify_records(actions) == [cs.RESENT]
    # ... and a second wrong report is not_applied (no second resend)
    report = LOW if kind == "speed" else MEDIUM
    machine, actions = cs.step(
        machine, cs.Poll(True, since + 6500, report), since + 11_000, P
    )
    assert machine.outcome == cs.NOT_APPLIED


@pytest.mark.parametrize("done", [cs.ResendDone(True, False, T), cs.ResendDone(False)])
def test_resend_failed_or_never_sent_is_not_applied(done) -> None:
    machine, since = resending()
    machine, actions = cs.step(machine, done, since + 6000, P)
    assert machine.outcome == cs.NOT_APPLIED
    assert verify_records(actions) == [cs.RESEND_FAILED, cs.NOT_APPLIED]


def test_resend_request_itself_doesnt_supersede() -> None:
    machine, since = resending()
    after, actions = cs.step(
        machine,
        cs.Request(None, "A04", "02", since + 6000, True, resend=True),
        since + 6000,
        P,
    )
    assert after.phase == cs.RESENDING
    assert actions == []


# --- unload -------------------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ["verifying", "resending"])
def test_unload_cancels(phase) -> None:
    machine, _ = verifying() if phase == "verifying" else resending()
    machine, actions = cs.step(machine, cs.Unload(), T + 9000, P)
    assert machine.phase == cs.IDLE
    assert cs.CancelResend() in actions and cs.CancelPoll() in actions
    assert actions[-1].data["event"] == cs.UNLOADED


def test_every_outcome_names_its_command() -> None:
    machine, since = verifying(cmd="ctx-42")
    _, actions = cs.step(machine, cs.Poll(True, since + 800, MEDIUM), since + 5000, P)
    records = [a.data for a in actions if isinstance(a, cs.Record)]
    assert all(r["cmd"] == "ctx-42" for r in records)
