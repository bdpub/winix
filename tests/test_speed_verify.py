"""beta.3 tests (issue #30): wait for the switch to Manual before a speed, verify the speed at the
first fresh report and resend it once, keep the optimistic state over stale reports, and count fresh
reports from the last request's start. Replays use the real timings of 2026-12-06/07."""

import asyncio
from datetime import datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.winix import device_wrapper as dw
from custom_components.winix.const import WINIX_DOMAIN
from homeassistant.components.fan import (
    ATTR_PERCENTAGE,
    ATTR_PRESET_MODE,
    DOMAIN as FAN_DOMAIN,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .fake_cloud import (  # noqa: TID251
    FakeWinixCloud,
    Rule,
    purifier_stub,
    setup_with_cloud,
    wait_until,
)

DEV = "dev_andrew"
FAN = "fan.winix_andrew_s_room"
DARK_AUTO = {"A02": "1", "A03": "01", "A04": "06", "A05": "02", "A07": "0", "S14": "1"}


def ms(text: str) -> int:
    """Epoch ms of an ISO time."""
    return int(datetime.fromisoformat(text).timestamp() * 1000)


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Don't wait a real second before the 500/503 retry."""
    monkeypatch.setattr("custom_components.winix.driver.RETRY_DELAY", 0)


@pytest.fixture
def cloud() -> FakeWinixCloud:
    """Andrew's Room in Winix's dark-room Auto (sleep airflow)."""
    fake = FakeWinixCloud()
    fake.add_device(DEV, A21="1257", **DARK_AUTO)
    return fake


async def setup(hass, cloud, freezer, at: str, created: str):
    """Set up at a given time, with the purifier's last report made at `created`."""
    freezer.move_to(at)
    cloud.creation_time[DEV] = ms(created)
    entry = await setup_with_cloud(
        hass, cloud, [purifier_stub(DEV, "Andrew's Room", "aa0000000003")]
    )
    cloud.requests.clear()
    return entry


def latencies(cloud: FakeWinixCloud, freezer: FrozenDateTimeFactory, *values_ms: int):
    """Make the cloud take these times (ms) to answer the next control requests, in order."""
    pending = list(values_ms)

    def tick(request) -> None:
        if request.kind == "ctrl" and pending:
            freezer.tick(timedelta(milliseconds=pending.pop(0)))

    cloud.before_answer = tick


def wrapper_of(entry):
    """The device wrapper."""
    return entry.runtime_data.get_device_wrappers()[0]


async def set_percentage(hass, percentage: int, context: Context | None = None) -> None:
    """fan.set_percentage."""
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_percentage",
        {ATTR_ENTITY_ID: FAN, ATTR_PERCENTAGE: percentage},
        blocking=True,
        context=context,
    )


async def poll_report(entry, cloud, freezer, at: str, created: str, **raw: str) -> None:
    """Poll at `at`, the cloud holding a report made at `created` with these attributes."""
    freezer.move_to(at)
    cloud.creation_time[DEV] = ms(created)
    cloud.attributes[DEV].update(raw)
    await entry.runtime_data.async_refresh()


def requests(entry) -> list[dict]:
    """The trace's request records."""
    return [r for r in wrapper_of(entry).trace.ring if r["type"] == "req"]


def outcomes(entry) -> list[tuple]:
    """The trace's verify outcomes: (outcome, speed, reported)."""
    return [
        (r["outcome"], r["speed"], r.get("reported"))
        for r in wrapper_of(entry).trace.ring
        if r["type"] == "verify"
    ]


# --- 1. wait for the mode switch ---------------------------------------------------------------


@pytest.fixture
def waits(cloud: FakeWinixCloud, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record each mode-switch wait as the number of cloud requests made before it."""
    seen: list[int] = []

    async def wait() -> None:
        seen.append(len(cloud.requests))

    monkeypatch.setattr(dw, "_wait_for_mode_switch", wait)
    return seen


async def test_wait_between_mode_and_speed_from_auto(
    hass: HomeAssistant, cloud, freezer, waits, enable_custom_integrations
) -> None:
    """From Auto: mode, wait, speed (fan action and set_state)."""
    await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )

    await set_percentage(hass, 50)
    assert cloud.controls() == [(DEV, "A03", "02"), (DEV, "A04", "02")]
    assert waits == [1]  # after the mode request, before the speed


async def test_set_state_waits_from_auto_not_from_manual(
    hass: HomeAssistant, cloud, freezer, waits, enable_custom_integrations
) -> None:
    """set_state: the wait follows a switch to Manual before a speed; none when already Manual
    or without a speed."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )

    response = await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "mode": "manual", "airflow": "high", "plasmawave": False},
        blocking=True,
        return_response=True,
    )
    assert response[FAN] == {
        "ok": True,
        "steps": 3,
        "error": None,
    }  # the wait isn't a step
    assert cloud.controls() == [
        (DEV, "A03", "02"),
        (DEV, "A04", "03"),
        (DEV, "A07", "0"),
    ]
    assert waits == [1]

    # Now Manual (polled): no wait
    await poll_report(
        entry, cloud, freezer, "2026-12-07T06:21:30+00:00", "2026-12-07T06:21:00+00:00"
    )
    cloud.requests.clear()
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "airflow": "turbo"},
        blocking=True,
    )
    await set_percentage(hass, 50)
    assert cloud.controls() == [
        (DEV, "A03", "02"),
        (DEV, "A04", "05"),
        (DEV, "A03", "02"),
        (DEV, "A04", "02"),
    ]
    assert waits == [1]

    # Manual without a speed: no wait
    await hass.services.async_call(
        WINIX_DOMAIN, "set_state", {ATTR_ENTITY_ID: FAN, "mode": "auto"}, blocking=True
    )
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:23:00+00:00",
        "2026-12-07T06:22:50+00:00",
        A03="01",
    )
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "mode": "manual"},
        blocking=True,
    )
    assert waits == [1]


async def test_wait_is_inside_the_device_lock(
    hass: HomeAssistant, cloud, freezer, monkeypatch, enable_custom_integrations
) -> None:
    """Another command waits for the whole sequence, including the wait."""
    await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    gate = asyncio.Event()

    async def wait() -> None:
        await gate.wait()

    monkeypatch.setattr(dw, "_wait_for_mode_switch", wait)

    ours = asyncio.create_task(set_percentage(hass, 75, Context()))
    await wait_until(lambda: len(cloud.controls()) == 1)
    other = asyncio.create_task(
        hass.services.async_call(
            WINIX_DOMAIN,
            "set_state",
            {ATTR_ENTITY_ID: FAN, "plasmawave": True},
            blocking=True,
        )
    )
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(cloud.controls()) == 1  # held during the wait
    gate.set()
    await asyncio.gather(ours, other)
    assert [c[1] for c in cloud.controls()] == ["A03", "A04", "A07"]


async def test_wait_uses_the_constant(
    hass: HomeAssistant, cloud: FakeWinixCloud, monkeypatch, enable_custom_integrations
) -> None:
    """The wait is MODE_SWITCH_WAIT_S (real clock, a short value)."""
    monkeypatch.setattr(dw, "MODE_SWITCH_WAIT_S", 0.05)
    entry = await setup_with_cloud(
        hass, cloud, [purifier_stub(DEV, "Andrew's Room", "aa0000000003")]
    )
    await set_percentage(hass, 50)
    first, second = requests(entry)[-2:]
    assert second["t0"] - (first["t0"] + first["ms"]) >= 45


def test_wait_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    """2 s, from the traces (see the comment at MODE_SWITCH_WAIT_S)."""
    monkeypatch.undo()  # the tests' 0 s
    assert dw.MODE_SWITCH_WAIT_S == 2.0


async def test_unit_model_wait_fixes_the_drop(
    hass: HomeAssistant, cloud, freezer, monkeypatch, enable_custom_integrations
) -> None:
    """With a unit that drops a speed during the switch (1 s): beta.2's timing lands at Low; with
    the 2 s wait the speed is applied."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    cloud.switch_ms[DEV] = 1000
    latencies(cloud, freezer, 256, 309)

    async def wait() -> None:
        freezer.tick(timedelta(seconds=2))

    monkeypatch.setattr(dw, "_wait_for_mode_switch", wait)
    await set_percentage(hass, 50)
    assert cloud.attributes[DEV]["A03"] == "02"
    assert cloud.attributes[DEV]["A04"] == "02"  # applied

    # Without the wait (beta.2's timing) the same unit lands at Low
    monkeypatch.setattr(dw, "_wait_for_mode_switch", lambda: asyncio.sleep(0))
    cloud.attributes[DEV].update(DARK_AUTO)
    await poll_report(
        entry, cloud, freezer, "2026-12-07T06:30:00+00:00", "2026-12-07T06:29:00+00:00"
    )
    latencies(cloud, freezer, 256, 309)
    await set_percentage(hass, 50)
    assert cloud.attributes[DEV]["A04"] == "01"


# --- 2. verify and resend once; 3. stale reports; real failure timings -------------------------


async def test_replay_2220_stale_poll_then_resend(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """Andrew's Room 2026-12-06 22:20:53 (PST), beta.2 timing: mode .578 (256 ms), speed .835
    (309 ms). Poll 54.221 returns the 22:19:15 report: kept optimistic. Poll 22:21:25 returns the
    22:20:54.085 report, Manual · Low: the speed is resent once, then confirmed."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    latencies(cloud, freezer, 256, 309)
    context = Context()

    await set_percentage(hass, 50, context)
    assert cloud.controls() == [(DEV, "A03", "02"), (DEV, "A04", "02")]
    state = hass.states.get(FAN)
    assert (state.attributes[ATTR_PRESET_MODE], state.attributes["airflow"]) == (
        "Manual (PlasmaWave off)",
        "medium",
    )

    # 22:20:54.221: a report from before the command (still Auto · Sleep): not shown
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:20:54.221+00:00",
        "2026-12-07T06:19:15.032+00:00",
        A03="01",
        A04="06",
    )
    state = hass.states.get(FAN)
    assert state.attributes["airflow"] == "medium"
    assert state.attributes["state_source"] == "optimistic"
    assert wrapper_of(entry).trace.ring[-1]["stale"] is True

    # 22:21:25.438: the purifier's own report (54.085, during the speed request): Manual · Low
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:21:25.438+00:00",
        "2026-12-07T06:20:54.085+00:00",
        A03="02",
        A04="01",
    )
    await wait_until(lambda: len(cloud.controls()) == 3)
    assert cloud.controls()[-1] == (DEV, "A04", "02")
    resend = requests(entry)[-1]
    assert resend["resend"] == 1
    assert resend["cmd"] == context.id
    await wait_until(lambda: outcomes(entry) == [("resent", "medium", "01")])
    await hass.async_block_till_done()
    state = hass.states.get(FAN)
    assert state.attributes["airflow"] == "low"  # what was reported, honestly
    assert (
        state.attributes["reports_since_command"] == 0
    )  # waiting for reports after the resend

    # The next fresh report shows Medium: confirmed, nothing more sent
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:21:56.876+00:00",
        "2026-12-07T06:21:26.000+00:00",
        A04="02",
    )
    state = hass.states.get(FAN)
    assert state.attributes["airflow"] == "medium"
    assert state.attributes["reports_since_command"] == 1
    assert len(cloud.controls()) == 3


async def test_replay_0613_resend_once_never_loops(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """Andrew's Room 2026-12-07 06:13:55 (PST): mode .288 (211 ms), speed .499 (246 ms); the
    first poll (06:14:17.594) has the 06:13:55.763 report, Manual · Low: one resend of High. If
    Low is reported again, nothing more is sent."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T14:13:55.288+00:00",
        "2026-12-07T14:12:00.000+00:00",
    )
    latencies(cloud, freezer, 211, 246)

    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "mode": "manual", "airflow": "high"},
        blocking=True,
    )
    assert [r["t0"] for r in requests(entry)] == [
        ms("2026-12-07T14:13:55.288+00:00"),
        ms("2026-12-07T14:13:55.499+00:00"),
    ]

    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T14:14:17.594+00:00",
        "2026-12-07T14:13:55.763+00:00",
        A03="02",
        A04="01",
    )
    await wait_until(lambda: len(cloud.controls()) == 3)
    assert cloud.controls()[-1] == (DEV, "A04", "03")
    await wait_until(lambda: outcomes(entry) == [("resent", "high", "01")])

    # Low again in the next fresh report: no second resend
    cloud.before_answer = None
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T14:14:48.535+00:00",
        "2026-12-07T14:14:18.000+00:00",
        A04="01",
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(cloud.controls()) == 3


async def test_replay_success_no_resend(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """Andrew's Room 2026-12-07 07:24:58 (PST): the first report (59.250) shows Medium."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T15:24:58.375+00:00",
        "2026-12-07T15:23:00.000+00:00",
    )
    latencies(cloud, freezer, 355, 330)
    await set_percentage(hass, 50)

    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T15:25:16.661+00:00",
        "2026-12-07T15:24:59.250+00:00",
        A03="02",
        A04="02",
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(cloud.controls()) == 2
    state = hass.states.get(FAN)
    assert state.attributes["reports_since_command"] == 1
    assert state.attributes["state_source"] == "poll"
    assert outcomes(entry) == [("confirmed", "medium", "02")]


async def test_another_call_drops_the_pending_verify(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """A person's command (another context) before the fresh report: no resend of the old speed."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await set_percentage(hass, 50, Context())  # ours

    freezer.tick(timedelta(seconds=5))
    await hass.services.async_call(  # a person: Manual (keep whatever speed)
        FAN_DOMAIN,
        "set_preset_mode",
        {ATTR_ENTITY_ID: FAN, ATTR_PRESET_MODE: "Manual (PlasmaWave off)"},
        blocking=True,
        context=Context(),
    )
    sent = len(cloud.controls())

    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:21:30+00:00",
        "2026-12-07T06:21:00+00:00",
        A03="02",
        A04="01",
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(cloud.controls()) == sent
    assert outcomes(entry) == [("superseded", "medium", None)]


async def test_stale_poll_after_set_state_is_shown(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """set_state writes no optimistic state, so a stale report is simply shown (and traced)."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "airflow": "medium"},
        blocking=True,
    )
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:20:54.221+00:00",
        "2026-12-07T06:19:15.032+00:00",
        A03="01",
        A04="06",
    )
    state = hass.states.get(FAN)
    assert state.attributes["state_source"] == "poll"
    assert state.attributes[ATTR_PRESET_MODE] == "Auto (PlasmaWave off)"
    assert wrapper_of(entry).trace.ring[-1]["stale"] is True


async def test_stale_hold_is_bounded(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """After STALE_HOLD_MAX_MS, even a stale report replaces the optimistic state."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await set_percentage(hass, 50)
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:26:00+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    assert hass.states.get(FAN).attributes["state_source"] == "poll"


# --- 4. fresh reports counted from the last request's start ------------------------------------


async def test_report_during_the_request_counts(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """2026-12-06 23:15:58.125: the purifier reported before the HTTP reply returned; it counts."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T07:15:57.374+00:00",
        "2026-12-07T07:14:00.000+00:00",
    )
    latencies(cloud, freezer, 380, 424)
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "mode": "auto", "plasmawave": False},
        blocking=True,
    )
    # last request: .754 + 424 ms = 58.178; the report was made at 58.125 (before the reply)
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T07:15:59.612+00:00",
        "2026-12-07T07:15:58.125+00:00",
        A03="01",
        A04="06",
    )
    assert hass.states.get(FAN).attributes["reports_since_command"] == 1


@pytest.mark.parametrize(
    ("arrives_s", "resent"),
    [(31.6, True), (59.0, True), (61.0, False), (95.0, False)],
)
async def test_verify_window(
    hass: HomeAssistant, cloud, freezer, arrives_s, resent, enable_custom_integrations
) -> None:
    """Only a fresh report reaching Home Assistant within VERIFY_WINDOW_S (60 s) of the last
    request's start is checked; later, the verify has expired and nothing is resent (Air control
    judges it), so the two layers never both resend."""
    assert dw.VERIFY_WINDOW_S == 60
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await set_percentage(hass, 50)
    speed_start = requests(entry)[-1]["t0"]

    # polls before it with the old report (stale), then the first fresh one, Manual · Low
    freezer.move_to(
        datetime.fromtimestamp((speed_start + arrives_s * 1000) / 1000).astimezone()
    )
    cloud.creation_time[DEV] = speed_start + 500
    cloud.attributes[DEV].update(A03="02", A04="01")
    await entry.runtime_data.async_refresh()
    for _ in range(20):
        await asyncio.sleep(0)

    if resent:
        await wait_until(lambda: len(cloud.controls()) == 3)
        assert outcomes(entry)[-1][0] == "resent"
    else:
        assert len(cloud.controls()) == 2
        assert outcomes(entry) == [("expired", "medium", None)]


async def test_verify_other_when_not_manual(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """A fresh report in Auto (or off) isn't the fork's to fix: no resend, outcome other."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await set_percentage(hass, 50)
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:21:25+00:00",
        "2026-12-07T06:21:00+00:00",
        A03="01",
        A04="06",
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(cloud.controls()) == 2
    assert outcomes(entry) == [("other", "medium", "06")]


async def test_verify_outcome_in_the_event(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """The window's event carries the verify outcome."""
    from pytest_homeassistant_custom_component.common import (  # noqa: PLC0415
        async_capture_events,
    )

    events = async_capture_events(hass, "winix_command_trace")
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    context = Context()
    await set_percentage(hass, 50, context)
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:21:25.438+00:00",
        "2026-12-07T06:20:54.085+00:00",
        A03="02",
        A04="01",
    )
    await wait_until(lambda: len(cloud.controls()) == 3)
    await wait_until(lambda: bool(outcomes(entry)))
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:27:00+00:00",
        "2026-12-07T06:21:30+00:00",
        A04="02",
    )

    assert len(events) == 1
    records = events[0].data["records"]
    verify = [r for r in records if r["type"] == "verify"]
    assert verify == [
        {
            "type": "verify",
            "cmd": context.id,
            "t": ms("2026-12-07T06:21:25.438+00:00"),
            "outcome": "resent",
            "speed": "medium",
            "reported": "01",
        }
    ]
    assert [r.get("resend") for r in records if r["type"] == "req"] == [None, None, 1]


# --- review fixes (M1, M2, should-fixes) ---------------------------------------------------------


async def _fresh_manual_report(entry, cloud, freezer, a04: str) -> None:
    """The purifier's first fresh report after the command: Manual at a04."""
    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:21:25+00:00",
        "2026-12-07T06:21:00+00:00",
        A02="1",
        A03="02",
        A04=a04,
    )
    for _ in range(20):
        await asyncio.sleep(0)


async def test_later_sleep_in_the_same_call_cancels_the_verify(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """M1: a speed, then Sleep in the same context: the speed is never resent over Sleep."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    context = Context()
    await set_percentage(hass, 50, context)
    await hass.services.async_call(
        FAN_DOMAIN,
        "set_preset_mode",
        {ATTR_ENTITY_ID: FAN, ATTR_PRESET_MODE: "Sleep"},
        blocking=True,
        context=context,
    )
    sent = len(cloud.controls())

    await _fresh_manual_report(entry, cloud, freezer, "06")
    assert len(cloud.controls()) == sent
    assert outcomes(entry) == [("superseded", "medium", None)]


async def test_turn_on_with_speed_and_sleep_no_resend(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """M1: one fan.turn_on with a percentage and preset Sleep: no Medium resent over Sleep."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await hass.services.async_call(
        FAN_DOMAIN,
        "turn_on",
        {ATTR_ENTITY_ID: FAN, ATTR_PERCENTAGE: 50, ATTR_PRESET_MODE: "Sleep"},
        blocking=True,
    )
    sent = len(cloud.controls())
    assert cloud.controls()[-1] == (DEV, "A04", "06")

    await _fresh_manual_report(
        entry, cloud, freezer, "01"
    )  # even a wrong-looking report
    assert len(cloud.controls()) == sent


async def test_plasmawave_in_the_same_call_keeps_the_verify(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """A PlasmaWave-only request (the legacy automation's plasmawave_off) keeps the check."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    context = Context()
    await set_percentage(hass, 50, context)
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "plasmawave": True},
        blocking=True,
        context=context,
    )
    await _fresh_manual_report(entry, cloud, freezer, "01")
    await wait_until(lambda: cloud.controls()[-1] == (DEV, "A04", "02"))
    await wait_until(lambda: outcomes(entry) == [("resent", "medium", "01")])


async def test_never_resend_over_a_sleep_report(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """A fresh report at sleep airflow (Sleep set at the unit) isn't "another speed": no resend."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await set_percentage(hass, 50)
    await _fresh_manual_report(entry, cloud, freezer, "06")
    assert len(cloud.controls()) == 2
    assert outcomes(entry) == [("other", "medium", "06")]


async def test_failed_command_shows_the_polled_state_at_once(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """M2: the speed request fails (HTTP 500 twice): the next poll shows the purifier's state,
    even a report from before the command (no stale hold for a failed command)."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    cloud.rules.append(
        Rule(lambda r: r.kind == "ctrl" and r.attr == "A04", status=500, count=2)
    )

    with pytest.raises(HomeAssistantError):
        await set_percentage(hass, 50)
    assert wrapper_of(entry).state_source == "optimistic"  # written before the request

    await poll_report(
        entry,
        cloud,
        freezer,
        "2026-12-07T06:20:58+00:00",
        "2026-12-07T06:19:15.032+00:00",
        A03="01",
        A04="06",
    )
    state = hass.states.get(FAN)
    assert state.attributes["state_source"] == "poll"
    assert state.attributes[ATTR_PRESET_MODE] == "Auto (PlasmaWave off)"


async def test_reports_since_command_zero_while_the_resend_is_in_flight(
    hass: HomeAssistant, cloud, freezer, enable_custom_integrations
) -> None:
    """From the moment a resend is decided until its request is done, the count reads 0."""
    entry = await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )
    await set_percentage(hass, 50)
    gate = asyncio.Event()
    cloud.rules.append(Rule(lambda r: r.kind == "ctrl" and r.attr == "A04", gate=gate))
    wrapper = wrapper_of(entry)

    await _fresh_manual_report(entry, cloud, freezer, "01")
    await wait_until(lambda: len(cloud.controls()) == 3)  # the resend, held in flight
    assert wrapper.reports_since_command == 0
    assert hass.states.get(FAN).attributes["reports_since_command"] == 0
    gate.set()
    await wait_until(lambda: bool(outcomes(entry)))
    assert wrapper.reports_since_command == 0  # no report since the resend yet


async def test_wait_after_power_on_before_a_speed(
    hass: HomeAssistant, cloud, freezer, waits, enable_custom_integrations
) -> None:
    """An off purifier (cached Manual): power, mode, wait, speed, for fan actions and set_state."""
    cloud.attributes[DEV].update(A02="0", A03="02", A04="02")
    await setup(
        hass,
        cloud,
        freezer,
        "2026-12-07T06:20:53.578+00:00",
        "2026-12-07T06:19:15.032+00:00",
    )

    await set_percentage(hass, 75)
    assert [c[1] for c in cloud.controls()] == ["A02", "A03", "A04"]
    assert waits == [2]  # after power and mode, before the speed

    cloud.requests.clear()
    waits.clear()
    await hass.services.async_call(
        WINIX_DOMAIN,
        "set_state",
        {ATTR_ENTITY_ID: FAN, "on": True, "airflow": "high"},
        blocking=True,
    )
    assert [c[1] for c in cloud.controls()] == ["A02", "A03", "A04"]
    assert waits == [2]
