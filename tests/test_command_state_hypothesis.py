"""Property tests (Hypothesis) of the command state machine.

1. `PureMachine`: command_state.step() driven against tests/fake_cloud.py's PurifierModel (thousands of
   steps): commands of every kind, polls, time passing, cloud failures, changes at the unit, Winix
   Auto changing its own speed, late and stale reports.
2. `WrapperMachine`: the device wrapper itself (real driver, fake cloud, no Home Assistant), smaller.

Invariants: at most MAX_RESENDS resends per command, and none after a later power/mode/speed command,
over Sleep or off, or over a change made after DROP_WINDOW_S; at most one outcome per command and,
once things settle, exactly one (or `superseded`); `confirmed` only when the purifier holds the
expected state; never busy without a pending poll or resend; settled within FORK_BUSY_MAX_S.
"""

import asyncio
from collections import Counter, defaultdict
import logging

from freezegun import freeze_time
from hypothesis import HealthCheck, settings, strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)

from custom_components.winix import command_state as cs, device_wrapper as dw

from .fake_cloud import FakeWinixCloud, PurifierModel, purifier_stub  # noqa: TID251

P = cs.Params(
    verify_window_s=60, verify_poll_delay_s=5, drop_window_s=10, max_resends=1
)
FORK_BUSY_MAX_MS = 240_000
POLL_MS = 30_000
SPEEDS = {"low": "01", "medium": "02", "high": "03", "turbo": "05"}
KINDS = [*SPEEDS, "auto", "sleep", "off", "plasma", "manual"]


def _plan(kind: str, attrs: dict[str, str]) -> list[tuple[str, str]]:
    """The requests of a command (as the wrapper sends them); "wait" is the mode-switch wait."""
    power = [] if attrs.get("A02") == "1" else [("A02", "1")]
    if kind in SPEEDS:
        switching = bool(power) or attrs.get("A03") != "02" or attrs.get("A04") == "06"
        return [
            *power,
            ("A03", "02"),
            *([("wait", "")] if switching else []),
            ("A04", SPEEDS[kind]),
        ]
    return {
        "auto": [*power, ("A03", "01"), ("A07", "0")],
        "sleep": [*power, ("A04", "06")],
        "off": [("A02", "0")],
        "plasma": [("A07", "0")],
        "manual": [*power, ("A03", "02")],
    }[kind]


class PureMachine(RuleBasedStateMachine):
    """step() against the purifier model."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 1_000_000_000
        self.model = PurifierModel(clock=lambda: self.now)
        self.machine = cs.Machine()
        self.count = 0
        self.next_poll = self.now + POLL_MS
        self.extra_poll: int | None = None
        self.fail_next = False
        self.outcomes: dict[str, list[str]] = defaultdict(list)
        self.superseded: set[str] = set()
        self.started: set[str] = set()
        self.resends: Counter[str] = Counter()
        self.latest_state_cmd: str | None = None
        self.external_at: list[int] = []
        self.last_poll: tuple[int | None, dict] | None = None

    @initialize(
        switch_ms=st.sampled_from([0, 800, 3000]),
        report_delay_ms=st.integers(100, 3000),
        visible_delay_ms=st.sampled_from([0, 1500, 20_000, 45_000]),
    )
    def setup_model(self, switch_ms, report_delay_ms, visible_delay_ms) -> None:
        self.model.switch_ms = switch_ms
        self.model.report_delay_ms = report_delay_ms
        self.model.visible_delay_ms = visible_delay_ms

    # --- stepping ---------------------------------------------------------------------------

    def apply(self, event: cs.Event) -> None:
        before = self.machine
        self.machine, actions = cs.step(self.machine, event, self.now, P)
        for action in actions:
            if isinstance(action, cs.Record):
                data = action.data
                if data["type"] == "state" and data["to"] == cs.SENDING:
                    self.started.add(data["cmd"])
                if data["type"] == "state" and "outcome" in data:
                    self.outcomes[data["cmd"]].append(data["outcome"])
                    if data["outcome"] == cs.CONFIRMED:
                        self._check_confirmed(before)
                if data["type"] == "verify" and data["outcome"] == cs.SUPERSEDED:
                    self.superseded.add(data["cmd"])
            elif isinstance(action, cs.PollAfter):
                self.extra_poll = self.now + int(action.seconds * 1000)
            elif isinstance(action, cs.CancelPoll):
                self.extra_poll = None
            elif isinstance(action, cs.QueueResend):
                self._check_resend_decision(before, event, action)
                self._resend(action)

    def _check_confirmed(self, before: cs.Machine) -> None:
        made, raw = self.last_poll
        assert before.expected.matches(raw)
        if not any(at >= made - self.model.report_delay_ms for at in self.external_at):
            assert before.expected.matches(self.model.attrs), (
                self.model.attrs,
                before.expected,
            )

    def _check_resend_decision(self, before: cs.Machine, event, action) -> None:
        assert isinstance(event, cs.Poll)
        raw = event.raw
        assert (
            raw.get("A02") == "1" and raw.get("A03") == "02"
        )  # never over off or Auto
        assert raw.get("A04") not in (None, "06")  # never over Sleep
        assert (
            event.creation - before.since <= P.drop_window_s * 1000
        )  # never over a change
        assert action.cmd == self.latest_state_cmd  # never after a later state command

    def _resend(self, action: cs.QueueResend) -> None:
        if self.machine.phase != cs.RESENDING or self.machine.cmd != action.cmd:
            self.apply(cs.ResendDone(False))
            return
        attr, value = (
            ("A03", "01")
            if action.expected.kind == "auto"
            else ("A04", action.expected.code)
        )
        t0 = self.now
        ok = not self.fail_next
        self.fail_next = False
        if ok:
            self.model.command(attr, value)
            self.resends[action.cmd] += 1
        self.now += 300
        self.apply(cs.Request(None, attr, value, t0, ok, resend=True))
        self.apply(cs.ResendDone(True, ok, t0))

    def _poll(self) -> None:
        made, attrs = self.model.visible()
        self.last_poll = (made, dict(attrs))
        self.apply(cs.Poll(True, made, dict(attrs)))

    # --- rules --------------------------------------------------------------------------------

    @rule(kind=st.sampled_from(KINDS))
    def command(self, kind: str) -> None:
        self.count += 1
        cmd = f"c{self.count}"
        intends = kind != "plasma"
        if intends:
            self.latest_state_cmd = cmd
        self.apply(cs.CommandStart(cmd, intends))
        for attr, value in _plan(kind, self.model.attrs):
            if attr == "wait":
                self.now += 2000
                continue
            t0 = self.now
            ok = not self.fail_next
            self.fail_next = False
            if ok:
                self.model.command(attr, value)
            self.now += 300
            self.apply(cs.Request(cmd, attr, value, t0, ok))
            if not ok:
                break
        self.apply(cs.CommandEnd(cmd))

    @rule(seconds=st.integers(1, 120))
    def time_passes(self, seconds: int) -> None:
        target = self.now + seconds * 1000
        while True:
            due = [
                t
                for t in (self.next_poll, self.extra_poll)
                if t is not None and t <= target
            ]
            if not due:
                break
            self.now = max(self.now, min(due))
            if self.extra_poll is not None and self.extra_poll <= self.now:
                self.extra_poll = None
                self._poll()
            if self.next_poll <= self.now:
                self.next_poll += POLL_MS
                self._poll()
        self.now = target

    @rule()
    def poll_now(self) -> None:
        self._poll()

    @rule()
    def poll_fails(self) -> None:
        self.apply(cs.Poll(False))

    @rule()
    def cloud_fails_next_request(self) -> None:
        self.fail_next = True

    @rule(
        change=st.sampled_from(
            [
                {"A03": "02", "A04": "03"},
                {"A03": "02", "A04": "06"},
                {"A03": "01"},
                {"A02": "0"},
                {"A02": "1"},
            ]
        )
    )
    def change_at_the_unit(self, change) -> None:
        self.model.unit_change(**change)
        self.external_at.append(self.now)

    @rule(
        seconds=st.integers(1, 50),
        change=st.sampled_from(
            [{"A03": "02", "A04": "03"}, {"A03": "02", "A04": "01"}]
        ),
    )
    def change_then_poll(self, seconds, change) -> None:
        """A change at the unit some seconds after the last command, then a poll (a late cloud:
        no regular poll in between)."""
        self.now += seconds * 1000
        self.model.unit_change(**change)
        self.external_at.append(self.now)
        self.now += self.model.report_delay_ms + self.model.visible_delay_ms
        self._poll()

    @rule(code=st.sampled_from(["01", "02", "03", "06"]))
    def winix_auto_changes_speed(self, code) -> None:
        self.model.auto_speed(code)
        self.external_at.append(self.now)

    @rule()
    def routine_report(self) -> None:
        self.model.routine_report()

    # --- invariants ---------------------------------------------------------------------------

    @invariant()
    def at_most_one_outcome_per_command(self) -> None:
        assert all(len(v) <= 1 for v in self.outcomes.values()), dict(self.outcomes)

    @invariant()
    def at_most_max_resends(self) -> None:
        assert all(n <= P.max_resends for n in self.resends.values())

    @invariant()
    def never_left_sending_or_resending(self) -> None:
        # a sequence and a resend run to their end within one rule: busy means verifying,
        # which the regular polls (and the extra poll) always end
        assert self.machine.phase not in (cs.SENDING, cs.RESENDING)

    @invariant()
    def settled_in_time(self) -> None:
        if self.machine.phase in cs.BUSY and self.machine.busy_since is not None:
            assert self.now - self.machine.busy_since <= FORK_BUSY_MAX_MS

    def teardown(self) -> None:
        self.time_passes(FORK_BUSY_MAX_MS // 1000)
        assert self.machine.phase not in cs.BUSY
        for cmd in self.started:
            ends = len(self.outcomes[cmd]) + (cmd in self.superseded)
            assert ends == 1, (cmd, self.outcomes[cmd], cmd in self.superseded)


PureMachine.TestCase.settings = settings(
    max_examples=400,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestPureMachine = PureMachine.TestCase


# --- the wrapper itself ------------------------------------------------------------------------


class WrapperMachine(RuleBasedStateMachine):
    """WinixDeviceWrapper with its real driver against the fake cloud and purifier model."""

    def __init__(self) -> None:
        super().__init__()
        self.freezer = freeze_time("2030-01-01T00:00:00+00:00")
        self.clock = self.freezer.start()
        self.loop = asyncio.new_event_loop()
        self.cloud = FakeWinixCloud()
        self.cloud.add_device("dev", A21="1")
        self.model = PurifierModel()  # the frozen clock
        self.cloud.models["dev"] = self.model
        self.wrapper = dw.WinixDeviceWrapper(
            self.cloud,
            purifier_stub("dev", "Room A", "aa0000000001"),
            logging.getLogger("x"),
            "id",
        )
        self.count = 0
        self.latest_state_cmd: str | None = None
        self.run(self.wrapper.update())

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def settle_tasks(self) -> None:
        for _ in range(5):
            task = self.wrapper._resend_task  # noqa: SLF001
            if task is not None and not task.done():
                self.run(task)
            self.run(asyncio.sleep(0))

    def command(self, func, intends: bool) -> None:
        self.count += 1
        cmd = f"c{self.count}"
        if intends:
            self.latest_state_cmd = cmd
        wrapper = self.wrapper
        try:
            self.run(
                dw.async_run_exclusive(
                    wrapper.command_lock,
                    func,
                    trace=wrapper.trace,
                    cmd=cmd,
                    on_start=lambda: wrapper.command_started(cmd, intends),
                    on_end=lambda: wrapper.command_finished(cmd),
                )
            )
        except Exception:  # noqa: BLE001
            pass

    @rule(speed=st.sampled_from(list(SPEEDS)))
    def set_speed(self, speed) -> None:
        self.command(lambda: self.wrapper.async_set_speed(speed), True)

    @rule()
    def set_auto(self) -> None:
        self.command(
            lambda: self.wrapper.async_set_state(mode="auto", plasmawave=False), True
        )

    @rule()
    def sleep(self) -> None:
        self.command(self.wrapper.async_sleep, True)

    @rule()
    def plasmawave_off(self) -> None:
        self.command(self.wrapper.async_plasmawave_off, False)

    @rule(seconds=st.sampled_from([1, 5, 30, 61]))
    def poll_after(self, seconds) -> None:
        self.clock.tick(seconds)
        try:
            self.run(self.wrapper.update())
        except Exception:  # noqa: BLE001
            pass
        self.settle_tasks()

    @rule(
        change=st.sampled_from(
            [{"A03": "02", "A04": "01"}, {"A04": "06"}, {"A02": "0"}]
        )
    )
    def change_at_the_unit(self, change) -> None:
        self.model.unit_change(**change)

    @rule()
    def switch_drops_speeds(self) -> None:
        self.model.switch_ms = 3000

    def records(self, kind: str) -> list[dict]:
        return [r for r in self.wrapper.trace.ring if r["type"] == kind]

    @invariant()
    def at_most_one_resend_per_command(self) -> None:
        resends = Counter(r["cmd"] for r in self.records("req") if r.get("resend"))
        assert all(n <= P.max_resends for n in resends.values()), resends

    @invariant()
    def resend_only_for_the_command_in_progress(self) -> None:
        """A resend is never sent after a newer command took over (superseded)."""
        current = None
        for r in self.wrapper.trace.ring:
            if r["type"] == "state" and r["to"] == cs.SENDING:
                current = r["cmd"]
            if r["type"] == "req" and r.get("resend"):
                assert r["cmd"] == current, (r["cmd"], current)

    @invariant()
    def at_most_one_outcome_per_command(self) -> None:
        outcomes = Counter(r["cmd"] for r in self.records("state") if "outcome" in r)
        assert all(n <= 1 for n in outcomes.values()), outcomes

    def teardown(self) -> None:
        self.wrapper.unload()
        self.loop.close()
        self.freezer.stop()


WrapperMachine.TestCase.settings = settings(
    max_examples=60,
    stateful_step_count=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestWrapperMachine = WrapperMachine.TestCase
