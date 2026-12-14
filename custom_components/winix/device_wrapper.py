"""Winix device wrapper."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import logging
import time
from typing import Any

import aiohttp

from .backoff import RATE_LIMITED, CloudGate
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
from . import command_state as cs
from .trace import CommandTrace, iso_ms, parse_ms

_LOGGER = logging.getLogger(__name__)

# A device shows as unavailable only after this many polls in a row have failed, so one failed
# poll doesn't flip it (and add offline/online rows downstream).
UNAVAILABLE_AFTER_FAILED_POLLS = 3
# 2.0.3-bd.8-beta.2: the connection-status request ("download connection status data") is made at
# most this often per device, and after any trouble (a failed poll, not connected); otherwise a poll
# is the state request alone. A purifier unplugged shows as offline within this time.
CONNECTION_CHECK_S = 15 * 60

# Where the cached state last came from: a poll of the cloud, or a command's optimistic write.
STATE_SOURCE_POLL = "poll"
STATE_SOURCE_OPTIMISTIC = "optimistic"

# bd.6-beta.3, from the command traces of/07 (issue #30): a speed command that reaches
# the purifier while it is still switching from Auto (or Sleep) to Manual is dropped. In both
# failures (Room B 22:20:53 Medium, 06:13:55 High, from Winix's dark-room Auto) the speed
# request followed the mode request by 0.21-0.26 s; the unit's first report, made ~0.5 s after the
# mode request while the speed request was in flight, said Manual · Low, and no later report
# changed it, although the cloud accepted the speed (S100). In the successes (Bedroom 20:21:53,
# 05:31:58; Room B 07:24:58) the first report came after the speed request and showed the
# speed; from Manual the same command works (22:30). So after a switch to Manual (or a power-on),
# wait this long before sending the speed. Not added when the purifier is already on in Manual.
# A mitigation, not a proof: Bedroom 20:21:53 succeeded with the same 0.25 s gap, and there were
# five commands in all. The guarantee is the verify-and-resend below; judge the wait by the
# "verify" outcomes of the first nights.
MODE_SWITCH_WAIT_S = 2.0

# The command state machine (command_state.py, issue #35): how long a verify waits for a fresh
# report (first fresh report 0.4-31.0 s after the last request's start over 34 commands: a 2x
# margin), the extra poll after a verified request, and the drop window (a wrong report made within
# it is "not applied"; seen so far: within 2.5 s). The drop window compares the purifier's own
# report time (creationTime) with Home Assistant's clock: fine while they agree (within 0.2 s in
# the traces; a negative age_ms in the trace would show a skew).
VERIFY_WINDOW_S = 60
VERIFY_POLL_DELAY_S = 5
DROP_WINDOW_S = 10
MAX_RESENDS = 1

# A report made before the device's last command request doesn't overwrite an optimistic state
# (22:20:54.221: a poll returned a report from 22:19:15 and showed the pre-command
# state). Only after a successful command (a failed one shows the polled state at once), and at
# most this long after the request; the purifier reports at least every ~3-4 min.
STALE_HOLD_MAX_MS = 5 * 60 * 1000

WAIT_STEP = "wait"

SET_STATE_MODES = ("auto", "manual", "sleep")
SET_STATE_AIRFLOWS = ("low", "medium", "high", "turbo", "sleep")


async def _wait_for_mode_switch() -> None:
    """Give the purifier time to finish switching to Manual before a speed command."""
    await asyncio.sleep(MODE_SWITCH_WAIT_S)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _params() -> cs.Params:
    """The machine's parameters, from this module's constants (patched in tests)."""
    return cs.Params(
        verify_window_s=VERIFY_WINDOW_S,
        verify_poll_delay_s=VERIFY_POLL_DELAY_S,
        drop_window_s=DROP_WINDOW_S,
        max_resends=MAX_RESENDS,
    )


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
    on_end: Callable[[], None] | None = None,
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
    on_start / on_end: called under the lock as the sequence starts and ends (guarded too);
    resend: the sequence is the integration's own resend.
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
        if on_end is not None:
            _trace_guarded(on_end)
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
    """Return a short code for a failed poll: rate_limited, timeout, http_<status>, connection or error."""
    if getattr(err, "code", None) == RATE_LIMITED:
        return RATE_LIMITED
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

        # The command state machine (command_state.py) and stale-report handling
        self._machine = cs.Machine()
        self._last_request_t0: int | None = None
        self._last_request_ok = False
        self._requests = 0  # control requests made (attempts)
        self._current_cmd: str | None = None
        self._resend_task: asyncio.Task | None = None
        self._resending = False
        self._cancel_poll: Callable[[], None] | None = None
        self._poll_lock = asyncio.Lock()
        self._unloaded = False
        self._listeners: list[Callable[[], None]] = []
        # Set by the manager: schedule one poll of this device after a delay; returns a canceller
        self.schedule_poll: Callable[[float], Callable[[], None]] | None = None
        self._connection_checked: float | None = None  # monotonic: the last connection-status answer
        self._poll_errors = 0  # polls in a row that failed with a request (not the gate's skips)

    @property
    def gate(self) -> CloudGate | None:
        """The account-wide back-off this device's requests go through (set by the manager)."""
        return self._driver.gate

    @gate.setter
    def gate(self, gate: CloudGate | None) -> None:
        self._driver.gate = gate

    @property
    def rate_limited(self) -> bool:
        """Return True while the account backs off (nothing is sent: see backoff.py)."""
        gate = self._driver.gate
        return gate is not None and gate.backing_off

    def poll_skipped(self) -> None:
        """A poll not made because the account backs off: counted as a failed poll (no request).

        The device keeps its last state and turns unavailable only after a few in a row, as for any
        failed poll (Air control treats an unavailable purifier as silent).
        """
        self._failed_polls += 1
        _trace_guarded(self.trace.poll_failed, RATE_LIMITED)
        self._event(cs.Poll(False))

    def _on_request(self, **record: Any) -> None:
        """Note each control request's start and result; feed the state machine; trace it."""
        self._requests += 1
        self._last_request_t0 = record.get("t0")
        self._last_request_ok = record.get("result") == "ok"
        if isinstance(record.get("t0"), int):
            self._event(
                cs.Request(
                    self._current_cmd,
                    str(record.get("attr")),
                    str(record.get("value")),
                    record["t0"],
                    self._last_request_ok,
                    resend=self._resending,
                    code=None if self._last_request_ok else str(record.get("result")),
                )
            )
        _trace_guarded(lambda: self.trace.request(**record))

    def command_started(self, cmd: str | None, intends: bool = True) -> None:
        """A command sequence starts (under the device lock), from the call with context id cmd.

        intends: the command is meant to set power, mode or speed. Only such a command (or a
        power, mode or speed request) supersedes a verify in progress; a PlasmaWave-only command,
        or one whose guard sends nothing, doesn't (2.0.3-bd.6-beta.4 let any command from
        another call cancel it: the legacy automation's queued runs, which call
        winix.plasmawave_off every time and usually send nothing, cancelled verifies with no
        request to the device).
        """
        self._current_cmd = cmd
        self._event(cs.CommandStart(cmd, intends))

    def command_finished(self, cmd: str | None) -> None:
        """The command sequence ended (under the device lock)."""
        self._event(cs.CommandEnd(cmd))
        self._current_cmd = None

    def _event(self, event: cs.Event) -> None:
        """Step the state machine and carry out its actions (never raises; nothing after unload)."""
        if self._unloaded:
            return
        try:
            self._machine, actions = cs.step(self._machine, event, _now_ms(), _params())
        except Exception:  # noqa: BLE001 # pylint: disable=broad-except
            self._logger.warning(
                "%s: command state machine failed", self._alias, exc_info=True
            )
            return
        for action in actions:
            try:
                self._act(action)
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                self._logger.debug(
                    "%s: action %s failed", self._alias, action, exc_info=True
                )

    def _act(self, action: cs.Action) -> None:
        if isinstance(action, cs.Record):
            data = action.data
            if data.get("type") == "verify" and str(data.get("speed")).startswith(
                "speed:"
            ):
                # the beta.3/beta.4 verify record named the speed ("medium"): keep comparable
                data = {**data, "speed": self._speed_name(data["speed"][6:])}
            _trace_guarded(self.trace.record, data)
        elif isinstance(action, cs.PollAfter):
            self._cancel_scheduled_poll()
            if self.schedule_poll is not None:
                self._cancel_poll = self.schedule_poll(action.seconds)
        elif isinstance(action, cs.CancelPoll):
            self._cancel_scheduled_poll()
        elif isinstance(action, cs.CancelResend):
            pass  # the resend task checks the machine before sending
        elif isinstance(action, cs.QueueResend):
            self._logger.info(
                "%s: the first report after the command shows another state; sending %s once more",
                self._alias,
                action.expected.as_text(),
            )
            machine = self._machine
            self._resend_task = asyncio.get_running_loop().create_task(
                self._async_resend(action, machine)
            )

    def _cancel_scheduled_poll(self) -> None:
        if self._cancel_poll is not None:
            cancel, self._cancel_poll = self._cancel_poll, None
            cancel()

    async def _async_resend(self, action: cs.QueueResend, queued: cs.Machine) -> None:
        """Send the expected speed or Auto once more, under the device lock.

        Skipped if the machine has moved on (a newer command superseded the verify).
        """
        sent = ok = False
        t0: int | None = None

        async def _send() -> None:
            nonlocal sent, ok, t0
            if not (
                self._machine.phase == cs.RESENDING and self._machine.cmd == queued.cmd
            ):
                return  # superseded by a newer command meanwhile
            self._resending = True
            try:
                before = self._requests
                if action.expected.kind == "auto":
                    await self._driver.auto()
                else:
                    speed = self._speed_name(action.expected.code)
                    await getattr(self._driver, speed)()
                ok = True
            finally:
                self._resending = False
                sent = self._requests != before
                t0 = self._last_request_t0 if sent else None

        try:
            await async_run_exclusive(
                self.command_lock,
                _send,
                trace=self.trace,
                cmd=action.cmd,
                resend=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
            self._logger.warning("%s: resend failed: %s", self._alias, err)
        finally:
            self._event(cs.ResendDone(sent, ok, t0))
            if self._resend_task is asyncio.current_task():
                self._resend_task = None

    def _speed_name(self, code: str | None) -> str:
        for name, value in (
            (self._driver.state_keys or {}).get(ATTR_AIRFLOW, {}).items()
        ):
            if value == code:
                return name
        raise ValueError(f"unknown airflow code {code}")

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call `listener` when this device alone was polled; return a remover."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def notify_listeners(self) -> None:
        """Tell this device's entities about a poll of this device alone."""
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                self._logger.debug("%s: listener failed", self._alias, exc_info=True)

    def unload(self) -> None:
        """The integration unloads: stop the machine for good (cancel its extra poll and resend;
        a command still running afterwards doesn't restart it)."""
        self._event(cs.Unload())
        self._unloaded = True
        self._cancel_scheduled_poll()
        task, self._resend_task = self._resend_task, None
        if task is not None and not task.done():
            task.cancel()

    @property
    def command_state(self) -> str | None:
        """Return the last command's state: sending, verifying, resending, settled (None before one)."""
        phase = self._machine.phase
        return None if phase == cs.IDLE else phase

    @property
    def command_outcome(self) -> str | None:
        """Return how the last command ended (None unless settled)."""
        return self._machine.outcome if self._machine.phase == cs.SETTLED else None

    @property
    def command_id(self) -> str | None:
        """Return the context id of the command command_state describes."""
        return None if self._machine.phase == cs.IDLE else self._machine.cmd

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

    async def update(self, check_connection: bool | None = None) -> None:
        """Update the device data.

        On failure the last state is kept and the failure counted; the device turns unavailable
        only after UNAVAILABLE_AFTER_FAILED_POLLS failures in a row (see is_available).
        check_connection: ask for the connection status too (two requests); None: if it's due here.
        The manager decides it per round, one device at a time (bd.8-beta.3).
        """
        async with self._poll_lock:
            await self._async_update(
                self.connection_check_due() if check_connection is None else check_connection
            )

    def connection_check_due(self) -> bool:
        """Should this device's next poll ask for the connection status? Every CONNECTION_CHECK_S,
        and while something is off: not connected, or a poll that failed with a request. A poll the
        back-off skipped isn't trouble (bd.8-beta.3: after a back-off every device came due at once).
        Never asked yet: due (the manager asks one device per round)."""
        return (
            self._connection_checked is None
            or not self._connected
            or self._poll_errors > 0
            or time.monotonic() - self._connection_checked >= CONNECTION_CHECK_S
        )

    def connection_check_overdue(self) -> float:
        """How long past due (s) the connection check is, for the manager's round-robin (0: not due)."""
        if not self.connection_check_due():
            return 0.0
        if self._connection_checked is None:
            return float("inf")
        return max(1.0, time.monotonic() - self._connection_checked - CONNECTION_CHECK_S)

    async def _async_update(self, check: bool = True) -> None:
        try:
            state, raw_state, connected = await self._driver.get_states(check_connection=check)
            if check:
                self._connection_checked = time.monotonic()
        except Exception as err:
            self._failed_polls += 1
            code = _error_code(err)
            if code != RATE_LIMITED:
                self._poll_errors += 1
            _trace_guarded(self.trace.poll_failed, code)
            self._event(cs.Poll(False))
            raise
        self._failed_polls = 0
        self._poll_errors = 0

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
        if self.is_air_purifier:
            self._event(cs.Poll(connected, creation, dict(raw_state or {})))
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
        if self._machine.phase == cs.RESENDING:
            return 0  # a resend is on its way: wait for reports after it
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
        for name, send in plan:
            self._logger.debug("%s => set_state %s", self._alias, name)
            if name == WAIT_STEP:
                await send()
                continue
            try:
                await send()
            except WinixCommandError as err:
                return SetStateResult(planned, done, err.code, str(err))
            except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
                self._logger.warning(
                    "%s => set_state %s failed: %s", self._alias, name, err
                )
                return SetStateResult(planned, done, "unknown", str(err))
            done += 1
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
