"""bd.5: setup signs in fresh (so purifiers added to the account later appear); one entry per Winix account."""

from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.winix.const import WINIX_AUTH_RESPONSE, WINIX_DOMAIN
from custom_components.winix.helpers import WinixException
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .common import TEST_DEVICE_ID, config_entry  # noqa: TID251


def _token(entry: MockConfigEntry) -> str:
    a = entry.data[WINIX_AUTH_RESPONSE]
    return a["access_token"] if isinstance(a, dict) else a.access_token


async def _setup(hass, entry, aioclient_mock, device_stub, device_data, login):
    aioclient_mock.get(
        f"https://us.api.winix-iot.com/common/event/connsttus/devices/{TEST_DEVICE_ID}",
        json={"statusCode": 200, "headers": {"resultCode": "S100"}, "body": {"deviceId": TEST_DEVICE_ID, "connYn": "Y"}},
    )
    aioclient_mock.get(f"https://us.api.winix-iot.com/common/event/sttus/devices/{TEST_DEVICE_ID}", json=device_data)
    with (
        patch("custom_components.winix.Helpers.get_device_stubs", return_value=[device_stub]) as stubs,
        patch("winix.WinixAccount.get_uuid"),
        patch("custom_components.winix.manager.Helpers.get_identity_id_sync", return_value="test_identity_id"),
        patch("custom_components.winix.Helpers.login", **login) as login_mock,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return login_mock, stubs


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_signs_in_fresh_and_uses_the_new_session(hass: HomeAssistant, device_stub, device_data, aioclient_mock: AiohttpClientMocker) -> None:
    from .common import FRESH_AUTH  # noqa: TID251, PLC0415

    entry = config_entry(hass)
    login, stubs = await _setup(hass, entry, aioclient_mock, device_stub, device_data, {"return_value": FRESH_AUTH})
    assert entry.state is ConfigEntryState.LOADED
    login.assert_called_once_with("username", "password")
    assert _token(entry) == "fresh_access_token"  # stored for later polls
    assert stubs.call_args.args[1] == "fresh_access_token"  # the device list is asked with the fresh session


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_falls_back_to_the_stored_session_when_sign_in_fails(hass: HomeAssistant, device_stub, device_data, aioclient_mock: AiohttpClientMocker) -> None:
    entry = config_entry(hass)
    login, stubs = await _setup(hass, entry, aioclient_mock, device_stub, device_data, {"side_effect": WinixException({"message": "down"})})
    assert entry.state is ConfigEntryState.LOADED
    assert _token(entry) == "access_token"
    assert stubs.call_args.args[1] == "access_token"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_second_entry_for_the_same_account_is_refused(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=WINIX_DOMAIN, data={CONF_USERNAME: "Owner@Example.com", CONF_PASSWORD: "x"}).add_to_hass(hass)  # no unique id, like old entries
    r = await hass.config_entries.flow.async_init(WINIX_DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.winix.config_flow.Helpers.async_login") as login:
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_USERNAME: "owner@example.com", CONF_PASSWORD: "y"})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "already_configured"
    login.assert_not_called()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_changes_the_login_and_keeps_the_entry(hass: HomeAssistant) -> None:
    from .common import FRESH_AUTH  # noqa: TID251, PLC0415

    entry = MockConfigEntry(domain=WINIX_DOMAIN, unique_id="old@example.com", data={CONF_USERNAME: "old@example.com", CONF_PASSWORD: "a", WINIX_AUTH_RESPONSE: {}})
    entry.add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reconfigure"
    with (
        patch("custom_components.winix.config_flow.Helpers.async_login", return_value=FRESH_AUTH),
        patch("homeassistant.config_entries.ConfigEntries.async_reload", return_value=True) as reload,
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_USERNAME: "new@example.com", CONF_PASSWORD: "b"})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "new@example.com" and entry.data[CONF_PASSWORD] == "b"
    assert entry.unique_id == "new@example.com"
    assert len(hass.config_entries.async_entries(WINIX_DOMAIN)) == 1
    reload.assert_called_once()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_refuses_a_login_another_entry_uses(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=WINIX_DOMAIN, data={CONF_USERNAME: "old@example.com", CONF_PASSWORD: "a"})
    entry.add_to_hass(hass)
    MockConfigEntry(domain=WINIX_DOMAIN, data={CONF_USERNAME: "new@example.com", CONF_PASSWORD: "b"}).add_to_hass(hass)
    r = await entry.start_reconfigure_flow(hass)
    with patch("custom_components.winix.config_flow.Helpers.async_login") as login:
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_USERNAME: "New@Example.com", CONF_PASSWORD: "b"})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "login_in_other_entry"
    assert entry.data[CONF_USERNAME] == "old@example.com"
    login.assert_not_called()
