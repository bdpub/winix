"""Winix Air Purifier fan entity."""

import asyncio
from typing import Any

import voluptuous as vol

from homeassistant.components.fan import (
    DOMAIN as FAN_DOMAIN,
    ENTITY_ID_FORMAT,
    FanEntity,
    FanEntityFeature,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import (
    AddEntitiesCallback,
    async_get_platforms,
)
from homeassistant.util.percentage import (
    ordered_list_item_to_percentage,
    percentage_to_ordered_list_item,
)

from . import WinixConfigEntry
from .const import (
    ATTR_AIRFLOW,
    FAN_SERVICES,
    LOGGER,
    PRESET_MODE_AUTO,
    PRESET_MODE_AUTO_PLASMA_OFF,
    PRESET_MODE_MANUAL,
    PRESET_MODE_MANUAL_PLASMA_OFF,
    PRESET_MODE_SLEEP,
    PRESET_MODES,
    SERVICE_SET_STATE,
    WINIX_DOMAIN,
)
from .device_wrapper import (
    SET_STATE_AIRFLOWS,
    SET_STATE_MODES,
    SetStateResult,
    WinixDeviceWrapper,
)
from .manager import WinixEntity, WinixManager

ATTR_REPORTS_SINCE_COMMAND = "reports_since_command"
ATTR_INTEGRATION_VERSION = "integration_version"
ATTR_COMMAND_STATE = "command_state"
ATTR_COMMAND_OUTCOME = "command_outcome"
ATTR_COMMAND_ID = "command_id"
ATTR_STATE_SOURCE = "state_source"
ATTR_RATE_LIMITED = "rate_limited"
ATTR_ON = "on"
ATTR_MODE = "mode"
ATTR_PLASMAWAVE = "plasmawave"
SET_STATE_FIELDS = (ATTR_ON, ATTR_MODE, ATTR_AIRFLOW, ATTR_PLASMAWAVE)

SET_STATE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
            vol.Optional(ATTR_ON): cv.boolean,
            vol.Optional(ATTR_MODE): vol.In(SET_STATE_MODES),
            vol.Optional(ATTR_AIRFLOW): vol.In(SET_STATE_AIRFLOWS),
            vol.Optional(ATTR_PLASMAWAVE): cv.boolean,
        }
    ),
    cv.has_at_least_one_key(*SET_STATE_FIELDS),
)


def _validate_set_state_fields(fields: dict[str, Any]) -> None:
    """Reject combinations that can't be one state."""
    mode = fields.get(ATTR_MODE)
    airflow = fields.get(ATTR_AIRFLOW)
    if fields.get(ATTR_ON) is False and len(fields) > 1:
        raise ServiceValidationError(
            "winix.set_state: with on: false, give no other fields (the purifier is turned off)"
        )
    if mode == "auto" and airflow is not None:
        raise ServiceValidationError(
            "winix.set_state: mode auto picks its own airflow; leave airflow out"
        )
    if mode == "sleep" and airflow not in (None, "sleep"):
        raise ServiceValidationError(
            "winix.set_state: mode sleep runs at sleep airflow; leave airflow out"
        )


def _find_purifiers(
    hass: HomeAssistant, entity_ids: list[str]
) -> list["WinixPurifier"]:
    """Return the purifier entities for entity_ids; raise if one is unknown or unavailable."""
    entities: dict[str, WinixPurifier] = {}
    for platform in async_get_platforms(hass, WINIX_DOMAIN):
        if platform.domain == FAN_DOMAIN:
            entities.update(
                (entity_id, entity)
                for entity_id, entity in platform.entities.items()
                if isinstance(entity, WinixPurifier)
            )

    purifiers = []
    for entity_id in dict.fromkeys(entity_ids):  # unique, in order
        entity = entities.get(entity_id)
        if entity is None:
            raise ServiceValidationError(
                f"winix.set_state: {entity_id} is not a Winix purifier"
            )
        if not entity.available:
            raise HomeAssistantError(
                f"winix.set_state: {entity_id} is unavailable; nothing was sent"
            )
        purifiers.append(entity)
    return purifiers


async def async_set_state_service(call: ServiceCall) -> ServiceResponse:
    """Handle winix.set_state: send an absolute state, forced and not optimistic.

    All target devices are checked first (unknown or unavailable: raise, nothing sent), then each
    device's sequence runs under its own lock, devices in parallel. Response per entity:
    {"ok", "steps" (cloud requests that succeeded), "error" (code or None)}. Without
    return_response, a failure raises instead.
    """
    fields = {key: call.data[key] for key in SET_STATE_FIELDS if key in call.data}
    _validate_set_state_fields(fields)
    purifiers = _find_purifiers(call.hass, call.data[ATTR_ENTITY_ID])

    results: list[SetStateResult] = await asyncio.gather(
        *(
            purifier.async_set_state(cmd=call.context.id, **fields)
            for purifier in purifiers
        )
    )
    for purifier, result in zip(purifiers, results, strict=True):
        LOGGER.debug("set_state %s %s => %s", purifier.entity_id, fields, result)

    if call.return_response:
        return {
            purifier.entity_id: result.as_response()
            for purifier, result in zip(purifiers, results, strict=True)
        }

    failures = [
        f"{purifier.entity_id}: {result.error} after {result.steps} of {result.planned} steps"
        f" ({result.message})"
        for purifier, result in zip(purifiers, results, strict=True)
        if not result.ok
    ]
    if failures:
        raise HomeAssistantError("winix.set_state failed: " + "; ".join(failures))
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WinixConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Winix air purifiers."""
    manager = entry.runtime_data
    entities = [
        WinixPurifier(wrapper, manager)
        for wrapper in manager.get_device_wrappers()
        if wrapper.is_air_purifier
    ]
    async_add_entities(entities)

    async def async_service_handler(service_call):
        """Service handler."""
        method = "async_" + service_call.service
        LOGGER.debug("Service '%s' invoked", service_call.service)

        # The defined services do not accept any additional parameters
        params = {}

        entity_ids = service_call.data.get(ATTR_ENTITY_ID)
        if entity_ids:
            devices = [entity for entity in entities if entity.entity_id in entity_ids]
        else:
            devices = entities

        # No forced refresh afterwards: it would read the cloud's pre-command state.
        for device in devices:
            if not hasattr(device, method):
                continue

            # Trace the commands under this call (the entity's own context may be stale)
            device.async_set_context(service_call.context)
            await getattr(device, method)(**params)

    for service in FAN_SERVICES:
        hass.services.async_register(
            WINIX_DOMAIN,
            service,
            async_service_handler,
            schema=vol.Schema({ATTR_ENTITY_ID: cv.entity_ids}),
        )

    hass.services.async_register(
        WINIX_DOMAIN,
        SERVICE_SET_STATE,
        async_set_state_service,
        schema=SET_STATE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    LOGGER.info("Added %s Winix fans", len(entities))


class WinixPurifier(WinixEntity, FanEntity):
    """Representation of a Winix Purifier entity."""

    # https://developers.home-assistant.io/docs/core/entity/fan/
    _attr_supported_features = (
        FanEntityFeature.PRESET_MODE
        | FanEntityFeature.SET_SPEED
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )

    _attr_translation_key = "purifier"

    def __init__(self, wrapper: WinixDeviceWrapper, coordinator: WinixManager) -> None:
        """Initialize the entity."""
        super().__init__(wrapper, coordinator)
        # Legacy format retained for existing installations; new entity types
        # should use f"<key>_{self._mac}" without the platform/winix prefix.
        self._attr_unique_id = ENTITY_ID_FORMAT.format(f"{WINIX_DOMAIN}_{self._mac}")

    @property
    def name(self) -> str | None:
        """Entity Name.

        Returning None, since this is the primary entity.
        """
        return None

    async def async_added_to_hass(self) -> None:
        """Name this entity in the device's command trace events."""
        await super().async_added_to_hass()
        self.device_wrapper.trace.entity_id = self.entity_id

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Extra attributes.

        airflow: current airflow (low/medium/high/turbo/sleep), also in Auto, where it is otherwise
        hidden. state_source: "optimistic" right after a person's fan action (what was requested),
        "poll" once the cloud has reported. reports_since_command: polled reports the purifier made
        after the last command request (0, 1, 2 = two or more; None before the first command), so a
        stale report can be told from a fresh one. Both change only around commands (a few recorder
        rows per command); the report time itself (creationTime) is in diagnostics and the command
        trace, not here: it would add a row at every new report. integration_version: this
        integration's running version (constant while loaded, so no extra rows).
        command_state / command_outcome / command_id: the last command's state (sending,
        verifying, resending, settled), how it ended (sent, confirmed, changed, not_applied,
        no_report, failed) and its context id (command_state.py). They ride on the writes that end
        a fan action and on polls: no write of their own. rate_limited: true while Winix
        rate-limits the account and nothing is sent (2.0.3-bd.8, backoff.py); it changes only when
        that starts or ends.
        """
        state = self.device_wrapper.get_state()
        return {
            ATTR_AIRFLOW: state.get(ATTR_AIRFLOW) if state else None,
            ATTR_STATE_SOURCE: self.device_wrapper.state_source,
            ATTR_REPORTS_SINCE_COMMAND: self.device_wrapper.reports_since_command,
            ATTR_INTEGRATION_VERSION: self.coordinator.integration_version,
            ATTR_COMMAND_STATE: self.device_wrapper.command_state,
            ATTR_COMMAND_OUTCOME: self.device_wrapper.command_outcome,
            ATTR_COMMAND_ID: self.device_wrapper.command_id,
            ATTR_RATE_LIMITED: self.device_wrapper.rate_limited,
        }

    @property
    def is_on(self) -> bool:
        """Return true if switch is on."""
        LOGGER.debug(
            "Checking if device %s is on => %s",
            self.device_wrapper.device_stub.alias,
            self.device_wrapper.is_on,
        )
        return self.device_wrapper.is_on

    @property
    def percentage(self) -> int | None:
        """Return the current speed percentage."""
        state = self.device_wrapper.get_state()
        if state is None:
            return None
        if self.device_wrapper.is_sleep or self.device_wrapper.is_auto:
            return None
        if state.get(ATTR_AIRFLOW) is None:
            return None

        fan_speeds = self.device_wrapper.fan_speeds
        return ordered_list_item_to_percentage(fan_speeds, state.get(ATTR_AIRFLOW))

    @property
    def preset_mode(self) -> str | None:
        """Return the current preset mode, e.g., auto, smart, interval, favorite."""
        state = self.device_wrapper.get_state()
        if state is None:
            return None
        # Auto first: in Auto the unit drops to sleep airflow by itself when the room is dark
        # (light sensor), and that is still Auto. The airflow attribute shows the sleep speed.
        if self.device_wrapper.is_auto:
            return (
                PRESET_MODE_AUTO
                if self.device_wrapper.is_plasma_on
                else PRESET_MODE_AUTO_PLASMA_OFF
            )
        if self.device_wrapper.is_sleep:
            return PRESET_MODE_SLEEP
        if self.device_wrapper.is_manual:
            return (
                PRESET_MODE_MANUAL
                if self.device_wrapper.is_plasma_on
                else PRESET_MODE_MANUAL_PLASMA_OFF
            )

        return None

    @property
    def preset_modes(self) -> list[str] | None:
        """Return a list of available preset modes."""
        return PRESET_MODES

    @property
    def speed_list(self) -> list:
        """Get the list of available speeds."""
        return self.device_wrapper.fan_speeds

    @property
    def speed_count(self) -> int:
        """Return the number of speeds the fan supports."""
        return len(self.device_wrapper.fan_speeds)

    def _async_write_state_and_notify(self) -> None:
        """Write the optimistic state; also to the brightness select, which follows power.

        No delayed refresh: it read the cloud's pre-command state (it reports late), flipping
        the optimistic state back for a while; the regular poll confirms.
        """
        self.async_write_ha_state()
        if self.device_wrapper.features.supports_brightness_level:
            self.coordinator.async_update_listeners()

    async def _async_set_percentage(self, percentage: int) -> None:
        """Set the speed (without the lock; the caller holds it)."""
        if percentage == 0:
            await self.device_wrapper.async_turn_off()
        else:
            await self.device_wrapper.async_set_speed(
                percentage_to_ordered_list_item(
                    self.device_wrapper.fan_speeds, percentage
                )
            )

    async def async_set_percentage(self, percentage: int) -> None:
        """Set the speed percentage of the fan."""
        await self._async_command(lambda: self._async_set_percentage(percentage))
        self._async_write_state_and_notify()

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        # pylint: disable=unused-argument
        """Turn on the purifier: at the given speed or preset, else in Auto."""

        async def _turn_on() -> None:
            if percentage:
                await self._async_set_percentage(percentage)
            if preset_mode:
                await self.device_wrapper.async_set_preset_mode(preset_mode)
            elif not percentage:
                await self.device_wrapper.async_turn_on()

        await self._async_command(_turn_on)
        self._async_write_state_and_notify()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the purifier."""
        await self._async_command(self.device_wrapper.async_turn_off)
        self._async_write_state_and_notify()

    # The legacy winix.plasmawave_* services keep their "skip if already in that state" guard
    # (automations call them on every run).
    async def async_plasmawave_on(self) -> None:
        """Turn on plasma wave."""
        await self._async_command(
            self.device_wrapper.async_plasmawave_on, intends=False
        )
        self.async_write_ha_state()

    async def async_plasmawave_off(self) -> None:
        """Turn off plasma wave."""
        await self._async_command(
            self.device_wrapper.async_plasmawave_off, intends=False
        )
        self.async_write_ha_state()

    async def async_plasmawave_toggle(self) -> None:
        """Toggle plasma wave."""

        async def _toggle() -> None:
            if self.device_wrapper.is_plasma_on:
                await self.device_wrapper.async_plasmawave_off()
            else:
                await self.device_wrapper.async_plasmawave_on()

        await self._async_command(_toggle, intends=False)
        self.async_write_ha_state()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        await self._async_command(
            lambda: self.device_wrapper.async_set_preset_mode(preset_mode)
        )
        self.async_write_ha_state()

    async def async_set_state(
        self, cmd: str | None = None, **fields: Any
    ) -> SetStateResult:
        """Send an absolute state (winix.set_state): forced, under the device lock, no state write.

        cmd: the service call's context id (traced as the command's id).
        """
        intends = any(fields.get(key) is not None for key in ("on", "mode", "airflow"))
        return await self._async_command(
            lambda: self.device_wrapper.async_set_state(**fields),
            cmd=cmd,
            intends=intends,
        )
