"""Step 0 tests against a fake Winix cloud: set_state, the device lock, timeouts, guards, availability."""

import asyncio
from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.winix.const import WINIX_DOMAIN
from homeassistant.components.fan import (
    ATTR_PERCENTAGE,
    ATTR_PRESET_MODE,
    DOMAIN as FAN_DOMAIN,
)
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .fake_cloud import (  # noqa: TID251
    FakeWinixCloud,
    Rule,
    purifier_stub,
    setup_with_cloud,
    wait_until,
)

LIVING = "dev_living"
BED = "dev_bed"
FAN_LIVING = "fan.winix_living_room"
FAN_BED = "fan.winix_bedroom"

# Attribute codes and values (AirPurifierDriver)
POWER, MODE, AIRFLOW, PLASMA = "A02", "A03", "A04", "A07"
ON, OFF = "1", "0"
AUTO, MANUAL = "01", "02"
LOW, MEDIUM, HIGH, TURBO, SLEEP = "01", "02", "03", "05", "06"


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Don't wait a real second before the 500/503 retry."""
    monkeypatch.setattr("custom_components.winix.driver.RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeWinixCloud:
    """Two purifiers, both on in Auto at low airflow, PlasmaWave off."""
    fake = FakeWinixCloud()
    for device in (LIVING, BED):
        fake.add_device(
            device, A02=ON, A03=AUTO, A04=LOW, A07=OFF, A21="1257", S07="01"
        )
    return fake


@pytest.fixture
async def entry(hass: HomeAssistant, cloud: FakeWinixCloud, enable_custom_integrations):
    """Set up the integration (living room polled first) and forget the setup requests."""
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


async def set_state(hass: HomeAssistant, entity_id: str, **fields) -> dict:
    """Call winix.set_state with return_response."""
    return await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: entity_id, **fields},
        blocking=True,
        return_response=True,
    )


def ctrl(device: str):
    """Match control requests for a device."""
    return lambda r: r.kind == "ctrl" and r.device == device


# --- set_state: order, skipped fields, steps ---------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"on": True, "mode": "manual", "airflow": "high", "plasmawave": False},
            [(POWER, ON), (MODE, MANUAL), (AIRFLOW, HIGH), (PLASMA, OFF)],
        ),
        ({"plasmawave": False}, [(PLASMA, OFF)]),
        ({"plasmawave": True}, [(PLASMA, ON)]),
        ({"on": True}, [(POWER, ON)]),
        ({"on": False}, [(POWER, OFF)]),
        ({"mode": "auto"}, [(MODE, AUTO)]),
        (
            {"mode": "auto", "plasmawave": False},
            [(MODE, AUTO), (PLASMA, OFF)],
        ),
        ({"airflow": "medium"}, [(MODE, MANUAL), (AIRFLOW, MEDIUM)]),
        ({"mode": "manual"}, [(MODE, MANUAL)]),
        ({"mode": "sleep"}, [(AIRFLOW, SLEEP)]),
        (
            {"airflow": "turbo", "on": True},
            [(POWER, ON), (MODE, MANUAL), (AIRFLOW, TURBO)],
        ),
    ],
)
async def test_set_state_order_and_skipped_fields(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, fields, expected
) -> None:
    """Power first, then mode, airflow, PlasmaWave; fields not given are not sent; a running purifier
    gets no power-on unless `on: true` is given (it would turn PlasmaWave on)."""
    response = await set_state(hass, FAN_LIVING, **fields)

    assert cloud.controls() == [(LIVING, attr, value) for attr, value in expected]
    assert response == {FAN_LIVING: {"ok": True, "steps": len(expected), "error": None}}


async def test_set_state_forced(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Already in Auto with PlasmaWave off: mode and PlasmaWave are still sent (no cached-state guards).
    Power-on is the one exception: not sent to a running purifier (it would turn PlasmaWave on)."""
    response = await set_state(hass, FAN_LIVING, mode="auto", plasmawave=False)

    assert cloud.controls() == [
        (LIVING, MODE, AUTO),
        (LIVING, PLASMA, OFF),
    ]
    assert response[FAN_LIVING]["ok"]


async def test_set_state_plasmawave_false_always_sends(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """PlasmaWave already off: set_state still sends it (unlike the legacy service)."""
    assert (
        hass.states.get(FAN_LIVING).attributes[ATTR_PRESET_MODE]
        == "Auto (PlasmaWave off)"
    )

    await set_state(hass, FAN_LIVING, plasmawave=False)

    assert cloud.controls() == [(LIVING, PLASMA, OFF)]


async def test_set_state_several_entities(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """One response entry per entity."""
    response = await set_state(hass, [FAN_LIVING, FAN_BED], plasmawave=True)

    assert sorted(cloud.controls()) == [(BED, PLASMA, ON), (LIVING, PLASMA, ON)]
    assert response == {
        FAN_LIVING: {"ok": True, "steps": 1, "error": None},
        FAN_BED: {"ok": True, "steps": 1, "error": None},
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"on": False, "mode": "auto"},
        {"mode": "auto", "airflow": "high"},
        {"mode": "sleep", "airflow": "high"},
    ],
)
async def test_set_state_rejects_contradictions(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, fields
) -> None:
    """Combinations that can't be one state are rejected before anything is sent."""
    with pytest.raises(ServiceValidationError):
        await set_state(hass, FAN_LIVING, **fields)
    assert cloud.controls() == []


async def test_set_state_needs_a_field(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """entity_id alone is rejected."""
    with pytest.raises(Exception):  # noqa: B017, PT011 - voluptuous / validation error
        await set_state(hass, FAN_LIVING)
    assert cloud.controls() == []


# --- failures: 500/503, timeouts ---------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 503])
async def test_set_state_server_error_twice_reports_steps(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry, status
) -> None:
    """The airflow request fails twice: stop there, report 2 steps and the code."""
    cloud.rules.append(
        Rule(lambda r: r.kind == "ctrl" and r.attr == AIRFLOW, status=status, count=2)
    )

    response = await set_state(
        hass, FAN_LIVING, on=True, mode="manual", airflow="high", plasmawave=False
    )

    assert response == {
        FAN_LIVING: {"ok": False, "steps": 2, "error": f"http_{status}"}
    }
    # Retried once, then stopped: PlasmaWave never sent
    assert cloud.controls() == [
        (LIVING, POWER, ON),
        (LIVING, MODE, MANUAL),
        (LIVING, AIRFLOW, HIGH),
        (LIVING, AIRFLOW, HIGH),
    ]


async def test_set_state_server_error_raises_without_response(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Called without return_response, a failure raises, with the steps in the message."""
    cloud.rules.append(
        Rule(lambda r: r.kind == "ctrl" and r.attr == AIRFLOW, status=503, count=2)
    )

    with pytest.raises(HomeAssistantError, match=r"http_503 after 1 of 2 steps"):
        await hass.services.async_call(
            WINIX_DOMAIN,
            "set_state",
            {ATTR_ENTITY_ID: FAN_LIVING, "airflow": "high"},
            blocking=True,
        )


async def test_set_state_server_error_once_is_retried(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """One 500 then success: ok."""
    cloud.rules.append(Rule(lambda r: r.kind == "ctrl" and r.attr == MODE, status=500))

    response = await set_state(hass, FAN_LIVING, mode="auto")

    assert response == {FAN_LIVING: {"ok": True, "steps": 1, "error": None}}


async def test_set_state_request_timeout(
    hass: HomeAssistant,
    cloud: FakeWinixCloud,
    entry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that never answers times out per request; the outcome is reported, not hung."""
    monkeypatch.setattr("custom_components.winix.driver.REQUEST_TIMEOUT", 0.05)
    cloud.rules.append(Rule(lambda r: r.kind == "ctrl" and r.attr == MODE, hang=True))

    async with asyncio.timeout(5):
        response = await set_state(hass, FAN_LIVING, mode="manual", airflow="low")

    assert response == {FAN_LIVING: {"ok": False, "steps": 0, "error": "timeout"}}
    # Not retried (outcome unknown), nothing after it sent
    assert cloud.controls() == [(LIVING, MODE, MANUAL)]


async def test_poll_timeout(
    hass: HomeAssistant,
    cloud: FakeWinixCloud,
    entry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hanging poll request times out too, and only counts as one failed poll."""
    monkeypatch.setattr("custom_components.winix.driver.REQUEST_TIMEOUT", 0.05)
    cloud.rules.append(
        Rule(lambda r: r.kind == "state" and r.device == LIVING, hang=True)
    )
    manager = entry.runtime_data

    async with asyncio.timeout(5):
        await manager.async_refresh()

    wrapper = next(
        w for w in manager.get_device_wrappers() if w.device_stub.id == LIVING
    )
    assert wrapper.failed_polls == 1
    assert hass.states.get(FAN_LIVING).state == "on"


# --- the per-device lock ---------------------------------------------------------------------


async def test_lock_serialises_person_and_set_state_on_one_device(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """A person's fan action waits for a set_state in flight on the same device: no interleaving."""
    gate = asyncio.Event()
    cloud.rules.append(Rule(ctrl(LIVING), gate=gate))

    ours = asyncio.create_task(
        set_state(hass, FAN_LIVING, mode="manual", airflow="high", plasmawave=False)
    )
    await wait_until(lambda: len(cloud.controls()) == 1)

    person = asyncio.create_task(
        hass.services.async_call(
            FAN_DOMAIN,
            "set_percentage",
            {ATTR_ENTITY_ID: FAN_LIVING, ATTR_PERCENTAGE: 50},
            blocking=True,
        )
    )
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(cloud.controls()) == 1  # the person's action is waiting for the lock

    gate.set()
    await asyncio.gather(ours, person)

    assert cloud.controls() == [
        # set_state, whole (no power-on: the purifier is running)
        (LIVING, MODE, MANUAL),
        (LIVING, AIRFLOW, HIGH),
        (LIVING, PLASMA, OFF),
        # then the person's set_percentage(50)
        (LIVING, MODE, MANUAL),
        (LIVING, AIRFLOW, MEDIUM),
    ]


async def test_lock_is_per_device(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """A command held in flight on one device doesn't hold up another device."""
    gate = asyncio.Event()
    cloud.rules.append(Rule(ctrl(LIVING), gate=gate))

    living = asyncio.create_task(set_state(hass, FAN_LIVING, mode="auto"))
    await wait_until(lambda: len(cloud.controls(LIVING)) == 1)

    response = await set_state(hass, FAN_BED, mode="manual", airflow="turbo")
    assert response[FAN_BED]["ok"]
    assert len(cloud.controls(LIVING)) == 1  # still held

    gate.set()
    assert (await living)[FAN_LIVING]["ok"]


async def test_command_not_cancelled_halfway(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Cancelling the caller mid-sequence doesn't cut the sequence: it completes, then the lock frees."""
    gate = asyncio.Event()
    cloud.rules.append(Rule(ctrl(LIVING), gate=gate))

    task = asyncio.create_task(
        set_state(hass, FAN_LIVING, mode="manual", airflow="high", plasmawave=False)
    )
    await wait_until(lambda: len(cloud.controls()) == 1)
    task.cancel()
    await asyncio.sleep(0)
    gate.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    await wait_until(lambda: len(cloud.controls()) == 3)
    assert [c[1] for c in cloud.controls()] == [MODE, AIRFLOW, PLASMA]

    # The lock was released after the sequence: a next command goes through
    response = await set_state(hass, FAN_LIVING, plasmawave=True)
    assert response[FAN_LIVING]["ok"]


# --- availability and the poll loop ----------------------------------------------------------


async def test_set_state_unknown_entity_raises(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """An entity that isn't a Winix purifier is an error, not skipped."""
    with pytest.raises(ServiceValidationError, match="not a Winix purifier"):
        await set_state(hass, "fan.nonexistent", mode="auto")
    assert cloud.controls() == []


async def test_set_state_unavailable_entity_raises(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """An unavailable purifier raises (an entity service would skip it silently); nothing sent."""
    cloud.rules.append(
        Rule(lambda r: r.kind != "ctrl" and r.device == LIVING, status=500, count=3)
    )
    manager = entry.runtime_data
    for _ in range(3):
        await manager.async_refresh()
    assert hass.states.get(FAN_LIVING).state == STATE_UNAVAILABLE

    with pytest.raises(HomeAssistantError, match="unavailable"):
        await set_state(hass, [FAN_BED, FAN_LIVING], mode="auto")
    assert cloud.controls() == []


async def test_availability_debounced_and_devices_independent(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Unavailable only after 3 failed polls in a row; the other device keeps updating meanwhile."""
    cloud.rules.append(
        Rule(lambda r: r.kind != "ctrl" and r.device == LIVING, status=503, count=3)
    )
    manager = entry.runtime_data

    # Poll 1 fails for the living room (polled first); the bedroom still updates.
    cloud.attributes[BED][MODE] = MANUAL
    cloud.attributes[BED][AIRFLOW] = HIGH
    await manager.async_refresh()
    assert hass.states.get(FAN_LIVING).state == "on"  # still available, last state kept
    assert hass.states.get(FAN_BED).attributes[ATTR_PERCENTAGE] == 75

    # Poll 2: still available
    cloud.attributes[BED][AIRFLOW] = TURBO
    await manager.async_refresh()
    assert hass.states.get(FAN_LIVING).state == "on"
    assert hass.states.get(FAN_BED).attributes[ATTR_PERCENTAGE] == 100

    # Poll 3: now unavailable
    await manager.async_refresh()
    assert hass.states.get(FAN_LIVING).state == STATE_UNAVAILABLE
    assert hass.states.get(FAN_BED).state == "on"

    # Next good poll: back
    await manager.async_refresh()
    assert hass.states.get(FAN_LIVING).state == "on"


async def test_cloud_reports_disconnected_is_unavailable_at_once(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """A successful poll saying the device is offline is a fact, not a failure: no debounce. The
    connection status is asked every CONNECTION_CHECK_S (bd.8-beta.2): the first one after it."""
    from unittest.mock import patch  # noqa: PLC0415

    cloud.connected[LIVING] = False
    with patch("custom_components.winix.device_wrapper.CONNECTION_CHECK_S", 0):
        for _ in range(2):  # one device's connection status per round (bd.8-beta.3)
            await entry.runtime_data.async_refresh()
    assert hass.states.get(FAN_LIVING).state == STATE_UNAVAILABLE


# --- no optimistic write from set_state; no forced refreshes ---------------------------------


async def test_set_state_no_optimistic_write(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """The entity changes only when the cloud reports; set_state writes nothing itself. The
    command state machine's one extra poll (VERIFY_POLL_DELAY_S) brings the report."""
    before = hass.states.get(FAN_LIVING)
    assert before.attributes[ATTR_PRESET_MODE] == "Auto (PlasmaWave off)"

    response = await set_state(hass, FAN_LIVING, mode="manual", airflow="high")
    assert response[FAN_LIVING]["ok"]
    await hass.async_block_till_done()

    after = hass.states.get(FAN_LIVING)
    assert after.state == before.state
    assert after.attributes == before.attributes
    assert after.last_updated == before.last_updated
    assert cloud.polls() == 0  # nothing until the extra poll

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert cloud.polls() == 1  # one poll of this device (the state; bd.8-beta.2: no connection check)
    polled = hass.states.get(FAN_LIVING)
    assert polled.attributes[ATTR_PRESET_MODE] == "Manual (PlasmaWave off)"
    assert polled.attributes[ATTR_PERCENTAGE] == 75
    assert polled.attributes["airflow"] == "high"


async def test_plasmawave_off_no_forced_refresh(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """winix.plasmawave_off sends once and polls nothing (now or ~1 s / ~12 s later)."""
    cloud.attributes[LIVING][PLASMA] = ON
    await entry.runtime_data.async_refresh()
    cloud.requests.clear()

    await hass.services.async_call(
        WINIX_DOMAIN, "plasmawave_off", {ATTR_ENTITY_ID: FAN_LIVING}, blocking=True
    )
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))
    await hass.async_block_till_done()

    assert cloud.controls() == [(LIVING, PLASMA, OFF)]
    assert cloud.polls() == 0


async def test_legacy_plasmawave_off_skips_when_already_off(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """The legacy service keeps its guard: already off -> nothing sent (automations call it every run)."""
    await hass.services.async_call(
        WINIX_DOMAIN, "plasmawave_off", {ATTR_ENTITY_ID: FAN_LIVING}, blocking=True
    )
    await hass.services.async_call(WINIX_DOMAIN, "plasmawave_off", {}, blocking=True)

    assert cloud.controls() == []


# --- people's fan actions: forced, optimistic state is what was requested --------------------


async def test_set_percentage_optimistic_state_is_requested_speed(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """fan.set_percentage(50) from Auto shows Manual at medium (not an invented low), no refresh."""
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_percentage",
        {ATTR_ENTITY_ID: FAN_LIVING, ATTR_PERCENTAGE: 50},
        blocking=True,
    )

    state = hass.states.get(FAN_LIVING)
    assert state.attributes[ATTR_PRESET_MODE] == "Manual (PlasmaWave off)"
    assert state.attributes["airflow"] == "medium"
    assert state.attributes[ATTR_PERCENTAGE] == 50
    assert cloud.controls() == [
        (LIVING, MODE, MANUAL),
        (LIVING, AIRFLOW, MEDIUM),
    ]

    # One extra poll of this device after the speed (the command state machine), nothing more
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))
    await hass.async_block_till_done()
    assert cloud.polls() == 1  # this device's state (bd.8-beta.2: no connection check)


async def test_set_preset_auto_optimistic_airflow_unknown(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Auto (PlasmaWave off) from Manual: optimistic Auto, airflow unknown (not "low"); all sent."""
    cloud.attributes[LIVING][MODE] = MANUAL
    cloud.attributes[LIVING][AIRFLOW] = HIGH
    await entry.runtime_data.async_refresh()
    cloud.requests.clear()

    await hass.services.async_call(
        FAN_DOMAIN,
        "set_preset_mode",
        {ATTR_ENTITY_ID: FAN_LIVING, ATTR_PRESET_MODE: "Auto (PlasmaWave off)"},
        blocking=True,
    )

    state = hass.states.get(FAN_LIVING)
    assert state.attributes[ATTR_PRESET_MODE] == "Auto (PlasmaWave off)"
    assert state.attributes["airflow"] is None
    assert cloud.controls() == [
        (LIVING, MODE, AUTO),
        (LIVING, PLASMA, OFF),
    ]


async def test_fan_actions_forced(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """A person's action is sent even when the cache says it's already so (the cache can be stale),
    except power-on to a running purifier (it would turn PlasmaWave on; beta.4)."""
    # Already on in Auto: turn_on still sends Auto
    await hass.services.async_call(
        FAN_DOMAIN, "turn_on", {ATTR_ENTITY_ID: FAN_LIVING}, blocking=True
    )
    assert cloud.controls() == [(LIVING, MODE, AUTO)]

    cloud.requests.clear()
    await hass.services.async_call(
        FAN_DOMAIN, "turn_off", {ATTR_ENTITY_ID: FAN_LIVING}, blocking=True
    )
    await hass.services.async_call(
        FAN_DOMAIN, "turn_off", {ATTR_ENTITY_ID: FAN_LIVING}, blocking=True
    )
    assert cloud.controls() == [(LIVING, POWER, OFF), (LIVING, POWER, OFF)]
    assert hass.states.get(FAN_LIVING).state == "off"
    assert cloud.polls() == 0


async def test_speed_change_on_a_running_purifier_leaves_plasmawave_off(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """beta.4: a person's (or the automation's) speed change sends no power-on to a running purifier,
    so the C909 doesn't turn PlasmaWave back on (2026-12-04 night)."""
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_percentage",
        {ATTR_ENTITY_ID: FAN_LIVING, ATTR_PERCENTAGE: 50},
        blocking=True,
    )
    assert (LIVING, POWER, ON) not in cloud.controls()
    assert cloud.attributes[LIVING][PLASMA] == OFF


async def test_set_state_powers_on_a_purifier_that_is_off(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """Off (as last reported): a mode change powers it on first; PlasmaWave false fixes the side effect."""
    await hass.services.async_call(
        FAN_DOMAIN, "turn_off", {ATTR_ENTITY_ID: FAN_LIVING}, blocking=True
    )
    cloud.requests.clear()
    await set_state(hass, FAN_LIVING, mode="auto", plasmawave=False)
    assert cloud.controls() == [
        (LIVING, POWER, ON),
        (LIVING, MODE, AUTO),
        (LIVING, PLASMA, OFF),
    ]
    assert cloud.attributes[LIVING][PLASMA] == OFF


async def test_set_state_explicit_on_is_always_sent(
    hass: HomeAssistant, cloud: FakeWinixCloud, entry
) -> None:
    """`on: true` is the caller's explicit ask: sent even to a running purifier."""
    await set_state(hass, FAN_LIVING, on=True, plasmawave=False)
    assert cloud.controls() == [(LIVING, POWER, ON), (LIVING, PLASMA, OFF)]
