"""The Winix component."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import partial

from winix import WinixAccount, auth

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HassJob, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import LOGGER, WINIX_DOMAIN
from .trace import EVENT_TYPE as TRACE_EVENT_TYPE
from .device_wrapper import WinixDeviceWrapper, async_run_exclusive
from .helpers import Helpers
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

        super().__init__(
            hass,
            LOGGER,
            name="WinixManager",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )

    async def _async_update_data(self) -> None:
        """Fetch the latest data from the source. This overrides the method in DataUpdateCoordinator.

        Each device is polled on its own: one device's failure doesn't stop the others updating.
        A failed device keeps its last state and turns unavailable only after a few failures in a
        row (WinixDeviceWrapper.is_available). Only the first refresh fails as a whole (if no device
        could be polled), so that setup is retried.
        """

        LOGGER.info("Updating devices")
        failed = 0
        for device_wrapper in self._device_wrappers:
            try:
                await device_wrapper.update()
            except Exception as err:  # noqa: BLE001 # pylint: disable=broad-except
                failed += 1
                LOGGER.warning(
                    "%s: poll failed (%d in a row%s): %s",
                    device_wrapper.device_stub.alias,
                    device_wrapper.failed_polls,
                    "" if device_wrapper.is_available else ", unavailable",
                    err,
                    exc_info=not isinstance(err, HomeAssistantError),
                )

        if failed and failed == len(self._device_wrappers) and not self._polled_once:
            raise UpdateFailed("No Winix device could be polled")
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
        device_stubs = await Helpers.get_device_stubs(self._client, token, uuid)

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
        """Poll one device now and update its entities (failures are counted as usual)."""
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
