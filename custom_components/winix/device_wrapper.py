"""Winix device wrapper."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import logging
import time
from typing import Any

import aiohttp

from .const import (
    AC_POWER_DRYING,
    AIRFLOW_SLEEP,
    ATTR_AC_CURRENT_TEMPERATURE,
    ATTR_AC_FAN_SPEED,
    ATTR_AC_MODE,
    ATTR_AC_POWER,
    ATTR_AC_SWING,
    ATTR_AC_TARGET_TEMPERATURE,
    ATTR_AC_TURBO,
    ATTR_AIRFLOW,
    ATTR_BRIGHTNESS_LEVEL,
    ATTR_CHILD_LOCK,
    ATTR_MODE,
    ATTR_PLASMA,
    ATTR_POWER,
    ATTR_TARGET_HUMIDITY,
    ATTR_TIMER,
    ATTR_UV_SANITIZE,
    ATTR_WATER_TANK,
    AUTO_DRY_VALUE,
    DEFAULT_FILTER_MAX_LIFE_HOURS,
    MODE_AUTO,
    MODE_MANUAL,
    OFF_VALUE,
    ON_VALUE,
    ORDERED_NAMED_FAN_SPEEDS,
    ORDERED_NAMED_TOWER_PRIME_FAN_SPEEDS,
    PRESET_MODE_AUTO,
    PRESET_MODE_AUTO_PLASMA_OFF,
    PRESET_MODE_MANUAL,
    PRESET_MODE_MANUAL_PLASMA_OFF,
    PRESET_MODE_SLEEP,
    PRESET_MODES,
    TOWER_PRIME_MODEL,
    Features,
    NumericPresetModes,
)
from .driver import (
    AirConditionerDriver,
    AirPurifierDriver,
    DehumidifierDriver,
    WinixCommandError,
)
from .model import ModelsInfo
from .stub import MyWinixDeviceStub
from .trace import CommandTrace, iso_ms, parse_ms

_LOGGER = logging.getLogger(__name__)

# A device shows as unavailable only after this many polls in a row have failed, so one failed
# poll doesn't flip it (and add offline/online rows downstream).
UNAVAILABLE_AFTER_FAILED_POLLS = 3

# Where the cached state last came from: a poll of the cloud, or a command's optimistic write.
STATE_SOURCE_POLL = "poll"
STATE_SOURCE_OPTIMISTIC = "optimistic"

# bd.6-beta.3, from the command traces of 2026-12-06/07 (issue #30): a speed command that reaches
# the purifier while it is still switching from Auto (or Sleep) to Manual is dropped. In both
# failures (Andrew's Room 22:20:53 Medium, 06:13:55 High, from Winix's dark-room Auto) the speed
# request followed the mode request by 0.21-0.26 s; the unit's first report, made ~0.5 s after the
# mode request while the speed request was in flight, said Manual · Low, and no later report
# changed it, although the cloud accepted the speed (S100). In the successes (Bedroom 20:21:53,
# 05:31:58; Andrew's Room 07:24:58) the first report came after the speed request and showed the
# speed; from Manual the same command works (22:30). So after a switch to Manual (or a power-on),
# wait this long before sending the speed. Not added when the purifier is already on in Manual.
# A mitigation, not a proof: Bedroom 20:21:53 succeeded with the same 0.25 s gap, and there were
# five commands in all. The guarantee is the verify-and-resend below; judge the wait by the
# "verify" outcomes of the first nights.
MODE_SWITCH_WAIT_S = 2.0

# After a speed command, the first fresh report (made after the last request started) is checked
# once: Manual at another speed -> the speed (A04) is resent once (repeated A04 is harmless on this
# unit). Only a fresh report that reaches Home Assistant within this time after the last request
# started is checked; then the verify disarms ("expired"): a later report is Air control's to
# judge, so the two layers never both resend. With 30 s polling and the cloud's 1.5-32 s report
# delay (2026-12-06/07 traces), the first fresh report normally arrives within it.
VERIFY_WINDOW_S = 60

# A report made before the device's last command request doesn't overwrite an optimistic state
# (2026-12-06 22:20:54.221: a poll returned a report from 22:19:15 and showed the pre-command
# state). Only after a successful command (a failed one shows the polled state at once), and at
# most this long after the request; the purifier reports at least every ~3-4 min.
STALE_HOLD_MAX_MS = 5 * 60 * 1000

WAIT_STEP = "wait"

# Power, mode and airflow: a request for one of them cancels a pending speed verify
_STATE_ATTRS = ("A02", "A03", "A04")

SET_STATE_MODES = ("auto", "manual", "sleep")
SET_STATE_AIRFLOWS = ("low", "medium", "high", "turbo", "sleep")


@dataclass(frozen=True)
class _SpeedVerify:
    """A speed command to check at the first fresh report (and resend once)."""

    cmd: str | None  # the command's context id
    speed: str  # airflow name, e.g. "medium"
    code: str  # its A04 value, e.g. "02"
    since: int  # the last request's start (epoch ms)


async def _wait_for_mode_switch() -> None:
    """Give the purifier time to finish switching to Manual before a speed command."""
    await asyncio.sleep(MODE_SWITCH_WAIT_S)


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True)
class SetStateResult:
    """Outcome of one set_state command sequence on one device."""

    planned: int  # cloud requests the sequence needed
    steps: int  # cloud requests that succeeded
    error: str | None = None  # None, timeout, connection, http_<status>, unknown
    message: str | None = None

    @property
    def ok(self) -> bool:
        """Return True if every request succeeded."""
        return self.error is None and self.steps == self.planned

    def as_response(self) -> dict[str, Any]:
        """Return the service response for this device."""
        return {"ok": self.ok, "steps": self.steps, "error": self.error}


async def async_run_exclusive[T](
    lock: asyncio.Lock,
    func: Callable[[], Awaitable[T]],
    trace: CommandTrace | None = None,
    cmd: str | None = None,
    on_start: Callable[[], None] | None = None,
    resend: bool = False,
) -> T:
    """Run one command sequence on a device while holding the device's lock.

    Only one sequence runs per device at a time (no interleaving of a person's action with an
    automation's). Once started, the sequence runs to its end even if the caller is cancelled
    (a half-applied command is worse than a late one); the cancellation is passed on afterwards.
    Each request has its own timeout in the driver, so this always ends.

    trace/cmd: the device's command trace and the command's id (the service call's context id),
    so each cloud request in the sequence is recorded under it. The trace can never fail or delay
    the command: every trace call is guarded, and a finished window's event is handed over outside
    the lock (before it, and after it for a window that closed during the sequence).
    on_start: called under the lock as the sequence starts (guarded too); resend: the sequence is
    the integration's own resend of a speed.
    """
    if trace is not None:
        _trace_guarded(trace.close_expired)
    async with lock:
        if on_start is not None:
            _trace_guarded(on_start)
        if trace is not None:
            _trace_guarded(trace.command_started, cmd, resend)
        task = asyncio.get_running_loop().create_task(func())
        caller_cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.done():
                    caller_cancelled = True
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                pass  # re-raised by task.result() below
        if trace is not None:
            _trace_guarded(trace.command_finished)
    if trace is not None:
        _trace_guarded(trace.flush)
    if caller_cancelled:
        _LOGGER.debug("Command sequence finished after its caller was cancelled")
        if not task.cancelled():
            task.exception()  # retrieved: nobody is waiting for it any more
        raise asyncio.CancelledError
    return task.result()


def _trace_guarded(call: Callable[..., Any], *args: Any) -> None:
    """Call into the command trace; instrumentation never breaks a command or a poll."""
    try:
        call(*args)
    except Exception:  # noqa: BLE001 # pylint: disable=broad-except
        _LOGGER.debug("Command trace failed", exc_info=True)


def _error_code(err: BaseException) -> str:
    """Return a short code for a failed poll: timeout, http_<status>, connection or error."""
    cause = err.__cause__
    if isinstance(err, TimeoutError) or isinstance(cause, TimeoutError):
        return "timeout"
    if isinstance(cause, aiohttp.ClientResponseError):
        return f"http_{cause.status}"
    if isinstance(cause, aiohttp.ClientError):
        return "connection"
    return "error"


def _select_driver(
    device_stub: MyWinixDeviceStub,
    client: aiohttp.ClientSession,
    identity_id: str,
) -> AirPurifierDriver | DehumidifierDriver | AirConditionerDriver:
    """Return the driver that matches the device's product group."""

    product_group = (device_stub.product_group or "").casefold()
    if product_group.startswith("air"):
        return AirPurifierDriver(device_stub.id, client, identity_id)

    if product_group.startswith("deh"):
        return DehumidifierDriver(device_stub.id, client, identity_id)

    if product_group.startswith("acn"):
        return AirConditionerDriver(device_stub.id, client, identity_id)

    raise ValueError(
        f"Unsupported product_group '{device_stub.product_group}' for device {device_stub.alias}"
    )


class WinixDeviceWrapper:
    """Representation of the Winix device data."""

    # pylint: disable=too-many-instance-attributes

    def __init__(
        self,
        client: aiohttp.ClientSession,
        device_stub: MyWinixDeviceStub,
        logger,
        identity_id: str,
    ) -> None:
        """Initialize the wrapper."""

        self._client = client
        self._driver = _select_driver(device_stub, client, identity_id)

        # Start as empty object in case fan was operated before it got updated
        self._state = {}
        self._raw_state = {}
        self._connected = False

        self._on = False
        self._auto = False
        self._manual = False
        self._plasma_on = False
        self._sleep = False
        self._logger = logger
        self._child_lock_on: bool | None = None
        self._brightness_level = None
        self._uv_sanitize: bool | None = None
        self._water_tank = False
        self._auto_dry = False
        # Air purifiers refresh this in async_initialize(); dehumidifiers leave the
        # default since the API does not expose filter_hour for them.

        self.filter_max_life = DEFAULT_FILTER_MAX_LIFE_HOURS

        self.device_stub = device_stub
        self._alias = device_stub.alias
        self._features = Features()

        # Held around every command sequence on this device (never around a poll).
        self.command_lock = asyncio.Lock()
        self._failed_polls = 0

        self._state_source: str | None = None
        self.trace = CommandTrace(
            self._driver.trace_state_keys,
            self._driver.trace_context_keys,
            device=device_stub.alias,
        )
        self._driver.on_request = self._on_request

        # Verify-and-resend of speed commands (see VERIFY_WINDOW_S) and stale-report handling
        self._last_request_t0: int | None = None
        self._last_request_ok = False
        self._resending = False
        self._current_cmd: str | None = None
        self._verify: _SpeedVerify | None = None
        self._resend: _SpeedVerify | None = None
        self._tasks: set[asyncio.Task] = set()

    def _on_request(self, **record: Any) -> None:
        """Note each control request's start and result, and record it in the command trace.

        A power, mode or airflow request (other than the resend itself) cancels a pending speed
        verify or resend, from any call: a later Sleep, Auto, off or other speed decides, and a
        speed is never resent over it. PlasmaWave-only requests keep it.
        """
        self._last_request_t0 = record.get("t0")
        self._last_request_ok = record.get("result") == "ok"
        if record.get("attr") in _STATE_ATTRS and not self._resending:
            if self._verify is not None:
                self._verify_outcome(self._verify, "superseded")
                self._verify = None
            if self._resend is not None:
                self._verify_outcome(self._resend, "superseded")
                self._resend = None
        _trace_guarded(lambda: self.trace.request(**record))

    def command_started(self, cmd: str | None) -> None:
        """A command sequence starts (under the device lock), from the call with context id cmd.

        A command from another call drops a pending speed verify or resend: the newer command
        decides.
        """
        if self._verify is not None and self._verify.cmd != cmd:
            self._verify_outcome(self._verify, "superseded")
            self._verify = None
        if self._resend is not None and self._resend.cmd != cmd:
            self._verify_outcome(self._resend, "superseded")
            self._resend = None
        self._current_cmd = cmd

    def _verify_outcome(
        self, verify: _SpeedVerify, outcome: str, reported: str | None = None
    ) -> None:
        """Record how a speed verify ended in the command trace.

        confirmed: the first fresh report showed the speed; resent / resend_failed: it showed
        Manual at another speed and the speed was sent once more; other: it showed something else
        (Auto, off: not the fork's to fix); expired: no fresh report within VERIFY_WINDOW_S;
        superseded: a newer command came first.
        """
        _trace_guarded(
            lambda: self.trace.verify(verify.cmd, outcome, verify.speed, reported)
        )

    def _expect_speed(self, speed: str) -> None:
        """Check the speed just sent at the first fresh report (purifiers)."""
        code = (self._driver.state_keys or {}).get(ATTR_AIRFLOW, {}).get(speed)
        if code is None or self._last_request_t0 is None:
            return
        if self._verify is not None:
            self._verify_outcome(self._verify, "superseded")
        self._verify = _SpeedVerify(
            self._current_cmd, speed, code, self._last_request_t0
        )

    def _check_speed(self, raw: Mapping[str, Any], creation: int | None) -> None:
        """At the first fresh report after a speed command: resend the speed once if it's wrong."""
        verify = self._verify
        if verify is None or self._expire_verify():
            return
        if creation is None or creation <= verify.since:
            return  # not fresh yet
        self._verify = None  # checked once, whatever it shows
        reported = raw.get("A04")
        if raw.get("A02") == "1" and raw.get("A03") == "02" and reported == verify.code:
            self._verify_outcome(verify, "confirmed", reported)
        elif (
            raw.get("A02") != "1"
            or raw.get("A03") != "02"
            or reported == self._sleep_code()
        ):
            # Auto, off or Sleep: not the fork's to fix, never a speed resent over it
            self._verify_outcome(verify, "other", reported)
        else:  # on, Manual, another speed
            self._logger.info(
                "%s: reported Manual airflow %s after a %s command; resending the speed once",
                self._alias,
                raw.get("A04"),
                verify.speed,
            )
            self._resend = verify
            task = asyncio.get_running_loop().create_task(
                self._async_resend(verify, reported)
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _sleep_code(self) -> str | None:
        """Return the sleep airflow's code (A04)."""
        return (self._driver.state_keys or {}).get(ATTR_AIRFLOW, {}).get(AIRFLOW_SLEEP)

    def _expire_verify(self) -> bool:
        """Disarm a verify whose window passed without a fresh report; True if it did."""
        verify = self._verify
        if verify is None or _now_ms() - verify.since <= VERIFY_WINDOW_S * 1000:
            return False
        self._verify = None
        self._verify_outcome(verify, "expired")
        return True

    async def _async_resend(self, verify: _SpeedVerify, reported: str | None) -> None:
        """Resend a speed once, under the device lock (unless a newer command dropped it)."""

        async def _send() -> None:
            if self._resend is not verify:
                return  # a newer command (recorded as superseded)
            self._logger.debug("%s => resend speed=%s", self._alias, verify.speed)
            self._resending = True
            try:
                await getattr(self._driver, verify.speed)()
            except Exception:
                self._verify_outcome(verify, "resend_failed", reported)
                raise
            finally:
                # Cleared only after the request: until then reports_since_command reads 0
                self._resending = False
                self._resend = None
            self._verify_outcome(verify, "resent", reported)

        try:
            await async_run_exclusive(
                self.command_lock, _send, trace=self.trace, cmd=verify.cmd, resend=True
            )
        except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
            self._logger.warning("%s: speed resend failed: %s", self._alias, err)
        finally:
            if self._resend is verify:
                self._resend = None

    async def async_initialize(self, token: str, uuid: str, models: ModelsInfo) -> None:
        """Fetch product-type-specific initialization data."""
        if self.is_air_purifier:
            self.filter_max_life = models.get_filter_max_life(self.device_stub.model_id)
            self._logger.debug(
                "%s: initialized air purifier device with filter_max_life=%d hours",
                self._alias,
                self.filter_max_life,
            )
        else:
            self._logger.debug("%s: initialized device", self._alias)

    def update_features(self) -> None:
        """Update the supported features based on the current state."""
        self._features.supports_brightness_level = self.brightness_level is not None
        self._features.supports_child_lock = self.is_child_lock_on is not None
        self._features.supports_uv_sanitize = self.is_uv_sanitize_on is not None

    async def update(self) -> None:
        """Update the device data.

        On failure the last state is kept and the failure counted; the device turns unavailable
        only after UNAVAILABLE_AFTER_FAILED_POLLS failures in a row (see is_available).
        """
        try:
            state, raw_state, connected = await self._driver.get_states()
        except Exception as err:
            self._failed_polls += 1
            code = _error_code(err)
            _trace_guarded(self.trace.poll_failed, code)
            self._expire_verify()
            raise
        self._failed_polls = 0

        report = getattr(self._driver, "last_report", None)
        creation = (
            parse_ms(report.get("creationTime"))
            if isinstance(report, Mapping)
            else None
        )
        stale = (
            creation is not None
            and self._last_request_t0 is not None
            and creation < self._last_request_t0
        )
        _trace_guarded(
            lambda: self.trace.poll(raw_state, report or {}, connected, stale)
        )
        self._expire_verify()  # past VERIFY_WINDOW_S: a later report is not the fork's to check
        if (
            stale
            and self._state_source == STATE_SOURCE_OPTIMISTIC
            and self._last_request_ok  # a failed command's optimistic state isn't kept
            and _now_ms() - self._last_request_t0 < STALE_HOLD_MAX_MS
        ):
            # A report from before the command: keep showing what was requested
            self._connected = connected
            self._logger.debug(
                "%s: kept the optimistic state over a report from before the command",
                self._alias,
            )
            return

        self._state, self._raw_state, self._connected = state, raw_state, connected
        self._state_source = STATE_SOURCE_POLL
        if self.is_air_purifier and not stale:
            self._check_speed(raw_state, creation)

        self._update_common_flags()
        if self.is_air_purifier:
            self._update_air_purifier_flags()
            self._logger.debug(
                "%s: updated connected=%s, on=%s, auto=%s, manual=%s, sleep=%s, "
                "airflow=%s, plasma=%s",
                self._alias,
                self._connected,
                self._on,
                self._auto,
                self._manual,
                self._sleep,
                self._state.get(ATTR_AIRFLOW),
                self._plasma_on,
            )
        elif self.is_dehumidifier:
            self._update_dehumidifier_flags()
            self._logger.debug(
                "%s: updated on=%s, auto_dry=%s, mode=%s, airflow=%s, "
                "uv_sanitize=%s, water_tank=%s",
                self._alias,
                self._on,
                self._auto_dry,
                self._state.get(ATTR_MODE),
                self._state.get(ATTR_AIRFLOW),
                self._uv_sanitize,
                self._water_tank,
            )

    def _update_common_flags(self) -> None:
        """Refresh device-common flags from the latest state."""
        self._on = self._state.get(ATTR_POWER) == ON_VALUE
        self._plasma_on = self._state.get(ATTR_PLASMA) == ON_VALUE

        value = self._state.get(ATTR_CHILD_LOCK)
        self._child_lock_on = value == ON_VALUE if value is not None else None

        self._brightness_level = self._state.get(ATTR_BRIGHTNESS_LEVEL)

    def _update_air_purifier_flags(self) -> None:
        """Refresh air-purifier-only flags from the latest state."""
        self._auto = self._manual = self._sleep = False

        # Sleep: airflow=sleep, mode can be manual
        # Auto: mode=auto, airflow can be anything
        # Low: manual+low

        if self._state.get(ATTR_MODE) == MODE_AUTO:
            self._auto = True
        elif self._state.get(ATTR_MODE) == MODE_MANUAL:
            self._manual = True

        if self._state.get(ATTR_AIRFLOW) == AIRFLOW_SLEEP:
            self._sleep = True

    def _update_dehumidifier_flags(self) -> None:
        """Refresh dehumidifier-only flags from the latest state."""
        value = self._state.get(ATTR_UV_SANITIZE)
        self._uv_sanitize = value == ON_VALUE if value is not None else None
        self._water_tank = self._state.get(ATTR_WATER_TANK) == ON_VALUE
        self._auto_dry = self._state.get(ATTR_POWER) == AUTO_DRY_VALUE

    def get_state(self) -> dict[str, str]:
        """Return the device data."""
        return self._state

    def get_raw_state(self) -> dict[str, str]:
        """Return the device raw data."""
        return self._raw_state

    @property
    def is_connected(self) -> bool:
        """Return True if the cloud last reported the device as connected."""
        return self._connected

    @property
    def state_source(self) -> str | None:
        """Return where the cached state last came from: "poll" or "optimistic" (None before a poll)."""
        return self._state_source

    @property
    def reported_at(self) -> str | None:
        """Return the purifier's own time of the last polled report (creationTime), ISO with ms.

        For diagnostics only: as a fan attribute it would add a recorder row at every new report.
        """
        try:
            return iso_ms(self.trace.last_creation_ms)
        except Exception:  # noqa: BLE001 # pylint: disable=broad-except
            return None

    @property
    def reports_since_command(self) -> int | None:
        """Return the polled reports made after the last command request (0-2; None before one)."""
        if self._resend is not None:
            return 0  # a resend of the speed is on its way: wait for reports after it
        try:
            value = self.trace.reports_since_command
        except Exception:  # noqa: BLE001 # pylint: disable=broad-except
            return None
        return value if isinstance(value, int) else None

    @property
    def failed_polls(self) -> int:
        """Return the number of polls in a row that failed."""
        return self._failed_polls

    @property
    def is_available(self) -> bool:
        """Return True if connected and the polls are working (debounced: see UNAVAILABLE_AFTER_FAILED_POLLS)."""
        return self._connected and self._failed_polls < UNAVAILABLE_AFTER_FAILED_POLLS

    @property
    def features(self) -> Features:
        """Return device features."""
        return self._features

    @property
    def fan_speeds(self) -> list[str]:
        """Return fan speeds supported by this purifier model."""
        if (self.device_stub.model or "").casefold() == TOWER_PRIME_MODEL.casefold():
            return ORDERED_NAMED_TOWER_PRIME_FAN_SPEEDS
        return ORDERED_NAMED_FAN_SPEEDS

    @property
    def is_air_conditioner(self) -> bool:
        """Return True if this device is an air conditioner."""
        return isinstance(self._driver, AirConditionerDriver)

    @property
    def ac_power_on(self) -> bool:
        """Return True if the air conditioner is powered on."""
        return self._state.get(ATTR_AC_POWER) == ON_VALUE

    @property
    def ac_is_drying(self) -> bool:
        """Return True if the AC is in its anti-mold auto-dry transition (C02=2).

        A plain power-on command is ignored by the physical unit while in
        this state - callers must send off then on.
        """
        return self._state.get(ATTR_AC_POWER) == AC_POWER_DRYING

    @property
    def ac_mode(self) -> str | None:
        """Return the current operating mode."""
        return self._state.get(ATTR_AC_MODE)

    @property
    def ac_target_temperature(self) -> int | None:
        """Return the target temperature in Celsius."""
        return self._state.get(ATTR_AC_TARGET_TEMPERATURE)

    @property
    def ac_current_temperature(self) -> int | None:
        """Return the current room temperature in Celsius."""
        return self._state.get(ATTR_AC_CURRENT_TEMPERATURE)

    @property
    def ac_fan_speed(self) -> int | None:
        """Return the current fan speed, 1-5."""
        return self._state.get(ATTR_AC_FAN_SPEED)

    @property
    def ac_swing_on(self) -> bool:
        """Return True if left-right swing is on."""
        return self._state.get(ATTR_AC_SWING) == ON_VALUE

    @property
    def ac_turbo_on(self) -> bool:
        """Return True if turbo is on."""
        return self._state.get(ATTR_AC_TURBO) == ON_VALUE

    async def async_ac_turn_on(self) -> None:
        """Turn the air conditioner on."""
        self._state[ATTR_AC_POWER] = ON_VALUE
        await self._driver.turn_on()

    async def async_ac_turn_off(self) -> None:
        """Turn the air conditioner off."""
        self._state[ATTR_AC_POWER] = OFF_VALUE
        await self._driver.turn_off()

    async def async_ac_set_mode(self, mode: str) -> None:
        """Set the operating mode."""
        self._state[ATTR_AC_MODE] = mode
        await self._driver.set_mode(mode)

    async def async_ac_set_target_temperature(self, temperature: int) -> None:
        """Set the target temperature in Celsius."""
        self._state[ATTR_AC_TARGET_TEMPERATURE] = temperature
        await self._driver.set_target_temperature(temperature)

    async def async_ac_set_fan_speed(self, speed: int) -> None:
        """Set the fan speed, 1-5, and turn off mutually exclusive turbo mode."""
        self._state[ATTR_AC_FAN_SPEED] = speed
        await self._driver.set_fan_speed(speed)
        await self.async_ac_set_turbo(False)

    async def async_ac_set_swing(self, on: bool) -> None:
        """Turn left-right swing on or off."""
        self._state[ATTR_AC_SWING] = ON_VALUE if on else OFF_VALUE
        await self._driver.set_swing(on)

    async def async_ac_set_turbo(self, on: bool) -> None:
        """Turn turbo on or off."""
        self._state[ATTR_AC_TURBO] = ON_VALUE if on else OFF_VALUE
        await self._driver.set_turbo(on)

    @property
    def is_air_purifier(self) -> bool:
        """Return True if this device is an air purifier."""
        return isinstance(self._driver, AirPurifierDriver)

    @property
    def is_dehumidifier(self) -> bool:
        """Return True if this device is a dehumidifier."""
        return isinstance(self._driver, DehumidifierDriver)

    @property
    def is_on(self) -> bool:
        """Return True if the device is powered on."""
        return self._on

    @property
    def is_auto_dry(self) -> bool:
        """Return True if the dehumidifier is in auto-dry power state."""
        return self._auto_dry

    @property
    def is_auto(self) -> bool:
        """Return if the purifier is in Auto mode."""
        return self._auto

    @property
    def is_manual(self) -> bool:
        """Return if the purifier is in Manual mode."""
        return self._manual

    @property
    def is_plasma_on(self) -> bool:
        """Return if plasma is on."""
        return self._plasma_on

    @property
    def is_sleep(self) -> bool:
        """Return if the purifier is in Sleep mode."""
        return self._sleep

    async def async_ensure_on(self) -> None:
        """Power the device on, unless it's known to be on.

        bd.5-beta.4: a power-on command turns PlasmaWave back on on the C909 even when the purifier is
        already running (2026-12-04 night: PlasmaWave came on after 30 of 55 speed commands, 0 of 16
        before beta.1 made this step unconditional). So it's sent only when the purifier is off or its
        state is unknown; everything else stays forced.
        """
        if self._on and self._state.get(ATTR_POWER) == ON_VALUE:
            return
        self._on = True
        self._state[ATTR_POWER] = ON_VALUE
        self._state_source = STATE_SOURCE_OPTIMISTIC

        self._logger.debug("%s => turned on", self._alias)
        await self._driver.turn_on()

    async def async_turn_on(self) -> None:
        """Turn on the device. Air purifiers enter Auto mode; other devices simply power on."""
        await self.async_ensure_on()
        if self.is_air_purifier:
            await self.async_set_mode(MODE_AUTO)

    async def async_turn_off(self) -> None:
        """Turn off the device. Always sent (no cached-state guard)."""
        self._on = False
        # Dehumidifiers may transition to AUTO_DRY_VALUE instead;
        # next refresh reconciles.
        self._state[ATTR_POWER] = OFF_VALUE
        self._state_source = STATE_SOURCE_OPTIMISTIC

        self._logger.debug("%s => turned off", self._alias)
        await self._driver.turn_off()

    async def async_set_mode(self, mode: str) -> None:
        """Set the operating mode. Accepts device-specific mode constants.

        Purifiers: always sent (no cached-state guard). The optimistic state is only what was
        requested: in Auto the unit picks its own airflow, so the airflow is unknown until the
        cloud reports it. Plasma state is left unchanged. The Winix server seems to sometimes
        turns it on for Auto mode.
        """

        if mode not in self._driver.state_keys[ATTR_MODE]:
            self._logger.error("%s => unsupported mode=%s", self._alias, mode)
            return

        if self.is_air_purifier:
            if mode == MODE_AUTO:
                self._auto = True
                self._manual = False
                self._sleep = False
                self._state[ATTR_MODE] = MODE_AUTO
                self._state_source = STATE_SOURCE_OPTIMISTIC
                self._state.pop(
                    ATTR_AIRFLOW, None
                )  # chosen by the unit: unknown until reported

                self._logger.debug("%s => set mode=auto", self._alias)
                await self._driver.auto()
            elif mode == MODE_MANUAL:
                if not self._manual or self._sleep:
                    # Leaving Auto or Sleep: the airflow the unit lands on is unknown until reported.
                    self._state.pop(ATTR_AIRFLOW, None)
                self._manual = True
                self._auto = False
                self._sleep = False
                self._state[ATTR_MODE] = MODE_MANUAL
                self._state_source = STATE_SOURCE_OPTIMISTIC

                self._logger.debug("%s => set mode=manual", self._alias)
                await self._driver.manual()
        elif self.is_dehumidifier:
            if self._state.get(ATTR_MODE) == mode:
                return
            await self._driver.set_mode(mode)
            self._state[ATTR_MODE] = mode
            self._state_source = STATE_SOURCE_OPTIMISTIC

    async def async_plasmawave_on(self, force: bool = False) -> None:
        """Turn on plasma wave.

        Without force, skipped if the cached state is already on: kept for the legacy
        winix.plasmawave_* services, which automations call on every run. Fan actions force it.
        """

        if force or not self._plasma_on:
            self._plasma_on = True
            self._state[ATTR_PLASMA] = ON_VALUE
            self._state_source = STATE_SOURCE_OPTIMISTIC

            self._logger.debug("%s => set plasmawave=on", self._alias)
            await self._driver.plasmawave_on()

    async def async_plasmawave_off(self, force: bool = False) -> None:
        """Turn off plasma wave (skipped if already off unless forced; see async_plasmawave_on)."""

        if force or self._plasma_on:
            self._plasma_on = False
            self._state[ATTR_PLASMA] = OFF_VALUE
            self._state_source = STATE_SOURCE_OPTIMISTIC

            self._logger.debug("%s => set plasmawave=off", self._alias)
            await self._driver.plasmawave_off()

    def _plan_set_state(
        self,
        on: bool | None,
        mode: str | None,
        airflow: str | None,
        plasmawave: bool | None,
    ) -> list[tuple[str, Callable[[], Awaitable[None]]]]:
        """Return the cloud requests for a set_state, in order: power, mode, airflow, PlasmaWave.

        A WAIT_STEP (no cloud request) follows a switch to Manual from Auto or Sleep when a speed
        follows (MODE_SWITCH_WAIT_S). Fields not given are not sent. A mode or airflow implies power on, sent only when the purifier
        isn't known to be on (a power-on command turns PlasmaWave on on the C909; an explicit `on: true`
        is always sent). An airflow without a mode implies Manual. Combinations are validated by the
        caller (service schema).
        """
        driver: AirPurifierDriver = self._driver
        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        if on is False:
            steps.append(("power=off", driver.turn_off))
        elif on is True or (
            (mode is not None or airflow is not None)
            and not (self._on and self._state.get(ATTR_POWER) == ON_VALUE)
        ):
            steps.append(("power=on", driver.turn_on))

        # Switching from Auto or Sleep (or an unknown state) to Manual, or powering on, before a
        # speed: wait for it
        switching = (
            not self._manual
            or self._sleep
            or bool(steps and steps[-1][0] == "power=on")
        )
        if mode == "sleep" or (mode in (None, "manual") and airflow == AIRFLOW_SLEEP):
            if mode == "manual":
                steps.append(("mode=manual", driver.manual))
                if switching:
                    steps.append((WAIT_STEP, _wait_for_mode_switch))
            steps.append(("airflow=sleep", driver.sleep))
        elif mode == "auto":
            steps.append(("mode=auto", driver.auto))
        elif mode == "manual" or airflow is not None:
            steps.append(("mode=manual", driver.manual))
            if airflow is not None:
                if switching:
                    steps.append((WAIT_STEP, _wait_for_mode_switch))
                steps.append((f"airflow={airflow}", getattr(driver, airflow)))

        if plasmawave is not None:
            steps.append(
                (
                    f"plasmawave={'on' if plasmawave else 'off'}",
                    driver.plasmawave_on if plasmawave else driver.plasmawave_off,
                )
            )
        return steps

    async def async_set_state(
        self,
        on: bool | None = None,
        mode: str | None = None,
        airflow: str | None = None,
        plasmawave: bool | None = None,
    ) -> SetStateResult:
        """Send an absolute state to the purifier: forced and not optimistic.

        Every given field is sent (no cached-state guards), and the cached state is not touched:
        it changes only when the cloud reports it (next poll). Stops at the first failed request
        and reports how many requests succeeded. Run it under command_lock.
        """
        plan = self._plan_set_state(on, mode, airflow, plasmawave)
        planned = sum(1 for name, _ in plan if name != WAIT_STEP)
        done = 0
        speed_sent = False
        for name, send in plan:
            self._logger.debug("%s => set_state %s", self._alias, name)
            if name == WAIT_STEP:
                await send()
                continue
            try:
                await send()
            except WinixCommandError as err:
                if speed_sent:
                    self._expect_speed(airflow)
                return SetStateResult(planned, done, err.code, str(err))
            except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
                self._logger.warning(
                    "%s => set_state %s failed: %s", self._alias, name, err
                )
                if speed_sent:
                    self._expect_speed(airflow)
                return SetStateResult(planned, done, "unknown", str(err))
            done += 1
            speed_sent = speed_sent or (
                name.startswith("airflow=") and name != "airflow=sleep"
            )
        if speed_sent:
            self._expect_speed(airflow)
        return SetStateResult(planned, done)

    @property
    def is_child_lock_on(self) -> bool | None:
        """Return if child lock is on."""
        return self._child_lock_on

    async def async_child_lock_on(self) -> bool:
        """Turn on child lock."""

        if not self._features.supports_child_lock or self._child_lock_on:
            return False

        await self._driver.child_lock_on()
        self._child_lock_on = True
        self._state[ATTR_CHILD_LOCK] = ON_VALUE
        return True

    async def async_child_lock_off(self) -> bool:
        """Turn off child lock."""

        if not self._features.supports_child_lock or not self._child_lock_on:
            return False

        await self._driver.child_lock_off()
        self._child_lock_on = False
        self._state[ATTR_CHILD_LOCK] = OFF_VALUE
        return True

    @property
    def brightness_level(self) -> int | None:
        """Return current brightness level."""
        return self._brightness_level

    async def async_set_brightness_level(self, value: int) -> bool:
        """Set brightness level."""

        if not self._features.supports_brightness_level or (
            self._brightness_level == value
        ):
            return False

        await self._driver.set_brightness_level(value)
        self._brightness_level = value
        self._state[ATTR_BRIGHTNESS_LEVEL] = value
        return True

    async def async_sleep(self) -> None:
        """Turn the purifier in Manual mode with Sleep airflow. Plasma state is left unchanged.

        Always sent (no cached-state guard).
        """
        self._sleep = True
        self._auto = False
        self._manual = False
        self._state[ATTR_AIRFLOW] = AIRFLOW_SLEEP
        self._state_source = STATE_SOURCE_OPTIMISTIC
        self._state[ATTR_MODE] = MODE_MANUAL

        self._logger.debug("%s => set mode=sleep", self._alias)
        await self._driver.sleep()

    async def async_set_speed(self, speed) -> None:
        """Set the device fan speed."""

        if self.is_air_purifier:
            # Setting speed requires the fan to be on and in manual mode; from Auto or Sleep the
            # purifier needs time to switch before it takes a speed (MODE_SWITCH_WAIT_S)
            switching = (
                not self._manual
                or self._sleep
                or not (
                    self._on and self._state.get(ATTR_POWER) == ON_VALUE
                )  # power-on sent
            )
            await self.async_ensure_on()
            await self.async_set_mode(MODE_MANUAL)
            if switching:
                await _wait_for_mode_switch()

            # After set_mode, which clears the airflow it can't know: the optimistic state is
            # Manual at the requested speed.
            self._state[ATTR_AIRFLOW] = speed
            self._state_source = STATE_SOURCE_OPTIMISTIC
            self._sleep = speed == AIRFLOW_SLEEP

            self._logger.debug("%s => set speed=%s", self._alias, speed)
            await getattr(self._driver, speed)()
            self._expect_speed(speed)
        elif self.is_dehumidifier:
            if self._state.get(ATTR_AIRFLOW) == speed:
                return
            await self._driver.set_fan_speed(speed)
            self._state[ATTR_AIRFLOW] = speed
            self._state_source = STATE_SOURCE_OPTIMISTIC

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Turn the purifier on and put it in the new preset mode."""

        preset_mode = preset_mode.strip()

        if preset_mode not in PRESET_MODES:
            values = [item.value for item in NumericPresetModes]

            # Convert the numeric preset mode to its corresponding key
            if preset_mode in values:
                index = int(preset_mode) - 1
                preset_mode = PRESET_MODES[index]
            else:
                raise ValueError(f"Invalid preset mode: {preset_mode}")

        await self.async_ensure_on()
        self._logger.debug("%s => set mode=%s", self._alias, preset_mode)

        if preset_mode == PRESET_MODE_SLEEP:
            await self.async_sleep()
        elif preset_mode == PRESET_MODE_AUTO:
            await self.async_set_mode(MODE_AUTO)
            await self.async_plasmawave_on(True)
        elif preset_mode == PRESET_MODE_AUTO_PLASMA_OFF:
            await self.async_set_mode(MODE_AUTO)
            await self.async_plasmawave_off(True)
        elif preset_mode == PRESET_MODE_MANUAL:
            await self.async_set_mode(MODE_MANUAL)
            await self.async_plasmawave_on(True)
        elif preset_mode == PRESET_MODE_MANUAL_PLASMA_OFF:
            await self.async_set_mode(MODE_MANUAL)
            await self.async_plasmawave_off(True)

    @property
    def is_uv_sanitize_on(self) -> bool | None:
        """Return if UV sanitize is on."""
        return self._uv_sanitize

    async def async_uv_sanitize_on(self) -> bool:
        """Turn on UV sanitize."""
        if not self._features.supports_uv_sanitize or self._uv_sanitize:
            return False
        await self._driver.uv_sanitize_on()
        self._uv_sanitize = True
        self._state[ATTR_UV_SANITIZE] = ON_VALUE
        return True

    async def async_uv_sanitize_off(self) -> bool:
        """Turn off UV sanitize."""
        if not self._features.supports_uv_sanitize or not self._uv_sanitize:
            return False
        await self._driver.uv_sanitize_off()
        self._uv_sanitize = False
        self._state[ATTR_UV_SANITIZE] = OFF_VALUE
        return True

    @property
    def is_water_tank_available(self) -> bool:
        """Return True if the water tank is not full and not detached."""
        return not self._water_tank

    async def async_set_humidity(self, humidity: int) -> bool:
        """Set the target humidity (35-70 %, 5 % steps)."""
        if self._state.get(ATTR_TARGET_HUMIDITY) == humidity:
            return False
        await self._driver.set_humidity(humidity)
        self._state[ATTR_TARGET_HUMIDITY] = humidity
        return True

    async def async_set_timer(self, hours: int) -> bool:
        """Set the dehumidifier timer (0 = off, 1-24 hours)."""
        if self._state.get(ATTR_TIMER) == hours:
            return False
        await self._driver.set_timer(hours)
        self._state[ATTR_TIMER] = hours
        return True
