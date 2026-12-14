"""The WinixDriver component."""

import asyncio
from collections.abc import Callable
from enum import Enum, unique
import json as jsonlib
import time
from typing import Any

import aiohttp

from homeassistant.exceptions import HomeAssistantError

from .backoff import RATE_LIMITED, CloudGate, Ticket, parse_retry_after
from .const import (
    AC_MODE_AUTO,
    AC_MODE_COOL,
    AC_MODE_DEHUMIDIFICATION,
    AC_MODE_FAN_ONLY,
    AC_POWER_DRYING,
    AIRFLOW_HIGH,
    AIRFLOW_LOW,
    AIRFLOW_MEDIUM,
    AIRFLOW_SLEEP,
    AIRFLOW_SUPER,
    AIRFLOW_TURBO,
    ATTR_AC_CURRENT_TEMPERATURE,
    ATTR_AC_FAN_SPEED,
    ATTR_AC_MODE,
    ATTR_AC_POWER,
    ATTR_AC_SWING,
    ATTR_AC_TARGET_TEMPERATURE,
    ATTR_AC_TURBO,
    ATTR_AIR_AQI,
    ATTR_AIRFLOW,
    ATTR_BRIGHTNESS_LEVEL,
    ATTR_CHILD_LOCK,
    ATTR_CURRENT_HUMIDITY,
    ATTR_FILTER_HOUR,
    ATTR_MODE,
    ATTR_PLASMA,
    ATTR_POWER,
    ATTR_POWER_CONSUMPTION,
    ATTR_TARGET_HUMIDITY,
    ATTR_TIMER,
    ATTR_UV_SANITIZE,
    ATTR_WATER_TANK,
    AUTO_DRY_VALUE,
    LOGGER,
    MODE_AUTO,
    MODE_CLOTHES,
    MODE_CONTINUOUS,
    MODE_MANUAL,
    MODE_QUIET,
    MODE_SHOES,
    OFF_VALUE,
    ON_VALUE,
)

# Modified from https://github.com/hfern/winix to support async operations

RETRY_DELAY = 1  # seconds
REQUEST_TIMEOUT = 10  # seconds, per HTTP request


class WinixTransientError(HomeAssistantError):
    """Raised for transient network errors that may resolve on retry."""


class WinixRateLimited(WinixTransientError):
    """A request the account-wide back-off refused (nothing was sent)."""

    code = RATE_LIMITED


class WinixCommandError(HomeAssistantError):
    """A command request failed; code says how (timeout, connection, http_<status>)."""

    def __init__(self, message: str, code: str) -> None:
        """Initialize with a message and a short machine-readable code."""
        super().__init__(message)
        self.code = code


@unique
class BrightnessLevel(Enum):
    """Brightness levels."""

    Level0 = 0
    Level1 = 30
    Level2 = 70
    Level3 = 100


class WinixDriver:
    """Base Winix driver."""

    # pylint: disable=line-too-long
    CTRL_URL = "https://us.api.winix-iot.com/common/control/devices/{deviceid}/{identityid}/{attribute}:{value}"
    STATE_URL = "https://us.api.winix-iot.com/common/event/sttus/devices/{deviceid}"
    CONNECTION_STATE_URL = (
        "https://us.api.winix-iot.com/common/event/connsttus/devices/{deviceid}"
    )

    category_keys: dict[str, str] | None = None
    state_keys: dict[str, dict[str, str]] | None = None

    # Raw attributes for the command trace: the device's state (compared between polls) and
    # context recorded with each poll.
    trace_state_keys: tuple[str, ...] = ()
    trace_context_keys: tuple[str, ...] = ()

    def __init__(
        self, device_id: str, client: aiohttp.ClientSession, identity_id: str
    ) -> None:
        """Create an instance of WinixDriver."""
        self.device_id = device_id
        self._client = client
        self._identity_id = identity_id
        # Called once per control request (each attempt) for the command trace:
        # attr, value, t0 (epoch ms), ms, result, http, code, msg.
        self.on_request: Callable[..., None] | None = None
        # The last state report's own metadata (creationTime in epoch ms, rssi), from get_states.
        self.last_report: dict[str, Any] = {}
        # The account-wide back-off (2.0.3-bd.8), shared by every device of the entry; None: no gating.
        self.gate: CloudGate | None = None

    def _gate_enter(self) -> Ticket | None:
        """A ticket for one request, or None if the back-off refuses it (see backoff.CloudGate)."""
        return Ticket() if self.gate is None else self.gate.enter()

    def _gate_ok(self, ticket: Ticket) -> None:
        if self.gate is not None:
            self.gate.ok(ticket)

    def _gate_failed(self, err: BaseException, ticket: Ticket) -> None:
        """Tell the gate how a request failed: http_<status> (with Retry-After), timeout, connection, bad_body."""
        if self.gate is None:
            return
        retry_after = None
        if isinstance(err, aiohttp.ClientResponseError):
            code = f"http_{err.status}"
            headers = getattr(err, "headers", None) or {}
            retry_after = parse_retry_after(headers.get("Retry-After"), time.time())
        elif isinstance(err, TimeoutError):
            code = "timeout"
        elif isinstance(err, aiohttp.ClientError):
            code = "connection"
        else:
            code = "bad_body"
        self.gate.failed(code, retry_after, ticket)

    def _gate_leave(self, ticket: Ticket) -> None:
        """Always, after a request: one that got no outcome (cancelled) frees the probe slot."""
        if self.gate is not None:
            self.gate.leave(ticket)

    async def _gated_json(self, url: str, what: str, error: type[HomeAssistantError]) -> Any:
        """GET url through the gate and return its JSON; error (with what) on failure.

        The gate hears how every request ended: answered, failed (an HTTP error, a timeout, a body
        that isn't JSON) or neither (cancelled: leave() in the finally).
        """
        ticket = self._gate_enter()
        if ticket is None:
            raise WinixRateLimited(f"Not sent: Winix is rate-limiting this account ({what})")
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                response = await self._client.get(url)
                response.raise_for_status()
                json = await response.json()
        except aiohttp.ClientResponseError as err:
            self._gate_failed(err, ticket)
            raise error(f"Failed to download {what}: HTTP {err.status}") from err
        except aiohttp.ClientError as err:
            self._gate_failed(err, ticket)
            raise error(f"Error communicating with Winix: {err}") from err
        except TimeoutError as err:
            self._gate_failed(err, ticket)
            raise error("Timeout communicating with Winix") from err
        except ValueError as err:  # a body that isn't JSON (an overloaded cloud's error page)
            self._gate_failed(err, ticket)
            raise error(f"Unreadable {what} from Winix") from err
        else:
            self._gate_ok(ticket)
        finally:
            self._gate_leave(ticket)
        return json

    def _trace_request(
        self,
        attr: str,
        value: str,
        t0: int,
        started: float,
        result: str,
        http: int | None,
        body: str | None = None,
    ) -> None:
        """Hand one control request to the command trace (never raises)."""
        if self.on_request is None:
            return
        code = msg = None
        if body:
            try:
                headers = jsonlib.loads(body).get("headers") or {}
                code = headers.get("resultCode")
                msg = headers.get("resultMessage")
            except (ValueError, AttributeError):
                pass
        try:
            self.on_request(
                attr=attr,
                value=value,
                t0=t0,
                ms=round((time.monotonic() - started) * 1000),
                result=result,
                http=http,
                code=code,
                msg=msg,
            )
        except Exception:  # noqa: BLE001 # pylint: disable=broad-except
            LOGGER.debug("Command trace failed", exc_info=True)

    async def _rpc_attr(self, attr: str, value: str) -> None:
        """Make a raw API call with the given attribute code and value.

        Retries once after a delay if the first attempt fails with a 500 or 503 error, and raises
        WinixCommandError if the second one does too. Every request has its own timeout
        (REQUEST_TIMEOUT); a timeout means the outcome is unknown (the command may have reached the
        device), so it is not retried.
        """

        LOGGER.debug("_rpc_attr attribute=%s, value=%s", attr, value)
        url = self.CTRL_URL.format(
            deviceid=self.device_id,
            identityid=self._identity_id,
            attribute=attr,
            value=value,
        )

        for attempt in range(2):
            t0 = int(time.time() * 1000)
            started = time.monotonic()
            ticket = self._gate_enter()
            if ticket is None:
                # backing off (2.0.3-bd.8): nothing is sent; the command fails cleanly, no retry
                self._trace_request(attr, value, t0, started, RATE_LIMITED, None)
                raise WinixCommandError(
                    "Not sent: Winix is rate-limiting this account", RATE_LIMITED
                )
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    response = await self._client.get(url)
                    response.raise_for_status()
                    raw_resp = await response.text()
                LOGGER.debug("_rpc_attr response=%s", raw_resp)
                self._gate_ok(ticket)
                self._trace_request(
                    attr, value, t0, started, "ok", response.status, raw_resp
                )
            except aiohttp.ClientResponseError as err:
                self._gate_failed(err, ticket)
                self._trace_request(
                    attr, value, t0, started, f"http_{err.status}", err.status
                )
                # These responses are transient and may resolve on retry
                if err.status in [500, 503]:
                    if attempt == 0:
                        await asyncio.sleep(RETRY_DELAY)
                        continue
                    raise WinixCommandError(
                        f"Winix returned HTTP {err.status} twice",
                        f"http_{err.status}",
                    ) from err

                raise WinixCommandError(
                    f"Failed to download data: HTTP {err.status}", f"http_{err.status}"
                ) from err

            except aiohttp.ClientError as err:
                self._gate_failed(err, ticket)
                self._trace_request(attr, value, t0, started, "connection", None)
                raise WinixCommandError(
                    f"Error communicating with Winix: {err}", "connection"
                ) from err
            except TimeoutError as err:
                self._gate_failed(err, ticket)
                self._trace_request(attr, value, t0, started, "timeout", None)
                raise WinixCommandError(
                    "Timeout communicating with Winix", "timeout"
                ) from err
            else:
                return
            finally:
                self._gate_leave(ticket)

    async def control(self, category: str, state_key: str) -> None:
        """Control the device using semantic category/state names."""
        await self._rpc_attr(
            self.category_keys[category],
            self.state_keys[category][state_key],
        )

    async def get_states(
        self, check_connection: bool = True
    ) -> tuple[dict[str, str | int], dict[str, str], bool]:
        """Get the device computed and raw states.

        check_connection=False (2.0.3-bd.8-beta.2): skip the connection-status request and ask for
        the state only (one request instead of two); the device is then taken as connected. The
        wrapper asks for the connection status every CONNECTION_CHECK_S and after any trouble.

        This raises HomeAssistantError on communication errors, but returns an empty dict if the response is successfully received but doesn't contain expected data.
        This allows callers to handle missing data without crashing.
        """

        # pylint: disable=pointless-string-statement
        """
        {
            'statusCode': 200,
            'headers': {'resultCode': 'S100', 'resultMessage': 'device connected'},
            'body': {'deviceId': '847207688172_38hfydh49n', 'connYn': 'Y', 'updateTime': 1795417595898, 'sessionId': 'd9143ecd-ece0-40fe-b657-0db41d1d88d7', 'utcDatetime': '2026-11-23 07:06:35.035', 'utcTimestamp': 1795417595, 'deviceGroup': 'Air01', 'modelId': 'C610_US'}
        }
        """

        self.last_report = {}

        if not check_connection:
            return await self._get_state_data()

        # First get the device connection status, and if connected, then get the device state data. If not connected, return empty dicts.
        json = await self._gated_json(
            self.CONNECTION_STATE_URL.format(deviceid=self.device_id),
            "connection status data",
            WinixTransientError,
        )

        try:
            LOGGER.debug(json)
            connected_payload = json["body"].get(
                "connYn"
            )  # body can be empty if device is unregistered
        except Exception as err:  # pylint: disable=broad-except # noqa: BLE001
            LOGGER.error("Error parsing response json, received %s", json, exc_info=err)
            return {}, {}, False

        if connected_payload != "Y":
            return {}, {}, False
        return await self._get_state_data()

    async def _get_state_data(self) -> tuple[dict[str, str | int], dict[str, str], bool]:
        """The state request and its parsing (connected: True)."""
        json = await self._gated_json(
            self.STATE_URL.format(deviceid=self.device_id), "data", WinixTransientError
        )

        # pylint: disable=pointless-string-statement
        """
        {
            'statusCode': 200,
            'headers': {'resultCode': 'S100', 'resultMessage': ''},
            'body': {
                'deviceId': '847207352CE0_364yr8i989', 'totalCnt': 1,
                'data': [
                    {
                        'apiNo': 'A210', 'apiGroup': '001', 'deviceGroup': 'Air01', 'modelId': 'C545',
                        'attributes': {'A02': '0', 'A03': '01', 'A04': '01', 'A05': '01', 'A07': '0', 'A21': '1257', 'S07': '01', 'S08': '74', 'S14': '121'},
                        'rssi': '-55', 'creationTime': 1673449200634, 'utcDatetime': '2023-01-11 15:00:00', 'utcTimestamp': 1673449200
                    }
                ]
            }
        }

        Another sample from https://github.com/iprak/winix/issues/98
        {'statusCode': 200, 'headers': {'resultCode': 'S100', 'resultMessage': 'no data'}, 'body': {}}
        """

        headers = json.get("headers", {})
        if headers.get("resultMessage") == "no data":
            LOGGER.info("No data received")
            return {}, {}, True

        output = {}

        try:
            LOGGER.debug(json)
            data = json["body"]["data"][0]
            payload = data["attributes"]
            # The report's own time and signal (for the command trace and reported_at)
            self.last_report = {
                "creationTime": data.get("creationTime"),
                "rssi": data.get("rssi"),
            }
        except Exception as err:  # pylint: disable=broad-except # noqa: BLE001
            LOGGER.error("Error parsing response json, received %s", json, exc_info=err)

            # Return empty object so that callers don't crash (#37)
            return {}, {}, True

        for payload_key, attribute in payload.items():
            for category, local_key in self.category_keys.items():
                if payload_key == local_key:
                    # pylint: disable=consider-iterating-dictionary
                    if category in self.state_keys:
                        for value_key, value in self.state_keys[category].items():
                            if attribute == value:
                                output[category] = value_key
                    elif attribute:
                        try:
                            output[category] = int(attribute)
                        except ValueError:
                            continue

        return output, payload, True


class AirConditionerDriver(WinixDriver):
    """Winix Air Conditioner driver (deviceGroup "Acn01", modelId "AC100")."""

    trace_state_keys = ("C02", "C03", "C04", "C05", "C07", "C10")
    trace_context_keys = ("S01",)

    category_keys = {
        ATTR_POWER_CONSUMPTION: "S06",
        ATTR_AC_CURRENT_TEMPERATURE: "S01",
        ATTR_AC_POWER: "C02",
        ATTR_AC_MODE: "C03",
        ATTR_AC_FAN_SPEED: "C04",
        ATTR_AC_TURBO: "C05",
        ATTR_AC_TARGET_TEMPERATURE: "C07",
        ATTR_AC_SWING: "C10",
    }

    state_keys: dict[str, dict[str, str]] = {
        ATTR_AC_POWER: {OFF_VALUE: "0", ON_VALUE: "1", AC_POWER_DRYING: "2"},
        ATTR_AC_MODE: {
            AC_MODE_AUTO: "01",
            AC_MODE_COOL: "02",
            AC_MODE_FAN_ONLY: "03",
            AC_MODE_DEHUMIDIFICATION: "04",
        },
        ATTR_AC_SWING: {OFF_VALUE: "0", ON_VALUE: "1"},
        ATTR_AC_TURBO: {OFF_VALUE: "0", ON_VALUE: "1"},
    }

    async def turn_on(self) -> None:
        """Turn the device on."""
        await self.control(ATTR_AC_POWER, ON_VALUE)

    async def turn_off(self) -> None:
        """Turn the device off."""
        await self.control(ATTR_AC_POWER, OFF_VALUE)

    async def set_mode(self, mode: str) -> None:
        """Set the operating mode."""
        await self.control(ATTR_AC_MODE, mode)

    async def set_swing(self, on: bool) -> None:
        """Turn left-right swing on or off."""
        await self.control(ATTR_AC_SWING, ON_VALUE if on else OFF_VALUE)

    async def set_target_temperature(self, temperature: int) -> None:
        """Set the target temperature in Celsius."""
        await self._rpc_attr(
            self.category_keys[ATTR_AC_TARGET_TEMPERATURE], str(int(temperature))
        )

    async def set_fan_speed(self, speed: int) -> None:
        """Set fan speed 1-5."""
        await self._rpc_attr(self.category_keys[ATTR_AC_FAN_SPEED], f"{int(speed):02d}")

    async def set_turbo(self, on: bool) -> None:
        """Turn turbo on or off.

        C05 is the only attribute that needs to be written; the device itself
        cascades fan speed (C04) and target temperature (C07) accordingly.
        """
        await self.control(ATTR_AC_TURBO, ON_VALUE if on else OFF_VALUE)


class AirPurifierDriver(WinixDriver):
    """Winix Air Purifier driver."""

    # pylint: disable=line-too-long
    PARAM_URL = "https://us.api.winix-iot.com/common/event/param/devices/{deviceid}"

    # power, mode, airflow, PlasmaWave; then air quality (A05) and ambient light (S14, which
    # drives Auto's sleep airflow in the dark)
    trace_state_keys = ("A02", "A03", "A04", "A07")
    trace_context_keys = ("A05", "S14")

    category_keys = {
        ATTR_POWER: "A02",
        ATTR_MODE: "A03",
        ATTR_AIRFLOW: "A04",
        ATTR_AIR_AQI: "A05",
        ATTR_PLASMA: "A07",
        ATTR_CHILD_LOCK: "A08",
        ATTR_BRIGHTNESS_LEVEL: "A16",
        ATTR_FILTER_HOUR: "A21",
    }

    state_keys = {
        ATTR_POWER: {OFF_VALUE: "0", ON_VALUE: "1"},
        ATTR_MODE: {MODE_AUTO: "01", MODE_MANUAL: "02"},
        ATTR_AIRFLOW: {
            AIRFLOW_LOW: "01",
            AIRFLOW_MEDIUM: "02",
            AIRFLOW_HIGH: "03",
            AIRFLOW_TURBO: "05",
            AIRFLOW_SLEEP: "06",
            AIRFLOW_SUPER: "08",
        },
        ATTR_CHILD_LOCK: {OFF_VALUE: "0", ON_VALUE: "1"},
        ATTR_PLASMA: {OFF_VALUE: "0", ON_VALUE: "1"},
    }

    async def turn_off(self) -> None:
        """Turn the device off."""
        await self.control(ATTR_POWER, OFF_VALUE)

    async def turn_on(self) -> None:
        """Turn the device on."""
        await self.control(ATTR_POWER, ON_VALUE)

    async def auto(self) -> None:
        """Set device in auto mode."""
        await self.control(ATTR_MODE, MODE_AUTO)

    async def manual(self) -> None:
        """Set device in manual mode."""
        await self.control(ATTR_MODE, MODE_MANUAL)

    async def child_lock_off(self) -> None:
        """Turn child lock off."""
        await self.control(ATTR_CHILD_LOCK, OFF_VALUE)

    async def child_lock_on(self) -> None:
        """Turn child lock on."""
        await self.control(ATTR_CHILD_LOCK, ON_VALUE)

    async def set_brightness_level(self, value: int) -> bool:
        """Set brightness level."""
        if not any(e.value == value for e in BrightnessLevel):
            return False

        await self._rpc_attr(self.category_keys[ATTR_BRIGHTNESS_LEVEL], str(value))
        return True

    async def plasmawave_off(self) -> None:
        """Turn plasmawave off."""
        await self.control(ATTR_PLASMA, OFF_VALUE)

    async def plasmawave_on(self) -> None:
        """Turn plasmawave on."""
        await self.control(ATTR_PLASMA, ON_VALUE)

    async def low(self) -> None:
        """Set speed low."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_LOW)

    async def medium(self) -> None:
        """Set speed medium."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_MEDIUM)

    async def high(self) -> None:
        """Set speed high."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_HIGH)

    async def turbo(self) -> None:
        """Set speed turbo."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_TURBO)

    async def super(self) -> None:
        """Set speed to Super Clean."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_SUPER)

    async def sleep(self) -> None:
        """Set device in sleep mode."""
        await self.control(ATTR_AIRFLOW, AIRFLOW_SLEEP)

    async def get_filter_life(self) -> int | None:
        """Get the total filter life.

        Not called from get_state() — all devices seem to have a max
        9-month filter life, so polling this API is unnecessary.

        This raises HomeAssistantError on communication errors
        """
        json = await self._gated_json(
            self.PARAM_URL.format(deviceid=self.device_id), "data", HomeAssistantError
        )

        # pylint: disable=pointless-string-statement
        """
        {
            'statusCode': 200, 'headers': {'resultCode': 'S100', 'resultMessage': ''},
            'body': {
                'deviceId': '847207352CE0_364yr8i989', 'totalCnt': 1,
                'data': [
                    {
                        'apiNo': 'A240', 'apiGroup': '004', 'modelId': 'C545', 'attributes': {'P01': '6480'}
                    }
                ]
            }
        }
        """

        headers = json.get("headers", {})
        if headers.get("resultMessage") == "no data":
            LOGGER.info("No filter life data received")
            return None

        try:
            attributes = json["body"]["data"][0]["attributes"]
            if attributes:
                return int(attributes["P01"])
        except Exception:  # pylint: disable=broad-except # noqa: BLE001
            return None


class DehumidifierDriver(WinixDriver):
    """Winix Dehumidifier driver."""

    trace_state_keys = ("D02", "D03", "D04", "D05", "D13", "D15")
    trace_context_keys = ("D10", "D11")

    category_keys = {
        ATTR_POWER: "D02",
        ATTR_MODE: "D03",
        ATTR_AIRFLOW: "D04",
        ATTR_TARGET_HUMIDITY: "D05",
        ATTR_CHILD_LOCK: "D08",
        ATTR_CURRENT_HUMIDITY: "D10",
        ATTR_WATER_TANK: "D11",
        ATTR_UV_SANITIZE: "D13",
        ATTR_TIMER: "D15",
    }

    state_keys = {
        ATTR_POWER: {
            OFF_VALUE: "0",
            ON_VALUE: "1",
            AUTO_DRY_VALUE: "2",
        },
        ATTR_MODE: {
            MODE_AUTO: "01",
            MODE_MANUAL: "02",
            MODE_CLOTHES: "03",
            MODE_SHOES: "04",
            MODE_QUIET: "05",
            MODE_CONTINUOUS: "06",
        },
        ATTR_AIRFLOW: {
            AIRFLOW_HIGH: "01",
            AIRFLOW_LOW: "02",
            AIRFLOW_TURBO: "03",
        },
        ATTR_CHILD_LOCK: {
            OFF_VALUE: "0",
            ON_VALUE: "1",
        },
        ATTR_WATER_TANK: {
            OFF_VALUE: "0",  # not full and tank attached
            ON_VALUE: "1",  # full or tank detached
        },
        ATTR_UV_SANITIZE: {
            OFF_VALUE: "0",
            ON_VALUE: "1",
        },
    }

    async def turn_on(self) -> None:
        """Turn the device on."""
        await self.control(ATTR_POWER, ON_VALUE)

    async def turn_off(self) -> None:
        """Turn the device off."""
        await self.control(ATTR_POWER, OFF_VALUE)

    async def set_mode(self, mode: str) -> None:
        """Set operating mode."""
        await self.control(ATTR_MODE, mode)

    async def set_fan_speed(self, speed: str) -> None:
        """Set fan speed."""
        await self.control(ATTR_AIRFLOW, speed)

    async def set_humidity(self, humidity: int) -> None:
        """Set target humidity."""
        await self._rpc_attr(self.category_keys[ATTR_TARGET_HUMIDITY], str(humidity))

    async def child_lock_off(self) -> None:
        """Turn child lock off."""
        await self.control(ATTR_CHILD_LOCK, OFF_VALUE)

    async def child_lock_on(self) -> None:
        """Turn child lock on."""
        await self.control(ATTR_CHILD_LOCK, ON_VALUE)

    async def uv_sanitize_off(self) -> None:
        """Turn UV sanitize off."""
        await self.control(ATTR_UV_SANITIZE, OFF_VALUE)

    async def uv_sanitize_on(self) -> None:
        """Turn UV sanitize on."""
        await self.control(ATTR_UV_SANITIZE, ON_VALUE)

    async def set_timer(self, hours: int) -> None:
        """Set timer in hours (0 to disable)."""
        await self._rpc_attr(self.category_keys[ATTR_TIMER], str(hours))
