"""Replays of real command traces through the command state machine (command_state.step()).

tests/fixtures/traces.json holds 51 command windows recorded by forks beta.2 and beta.4 on four
purifiers, scrubbed: devices purifier_a..d, context ids cmd1.., all times relative to the window's
first request (creationTime included), no dates, names or signal strength.

- beta.2 (no verify yet): the three dropped speeds reach Resending; every other speed and every
  Auto command ends `confirmed`.
- beta.4: each recorded verify outcome is reproduced, except the `superseded` ones that no newer
  power/mode/speed request explains: beta.4 let the legacy automation's queued runs (which call
  winix.plasmawave_off every time and here sent nothing) cancel the verify. The machine keeps
  verifying through such a command, and those commands end `confirmed`.
"""

from collections import defaultdict
import json
from pathlib import Path

import pytest

from custom_components.winix import command_state as cs

WINDOWS = json.loads((Path(__file__).parent / "fixtures" / "traces.json").read_text())
P = cs.Params(
    verify_window_s=60, verify_poll_delay_s=5, drop_window_s=10, max_resends=1
)
BASE = 10**12  # relative times are placed here (the machine only compares them)


def _events(window: dict) -> list[tuple[int, int, cs.Event]]:
    """The window's records as (time, order, event): commands, requests (at their end), polls;
    and a PlasmaWave-only command from another context where a verify was superseded with no
    newer request (the legacy automation's queued run)."""
    records = window["records"]
    reqs = [r for r in records if r["type"] == "req"]
    events: list[tuple[int, int, cs.Event]] = []
    order = 0

    def add(at: int, event: cs.Event) -> None:
        nonlocal order
        order += 1
        events.append((BASE + at, order, event))

    by_cmd: dict[str, list[dict]] = defaultdict(list)
    for req in reqs:
        by_cmd[req["cmd"]].append(req)
    for cmd, cmd_reqs in by_cmd.items():
        add(cmd_reqs[0]["t0"] - 1, cs.CommandStart(cmd, intends=True))
        for req in cmd_reqs:
            add(
                req["t0"] + req["ms"],
                cs.Request(cmd, req["attr"], req["value"], BASE + req["t0"], req["ok"]),
            )
        last = cmd_reqs[-1]
        add(last["t0"] + last["ms"] + 1, cs.CommandEnd(cmd))
    for record in records:
        if record["type"] == "poll":
            creation = record.get("creation")
            add(
                record["t"],
                cs.Poll(
                    record["ok"],
                    None if creation is None else BASE + creation,
                    record.get("raw", {}),
                ),
            )
        elif record["type"] == "verify" and record["outcome"] == "superseded":
            explained = any(
                r["cmd"] != record["cmd"] and abs(r["t0"] - record["t"]) < 50
                for r in reqs
            )
            if not explained:
                add(record["t"], cs.CommandStart("queued-run", intends=False))
                add(record["t"] + 1, cs.CommandEnd("queued-run"))
    return sorted(events, key=lambda e: (e[0], e[1]))


def replay(window: dict) -> tuple[dict[str, list[str]], list[str]]:
    """Run a window; return the outcomes per command and the commands that reached Resending."""
    machine = cs.Machine()
    outcomes: dict[str, list[str]] = defaultdict(list)
    resending: list[str] = []
    for at, _order, event in _events(window):
        machine, actions = cs.step(machine, event, at, P)
        for action in actions:
            if isinstance(action, cs.Record) and action.data["type"] == "verify":
                outcomes[action.data["cmd"]].append(action.data["outcome"])
            elif isinstance(action, cs.Record) and "outcome" in action.data:
                if action.data["outcome"] in (cs.SENT, cs.FAILED):
                    outcomes[action.data["cmd"]].append(action.data["outcome"])
            elif isinstance(action, cs.QueueResend):
                resending.append(action.cmd)
                return outcomes, resending  # the recording has no resend to replay
    return outcomes, resending


def _kind(window: dict, cmd: str) -> str:
    reqs = [r for r in window["records"] if r["type"] == "req" and r["cmd"] == cmd]
    if any(r["attr"] == "A04" and r["value"] != "06" for r in reqs):
        return "speed"
    if any(r["attr"] == "A03" and r["value"] == "01" for r in reqs):
        return "auto"
    return "other"


BETA2 = [w for w in WINDOWS if w["fork"] == "beta.2"]
BETA4 = [w for w in WINDOWS if w["fork"] == "beta.4"]


def test_fixture_is_neutral() -> None:
    """Scrubbed: neutral device names and command ids, relative times only."""
    text = json.dumps(WINDOWS)
    assert {w["device"] for w in WINDOWS} <= {f"purifier_{c}" for c in "abcdefgh"}
    assert "rssi" not in text and "creationTime" not in text
    assert all(
        abs(r.get("t0", r.get("t", 0))) < 3_600_000
        for w in WINDOWS
        for r in w["records"]
    )
    assert len(BETA2) == 12 and len(BETA4) == 39


def test_beta2_drops_reach_resending_others_confirmed() -> None:
    resent = 0
    for window in BETA2:
        outcomes, resending = replay(window)
        for cmd in {r["cmd"] for r in window["records"] if r["type"] == "req"}:
            if cmd in resending:
                resent += 1
                assert _kind(window, cmd) == "speed"
            else:
                assert outcomes[cmd] == [cs.CONFIRMED], (
                    window["device"],
                    cmd,
                    outcomes,
                )
    assert (
        resent == 3
    )  # the three recorded drops (Manual · Low right after a speed from Auto)


@pytest.mark.parametrize("index", range(len(BETA4)))
def test_beta4_outcomes(index) -> None:
    window = BETA4[index]
    outcomes, resending = replay(window)
    assert resending == []  # beta.4's 2 s wait: no drop that night
    recorded = {
        r["cmd"]: r["outcome"] for r in window["records"] if r["type"] == "verify"
    }
    for cmd in {r["cmd"] for r in window["records"] if r["type"] == "req"}:
        kind = _kind(window, cmd)
        if cmd in recorded and recorded[cmd] == "superseded":
            at = next(
                r["t"]
                for r in window["records"]
                if r["type"] == "verify" and r["cmd"] == cmd
            )
            explained = any(
                r["type"] == "req" and r["cmd"] != cmd and abs(r["t0"] - at) < 50
                for r in window["records"]
            )
            if explained:  # a newer speed command: still superseded
                assert outcomes[cmd] == [cs.SUPERSEDED]
            else:  # the beta.4 bug: now verified through the queued run
                assert outcomes[cmd] == [cs.CONFIRMED], (cmd, outcomes)
        elif cmd in recorded:
            assert outcomes[cmd] == [recorded[cmd]], (cmd, outcomes, recorded)
        elif kind == "auto":
            assert outcomes[cmd] == [cs.CONFIRMED], (
                cmd,
                outcomes,
            )  # Auto is verified now
        else:
            assert outcomes[cmd] in ([cs.SENT], [cs.CONFIRMED]), (cmd, outcomes)


def test_beta4_superseded_fix_count() -> None:
    """How many beta.4 verifies the fix recovers (superseded with no newer request)."""
    recovered = 0
    for window in BETA4:
        outcomes, _ = replay(window)
        for record in window["records"]:
            if (
                record["type"] == "verify"
                and record["outcome"] == "superseded"
                and outcomes[record["cmd"]] == [cs.CONFIRMED]
            ):
                recovered += 1
    assert recovered == 9
