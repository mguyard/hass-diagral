"""Manage the Diagral API keys of a config entry."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from pydiagral.api import DiagralAPI
from pydiagral.exceptions import (
    APIKeyCreationError,
    APIValidationError,
    AuthenticationError,
    DiagralAPIError,
)

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .auth_failures import clock_is_off, format_clock_offset, read_clock_offset
from .const import (
    CONF_API_KEY,
    CONF_PIN_CODE,
    CONF_SECRET_KEY,
    CONF_SERIAL_ID,
    DETAIL_ACCESS_LOST,
    DETAIL_CLOCK_REFUSED,
    DIAGRAL_VENDOR,
    INTERACTIVE_REQUEST_TIMEOUT,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Characters of a key shown to the user: as many as pydiagral shows in its logs
SHOWN_KEY_CHARACTERS = 4


def mask_api_key(api_key: str) -> str:
    """Return the end of a key, enough to recognise it without revealing it."""
    if len(api_key) <= SHOWN_KEY_CHARACTERS:
        return "…"
    return f"…{api_key[-SHOWN_KEY_CHARACTERS:]}"


class ClockOffsetError(Exception):
    """Diagral refused a signed request because of the host clock."""

    def __init__(self, offset: float | None) -> None:
        """Keep the measured offset in seconds, positive when ahead, if large."""
        super().__init__(
            "Diagral refused the request time"
            if offset is None
            else f"The host clock is {offset:+.0f} s from Diagral's"
        )
        self.offset = offset


class AccessLostError(Exception):
    """The account that created the key no longer has access to the central."""


def renewal_form_errors(err: Exception) -> tuple[dict[str, str], dict[str, str]]:
    """Return the form errors and placeholders of a refused renewal, if known."""
    if isinstance(err, ClockOffsetError):
        if err.offset is None:
            return {"base": "clock_refused"}, {}
        return {"base": "clock_offset"}, {
            "clock_offset": format_clock_offset(err.offset)
        }
    if isinstance(err, AccessLostError):
        return {"base": "access_lost"}, {}
    return {}, {}


def raise_for_refusal(err: AuthenticationError, api: DiagralAPI) -> None:
    """Raise what Diagral's reason for a 401 means, when it gave one.

    Raises:
        ClockOffsetError: Diagral refused the request time.
        AccessLostError: The key's account lost access to the central.

    """
    if err.detail == DETAIL_CLOCK_REFUSED:
        offset = read_clock_offset(api)
        raise ClockOffsetError(offset if clock_is_off(offset) else None) from err
    if err.detail == DETAIL_ACCESS_LOST:
        raise AccessLostError from err


def account_client(hass: HomeAssistant, entry: ConfigEntry) -> DiagralAPI:
    """Return a client with the entry's account and PIN, without its API key."""
    return DiagralAPI(
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        serial_id=entry.data[CONF_SERIAL_ID],
        pincode=entry.data[CONF_PIN_CODE],
        request_timeout=INTERACTIVE_REQUEST_TIMEOUT,
        session=async_get_clientsession(hass),
        vendor=DIAGRAL_VENDOR,
    )


async def async_renew_api_key(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Replace the entry's API key with a new one, then delete the previous key.

    The new key is checked against the central before it is stored, and the entry
    is reloaded with it before the previous key is deleted, so the running entry
    never uses a deleted key. Deleting the previous key is best effort: it may
    already be gone, which is often why it is renewed.

    Raises:
        ClockOffsetError: Diagral refused the request time; no key was kept.
        AccessLostError: The account lost access to the central; no key was kept.
        PinCodeError: Diagral refused the stored PIN; no key was kept.
        AuthenticationError: Diagral refused the stored account.
        DiagralAPIError: Any other failure before the new key was stored.

    """
    previous_key = entry.data.get(CONF_API_KEY)
    async with account_client(hass, entry) as diagral:
        try:
            result = await diagral.try_connection(ephemeral=False)
        except AuthenticationError as err:
            raise_for_refusal(err, diagral)
            raise
        if result.keys is None:
            raise APIKeyCreationError("Diagral returned no API key")

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_API_KEY: result.keys.api_key,
                CONF_SECRET_KEY: result.keys.secret_key,
            },
        )
        _LOGGER.info("A new Diagral API key is stored for %s", entry.title)
        await hass.config_entries.async_reload(entry.entry_id)

        if previous_key and previous_key != result.keys.api_key:
            try:
                await diagral.delete_apikey(apikey=previous_key)
            except DiagralAPIError as err:
                _LOGGER.warning(
                    "The previous Diagral API key of %s could not be deleted (%s); "
                    "it may already be gone",
                    entry.title,
                    type(err).__name__,
                )


async def async_list_api_keys(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """Return the API keys Diagral lists for the entry's central.

    Raises:
        APIValidationError: The answer does not hold exactly one complete key list
            for the central, so it cannot be trusted to choose keys to delete.
        AuthenticationError: Diagral refused the stored account.
        DiagralAPIError: Any other failure.

    """
    serial_id = entry.data[CONF_SERIAL_ID].casefold()
    async with account_client(hass, entry) as diagral:
        systems = await diagral.get_systems()
    matches = [
        system
        for system in systems
        if isinstance(system.serial_id, str)
        and system.serial_id.casefold() == serial_id
    ]
    if len(matches) != 1:
        raise APIValidationError(
            f"Diagral lists the central {len(matches)} times, not once"
        )
    keys = matches[0].api_keys
    if not isinstance(keys, list) or not all(
        isinstance(key, str) and key for key in keys
    ):
        raise APIValidationError("Diagral returned no usable key list")
    return list(keys)


async def async_delete_api_keys(
    hass: HomeAssistant, entry: ConfigEntry, api_keys: list[str]
) -> int:
    """Delete the given keys of the entry's central and return how many failed.

    Every key is tried, even after a failure. The entry's own key is refused:
    deleting it would cut the entry off.
    """
    if entry.data.get(CONF_API_KEY) in api_keys:
        raise ValueError("The entry's own API key cannot be deleted here")
    failed = 0
    async with account_client(hass, entry) as diagral:
        for api_key in api_keys:
            try:
                await diagral.delete_apikey(apikey=api_key)
            except DiagralAPIError as err:
                failed += 1
                _LOGGER.warning(
                    "A Diagral API key of %s could not be deleted (%s)",
                    entry.title,
                    type(err).__name__,
                )
    _LOGGER.info(
        "Deleted %d of %d Diagral API keys for %s",
        len(api_keys) - failed,
        len(api_keys),
        entry.title,
    )
    return failed
