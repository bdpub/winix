"""2.0.3-bd.8: the account-wide back-off (backoff.py), the 60 s poll interval option, devices
disabled in Home Assistant, and quieter logs. The gate on its own with fake clocks, then the
integration against the fake cloud."""

from datetime import timedelta
import logging

import pytest

from custom_components.winix import CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
from custom_components.winix.backoff import (
    FAILURES_BEFORE_BACKOFF,
    FIRST_BACKOFF_S,
    MAX_BACKOFF_S,
    CloudGate,
    parse_retry_after,
)
from custom_components.winix.const import WINIX_DOMAIN
from homeassistant.components.fan import ATTR_PERCENTAGE, DOMAIN as FAN_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import device_registry as dr

from .fake_cloud import FakeWinixCloud, Rule, purifier_stub, setup_with_cloud  # noqa: TID251

# --- the gate on its own -------------------------------------------------------------------------


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def gate(clock: Clock) -> CloudGate:
    changes: list[bool] = []
    g = CloudGate(clock=clock, wall=clock, logger=logging.getLogger("test.backoff"))
    g.on_change = lambda: changes.append(g.backing_off)
    g.changes = changes  # type: ignore[attr-defined]
    return g


def test_429_backs_off_then_one_probe(gate: CloudGate, clock: Clock) -> None:
    t = gate.enter()
    gate.failed("http_429", ticket=t)
    assert gate.backing_off and gate.reason == "http_429"
    assert gate.enter() is None  # waiting: nothing goes out
    clock.t += FIRST_BACKOFF_S - 1
    assert gate.enter() is None
    clock.t += 1
    probe = gate.enter()
    assert probe is not None and probe.probe
    assert gate.enter() is None  # only one
    gate.ok(probe)
    assert not gate.backing_off and gate.enter() is not None
    assert gate.changes == [True, False]  # type: ignore[attr-defined]


def test_only_the_probe_ends_it(gate: CloudGate, clock: Clock) -> None:
    """A request already in flight when the back-off began can't end it (review should-fix)."""
    early = gate.enter()
    gate.failed("http_429", ticket=gate.enter())
    gate.ok(early)  # answered after the 429
    assert gate.backing_off


def test_retry_after_longer_is_honoured(gate: CloudGate, clock: Clock) -> None:
    gate.failed("http_429", retry_after=300)
    clock.t += 299
    assert gate.enter() is None
    clock.t += 1
    assert gate.enter() is not None


def test_short_retry_after_never_shortens_the_wait(gate: CloudGate, clock: Clock) -> None:
    """M3: Retry-After 1 on every answer still doubles the waits; never under 60 s."""
    gate.failed("http_429", retry_after=1)
    waits = []
    for _ in range(4):
        start = clock.t
        while (probe := gate.enter()) is None:
            clock.t += 1
        waits.append(clock.t - start)
        gate.failed("http_429", retry_after=1, ticket=probe)
    assert waits == [60, 120, 240, 480]


def test_failed_probes_double_up_to_the_cap(gate: CloudGate, clock: Clock) -> None:
    gate.failed("http_429")
    waits = []
    for _ in range(6):
        start = clock.t
        while (probe := gate.enter()) is None:
            clock.t += 1
        waits.append(clock.t - start)
        gate.failed("http_429", ticket=probe)
    assert waits == [60, 120, 240, 480, 900, 900]
    assert max(waits) == MAX_BACKOFF_S
    assert gate.changes == [True]  # type: ignore[attr-defined]  # still the same back-off


def test_level_steps_down_and_decays(gate: CloudGate, clock: Clock) -> None:
    """The limit back at once: not 1 min again (review should-fix); an hour later it is."""
    gate.failed("http_429")
    for _ in range(2):  # waits 60, 120
        while (probe := gate.enter()) is None:
            clock.t += 1
        gate.failed("http_429", ticket=probe)
    while (probe := gate.enter()) is None:
        clock.t += 1
    gate.ok(probe)  # level 3 -> 2
    gate.failed("http_429")
    assert gate.wait_left() == 240
    while (probe := gate.enter()) is None:
        clock.t += 1
    gate.ok(probe)
    clock.t += 3601
    gate.failed("http_429")
    assert gate.wait_left() == 60


def test_a_probe_failing_otherwise_also_waits_longer(gate: CloudGate, clock: Clock) -> None:
    gate.failed("http_429")
    clock.t += FIRST_BACKOFF_S
    probe = gate.enter()
    gate.failed("bad_body", ticket=probe)  # e.g. an error page instead of JSON
    assert gate.backing_off and gate.enter() is None
    clock.t += 2 * FIRST_BACKOFF_S
    assert gate.enter() is not None


def test_a_cancelled_probe_frees_the_slot_without_escalating(gate: CloudGate, clock: Clock) -> None:
    """M1: a probe that ends with no outcome (cancelled) doesn't jam the gate."""
    gate.failed("http_429")
    clock.t += FIRST_BACKOFF_S
    probe = gate.enter()
    gate.leave(probe)  # cancelled: neither ok() nor failed()
    again = gate.enter()
    assert again is not None and again.probe  # the next request is the probe, at once
    assert gate.level == 1  # not escalated


def test_a_probe_with_no_outcome_is_given_up(gate: CloudGate, clock: Clock) -> None:
    gate.failed("http_429")
    clock.t += FIRST_BACKOFF_S
    assert gate.enter() is not None  # never answered, never left
    clock.t += 30
    assert gate.enter() is None
    clock.t += 31
    assert gate.enter() is not None


def test_leave_after_an_outcome_changes_nothing(gate: CloudGate, clock: Clock) -> None:
    gate.failed("http_429")
    clock.t += FIRST_BACKOFF_S
    probe = gate.enter()
    gate.failed("http_429", ticket=probe)
    gate.leave(probe)
    assert gate.enter() is None and gate.level == 2


def test_5xx_and_timeouts_need_a_run(gate: CloudGate) -> None:
    for _ in range(FAILURES_BEFORE_BACKOFF - 1):
        gate.failed("http_503")
    assert not gate.backing_off
    gate.ok(gate.enter())  # an answer in between starts the count again
    for _ in range(FAILURES_BEFORE_BACKOFF - 1):
        gate.failed("timeout")
    assert not gate.backing_off
    gate.failed("http_500")
    assert gate.backing_off and gate.reason == "http_5xx"


def test_other_failures_dont_count(gate: CloudGate) -> None:
    for _ in range(10):
        gate.failed("connection")
        gate.failed("http_404")
        gate.failed("bad_body")
    assert not gate.backing_off


def test_logs_only_its_changes(gate: CloudGate, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="test.backoff")
    gate.failed("http_429")
    for _ in range(3):  # failed probes
        clock.t += MAX_BACKOFF_S
        gate.failed("http_429", ticket=gate.enter())
    clock.t += MAX_BACKOFF_S
    gate.ok(gate.enter())
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 2
    assert warnings[0].startswith("Winix rate-limited us (HTTP 429); backing off 1 min")
    assert warnings[1].startswith("Winix answering again")


@pytest.mark.parametrize(
    ("value", "expected"),
    [("120", 120.0), (None, None), ("", None), ("soon", None), ("Thu, 01 Jan 1970 00:10:00 GMT", 300.0)],
)
def test_parse_retry_after(value: str | None, expected: float | None) -> None:
    assert parse_retry_after(value, now_wall=300.0) == expected


# --- in the integration --------------------------------------------------------------------------

A, B = "dev_a", "dev_b"
FAN_A, FAN_B = "fan.winix_room_a", "fan.winix_room_b"
AUTO = {"A02": "1", "A03": "01", "A04": "01", "A07": "0", "A21": "1"}
START = "2030-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.winix.driver.RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeWinixCloud:
    fake = FakeWinixCloud()
    for device in (A, B):
        fake.add_device(device, **AUTO)
    return fake


@pytest.fixture
async def entry(hass: HomeAssistant, cloud, freezer, enable_custom_integrations):
    freezer.move_to(START)
    config_entry = await setup_with_cloud(
        hass, cloud, [purifier_stub(A, "Room A", "aa01"), purifier_stub(B, "Room B", "aa02")]
    )
    cloud.requests.clear()
    return config_entry


def limited(count: int = 1000, retry_after: str | None = None) -> Rule:
    """Every request answered 429 (Winix's rate limit), count times."""
    return Rule(
        lambda r: True, status=429, count=count, headers={"Retry-After": retry_after} if retry_after else None
    )


async def tick(entry, freezer, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    await entry.runtime_data.async_refresh()


async def test_default_interval_is_60_s(entry) -> None:
    assert DEFAULT_SCAN_INTERVAL == 60
    assert entry.runtime_data.update_interval == timedelta(seconds=60)


async def test_poll_interval_option(hass: HomeAssistant, entry, cloud) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["data_schema"]({})[CONF_SCAN_INTERVAL] == 60
    with pytest.raises(Exception):  # noqa: B017 - voluptuous refuses it
        result["data_schema"]({CONF_SCAN_INTERVAL: 10})
    from unittest.mock import patch  # noqa: PLC0415

    with (
        patch("custom_components.winix.aiohttp_client.async_get_clientsession", return_value=cloud),
        patch(
            "custom_components.winix.Helpers.get_device_stubs",
            return_value=[purifier_stub(A, "Room A", "aa01"), purifier_stub(B, "Room B", "aa02")],
        ),
        patch("winix.WinixAccount.get_uuid"),
        patch("custom_components.winix.manager.Helpers.get_identity_id_sync", return_value="identity"),
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_SCAN_INTERVAL: 120})
        await hass.async_block_till_done()
    assert entry.options[CONF_SCAN_INTERVAL] == 120
    assert entry.runtime_data.update_interval == timedelta(seconds=120)


async def test_429_stops_every_poll_then_one_probe_resumes(
    hass: HomeAssistant, entry, cloud, freezer, caplog: pytest.LogCaptureFixture
) -> None:
    cloud.rules.append(limited())
    await tick(entry, freezer, 60)
    assert len(cloud.requests) == 1  # the first 429: the rest of the round isn't asked
    assert hass.states.get(FAN_A).attributes["rate_limited"] is True
    assert hass.states.get(FAN_B).attributes["rate_limited"] is True
    for _ in range(5):  # within the 1-min wait: nothing
        await tick(entry, freezer, 10)
    assert len(cloud.requests) == 1
    await tick(entry, freezer, 15)  # the wait is over: one probe, still 429
    assert len(cloud.requests) == 2
    await tick(entry, freezer, 60)  # now waiting 2 min
    assert len(cloud.requests) == 2
    cloud.rules.clear()
    await tick(entry, freezer, 61)  # the probe works: every device polled again
    assert [r.kind for r in cloud.requests[2:]] == ["state", "state"]  # skipped polls aren't trouble (F2)
    assert hass.states.get(FAN_A).attributes["rate_limited"] is False
    logged = [r.getMessage() for r in caplog.records if r.name.startswith("custom_components.winix") and r.levelno >= logging.WARNING]
    assert len([m for m in logged if "rate-limited" in m]) == 1
    assert len([m for m in logged if "answering again" in m]) == 1
    assert not [m for m in logged if "poll failed" in m]  # no warning per poll


async def test_retry_after_honoured_in_the_integration(hass: HomeAssistant, entry, cloud, freezer) -> None:
    cloud.rules.append(limited(count=1, retry_after="300"))
    await tick(entry, freezer, 60)
    for _ in range(4):
        await tick(entry, freezer, 60)  # 240 s: still waiting
    assert len(cloud.requests) == 1
    await tick(entry, freezer, 61)
    assert len(cloud.requests) == 3  # the probe worked: both devices (state only)


async def test_devices_turn_unavailable_while_waiting(hass: HomeAssistant, entry, cloud, freezer) -> None:
    cloud.rules.append(limited(retry_after="3600"))
    for _ in range(4):
        await tick(entry, freezer, 60)
    assert hass.states.get(FAN_A).state == "unavailable"  # silent for Air control, as offline
    assert len(cloud.requests) == 1


async def test_commands_during_back_off_fail_without_a_request(hass: HomeAssistant, entry, cloud, freezer) -> None:
    cloud.rules.append(limited(retry_after="600"))
    await tick(entry, freezer, 60)
    sent = len(cloud.requests)
    response = await hass.services.async_call(
        WINIX_DOMAIN, "set_state", {ATTR_ENTITY_ID: FAN_A, "mode": "auto"}, blocking=True, return_response=True
    )
    assert response[FAN_A]["ok"] is False
    assert response[FAN_A]["error"] == "rate_limited"
    assert len(cloud.requests) == sent  # nothing sent, no retry
    wrapper = next(w for w in entry.runtime_data.get_device_wrappers() if w.device_stub.id == A)
    assert wrapper.command_outcome == "failed"
    ends = [r for r in wrapper.trace.ring if r.get("type") == "state" and r.get("outcome") == "failed"]
    assert ends and ends[-1]["reason"] == "rate_limited"


async def test_fan_action_during_back_off_fails_cleanly(hass: HomeAssistant, entry, cloud, freezer) -> None:
    cloud.rules.append(limited(retry_after="600"))
    await tick(entry, freezer, 60)
    sent = len(cloud.requests)
    with pytest.raises(Exception, match="rate-limiting"):
        await hass.services.async_call(
            FAN_DOMAIN, "set_percentage", {ATTR_ENTITY_ID: FAN_A, ATTR_PERCENTAGE: 50}, blocking=True, context=Context()
        )
    assert len(cloud.requests) == sent


async def test_verify_poll_suppressed_while_backing_off(hass: HomeAssistant, entry, cloud, freezer) -> None:
    await hass.services.async_call(
        FAN_DOMAIN, "set_percentage", {ATTR_ENTITY_ID: FAN_A, ATTR_PERCENTAGE: 50}, blocking=True, context=Context()
    )
    wrapper = next(w for w in entry.runtime_data.get_device_wrappers() if w.device_stub.id == A)
    assert wrapper.command_state == "verifying"
    cloud.rules.append(limited(retry_after="600"))
    await tick(entry, freezer, 1)  # a poll gets the 429
    sent = len(cloud.requests)
    await entry.runtime_data.async_poll_device(wrapper)  # the extra poll after the command
    assert len(cloud.requests) == sent


async def test_5xx_in_a_row_back_off(hass: HomeAssistant, entry, cloud, freezer) -> None:
    cloud.rules.append(Rule(lambda r: True, status=503, count=1000))
    await tick(entry, freezer, 60)  # A conn 503, B conn 503
    await tick(entry, freezer, 60)  # A conn 503: the third in a row
    assert entry.runtime_data.gate.backing_off
    sent = len(cloud.requests)
    await tick(entry, freezer, 30)
    assert len(cloud.requests) == sent


async def test_disabled_device_is_not_polled(hass: HomeAssistant, entry, cloud, freezer) -> None:
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((WINIX_DOMAIN, "aa02"), entry.entry_id)
    assert device is not None
    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    cloud.requests.clear()
    await entry.runtime_data.async_refresh()
    assert {r.device for r in cloud.requests} == {A}
    wrapper_b = next(w for w in entry.runtime_data.get_device_wrappers() if w.device_stub.id == B)
    await entry.runtime_data.async_poll_device(wrapper_b)
    assert {r.device for r in cloud.requests} == {A}


async def test_diagnostics_say_why(hass: HomeAssistant, entry, cloud, freezer) -> None:
    from custom_components.winix.diagnostics import async_get_config_entry_diagnostics  # noqa: PLC0415

    cloud.rules.append(limited())
    await tick(entry, freezer, 60)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["rate_limited"] is True and diag["backoff_reason"] == "http_429"
    assert diag["scan_interval"] == 60
    assert all(d["polled"] for d in diag["devices"])


# --- review fixes: the probe never jams (M1), set-ups during a limit send nothing (M2) ----------


async def test_cancelled_probe_doesnt_jam_the_gate(hass: HomeAssistant, entry, cloud, freezer) -> None:
    """M1: the probe request cancelled mid-flight (a superseding command, an unload): the next
    round probes again, at once, with no longer wait."""
    import asyncio  # noqa: PLC0415

    cloud.rules.append(limited(count=1))
    await tick(entry, freezer, 60)
    held = asyncio.Event()
    cloud.rules.append(Rule(lambda r: True, gate=held))  # the probe hangs until cancelled
    freezer.tick(timedelta(seconds=61))
    task = hass.async_create_task(entry.runtime_data.async_refresh())
    await asyncio.sleep(0)
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate = entry.runtime_data.gate
    assert gate.backing_off and not gate.probing and gate.level == 1
    cloud.rules.clear()
    await entry.runtime_data.async_refresh()  # probes again and resumes
    assert not gate.backing_off


async def test_bad_body_on_the_probe_waits_longer(hass: HomeAssistant, entry, cloud, freezer) -> None:
    """M1: a probe answered with a body that isn't JSON is a failed probe, not a stuck one."""
    cloud.rules.append(limited(count=1))
    await tick(entry, freezer, 60)
    cloud.rules.append(Rule(lambda r: True, bad_body=True))
    await tick(entry, freezer, 61)
    gate = entry.runtime_data.gate
    assert gate.backing_off and not gate.probing and gate.level == 2
    sent = len(cloud.requests)
    await tick(entry, freezer, 60)  # waiting 2 min now
    assert len(cloud.requests) == sent


def _setup_patches(cloud, stubs_or_error):
    from unittest.mock import patch  # noqa: PLC0415

    stubs = (
        {"side_effect": stubs_or_error} if isinstance(stubs_or_error, Exception) else {"return_value": stubs_or_error}
    )
    return (
        patch("custom_components.winix.aiohttp_client.async_get_clientsession", return_value=cloud),
        patch("custom_components.winix.Helpers.get_device_stubs", **stubs),
        patch("winix.WinixAccount.get_uuid"),
        patch("custom_components.winix.manager.Helpers.get_identity_id_sync", return_value="identity"),
    )


async def test_reload_during_a_limit_sends_nothing(hass: HomeAssistant, entry, cloud, freezer) -> None:
    """M2: the gate is kept across set-ups; a reload (or re-enable) while backing off retries later
    without a single request: no sign-in, no device list, no poll."""
    from contextlib import ExitStack  # noqa: PLC0415
    from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415

    cloud.rules.append(limited(retry_after="600"))
    await tick(entry, freezer, 60)
    gate = entry.runtime_data.gate
    sent = len(cloud.requests)
    stubs = [purifier_stub(A, "Room A", "aa01"), purifier_stub(B, "Room B", "aa02")]
    with ExitStack() as stack:
        patches = [stack.enter_context(p) for p in _setup_patches(cloud, stubs)]
        login = stack.enter_context(
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "custom_components.winix.Helpers.login", side_effect=Exception("offline")
            )
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert len(cloud.requests) == sent
        assert not patches[1].called and not login.called
        assert next(iter(hass.data[WINIX_DOMAIN]["gates"].values())) is gate  # the same gate, still waiting
        # once the wait is over the set-up goes ahead; its device list is the probe
        cloud.rules.clear()
        freezer.tick(timedelta(seconds=601))
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert not gate.backing_off


async def test_device_list_429_at_setup_backs_off(hass: HomeAssistant, cloud, freezer, enable_custom_integrations) -> None:
    """M2: a 429 on the set-up's device list starts the back-off and retries the set-up later."""
    from contextlib import ExitStack  # noqa: PLC0415
    from custom_components.winix.helpers import WinixException  # noqa: PLC0415
    from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415

    from .common import config_entry  # noqa: PLC0415, TID251

    freezer.move_to(START)
    entry = config_entry(hass)
    error = WinixException({"message": "Failed to get device list", "http_status": 429})
    with ExitStack() as stack:
        for p in _setup_patches(cloud, error):
            stack.enter_context(p)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    gate = next(iter(hass.data[WINIX_DOMAIN]["gates"].values()))
    assert gate.backing_off and gate.reason == "http_429"


# --- bd.8-beta.2: fewer requests per poll, and an interval that adapts ---------------------------


async def test_connection_status_only_every_15_min(hass: HomeAssistant, entry, cloud, freezer) -> None:
    """One request per device per poll (the state); the connection status every 15 min, one device
    per round (bd.8-beta.3)."""
    for _ in range(3):  # set-up asked A's; B's comes next round; then nothing is due
        await tick(entry, freezer, 60)
    assert [r.kind for r in cloud.requests] == ["state", "conn", "state", "state", "state", "state", "state"]
    cloud.requests.clear()
    await tick(entry, freezer, 15 * 60)  # both due: one per round
    assert [r.kind for r in cloud.requests].count("conn") == 1
    cloud.requests.clear()
    await tick(entry, freezer, 60)
    assert [r.kind for r in cloud.requests].count("conn") == 1


async def test_connection_status_after_trouble(hass: HomeAssistant, entry, cloud, freezer) -> None:
    await tick(entry, freezer, 60)  # B's first connection check
    cloud.rules.append(Rule(lambda r: r.device == A and r.kind == "state", status=500))
    await tick(entry, freezer, 60)  # A's state request fails
    cloud.requests.clear()
    await tick(entry, freezer, 60)
    assert [(r.device, r.kind) for r in cloud.requests] == [(A, "conn"), (A, "state"), (B, "state")]


async def test_after_a_back_off_one_connection_check_per_round(hass: HomeAssistant, entry, cloud, freezer) -> None:
    """F2: skipped polls aren't trouble; recovery isn't every device's connection check at once."""
    await tick(entry, freezer, 60)
    cloud.rules.append(limited(count=1))
    await tick(entry, freezer, 60)
    for _ in range(3):
        await tick(entry, freezer, 60)
    assert not entry.runtime_data.gate.backing_off
    rounds: list[list[str]] = []
    start = 0
    for _ in range(2):
        start = len(cloud.requests)
        await tick(entry, freezer, 120)
        rounds.append([r.kind for r in cloud.requests[start:]])
    assert all(k.count("conn") <= 1 for k in rounds), rounds


async def test_interval_learns_and_keeps_a_floor(hass: HomeAssistant, entry, cloud, freezer) -> None:
    """F1: halve only after a clean day; limited below a day-clean interval: stay at it."""
    manager = entry.runtime_data

    async def limit_once() -> None:
        cloud.rules.append(limited(count=1))
        await tick(entry, freezer, manager.update_interval.total_seconds())
        while manager.gate.backing_off:
            await tick(entry, freezer, 60)

    await limit_once()
    await limit_once()
    assert manager.update_interval == timedelta(seconds=240)
    await tick(entry, freezer, 2 * 3600)
    assert manager.update_interval == timedelta(seconds=240)  # 2 h clean isn't enough now
    await tick(entry, freezer, 24 * 3600)  # a clean day: 240 s remembered as clean; try 120 s
    assert manager.update_interval == timedelta(seconds=120)
    await limit_once()  # limited at 120 s: back to 240 s, and that is the floor
    assert manager.update_interval == timedelta(seconds=240)
    assert manager.gate.floor_level == 2
    await tick(entry, freezer, 24 * 3600)
    await tick(entry, freezer, 24 * 3600)
    assert manager.update_interval == timedelta(seconds=240)  # not below the floor


async def test_learned_interval_survives_a_restart(hass: HomeAssistant, entry, cloud, freezer, hass_storage) -> None:
    """F1: the gate's state is saved; a restart (a fresh hass.data) starts at the learned interval
    and a back-off still running goes on."""
    from contextlib import ExitStack  # noqa: PLC0415
    from unittest.mock import patch  # noqa: PLC0415

    from custom_components.winix import BACKOFF_STORE_KEY  # noqa: PLC0415

    cloud.rules.append(limited(count=1))
    await tick(entry, freezer, 60)
    await tick(entry, freezer, 61)
    assert entry.runtime_data.update_interval == timedelta(seconds=120)
    cloud.rules.append(limited(count=1, retry_after="900"))
    await tick(entry, freezer, 120)  # backing off again, 15 min
    freezer.tick(timedelta(seconds=10))
    async_fire = __import__("pytest_homeassistant_custom_component.common", fromlist=["async_fire_time_changed"]).async_fire_time_changed
    async_fire(hass)
    await hass.async_block_till_done()
    saved = hass_storage[BACKOFF_STORE_KEY]["data"]
    assert next(iter(saved.values()))["slow_level"] == 2
    # a restart: nothing in memory but the saved file
    await hass.config_entries.async_unload(entry.entry_id)
    hass.data.pop(WINIX_DOMAIN, None)
    stubs = [purifier_stub(A, "Room A", "aa01"), purifier_stub(B, "Room B", "aa02")]
    with ExitStack() as stack:
        for p in _setup_patches(cloud, stubs):
            stack.enter_context(p)
        stack.enter_context(patch("custom_components.winix.Helpers.login", side_effect=Exception("offline")))
        sent = len(cloud.requests)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415

        assert entry.state is ConfigEntryState.SETUP_RETRY  # the back-off goes on
        assert len(cloud.requests) == sent
        cloud.rules.clear()
        freezer.tick(timedelta(seconds=900))
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.update_interval == timedelta(seconds=240)


async def test_interval_kept_across_reload(hass: HomeAssistant, entry, cloud, freezer) -> None:
    from contextlib import ExitStack  # noqa: PLC0415
    from unittest.mock import patch  # noqa: PLC0415

    cloud.rules.append(limited(count=1))
    await tick(entry, freezer, 60)
    await tick(entry, freezer, 61)
    assert entry.runtime_data.update_interval == timedelta(seconds=120)
    stubs = [purifier_stub(A, "Room A", "aa01"), purifier_stub(B, "Room B", "aa02")]
    with ExitStack() as stack:
        for p in _setup_patches(cloud, stubs):
            stack.enter_context(p)
        stack.enter_context(patch("custom_components.winix.Helpers.login", side_effect=Exception("offline")))
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.runtime_data.update_interval == timedelta(seconds=120)
