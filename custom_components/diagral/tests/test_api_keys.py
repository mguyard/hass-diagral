"""Tests for the API key management of a config entry."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from custom_components.diagral.api_keys import (
    AccessLostError,
    ClockOffsetError,
    async_delete_api_keys,
    async_list_api_keys,
    async_renew_api_key,
    mask_api_key,
    renewal_form_errors,
)
from custom_components.diagral.const import (
    CONF_API_KEY,
    CONF_PIN_CODE,
    CONF_SECRET_KEY,
    CONF_SERIAL_ID,
)
from pydiagral.exceptions import (
    APIKeyCreationError,
    APIValidationError,
    AuthenticationError,
    DiagralAPIError,
    PinCodeError,
)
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


def systems(*entries: tuple[str, list[str]]) -> list[SimpleNamespace]:
    """Return what get_systems() answers for the given centrals."""
    return [
        SimpleNamespace(serial_id=serial, api_keys=keys) for serial, keys in entries
    ]


async def list_keys(hass, entry, api_cls):
    """Run the listing against the mocked client."""
    with (
        patch("custom_components.diagral.api_keys.DiagralAPI", api_cls),
        patch("custom_components.diagral.api_keys.async_get_clientsession"),
    ):
        return await async_list_api_keys(hass, entry)


async def delete_keys(hass, entry, api_cls, keys):
    """Run the deletion against the mocked client."""
    with (
        patch("custom_components.diagral.api_keys.DiagralAPI", api_cls),
        patch("custom_components.diagral.api_keys.async_get_clientsession"),
    ):
        return await async_delete_api_keys(hass, entry, keys)


class TestMaskApiKey:
    """Only the last characters of a key are ever shown."""

    def test_shows_the_last_four_characters(self):
        """A key is recognisable by its end, as in pydiagral's logs."""
        assert mask_api_key("ABCDEFGH1234") == "…1234"

    def test_short_key_is_fully_hidden(self):
        """A key too short to hide most of it shows nothing."""
        assert mask_api_key("1234") == "…"


class TestListApiKeys:
    """The keys of the entry's central, from the account's list."""

    async def test_returns_the_keys_of_this_central_only(self):
        """Keys of the account's other centrals are left out."""
        hass, entry, api_cls, api = make_setup()
        api.get_systems = AsyncMock(
            return_value=systems(
                ("OTHERCENTRAL", ["OTHERKEY"]),
                ("fakecentral01", ["OLDAPIKEY", "KEY2"]),
            )
        )

        assert await list_keys(hass, entry, api_cls) == ["OLDAPIKEY", "KEY2"]

    @pytest.mark.parametrize(
        "answer",
        [
            systems(("OTHERCENTRAL", ["OTHERKEY"])),
            systems(("FAKECENTRAL01", ["A"]), ("FAKECENTRAL01", ["B"])),
            systems(("FAKECENTRAL01", None)),
        ],
        ids=["central-missing", "central-twice", "no-key-list"],
    )
    async def test_doubtful_answer_is_an_error(self, answer):
        """Nothing is offered for deletion from a list that cannot be trusted."""
        hass, entry, api_cls, api = make_setup()
        api.get_systems = AsyncMock(return_value=answer)

        with pytest.raises(APIValidationError):
            await list_keys(hass, entry, api_cls)


class TestDeleteApiKeys:
    """Selected keys are deleted one by one; the entry's own key never is."""

    async def test_deletes_each_selected_key(self):
        """One DELETE per key, and no failure to report."""
        hass, entry, api_cls, api = make_setup()
        api.delete_apikey = AsyncMock()

        failed = await delete_keys(hass, entry, api_cls, ["KEY2", "KEY3"])

        assert failed == 0
        assert api.delete_apikey.await_args_list == [
            call(apikey="KEY2"),
            call(apikey="KEY3"),
        ]

    async def test_a_failure_does_not_stop_the_others(self, caplog):
        """Every key is tried; the failures are counted, without the key."""
        hass, entry, api_cls, api = make_setup()
        api.delete_apikey = AsyncMock(side_effect=[DiagralAPIError("boom"), None])

        failed = await delete_keys(hass, entry, api_cls, ["KEY2", "KEY3"])

        assert failed == 1
        assert api.delete_apikey.await_count == 2
        assert "KEY2" not in caplog.text

    async def test_refuses_the_entry_s_own_key(self):
        """Deleting the key the entry runs with would cut it off."""
        hass, entry, api_cls, api = make_setup()
        api.delete_apikey = AsyncMock()

        with pytest.raises(ValueError):
            await delete_keys(hass, entry, api_cls, ["KEY2", "OLDAPIKEY"])

        api.delete_apikey.assert_not_called()


CLOCK_REFUSED = AuthenticationError(
    "Diagral authentication error (HTTP 401): Timestamp is too old or invalid",
    status_code=401,
    detail="Timestamp is too old or invalid",
)
ACCESS_LOST = AuthenticationError(
    "Diagral authentication error (HTTP 401): Invalid API key for this system",
    status_code=401,
    detail="Invalid API key for this system",
)


class TestRenewRefusedWithAReason:
    """Diagral's reason for refusing the new key says what to fix."""

    @pytest.mark.parametrize(
        ("offset", "shown"),
        [(-42.0, -42.0), (1.0, None), (None, None)],
        ids=["far-clock", "close-clock", "unmeasured"],
    )
    async def test_refused_time_names_the_clock(self, offset, shown):
        """The offset is shown only when it is large enough to explain it."""
        hass, entry, api_cls, api = make_setup()
        hass.manager.try_connection.side_effect = CLOCK_REFUSED
        api.clock_offset = offset

        with pytest.raises(ClockOffsetError) as raised:
            await renew(hass, entry, api_cls)

        assert raised.value.offset == shown
        hass.manager.update_entry.assert_not_called()

    async def test_lost_access_is_named(self):
        """A renewal cannot restore the account's access to the central."""
        hass, entry, api_cls, _ = make_setup()
        hass.manager.try_connection.side_effect = ACCESS_LOST

        with pytest.raises(AccessLostError):
            await renew(hass, entry, api_cls)

        hass.manager.update_entry.assert_not_called()

    async def test_refused_pin_stays_the_pin_whatever_the_clock(self):
        """Diagral names the PIN itself: the clock is not guessed any more."""
        hass, entry, api_cls, api = make_setup()
        hass.manager.try_connection.side_effect = PinCodeError(
            "x", status_code=401, detail="Invalid PIN code"
        )
        api.clock_offset = -42.0

        with pytest.raises(PinCodeError):
            await renew(hass, entry, api_cls)


class TestRenewalFormErrors:
    """The error and placeholder a form shows for a refused renewal."""

    @pytest.mark.parametrize(
        ("err", "errors", "placeholders"),
        [
            (
                ClockOffsetError(-42.0),
                {"base": "clock_offset"},
                {"clock_offset": "-42 s"},
            ),
            (ClockOffsetError(None), {"base": "clock_refused"}, {}),
            (AccessLostError(), {"base": "access_lost"}, {}),
            (ValueError(), {}, {}),
        ],
        ids=["measured-clock", "refused-clock", "access-lost", "other"],
    )
    def test_errors(self, err, errors, placeholders):
        """Each known refusal has its own message."""
        assert renewal_form_errors(err) == (errors, placeholders)
