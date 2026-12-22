"""Tests for the API key management of a config entry."""

import logging
from unittest.mock import AsyncMock, MagicMock, call, patch

from custom_components.diagral.api_keys import async_renew_api_key
from custom_components.diagral.const import (
    CONF_API_KEY,
    CONF_PIN_CODE,
    CONF_SECRET_KEY,
    CONF_SERIAL_ID,
)
from pydiagral.exceptions import APIKeyCreationError, DiagralAPIError, PinCodeError
from pydiagral.models import ApiKeyWithSecret, TryConnectResult
import pytest

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

ENTRY_DATA = {
    CONF_SERIAL_ID: "FAKECENTRAL01",
    CONF_USERNAME: "user@example.com",
    CONF_PASSWORD: "PASSWORDSECRET",
    CONF_PIN_CODE: "97531",
    CONF_API_KEY: "OLDAPIKEY",
    CONF_SECRET_KEY: "OLDSECRETKEY",
    "webhook_id": "EXISTINGWEBHOOK",
}
NEW_KEYS = ApiKeyWithSecret(api_key="NEWAPIKEY", secret_key="NEWSECRETKEY")


def make_setup() -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
    """Return a mocked hass, entry, DiagralAPI class and client.

    Every call that matters is recorded on one manager, to check their order.
    """
    manager = MagicMock()
    hass = MagicMock()
    hass.config_entries.async_update_entry = manager.update_entry
    hass.config_entries.async_reload = manager.reload
    manager.reload.side_effect = AsyncMock(return_value=True)

    entry = MagicMock()
    entry.entry_id = "entry"
    entry.title = "fake home (FAKECENTRAL01)"
    entry.data = dict(ENTRY_DATA)

    api = MagicMock()
    api.try_connection = manager.try_connection
    manager.try_connection.side_effect = AsyncMock(
        return_value=TryConnectResult(result=True, keys=NEW_KEYS)
    )
    api.delete_apikey = manager.delete_apikey
    manager.delete_apikey.side_effect = AsyncMock(return_value=None)

    api_cls = MagicMock()
    api_cls.return_value.__aenter__ = AsyncMock(return_value=api)
    api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
    hass.manager = manager
    return hass, entry, api_cls, api


async def renew(hass: MagicMock, entry: MagicMock, api_cls: MagicMock) -> None:
    """Run the renewal against the mocked client."""
    with (
        patch("custom_components.diagral.api_keys.DiagralAPI", api_cls),
        patch("custom_components.diagral.api_keys.async_get_clientsession"),
    ):
        await async_renew_api_key(hass, entry)


class TestRenewApiKey:
    """A new key replaces the entry's key before the previous one is deleted."""

    async def test_new_key_is_stored_and_used_before_the_old_is_deleted(self):
        """Create, store, reload, then delete: the entry never runs a deleted key."""
        hass, entry, api_cls, _ = make_setup()

        await renew(hass, entry, api_cls)

        new_data = {
            **ENTRY_DATA,
            CONF_API_KEY: "NEWAPIKEY",
            CONF_SECRET_KEY: "NEWSECRETKEY",
        }
        assert hass.manager.mock_calls == [
            call.try_connection(ephemeral=False),
            call.update_entry(entry, data=new_data),
            call.reload("entry"),
            call.delete_apikey(apikey="OLDAPIKEY"),
        ]

    async def test_client_has_the_account_but_no_stored_key(self):
        """The client must create a key: given the stored one, it would reuse it."""
        hass, entry, api_cls, _ = make_setup()

        await renew(hass, entry, api_cls)

        kwargs = api_cls.call_args.kwargs
        assert kwargs["username"] == "user@example.com"
        assert kwargs["password"] == "PASSWORDSECRET"
        assert kwargs["serial_id"] == "FAKECENTRAL01"
        assert kwargs["pincode"] == "97531"
        assert "apikey" not in kwargs
        assert "secret_key" not in kwargs

    @pytest.mark.parametrize(
        "error",
        [PinCodeError("refused", status_code=401), DiagralAPIError("down")],
        ids=["pin-refused", "cloud-error"],
    )
    async def test_failed_creation_changes_nothing(self, error):
        """No key was created: the entry, its reload and the old key are untouched."""
        hass, entry, api_cls, _ = make_setup()
        hass.manager.try_connection.side_effect = error

        with pytest.raises(type(error)):
            await renew(hass, entry, api_cls)

        hass.manager.update_entry.assert_not_called()
        hass.manager.reload.assert_not_called()
        hass.manager.delete_apikey.assert_not_called()

    async def test_answer_without_keys_changes_nothing(self):
        """A connection that returns no key is a failed creation."""
        hass, entry, api_cls, _ = make_setup()
        hass.manager.try_connection.side_effect = AsyncMock(
            return_value=TryConnectResult(result=True, keys=None)
        )

        with pytest.raises(APIKeyCreationError):
            await renew(hass, entry, api_cls)

        hass.manager.update_entry.assert_not_called()
        hass.manager.delete_apikey.assert_not_called()

    async def test_old_key_that_cannot_be_deleted_is_only_reported(self, caplog):
        """The new key is in place; a leftover old key is not a failure."""
        hass, entry, api_cls, _ = make_setup()
        hass.manager.delete_apikey.side_effect = DiagralAPIError("gone")

        await renew(hass, entry, api_cls)

        hass.manager.update_entry.assert_called_once()
        assert "could not be deleted" in caplog.text

    async def test_no_secret_is_logged(self, caplog):
        """Neither key, secret, password nor PIN reaches the log."""
        caplog.set_level(logging.DEBUG, logger="custom_components.diagral")
        hass, entry, api_cls, _ = make_setup()
        hass.manager.delete_apikey.side_effect = DiagralAPIError("gone")

        await renew(hass, entry, api_cls)

        for secret in (
            "OLDAPIKEY",
            "OLDSECRETKEY",
            "NEWAPIKEY",
            "NEWSECRETKEY",
            "PASSWORDSECRET",
            "97531",
        ):
            assert secret not in caplog.text
