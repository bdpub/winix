"""Command trace tests against the fake Winix cloud: request and poll records, the event, diagnostics,
and the fan's state_source / reports_since_command attributes."""

from datetime import timedelta
import json
from pathlib import Path

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.winix.const import WINIX_DOMAIN
from custom_components.winix.diagnostics import async_get_config_entry_diagnostics
from custom_components.winix.trace import EVENT_MAX_BYTES, EVENT_TYPE, RING_SIZE
from homeassistant.components.fan import ATTR_PERCENTAGE, DOMAIN as FAN_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Context, HomeAssistant

from .fake_cloud import (  # noqa: TID251
    FakeWinixCloud,
    Rule,
    purifier_stub,
    setup_with_cloud,
)

LIVING = "dev_living"
BED = "dev_bed"
FAN_LIVING = "fan.winix_living_room"
IDENTITY = "identity"  # the identity id setup_with_cloud hands the driver (part of control URLs)

# The running version, from the integration's manifest
VERSION = json.loads(
    (Path(__file__).parent.parent / "custom_components/winix/manifest.json").read_text()
)["version"]

START = "2026-12-06T08:11:04.155+00:00"
START_MS = 1796544664155
CREATED_MS = 1796544600000  # the fake cloud's initial creationTime: 08:10:00.000


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Don't wait a real second before the 500/503 retry."""
    monkeypatch.setattr("custom_components.winix.driver.RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeWinixCloud:
    """Two purifiers in Winix's own Auto at sleep airflow (dark room), PlasmaWave off."""
    fake = FakeWinixCloud()
    for device in (LIVING, BED):
        fake.add_device(
            device, A02="1", A03="01", A04="06", A05="01", A07="0", S14="3", A21="1257"
        )
    return fake


@pytest.fixture
async def entry(
    hass: HomeAssistant,
    cloud: FakeWinixCloud,
    freezer: FrozenDateTimeFactory,
    enable_custom_integrations,
):
    """Set up at a fixed time, then forget the setup requests."""
    freezer.move_to(START)
    config_entry = await setup_with_cloud(
        hass,
        cloud,
        [
            purifier_stub(LIVING, "Living Room", "aa0000000001"),
            purifier_stub(BED, "Bedroom", "aa0000000002"),
        ],
    )
    cloud.requests.clear()
    return config_entry


def living(entry):
    """Return the living room's device wrapper."""
    return next(
        w
        for w in entry.runtime_data.get_device_wrappers()
        if w.device_stub.id == LIVING
    )


async def set_percentage(
    hass: HomeAssistant, percentage: int, context: Context
) -> None:
    """A person's (or automation's) fan.set_percentage."""
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_percentage",
        {ATTR_ENTITY_ID: FAN_LIVING, ATTR_PERCENTAGE: percentage},
        blocking=True,
        context=context,
    )


def requests(trace) -> list[dict]:
    """Return the request records in the ring."""
    return [r for r in trace.ring if r["type"] == "req"]


async def test_command_records_requests_then_polls(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """One record per cloud request under the call's context id; then polls with raw attributes."""
    trace = living(entry).trace
    context = Context()

    await set_percentage(hass, 75, context)

    # Already on: mode then airflow (no power-on, beta.4)
    assert requests(trace) == [
        {
            "type": "req",
            "cmd": context.id,
            "seq": 1,
            "attr": "A03",
            "value": "02",
            "t0": START_MS,
            "ms": 0,
            "result": "ok",
            "http": 200,
            "code": "S100",
        },
        {
            "type": "req",
            "cmd": context.id,
            "seq": 2,
            "attr": "A04",
            "value": "03",
            "t0": START_MS,
            "ms": 0,
            "result": "ok",
            "http": 200,
            "code": "S100",
        },
    ]

    # The unit reports 6.363 s later, at Low (the case under investigation)
    freezer.tick(timedelta(seconds=6.363))
    cloud.attributes[LIVING]["A04"] = "01"
    cloud.creation_time[LIVING] = START_MS + 5000
    await entry.runtime_data.async_refresh()

    poll = [r for r in trace.ring if r["type"] == "poll"][-1]
    assert poll == {
        "type": "poll",
        "t": START_MS + 6363,
        "raw": {
            "A02": "1",
            "A03": "02",
            "A04": "01",
            "A07": "0",
            "A05": "01",
            "S14": "3",
        },
        "creationTime": START_MS + 5000,
        "connected": True,
        "age_ms": 1363,
        "rssi": "-55",
    }


async def test_set_state_and_legacy_service_traced_under_their_call(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """winix.set_state and winix.plasmawave_on are traced under their own call's context id."""
    trace = living(entry).trace
    ours, legacy = Context(), Context()

    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN_LIVING, "mode": "manual", "airflow": "medium"},
        blocking=True,
        context=ours,
    )
    await hass.services.async_call(
        WINIX_DOMAIN,
        "plasmawave_on",
        {ATTR_ENTITY_ID: FAN_LIVING},
        blocking=True,
        context=legacy,
    )

    # seq counts per device, so every request record is unique
    assert [(r["cmd"], r["seq"], r["attr"]) for r in requests(trace)] == [
        (ours.id, 1, "A03"),
        (ours.id, 2, "A04"),
        (legacy.id, 3, "A07"),
    ]


async def test_failed_request_and_retry_recorded(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Each attempt is its own record, with its HTTP result."""
    cloud.rules.append(Rule(lambda r: r.kind == "ctrl" and r.attr == "A04", status=503))
    trace = living(entry).trace

    await set_percentage(hass, 50, Context())

    assert [(r["seq"], r["attr"], r["result"], r["http"]) for r in requests(trace)] == [
        (1, "A03", "ok", 200),
        (2, "A04", "http_503", 503),
        (3, "A04", "ok", 200),
    ]


async def test_event_fires_once_per_window(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """One winix_command_trace event, 5 min after the last request, with the whole window."""
    events = async_capture_events(hass, EVENT_TYPE)
    manager = entry.runtime_data
    first, second = Context(), Context()

    await set_percentage(hass, 75, first)
    for _ in range(4):  # 4 polls, 30 s apart
        freezer.tick(timedelta(seconds=30))
        await manager.async_refresh()
    await set_percentage(hass, 100, second)  # a second command extends the window
    for _ in range(9):  # 4.5 min of polls after the last request: still open
        freezer.tick(timedelta(seconds=30))
        await manager.async_refresh()
    assert events == []

    freezer.tick(timedelta(seconds=31))
    await (
        manager.async_refresh()
    )  # the first poll 5 min after the last request closes it
    for _ in range(3):
        freezer.tick(timedelta(seconds=30))
        await manager.async_refresh()

    assert len(events) == 1
    data = events[0].data
    assert data["entity_id"] == FAN_LIVING
    assert data["device"] == "Living Room"
    assert data["cmds"] == [first.id, second.id]
    assert data["closed_by"] == "window"
    assert data["v"] == VERSION
    assert data["start"] == START_MS
    assert data["dropped"] == 0
    # The state before: Auto at sleep airflow, from the setup poll
    assert data["before"]["raw"]["A03"] == "01"
    assert data["before"]["raw"]["A04"] == "06"
    kinds = [r["type"] for r in data["records"]]
    # requests and polls in order; the command state machine adds one extra poll after a
    # verified request (VERIFY_POLL_DELAY_S), which fires here as the frozen clock moves on
    seq = [k for k in kinds if k not in ("verify", "state")]
    first_poll_run = seq[2 : seq.index("req", 2)]
    assert seq[:2] == ["req", "req"]
    assert set(first_poll_run) == {"poll"} and len(first_poll_run) in (4, 5)
    assert seq.count("req") == 4
    assert set(seq) == {"req", "poll"}
    # no fresh report in 60 s (the fake's report time doesn't move): both checks expired
    assert [r["outcome"] for r in data["records"] if r["type"] == "verify"] == [
        "no_report",
        "no_report",
    ]
    assert len(json.dumps(data, separators=(",", ":"))) <= EVENT_MAX_BYTES

    # Nothing secret: no identity id (in the control URLs) or Winix device id
    text = json.dumps(data)
    assert IDENTITY not in text
    assert LIVING not in text


async def test_event_bounded_middle_polls_dropped(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """A window with many polls is cut to EVENT_MAX_BYTES from the middle: the requests, the
    earliest polls after the command (what explains a drop) and the last poll are kept."""
    events = async_capture_events(hass, EVENT_TYPE)
    manager = entry.runtime_data
    context = Context()

    await set_percentage(hass, 75, context)
    for i in range(140):  # a poll every 2 s for 280 s, each with a new report
        freezer.tick(timedelta(seconds=2))
        cloud.creation_time[LIVING] = START_MS + 2000 * (i + 1)
        await manager.async_refresh()
    freezer.tick(timedelta(seconds=30))
    await manager.async_refresh()

    assert len(events) == 1
    data = events[0].data
    size = len(json.dumps(data, separators=(",", ":")))
    assert size <= EVENT_MAX_BYTES
    assert data["dropped"] > 0
    records = data["records"]
    assert [r["attr"] for r in records if r["type"] == "req"] == ["A03", "A04"]
    polls = [r for r in records if r["type"] == "poll"]
    assert len(polls) + data["dropped"] == 140
    created = [p["creationTime"] for p in polls]
    # The earliest polls after the command, in order, then a gap, then the last poll
    assert created[:-1] == [START_MS + 2000 * (i + 1) for i in range(len(polls) - 1)]
    assert created[-1] == START_MS + 2000 * 140


async def test_polls_outside_windows_recorded_only_on_change(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """No command: unchanged polls are only counted; a change (Auto's own airflow) is recorded."""
    trace = living(entry).trace
    manager = entry.runtime_data
    ring_before = len(trace.ring)
    polls_ok = trace.polls_ok

    for _ in range(3):
        freezer.tick(timedelta(seconds=30))
        await manager.async_refresh()
    assert len(trace.ring) == ring_before
    assert trace.polls_ok == polls_ok + 3

    cloud.attributes[LIVING]["A04"] = "02"  # the light came on: Auto picks medium
    freezer.tick(timedelta(seconds=30))
    await manager.async_refresh()
    assert len(trace.ring) == ring_before + 1
    assert trace.ring[-1]["raw"]["A04"] == "02"

    cloud.attributes[LIVING]["S14"] = "40"  # context only: not a change of state
    freezer.tick(timedelta(seconds=30))
    await manager.async_refresh()
    assert len(trace.ring) == ring_before + 1


async def test_failed_polls_counted_and_traced_in_window(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """A failed poll is counted, and recorded with its error during a window."""
    trace = living(entry).trace
    cloud.rules.append(
        Rule(lambda r: r.kind == "conn" and r.device == LIVING, status=503)
    )

    await set_percentage(hass, 75, Context())
    freezer.tick(timedelta(seconds=30))
    await entry.runtime_data.async_refresh()

    assert trace.polls_failed == 1
    assert trace.ring[-1] == {
        "type": "poll",
        "t": START_MS + 30000,
        "error": "http_503",
    }


async def test_diagnostics_shows_the_ring(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """Diagnostics: per device the counters, the open window and the ring; nothing secret."""
    context = Context()
    await set_percentage(hass, 75, context)
    freezer.tick(timedelta(seconds=30))
    cloud.creation_time[LIVING] = START_MS + 1000  # a report made after the command
    await entry.runtime_data.async_refresh()

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["v"] == VERSION
    device = next(d for d in diagnostics["devices"] if d["device"] == "Living Room")
    assert device["entity_id"] == FAN_LIVING
    assert device["polls_ok"] == 2  # setup + 1
    assert device["polls_failed"] == 0
    assert device["window"]["cmds"] == [context.id]
    assert device["window"]["closes_after"] == START_MS + 5 * 60 * 1000
    assert [r["type"] for r in device["ring"] if r["type"] != "state"] == [
        "poll",
        "req",
        "req",
        "poll",
        "verify",
    ]
    assert [r for r in device["ring"] if r["type"] == "verify"][-1][
        "outcome"
    ] == "confirmed"
    assert device["command_state"] == "settled"
    assert device["command_outcome"] == "confirmed"
    assert device["command_id"] == context.id
    assert device["state_source"] == "poll"
    assert device["reported_at"] == "2026-12-06T08:11:05.155+00:00"
    text = json.dumps(diagnostics)
    for secret in (IDENTITY, LIVING, "access_token", "password", "username"):
        assert secret not in text


async def test_ring_is_bounded(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """The ring keeps the last RING_SIZE records."""
    trace = living(entry).trace
    for _ in range(RING_SIZE):
        await set_percentage(hass, 75, Context())
    assert len(trace.ring) == RING_SIZE


async def test_state_source_and_reports_since_command(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """state_source: optimistic after a person's fan action, poll after the next poll; set_state
    writes nothing. reports_since_command: reports made after the last request, capped at 2."""
    state = hass.states.get(FAN_LIVING)
    assert state.attributes["state_source"] == "poll"
    assert state.attributes["reports_since_command"] is None  # no command yet
    assert "reported_at" not in state.attributes

    await set_percentage(hass, 75, Context())
    state = hass.states.get(FAN_LIVING)
    assert state.attributes["state_source"] == "optimistic"
    assert state.attributes["percentage"] == 75
    assert state.attributes["reports_since_command"] == 0

    async def poll(seconds: float, created: int) -> dict:
        freezer.tick(timedelta(seconds=seconds))
        cloud.creation_time[LIVING] = created
        await entry.runtime_data.async_refresh()
        return hass.states.get(FAN_LIVING).attributes

    # A stale report (made before the command) doesn't count, and doesn't overwrite the
    # optimistic state (beta.3)
    cloud.attributes[LIVING]["A03"] = "01"  # what the purifier said before the command
    attributes = await poll(6, START_MS - 1000)
    assert attributes["state_source"] == "optimistic"
    assert attributes["percentage"] == 75
    assert attributes["reports_since_command"] == 0
    assert living(entry).trace.ring[-1]["stale"] is True
    cloud.attributes[LIVING]["A03"] = "02"
    cloud.attributes[LIVING]["A04"] = "03"
    # A fresh one does; the same report polled again doesn't count twice
    assert (await poll(30, START_MS + 6000))["reports_since_command"] == 1
    assert (await poll(30, START_MS + 6000))["reports_since_command"] == 1
    assert (await poll(30, START_MS + 60000))["reports_since_command"] == 2
    assert (await poll(30, START_MS + 90000))["reports_since_command"] == 2  # capped

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    device = next(d for d in diagnostics["devices"] if d["device"] == "Living Room")
    assert device["reported_at"] == "2026-12-06T08:12:34.155+00:00"
    assert device["reports_since_command"] == 2

    # set_state is not optimistic: the source stays "poll"; its request starts a new count
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN_LIVING, "airflow": "high"},
        blocking=True,
    )
    await entry.runtime_data.async_refresh()  # the same, older report
    attributes = hass.states.get(FAN_LIVING).attributes
    assert attributes["state_source"] == "poll"
    assert attributes["reports_since_command"] == 0


@pytest.mark.parametrize(
    ("created", "expected"),
    [
        (START_MS + 5000, START_MS + 5000),
        (float(START_MS + 5000), START_MS + 5000),
        (str(START_MS + 5000), START_MS + 5000),
        ("not a time", None),
        ("inf", None),
        (float("nan"), None),
        (None, None),
        ([1, 2], None),
    ],
)
async def test_creation_time_types(
    hass: HomeAssistant,
    cloud: FakeWinixCloud,
    entry,
    freezer: FrozenDateTimeFactory,
    created,
    expected,
) -> None:
    """creationTime may be an int, float or numeric string; anything else is recorded as null."""
    trace = living(entry).trace
    await set_percentage(hass, 75, Context())
    freezer.tick(timedelta(seconds=6))
    cloud.creation_time[LIVING] = created
    await entry.runtime_data.async_refresh()

    poll = [r for r in trace.ring if r["type"] == "poll"][-1]
    assert poll["type"] == "poll"
    assert poll["creationTime"] == expected
    assert poll["age_ms"] == (None if expected is None else START_MS + 6000 - expected)
    assert hass.states.get(FAN_LIVING).attributes["state_source"] == "poll"


class _BrokenTrace:
    """A trace whose every method raises."""

    def __getattr__(self, name):
        def broken(*args, **kwargs):
            raise RuntimeError(f"trace.{name} broken")

        return broken


async def test_broken_trace_never_breaks_commands_or_polls(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """A trace that raises: the command is still sent whole, and polls still update the state."""
    wrapper = living(entry)
    wrapper.trace = _BrokenTrace()

    await set_percentage(hass, 100, Context())
    assert cloud.controls(LIVING) == [(LIVING, "A03", "02"), (LIVING, "A04", "05")]

    response = await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN_LIVING, "airflow": "high"},
        blocking=True,
        return_response=True,
    )
    assert response[FAN_LIVING]["ok"]

    cloud.attributes[LIVING]["A04"] = "03"
    freezer.tick(timedelta(seconds=30))
    cloud.creation_time[LIVING] = START_MS + 20000  # made after the commands
    await entry.runtime_data.async_refresh()
    state = hass.states.get(FAN_LIVING)
    assert state.attributes["percentage"] == 75
    assert state.attributes["state_source"] == "poll"


async def test_event_handler_error_doesnt_break_a_command(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """A window closing at the next command, with an event handler that raises: the command goes."""
    trace = living(entry).trace

    def broken(_):
        raise RuntimeError("event broken")

    trace.on_window_closed = broken
    await set_percentage(hass, 75, Context())
    freezer.tick(timedelta(minutes=6))
    await set_percentage(hass, 100, Context())  # closes the first window first

    assert [c[1:] for c in cloud.controls(LIVING)] == [
        ("A03", "02"),
        ("A04", "03"),
        ("A03", "02"),
        ("A04", "05"),
    ]


async def test_open_window_fired_on_unload(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """Unloading (or reloading) fires the open windows' events, marked closed_by unload."""
    events = async_capture_events(hass, EVENT_TYPE)
    context = Context()
    await set_percentage(hass, 75, context)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["closed_by"] == "unload"
    assert events[0].data["cmds"] == [context.id]
    assert events[0].data["entity_id"] == FAN_LIVING


async def test_open_window_fired_on_stop(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """Home Assistant stopping fires the open windows' events, marked closed_by stop."""
    events = async_capture_events(hass, EVENT_TYPE)
    await set_percentage(hass, 75, Context())

    hass.bus.async_fire("homeassistant_stop")
    await hass.async_block_till_done()

    assert [e.data["closed_by"] for e in events] == ["stop"]


async def test_msg_kept_only_when_not_success(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Winix's free-text resultMessage is kept only when the code isn't S100."""
    trace = living(entry).trace
    trace.request("A04", "03", START_MS, 300, "ok", 200, "S100", "fine")
    trace.request("A04", "03", START_MS, 300, "ok", 200, "F200", "device busy")
    first, second = requests(trace)[-2:]
    assert "msg" not in first
    assert second["msg"] == "device busy"


async def test_event_fired_outside_the_device_lock(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """A window that closes when the next command starts is handed over outside the lock."""
    wrapper = living(entry)
    locked_when_fired = []
    wrapper.trace.on_window_closed = lambda _: locked_when_fired.append(
        wrapper.command_lock.locked()
    )

    await set_percentage(hass, 75, Context())
    freezer.tick(timedelta(minutes=6))
    await set_percentage(hass, 100, Context())

    assert locked_when_fired == [False]


async def test_integration_version_attribute_is_constant(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, freezer: FrozenDateTimeFactory
) -> None:
    """integration_version: the manifest's version on every fan state, unchanged by commands and polls."""
    assert hass.states.get(FAN_LIVING).attributes["integration_version"] == VERSION

    await set_percentage(hass, 75, Context())
    freezer.tick(timedelta(seconds=30))
    await entry.runtime_data.async_refresh()
    assert hass.states.get(FAN_LIVING).attributes["integration_version"] == VERSION
    assert (
        hass.states.get("fan.winix_bedroom").attributes["integration_version"]
        == VERSION
    )
