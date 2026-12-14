"""A fake Winix cloud at the HTTP boundary: stands in for the aiohttp session the driver uses.

It keeps each device's attributes, applies control requests to them, answers the connection and
state requests from them, and records every request in arrival order. Rules make chosen requests
fail (HTTP status), hang (for timeouts) or wait for a gate (to hold a request in flight).
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import re
import time
from typing import Any
from unittest.mock import Mock, patch

import aiohttp
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.winix.stub import MyWinixDeviceStub
from homeassistant.core import HomeAssistant

from .common import config_entry  # noqa: TID251

_CTRL = re.compile(r"/common/control/devices/([^/]+)/[^/]+/(\w+):(\w+)$")
_CONN = re.compile(r"/common/event/connsttus/devices/([^/]+)$")
_STATE = re.compile(r"/common/event/sttus/devices/([^/]+)$")


@dataclass(frozen=True)
class Request:
    """One request as the cloud received it."""

    kind: str  # ctrl, conn or state
    device: str
    attr: str | None = None
    value: str | None = None


@dataclass
class Rule:
    """Make matching requests fail, hang or wait (for the next `count` matches)."""

    match: Callable[[Request], bool]
    status: int | None = None  # answer with this HTTP status (command not applied)
    hang: bool = False  # never answer (the driver's timeout fires)
    gate: asyncio.Event | None = None  # wait for this event, then answer normally
    count: int = 1
    headers: dict[str, str] | None = None  # with status: the answer's headers (e.g. Retry-After)
    bad_body: bool = False  # answer 200 with a body that isn't JSON


_NOT_JSON = object()


class FakeResponse:
    """Just enough of aiohttp.ClientResponse for the driver."""

    def __init__(self, status: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        """Initialize."""
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        """Raise like aiohttp for 4xx/5xx (with the answer's headers, as aiohttp does)."""
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=Mock(), history=(), status=self.status, message="fake", headers=self.headers
            )

    async def json(self) -> Any:
        """Return the JSON body (a ValueError for a body that isn't JSON, as json.loads gives)."""
        if self._payload is _NOT_JSON:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload

    async def text(self) -> str:
        """Return the text body (a control request's answer)."""
        return '{"statusCode":200,"headers":{"resultCode":"S100","resultMessage":""},"body":{}}'


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class PurifierModel:
    """A purifier as the cloud sees it: its state, and the reports it makes (pure, no I/O).

    - The clock is injected (epoch ms; the tests' frozen clock by default).
    - A report is made `report_delay_ms` after each change, and only on a change (or a routine
      report); the cloud serves it `visible_delay_ms` after it was made, and until then the
      previous report (a stale one).
    - Switching Auto (or Sleep) to Manual lands at Low; a speed (A04) that arrives within
      `switch_ms` of that switch is accepted but not applied (the dropped-speed fault).
    - A change at the unit (buttons, the Winix app) and Winix Auto changing its own airflow.
    """

    attrs: dict[str, str] = field(
        default_factory=lambda: {"A02": "1", "A03": "01", "A04": "06", "A07": "0"}
    )
    clock: Callable[[], int] = _now_ms
    switch_ms: int = 0
    report_delay_ms: int = 300
    visible_delay_ms: int = 0
    reports: list[tuple[int, dict[str, str]]] = field(default_factory=list)
    switch_end: int = 0
    applied: list[tuple[int, str, str]] = field(
        default_factory=list
    )  # (at, attr, value)

    def __post_init__(self) -> None:
        """Start with one report, made a minute ago."""
        if not self.reports:
            self.reports.append((self.clock() - 60_000, dict(self.attrs)))

    def _report(self) -> None:
        self.reports.append((self.clock() + self.report_delay_ms, dict(self.attrs)))

    def command(self, attr: str, value: str) -> bool:
        """Apply a control request; return True if the unit applied it."""
        now = self.clock()
        before = dict(self.attrs)
        if attr == "A03" and value == "02" and self.attrs.get("A03") != "02":
            self.attrs["A03"], self.attrs["A04"] = "02", "01"  # Manual lands at Low
            self.switch_end = now + self.switch_ms
        elif attr == "A03" and value == "02" and self.attrs.get("A04") == "06":
            self.attrs["A04"] = "01"  # Sleep -> Manual: Low
            self.switch_end = now + self.switch_ms
        elif attr == "A04" and now < self.switch_end:
            return False  # accepted, never applied
        elif attr == "A02" and value == "1" and self.attrs.get("A02") != "1":
            self.attrs["A02"] = "1"
            self.attrs["A07"] = "1"  # power-on turns PlasmaWave on (C909)
        else:
            self.attrs[attr] = value
        self.applied.append((now, attr, value))
        if self.attrs != before:
            self._report()
        return True

    def unit_change(self, **attrs: str) -> None:
        """Someone changes the purifier at the unit or in the Winix app."""
        self.attrs.update(attrs)
        self._report()

    def auto_speed(self, code: str) -> None:
        """Winix Auto changes its own airflow (no-op unless in Auto)."""
        if self.attrs.get("A03") == "01" and self.attrs.get("A02") == "1":
            self.attrs["A04"] = code
            self._report()

    def routine_report(self) -> None:
        """The unit reports without a change (every few minutes)."""
        self._report()

    def visible(self) -> tuple[int, dict[str, str]]:
        """The report the cloud serves now: the latest made and visible."""
        now = self.clock()
        shown = [r for r in self.reports if r[0] + self.visible_delay_ms <= now]
        return max(shown, key=lambda r: r[0]) if shown else self.reports[0]


@dataclass
class FakeWinixCloud:
    """The fake cloud."""

    attributes: dict[str, dict[str, str]] = field(default_factory=dict)
    connected: dict[str, bool] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    # The purifier's own report time (epoch ms) and signal, as in the state response
    creation_time: dict[str, int] = field(default_factory=dict)
    rssi: dict[str, str] = field(default_factory=dict)
    # Called with each request before it's answered (e.g. to move a frozen clock: request time)
    before_answer: Callable[[Request], None] | None = None
    # A purifier model (beta.3, from the 2026-12-06/07 traces): switching Auto -> Manual takes
    # switch_ms; the unit reports Manual · Low report_ms after the mode command, and a speed (A04)
    # that arrives before the switch is done is accepted but not applied. Off when not set.
    switch_ms: dict[str, int] = field(default_factory=dict)
    report_ms: int = 507
    _switch_end: dict[str, int] = field(default_factory=dict)
    # Devices served by a PurifierModel (control requests applied to it, reports from it)
    models: dict[str, PurifierModel] = field(default_factory=dict)

    def add_device(self, device_id: str, **attributes: str) -> None:
        """Add a device with its reported attributes (A02 power, A03 mode, ...)."""
        self.attributes[device_id] = dict(attributes)
        self.connected[device_id] = True
        self.creation_time[device_id] = 1796544600000  # 2026-12-06T08:10:00.000Z
        self.rssi[device_id] = "-55"

    def controls(self, device: str | None = None) -> list[tuple[str, str, str]]:
        """Return the control requests received so far: (device, attr, value)."""
        return [
            (r.device, r.attr, r.value)
            for r in self.requests
            if r.kind == "ctrl" and device in (None, r.device)
        ]

    def polls(self) -> int:
        """Return how many state/connection requests were received."""
        return sum(1 for r in self.requests if r.kind != "ctrl")

    async def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """Answer a GET like the Winix cloud."""
        if m := _CTRL.search(url):
            request = Request("ctrl", m.group(1), m.group(2), m.group(3))
        elif m := _CONN.search(url):
            request = Request("conn", m.group(1))
        elif m := _STATE.search(url):
            request = Request("state", m.group(1))
        else:
            raise AssertionError(f"unexpected URL {url}")
        self.requests.append(request)
        arrived = int(time.time() * 1000)
        if self.before_answer is not None:
            self.before_answer(request)

        for rule in self.rules:
            if rule.count > 0 and rule.match(request):
                rule.count -= 1
                if rule.gate is not None:
                    await rule.gate.wait()
                if rule.hang:
                    await asyncio.Event().wait()
                if rule.status is not None:
                    return FakeResponse(rule.status, headers=rule.headers)
                if rule.bad_body:
                    return FakeResponse(200, _NOT_JSON)
                break

        model = self.models.get(request.device)
        if model is not None and request.kind == "ctrl":
            model.command(request.attr, request.value)
            return FakeResponse(200)
        if model is not None and request.kind == "state":
            made, attrs = model.visible()
            return FakeResponse(
                200,
                {
                    "statusCode": 200,
                    "headers": {"resultCode": "S100", "resultMessage": ""},
                    "body": {
                        "deviceId": request.device,
                        "data": [
                            {
                                "attributes": {
                                    **self.attributes.get(request.device, {}),
                                    **attrs,
                                },
                                "rssi": "-55",
                                "creationTime": made,
                            }
                        ],
                    },
                },
            )
        if request.kind == "ctrl" and request.device in self.switch_ms:
            attributes = self.attributes[request.device]
            if (
                request.attr == "A03"
                and request.value == "02"
                and attributes["A03"] != "02"
            ):
                self._switch_end[request.device] = (
                    arrived + self.switch_ms[request.device]
                )
                attributes["A03"], attributes["A04"] = "02", "01"  # Manual lands at Low
                self.creation_time[request.device] = arrived + self.report_ms
                return FakeResponse(200)
            if request.attr == "A04" and arrived < self._switch_end.get(
                request.device, 0
            ):
                return FakeResponse(200)  # accepted (S100), never applied
            if request.attr in ("A03", "A04", "A07"):
                attributes[request.attr] = request.value
                self.creation_time[request.device] = arrived + 200
                return FakeResponse(200)
        if request.kind == "ctrl":
            self.attributes[request.device][request.attr] = request.value
            if request.attr == "A02" and request.value == "1":
                # like a real C909 (2026-12-04): a power-on command turns PlasmaWave on, even when already on
                self.attributes[request.device]["A07"] = "1"
            return FakeResponse(200)
        if request.kind == "conn":
            connected = self.connected.get(request.device, False)
            return FakeResponse(
                200,
                {
                    "statusCode": 200,
                    "headers": {"resultCode": "S100", "resultMessage": ""},
                    "body": {"connYn": "Y" if connected else "N"},
                },
            )
        return FakeResponse(
            200,
            {
                "statusCode": 200,
                "headers": {"resultCode": "S100", "resultMessage": ""},
                "body": {
                    "deviceId": request.device,
                    "data": [
                        {
                            "attributes": dict(self.attributes[request.device]),
                            "rssi": self.rssi[request.device],
                            "creationTime": self.creation_time[request.device],
                        }
                    ],
                },
            },
        )


def purifier_stub(device_id: str, alias: str, mac: str) -> MyWinixDeviceStub:
    """Return a purifier device stub."""
    return MyWinixDeviceStub(
        id=device_id,
        mac=mac,
        alias=alias,
        location_code="loc",
        filter_replace_date="date",
        model="C545",
        model_id="C545",
        sw_version="1.0",
        product_group="Air01",
    )


async def setup_with_cloud(
    hass: HomeAssistant, cloud: FakeWinixCloud, stubs: list[MyWinixDeviceStub]
) -> MockConfigEntry:
    """Set up the integration with the fake cloud as its HTTP session."""
    entry = config_entry(hass)
    with (
        patch(
            "custom_components.winix.aiohttp_client.async_get_clientsession",
            return_value=cloud,
        ),
        patch(
            "custom_components.winix.Helpers.get_device_stubs",
            return_value=stubs,
        ),
        patch("winix.WinixAccount.get_uuid"),
        patch(
            "custom_components.winix.manager.Helpers.get_identity_id_sync",
            return_value="identity",
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def wait_until(condition: Callable[[], bool], rounds: int = 500) -> None:
    """Let the event loop run until condition() holds."""
    for _ in range(rounds):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")
