"""Config flow for Winix purifier."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from winix import auth

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import LOGGER, WINIX_AUTH_RESPONSE, WINIX_DOMAIN, WINIX_NAME
from .helpers import Helpers, WinixException

REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})

AUTH_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)


SCAN_INTERVAL_MIN = 30
SCAN_INTERVAL_MAX = 900


class WinixOptionsFlow(config_entries.OptionsFlow):
    """Options: the poll interval (2.0.3-bd.8; default 60 s, every device of the account each time)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Show and save the poll interval."""
        from . import CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL  # noqa: PLC0415 (import cycle)

        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=SCAN_INTERVAL_MIN, max=SCAN_INTERVAL_MAX)
                    )
                }
            ),
        )


class WinixFlowHandler(config_entries.ConfigFlow, domain=WINIX_DOMAIN):
    """Config flow handler."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> WinixOptionsFlow:
        """Return the options flow (the poll interval)."""
        return WinixOptionsFlow()

    def __init__(self) -> None:
        """Start a config flow."""
        self._reauth_unique_id = None

    async def _validate_input(self, username: str, password: str):
        """Validate the user input."""
        try:
            auth_response = await Helpers.async_login(self.hass, username, password)
        except WinixException as err:
            if err.result_code == "UserNotFoundException":
                return {"errors": {"base": "invalid_user"}, WINIX_AUTH_RESPONSE: None}

            LOGGER.error("Unexpected error during authentication: %s", err)

            return {
                "errors": {"base": "invalid_auth"},
                WINIX_AUTH_RESPONSE: None,
            }
        else:
            return {"errors": None, WINIX_AUTH_RESPONSE: auth_response}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle a flow initialized by the user."""

        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            # One entry per Winix account (bd.5): older entries may lack the unique id, so compare usernames too.
            # Two entries poll every purifier twice and keep signing each other out.
            if any(
                str(e.data.get(CONF_USERNAME, "")).lower() == username.lower()
                for e in self._async_current_entries(include_ignore=False)
            ):
                return self.async_abort(reason="already_configured")
            errors_and_auth = await self._validate_input(
                username, user_input[CONF_PASSWORD]
            )
            errors = errors_and_auth["errors"]
            if not errors:
                auth_response: auth.WinixAuthResponse = errors_and_auth[
                    WINIX_AUTH_RESPONSE
                ]
                await self.async_set_unique_id(username)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=WINIX_NAME,
                    data={**user_input, WINIX_AUTH_RESPONSE: auth_response},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=AUTH_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Change the Winix login of the existing entry (bd.5). Entities stay: they're keyed by each purifier's MAC.

        Use it when the purifiers Home Assistant should see are on another login: a login only sees its own
        purifiers, and adding a second entry polls shared purifiers twice.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            if any(
                e.entry_id != entry.entry_id
                and str(e.data.get(CONF_USERNAME, "")).lower() == username.lower()
                for e in self._async_current_entries(include_ignore=False)
            ):
                return self.async_abort(reason="login_in_other_entry")
            result = await self._validate_input(username, user_input[CONF_PASSWORD])
            errors = result["errors"] or {}
            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=username,
                    data={
                        **entry.data,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        WINIX_AUTH_RESPONSE: result[WINIX_AUTH_RESPONSE],
                    },
                )
        schema = self.add_suggested_values_to_schema(
            AUTH_DATA_SCHEMA, {CONF_USERNAME: entry.data.get(CONF_USERNAME, "")}
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        # pylint: disable=unused-argument
        """Handle reauthentication."""
        self._reauth_unique_id = self.context["unique_id"]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Handle reauthentication."""
        errors = {}
        existing_entry = await self.async_set_unique_id(self._reauth_unique_id)
        username = existing_entry.data[CONF_USERNAME]
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            errors_and_auth = await self._validate_input(username, password)
            errors = errors_and_auth["errors"]
            if not errors:
                auth_response = errors_and_auth[WINIX_AUTH_RESPONSE]
                self.hass.config_entries.async_update_entry(
                    existing_entry,
                    data={
                        **existing_entry.data,
                        CONF_PASSWORD: password,
                        WINIX_AUTH_RESPONSE: auth_response,
                    },
                )
                await self.hass.config_entries.async_reload(existing_entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            description_placeholders={CONF_USERNAME: username},
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
        )
