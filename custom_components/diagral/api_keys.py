"""Manage the Diagral API keys of a config entry."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from pydiagral.api import DiagralAPI
from pydiagral.exceptions import APIKeyCreationError, DiagralAPIError

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_API_KEY,
    CONF_PIN_CODE,
    CONF_SECRET_KEY,
    CONF_SERIAL_ID,
    DIAGRAL_VENDOR,
    INTERACTIVE_REQUEST_TIMEOUT,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)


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
        PinCodeError: Diagral refused the stored PIN; no key was kept.
        AuthenticationError: Diagral refused the stored account.
        DiagralAPIError: Any other failure before the new key was stored.

    """
    previous_key = entry.data.get(CONF_API_KEY)
    async with account_client(hass, entry) as diagral:
        result = await diagral.try_connection(ephemeral=False)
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
