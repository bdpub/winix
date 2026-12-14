"""The Winix component."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import partial

import aiohttp

from winix import WinixAccount, auth

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HassJob, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .backoff import CloudGate
from .const import LOGGER, WINIX_DOMAIN
from .trace import EVENT_TYPE as TRACE_EVENT_TYPE
from .device_wrapper import WinixDeviceWrapper, async_run_exclusive
from .driver import WinixRateLimited
from .helpers import Helpers, WinixException
from .model import ModelsInfo

STATE_REFRESH_DELAY = 4


class WinixEntity(CoordinatorEntity):
    """Represents a Winix entity."""

    _attr_has_entity_name = True
    _attr_attribution = "Data provided by Winix"

    def __init__(self, wrapper: WinixDeviceWrapper, coordinator: WinixManager) -> None:
        """Initialize the Winix entity."""
        super().__init__(coordinator)

        device_stub = wrapper.device_stub

        self._mac = device_stub.mac.lower()
        self.device_wrapper = wrapper

        self._attr_device_info = DeviceInfo(
            identifiers={(WINIX_DOMAIN, self._mac)},
            name=f"Winix {device_stub.alias}",
            manufacturer="Winix",
            model=device_stub.model,
            model_id=device_stub.model_id,
            sw_version=device_stub.sw_version,
        )

    async def async_added_to_hass(self) -> None:
        """Also listen to this device's own updates (the extra poll after a command)."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.device_wrapper.add_listener(self._handle_coordinator_update)
        )

    @property
    def available(self) -> bool:
        """Return True if the device is connected and its polls work (debounced in the wrapper)."""
        return self.device_wrapper.is_available

    async def _async_command[T](
        self,
        func: Callable[[], Awaitable[T]],
        cmd: str | None = None,
        intends: bool = True,
    ) -> T:
        """Run a command sequence under the device's lock, to its end (see async_run_exclusive).

        Its cloud requests are traced under cmd, by default the context id of the service call
        that started it (Home Assistant sets the entity's context before calling the action).
        intends: the command is meant to set power, mode or speed (False for PlasmaWave,
        brightness, child lock...): only such a command supersedes a verify in progress.
        """
        if cmd is None and self._context is not None:
            cmd = self._context.id
        wrapper = self.device_wrapper
        return await async_run_exclusive(
            wrapper.command_lock,
            func,
            trace=wrapper.trace,
            cmd=cmd,
            on_start=lambda: wrapper.command_started(cmd, intends),
            on_end=lambda: wrapper.command_finished(cmd),
        )

    def _async_write_state_and_schedule_refresh(self) -> None:
        """Write optimistic state and schedule a delayed coordinator refresh."""
        self.async_write_ha_state()
        async_call_later(
            self.hass,
            STATE_REFRESH_DELAY,
            HassJob(self._async_refresh, cancel_on_shutdown=True),
        )

    async def _async_refresh(self, _: datetime) -> None:
        """Refresh device state from the coordinator."""
        await self.coordinator.async_request_refresh()

        # Notify related entities such as the brightness selection.
        if self.device_wrapper.features.supports_brightness_level:
            self.coordinator.async_update_listeners()


class WinixManager(DataUpdateCoordinator):
    """Representation of the Winix device manager."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        auth_response: auth.WinixAuthResponse,
        scan_interval: int,
        client,
        gate: CloudGate | None = None,
    ) -> None:
        """Initialize the manager."""

        # Always initialize _device_wrappers in case async_prepare_devices_wrappers
        # was not invoked.
        self._device_wrappers: list[WinixDeviceWrapper] = []
        self._auth_response = auth_response
        self._client = client
        self._polled_once = False
        self.models: ModelsInfo = ModelsInfo()
        # This integration's running version (manifest), set at setup; constant while loaded.
        self.integration_version: str | None = None
        self.scan_interval = scan_interval
        # The account-wide back-off (2.0.3-bd.8): every device's requests go through it. Its changes
        # (backing off, answering again) rewrite every entity (the fans' rate_limited attribute).
        # One per Winix account, kept across set-up attempts and reloads (passed in from hass.data).
        self.gate = gate if gate is not None else CloudGate(logger=LOGGER)
        self.gate.on_change = self._gate_changed

        super().__init__(
            hass,
            LOGGER,
            name="WinixManager",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )

    def _gate_changed(self) -> None:
        """Backing off started or ended: rewrite the entities (rate_limited)."""
        self.async_update_listeners()

    def device_enabled(self, wrapper: WinixDeviceWrapper) -> bool:
        """Return False if the owner disabled this device in Home Assistant (it isn't polled)."""
        registry = dr.async_get(self.hass)
        identifier = (WINIX_DOMAIN, wrapper.device_stub.mac.lower())
        if hasattr(registry, "async_get_device_by_identifier"):  # newer Home Assistant
            device = registry.async_get_device_by_identifier(
                identifier, self.config_entry.entry_id
            )
        else:
            device = registry.async_get_device(identifiers={identifier})
        return device is None or device.disabled_by is None

    async def _async_update_data(self) -> None:
        """Fetch the latest data from the source. This overrides the method in DataUpdateCoordinator.

        Each device is polled on its own: one device's failure doesn't stop the others updating.
        A failed device keeps its last state and turns unavailable only after a few failures in a
        row (WinixDeviceWrapper.is_available). Only the first refresh fails as a whole (if no device
        could be polled), so that setup is retried.

        2.0.3-bd.8: a device disabled in Home Assistant isn't polled; while the account backs off
        nothing is polled, except the one probe once the wait is over (backoff.py). A device's
        failures are logged when they start and when it turns unavailable, not every poll.
        """

        LOGGER.debug("Updating devices")
        failed = polled = 0
        for device_wrapper in self._device_wrappers:
            if not self.device_enabled(device_wrapper):
                continue
            if self.gate.backing_off and not self.gate.can_probe():
                device_wrapper.poll_skipped()
                continue
            polled += 1
            was_available = device_wrapper.is_available
            try:
                await device_wrapper.update()
            except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
                failed += 1
                if self.gate.backing_off:
                    continue  # the gate logs its own start and end
                if device_wrapper.failed_polls == 1 or (was_available and not device_wrapper.is_available):
                    LOGGER.warning(
                        "%s: poll failed (%d in a row%s): %s",
                        device_wrapper.device_stub.alias,
                        device_wrapper.failed_polls,
                        "" if device_wrapper.is_available else ", unavailable",
                        err,
                        exc_info=not isinstance(err, HomeAssistantError),
                    )
                else:
                    LOGGER.debug("%s: poll failed again: %s", device_wrapper.device_stub.alias, err)
            else:
                if not was_available and device_wrapper.is_available:
                    LOGGER.info("%s: polls work again", device_wrapper.device_stub.alias)

        if failed and failed == polled and not self._polled_once:
            raise UpdateFailed("No Winix device could be polled")
        if polled:
            self._polled_once = True

    def update_features(self) -> None:
        """Update the supported features based on the current state."""
        for wrapper in self._device_wrappers:
            wrapper.update_features()

    async def prepare_devices_wrappers(
        self, access_token: str = "", id_token: str = ""
    ) -> None:
        """Prepare device wrappers.

        Raises WinixException.
        """
        self._device_wrappers = []  # Reset device_stubs

        token = access_token or self._auth_response.access_token
        id_tok = id_token or self._auth_response.id_token
        uuid = WinixAccount(token).get_uuid()

        # Don't log the failure exceptions here, they are logged in the caller. Just raise them up.
        # The device list goes through the back-off too (2.0.3-bd.8): a set-up retried during a rate
        # limit sends nothing until the wait is over.
        ticket = self.gate.enter()
        if ticket is None:
            raise WinixRateLimited("Not sent: Winix is rate-limiting this account (device list)")
        try:
            device_stubs = await Helpers.get_device_stubs(self._client, token, uuid)
        except WinixException as err:
            self.gate.failed(f"http_{err.http_status}" if err.http_status else "error", None, ticket)
            raise
        except TimeoutError:
            self.gate.failed("timeout", None, ticket)
            raise
        except aiohttp.ClientError:
            self.gate.failed("connection", None, ticket)
            raise
        else:
            self.gate.ok(ticket)
        finally:
            self.gate.leave(ticket)

        # boto3 call must run in an executor thread (synchronous I/O).
        identity_id = await self.hass.async_add_executor_job(
            Helpers.get_identity_id_sync, id_tok
        )

        if device_stubs:
            for device_stub in device_stubs:
                try:
                    wrapper = WinixDeviceWrapper(
                        self._client, device_stub, LOGGER, identity_id
                    )
                except ValueError as err:
                    LOGGER.warning("Skipping device: %s", err)
                    continue

                try:
                    await wrapper.async_initialize(token, uuid, self.models)
                except Exception as err:
                    LOGGER.warning(
                        "Failed to initialize device %s: %s", device_stub.alias, err
                    )
                    raise

                wrapper.gate = self.gate
                wrapper.trace.on_window_closed = self._fire_trace_event
                wrapper.trace.version = self.integration_version
                wrapper.schedule_poll = partial(self._schedule_device_poll, wrapper)
                self._device_wrappers.append(wrapper)

            LOGGER.info("%d devices found", len(self._device_wrappers))
        else:
            LOGGER.info("No devices found")

    def _schedule_device_poll(
        self, wrapper: WinixDeviceWrapper, seconds: float
    ) -> Callable[[], None]:
        """Poll one device once after a delay (the command state machine's extra poll)."""

        async def _poll(_now: datetime) -> None:
            await self.async_poll_device(wrapper)

        return async_call_later(
            self.hass, seconds, HassJob(_poll, cancel_on_shutdown=True)
        )

    async def async_poll_device(self, wrapper: WinixDeviceWrapper) -> None:
        """Poll one device now and update its entities (failures are counted as usual).

        Its requests go through the same account-wide gate as every poll and command: not made
        while the account backs off (the verify then ends with no report), nor for a device disabled
        in Home Assistant.
        """
        if (self.gate.backing_off and not self.gate.can_probe()) or not self.device_enabled(wrapper):
            return
        try:
            await wrapper.update()
        except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
            LOGGER.debug("%s: extra poll failed: %s", wrapper.device_stub.alias, err)
        # Only this device's entities: rewriting the others would give them a new last_reported
        # without a poll (Air control counts last_reported as a report)
        wrapper.notify_listeners()

    def unload_devices(self) -> None:
        """Stop each device's command state machine (cancel extra polls and resends)."""
        for wrapper in self._device_wrappers:
            try:
                wrapper.unload()
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                LOGGER.debug("Command state unload failed", exc_info=True)

    def flush_traces(self, closed_by: str) -> None:
        """Close every device's open command window now and fire its event (unload, stop)."""
        for wrapper in self._device_wrappers:
            try:
                wrapper.trace.close_now(closed_by)
            except Exception:  # noqa: BLE001 # pylint: disable=broad-except
                LOGGER.debug("Command trace flush failed", exc_info=True)

    def _fire_trace_event(self, data: dict) -> None:
        """Fire one winix_command_trace event for a finished command window."""
        self.hass.bus.async_fire(TRACE_EVENT_TYPE, data)

    def get_device_wrappers(self) -> list[WinixDeviceWrapper]:
        """Return the device wrapper objects."""
        return self._device_wrappers
