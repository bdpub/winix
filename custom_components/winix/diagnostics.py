"""Diagnostics for Winix: the command trace and poll counters of each device.

Nothing secret: no login, tokens, account or device ids (the config entry's data is left out).
"""

from typing import Any

from homeassistant.core import HomeAssistant

from . import WinixConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: WinixConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    manager = entry.runtime_data
    devices = []
    for wrapper in manager.get_device_wrappers():
        stub = wrapper.device_stub
        devices.append(
            {
                "device": stub.alias,
                "model": stub.model,
                "model_id": stub.model_id,
                "sw_version": stub.sw_version,
                "available": wrapper.is_available,
                "polled": manager.device_enabled(wrapper),  # False: disabled in Home Assistant
                "failed_polls_in_a_row": wrapper.failed_polls,
                "state_source": wrapper.state_source,
                "command_state": wrapper.command_state,
                "command_outcome": wrapper.command_outcome,
                "command_id": wrapper.command_id,
                **wrapper.trace.as_diagnostics(),
            }
        )
    return {
        "v": manager.integration_version,
        "scan_interval": manager.scan_interval,
        "poll_interval_now": manager.current_interval,
        **manager.gate.as_diagnostics(),
        "devices": devices,
    }
