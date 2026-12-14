"""The command state machine in the integration (fake cloud, Home Assistant): the superseded fix,
the fan's command_state / command_outcome / command_id, Auto verified, changed, no_report, the extra
poll and unload."""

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
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from .fake_cloud import FakeWinixCloud, purifier_stub, setup_with_cloud, wait_until  # noqa: TID251

A, B = "dev_a", "dev_b"
FAN_A, FAN_B = "fan.winix_room_a", "fan.winix_room_b"
DARK_AUTO = {"A02": "1", "A03": "01", "A04": "06", "A07": "0"}
START = "2030-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Don't wait a real second before the 500/503 retry."""
    monkeypatch.setattr("custom_components.winix.driver.RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeWinixCloud:
    fake = FakeWinixCloud()
    for device in (A, B):
        fake.add_device(device, A21="1", **DARK_AUTO)
    return fake


@pytest.fixture
async def entry(hass: HomeAssistant, cloud, freezer, enable_custom_integrations):
    freezer.move_to(START)
    config_entry = await setup_with_cloud(
        hass,
        cloud,
        [purifier_stub(A, "Room A", "aa01"), purifier_stub(B, "Room B", "aa02")],
    )
    cloud.requests.clear()
    return config_entry


def wrapper(entry, device):
    return next(
        w
        for w in entry.runtime_data.get_device_wrappers()
        if w.device_stub.id == device
    )


def now_ms() -> int:
    return int(dt_util.utcnow().timestamp() * 1000)


async def report(
    entry, cloud, freezer, seconds: float, made_after_ms: int, devices=(A,), **raw
) -> None:
    """Poll `seconds` later; the purifiers report `raw`, made `made_after_ms` after their last
    command request started."""
    for device in devices:
        cloud.creation_time[device] = (
            wrapper(entry, device)._last_request_t0 + made_after_ms
        )  # noqa: SLF001
        cloud.attributes[device].update(raw)
    freezer.tick(timedelta(seconds=seconds))
    await entry.runtime_data.async_refresh()


def attrs(hass, fan):
    state = hass.states.get(fan).attributes
    return state["command_state"], state["command_outcome"], state["command_id"]


async def set_percentage(hass, fan, percentage, context):
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_percentage",
        {ATTR_ENTITY_ID: fan, ATTR_PERCENTAGE: percentage},
        blocking=True,
        context=context,
    )


async def test_queued_plasmawave_run_doesnt_supersede(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """The beta.4 puzzle: one automation run sets both purifiers' speed (one context); its queued
    next run calls winix.plasmawave_off for each (another context, sending nothing). The verifies
    go on and end confirmed (beta.4 recorded `superseded` for both)."""
    run1 = Context()
    for fan in (FAN_A, FAN_B):
        await set_percentage(hass, fan, 50, run1)
        await hass.services.async_call(
            WINIX_DOMAIN,
            "plasmawave_off",
            {ATTR_ENTITY_ID: fan},
            blocking=True,
            context=run1,
        )
    run2 = Context()  # the queued run
    for fan in (FAN_A, FAN_B):
        await hass.services.async_call(
            WINIX_DOMAIN,
            "plasmawave_off",
            {ATTR_ENTITY_ID: fan},
            blocking=True,
            context=run2,
        )
    assert attrs(hass, FAN_A) == ("verifying", None, run1.id)
    assert len(cloud.controls()) == 4  # A03, A04 per purifier; no PlasmaWave sent

    await report(entry, cloud, freezer, 20, 400, (A, B), A03="02", A04="02")
    for fan in (FAN_A, FAN_B):
        assert attrs(hass, fan) == ("settled", "confirmed", run1.id)
    for device in (A, B):
        verifies = [
            r for r in wrapper(entry, device).trace.ring if r["type"] == "verify"
        ]
        assert [v["outcome"] for v in verifies] == ["confirmed"]


async def test_newer_speed_command_still_supersedes(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    first, second = Context(), Context()
    await set_percentage(hass, FAN_A, 50, first)
    await set_percentage(hass, FAN_A, 100, second)
    verifies = [r for r in wrapper(entry, A).trace.ring if r["type"] == "verify"]
    assert [(v["outcome"], v["cmd"]) for v in verifies] == [("superseded", first.id)]
    assert attrs(hass, FAN_A) == ("verifying", None, second.id)


async def test_attributes_through_a_resend(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """verifying -> resending -> verifying -> settled/confirmed, all under the call's id."""
    context = Context()
    await set_percentage(hass, FAN_A, 50, context)
    assert attrs(hass, FAN_A) == ("verifying", None, context.id)

    await report(
        entry, cloud, freezer, 20, 300, A03="02", A04="01"
    )  # dropped: Manual · Low
    await wait_until(lambda: cloud.controls()[-1] == (A, "A04", "02"))
    await wait_until(lambda: wrapper(entry, A).command_state == "verifying")
    resend = [r for r in wrapper(entry, A).trace.ring if r["type"] == "req"][-1]
    assert (resend["resend"], resend["cmd"]) == (1, context.id)

    await report(entry, cloud, freezer, 10, 500, A04="02")
    assert attrs(hass, FAN_A) == ("settled", "confirmed", context.id)


async def test_auto_is_verified_and_resent(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """An Auto command whose first fresh report shows Manual at a speed: Auto is sent once more."""
    cloud.attributes[A].update(A03="02", A04="03")
    await entry.runtime_data.async_refresh()
    context = Context()
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_preset_mode",
        {ATTR_ENTITY_ID: FAN_A, ATTR_PRESET_MODE: "Auto (PlasmaWave off)"},
        blocking=True,
        context=context,
    )
    assert attrs(hass, FAN_A)[0] == "verifying"
    await report(entry, cloud, freezer, 20, 300, A03="02", A04="03")
    await wait_until(lambda: cloud.controls()[-1] == (A, "A03", "01"))
    await wait_until(lambda: wrapper(entry, A).command_state == "verifying")
    await report(entry, cloud, freezer, 10, 300, A03="01", A04="06")
    assert attrs(hass, FAN_A) == ("settled", "confirmed", context.id)


async def test_late_wrong_report_is_changed(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """A wrong report made more than DROP_WINDOW_S after the request: someone changed it."""
    await set_percentage(hass, FAN_A, 50, Context())
    await report(entry, cloud, freezer, 30, 15_000, A03="02", A04="01")
    assert attrs(hass, FAN_A)[:2] == ("settled", "changed")
    assert cloud.controls()[-1] == (A, "A04", "02")  # nothing resent


async def test_no_fresh_report_is_no_report(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    await set_percentage(hass, FAN_A, 50, Context())
    for _ in range(3):  # the old report, polled for over 60 s
        freezer.tick(timedelta(seconds=30))
        await entry.runtime_data.async_refresh()
    assert attrs(hass, FAN_A)[:2] == ("settled", "no_report")


async def test_failed_command(hass: HomeAssistant, cloud, freezer, entry) -> None:
    from .fake_cloud import Rule  # noqa: PLC0415

    cloud.rules.append(
        Rule(lambda r: r.kind == "ctrl" and r.attr == "A04", status=500, count=2)
    )
    with pytest.raises(Exception):  # noqa: B017, PT011
        await set_percentage(hass, FAN_A, 50, Context())
    assert wrapper(entry, A).command_outcome == "failed"


async def test_extra_poll_after_a_verified_command(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """One poll of this purifier VERIFY_POLL_DELAY_S after the request, so the verdict comes in
    seconds."""
    context = Context()
    await set_percentage(hass, FAN_A, 50, context)
    cloud.creation_time[A] = wrapper(entry, A)._last_request_t0 + 400  # noqa: SLF001
    cloud.attributes[A].update(A03="02", A04="02")
    polls = cloud.polls()
    freezer.tick(timedelta(seconds=5.5))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert cloud.polls() == polls + 1  # the state of that one purifier (bd.8-beta.2: no connection check)
    assert {r.device for r in cloud.requests[-1:]} == {A}
    assert attrs(hass, FAN_A) == ("settled", "confirmed", context.id)


async def test_plasmawave_command_alone_is_sent(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """A PlasmaWave command that sends something, with nothing being verified: sent."""
    cloud.attributes[A]["A07"] = "1"
    await entry.runtime_data.async_refresh()
    context = Context()
    await hass.services.async_call(
        WINIX_DOMAIN,
        "plasmawave_off",
        {ATTR_ENTITY_ID: FAN_A},
        blocking=True,
        context=context,
    )
    assert wrapper(entry, A).command_outcome == "sent"
    assert wrapper(entry, A).command_id == context.id


async def test_unload_cancels_and_records(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    await set_percentage(hass, FAN_A, 50, Context())
    w = wrapper(entry, A)
    assert w.command_state == "verifying"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert w.command_state is None
    assert any(r["type"] == "state" and r["event"] == "unloaded" for r in w.trace.ring)
    polls = cloud.polls()
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert cloud.polls() == polls  # the extra poll was cancelled
    await asyncio.sleep(0)


async def test_extra_poll_updates_only_that_purifier(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """The extra poll rewrites only the commanded purifier's entities: the others keep their
    last_reported (Air control counts it as a report)."""
    other_before = hass.states.get(FAN_B)
    room_b = {
        s.entity_id: s.last_reported
        for s in hass.states.async_all()
        if "room_b" in s.entity_id
    }
    await set_percentage(hass, FAN_A, 50, Context())
    cloud.creation_time[A] = wrapper(entry, A)._last_request_t0 + 400  # noqa: SLF001
    cloud.attributes[A].update(A03="02", A04="02")
    freezer.tick(timedelta(seconds=5.5))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    assert attrs(hass, FAN_A)[:2] == ("settled", "confirmed")  # A was updated
    other_after = hass.states.get(FAN_B)
    assert other_after.last_reported == other_before.last_reported
    assert other_after.last_updated == other_before.last_updated
    assert len(room_b) > 1
    assert {
        s.entity_id: s.last_reported
        for s in hass.states.async_all()
        if "room_b" in s.entity_id
    } == room_b


async def test_no_restart_after_unload(
    hass: HomeAssistant, cloud, freezer, entry
) -> None:
    """A command still running when the integration unloads doesn't restart the machine."""
    w = wrapper(entry, A)
    w.unload()
    w.command_started("late", True)
    w._on_request(  # noqa: SLF001
        attr="A04", value="02", t0=now_ms(), ms=100, result="ok", http=200
    )
    w.command_finished("late")
    assert w.command_state is None
    assert w._cancel_poll is None  # noqa: SLF001
