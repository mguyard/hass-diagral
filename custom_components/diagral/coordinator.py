"""DataUpdateCoordinator for Diagral integration."""

import asyncio
from datetime import datetime, timedelta
from http import HTTPStatus
import logging
from typing import TYPE_CHECKING, Any

from pydiagral.api import DiagralAPI
from pydiagral.exceptions import (
    AuthenticationError,
    ClientError,
    DiagralAPIError,
    PinCodeError,
    ServerError,
)
from pydiagral.models import (
    AlarmConfiguration,
    Anomalies,
    DeviceInfos,
    SystemApiKeys,
    SystemStatus,
)

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
import homeassistant.util.dt as dt_util

from .auth_failures import clear_auth_failures, read_clock_offset, record_auth_failure
from .const import (
    ANOMALIES_READ_TIMEOUT,
    BRAND,
    CONF_API_KEY,
    CONF_SERIAL_ID,
    DEFAULT_SCAN_INTERVAL,
    DETAIL_ACCESS_LOST,
    DETAIL_CENTRAL_OFFLINE,
    DETAIL_CLOCK_REFUSED,
    DIAGRAL_VENDOR,
    DOMAIN,
    HTTP_SERVER_ERROR,
    INTERACTIVE_REQUEST_TIMEOUT,
    PING_TIMEOUT,
    READ_ATTEMPT_TIMEOUTS,
    READ_RETRY_BUDGET,
    READ_RETRY_PAUSES,
)

if TYPE_CHECKING:
    from . import DiagralConfigEntry

_LOGGER = logging.getLogger(__name__)


def is_central_offline(err: Exception) -> bool:
    """Return whether Diagral said it cannot reach the central."""
    return isinstance(err, ServerError) and err.detail == DETAIL_CENTRAL_OFFLINE


def is_transient_error(err: Exception) -> bool:
    """Return whether a failed read may succeed when retried."""
    if is_central_offline(err):
        return False
    if isinstance(err, TimeoutError | ClientError | ServerError):
        return True
    status_code = getattr(err, "status_code", None)
    return status_code is not None and status_code >= HTTP_SERVER_ERROR


def stored_key_is_listed(
    systems: list[SystemApiKeys], serial_id: str, api_key: str
) -> bool | None:
    """Return key presence only when the central's complete list is unambiguous."""
    if not isinstance(serial_id, str) or not isinstance(api_key, str) or not api_key:
        return None
    matches = [
        system
        for system in systems
        if isinstance(system.serial_id, str)
        and system.serial_id.casefold() == serial_id.casefold()
    ]
    if len(matches) != 1:
        return None
    keys = matches[0].api_keys
    if not isinstance(keys, list) or not all(
        isinstance(key, str) and key for key in keys
    ):
        return None
    return api_key in keys


class DiagralDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Diagral data."""

    config_entry: DiagralConfigEntry

    def __init__(
        self, hass: HomeAssistant, config_entry: DiagralConfigEntry, api: DiagralAPI
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.api = api
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self.webhook_status: str | None = None
        # Why Diagral refused the webhook URL, when it said so
        self.webhook_refusal: str | None = None
        self.last_webhook: datetime | None = None
        self.cloud_reachable: bool | None = None
        self.central_connected: bool | None = None
        self.anomalies_available = True

    @callback
    def async_set_webhook_status(self, status: str, refusal: str | None = None) -> None:
        """Record the state of the webhook and refresh the entities."""
        self.webhook_status = status
        self.webhook_refusal = refusal
        self.async_update_listeners()

    @callback
    def async_webhook_received(self) -> None:
        """Record that a notification arrived and refresh the entities."""
        self.last_webhook = dt_util.utcnow()
        self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Diagral API, retrying transient failures."""
        _LOGGER.debug("Updating data with API instance: %s", id(self.api))
        self.cloud_reachable, self.central_connected = await asyncio.gather(
            self._async_ping(), self._async_read_connection_state()
        )
        # A failed first refresh fails the setup, which Home Assistant retries.
        timeouts = READ_ATTEMPT_TIMEOUTS if self.data else READ_ATTEMPT_TIMEOUTS[:1]
        try:
            async with asyncio.timeout(READ_RETRY_BUDGET):
                updated_data = await self._async_read_with_retries(timeouts)
        except TimeoutError as err:
            self.last_error = type(err).__name__
            raise UpdateFailed("Timeout communicating with API") from err
        except DiagralAPIError as err:
            self.last_error = type(err).__name__
            if is_central_offline(err):
                self.central_connected = False
                raise UpdateFailed(
                    "The alarm central is not connected to the Diagral cloud"
                ) from err
            if isinstance(err, PinCodeError):
                # Only the user knows the new PIN: the reauth asks for it
                clear_auth_failures(self.hass, self.config_entry.entry_id)
                raise ConfigEntryAuthFailed(
                    "Diagral refused the stored PIN code"
                ) from err
            if (
                isinstance(err, AuthenticationError)
                and err.status_code == HTTPStatus.UNAUTHORIZED
            ):
                # A clock or a lost access is said outright: no need to ask the account
                if err.detail not in (DETAIL_CLOCK_REFUSED, DETAIL_ACCESS_LOST):
                    await self._async_check_stored_key(err)
                # The repair fits the cause; only a refused key offers a renewal
                record_auth_failure(
                    self.hass,
                    self.config_entry,
                    read_clock_offset(self.api),
                    err.detail,
                )
            raise UpdateFailed(f"Error communicating with API: {err}") from err

        clear_auth_failures(self.hass, self.config_entry.entry_id)
        self.last_error = None

        if updated_data is None:
            _LOGGER.debug("Received invalid data from API, keeping old data")
            return self.data
        self.last_success = dt_util.utcnow()
        self.data = updated_data
        await self._update_device_info()
        return updated_data

    async def _async_check_stored_key(self, err: AuthenticationError) -> None:
        """Ask the account whether the refused key still exists.

        Raises ConfigEntryAuthFailed when the account's password or the key is
        gone, as only the user can fix either; returns when the key is listed or
        the account cannot tell.
        """
        try:
            # A 401 alone can also mean a cloud error.
            # A new client avoids a cached bearer token that may have
            # expired while normal signed reads kept working.
            async with DiagralAPI(
                username=self.config_entry.data[CONF_USERNAME],
                password=self.config_entry.data[CONF_PASSWORD],
                request_timeout=INTERACTIVE_REQUEST_TIMEOUT,
                session=self.api.session,
                vendor=DIAGRAL_VENDOR,
            ) as account_api:
                systems = await account_api.get_systems()
        except AuthenticationError as account_err:
            # The password is refused too: only the user can fix it
            clear_auth_failures(self.hass, self.config_entry.entry_id)
            raise ConfigEntryAuthFailed(
                "Diagral refused the stored account"
            ) from account_err
        except DiagralAPIError:
            pass
        else:
            if (
                stored_key_is_listed(
                    systems,
                    self.config_entry.data[CONF_SERIAL_ID],
                    self.config_entry.data[CONF_API_KEY],
                )
                is False
            ):
                # Home Assistant raises its own repair for a reauth
                clear_auth_failures(self.hass, self.config_entry.entry_id)
                raise ConfigEntryAuthFailed(
                    "The stored Diagral API key is absent from the central"
                ) from err

    async def _async_ping(self) -> bool:
        """Tell whether the cloud answers at all, whatever the credentials."""
        try:
            async with asyncio.timeout(PING_TIMEOUT):
                await self.api.ping()
        except (DiagralAPIError, TimeoutError) as err:
            _LOGGER.debug(
                "Diagral cloud did not answer the ping (%s)", type(err).__name__
            )
            return False
        return True

    async def _async_read_connection_state(self) -> bool | None:
        """Ask Diagral whether the central is connected, or None if it cannot tell."""
        try:
            async with asyncio.timeout(PING_TIMEOUT):
                state = await self.api.get_connection_state()
        except (DiagralAPIError, TimeoutError) as err:
            _LOGGER.debug(
                "Diagral did not say whether the central is connected (%s)",
                type(err).__name__,
            )
            return None
        return state.connected

    async def _async_read_with_retries(
        self, timeouts: tuple[float, ...]
    ) -> dict[str, Any] | None:
        """Read the data, each retry with a longer deadline after a longer pause."""
        for attempt, timeout in enumerate(timeouts):
            try:
                async with asyncio.timeout(timeout):
                    return await self._async_read()
            except (DiagralAPIError, TimeoutError) as err:
                if attempt == len(timeouts) - 1 or not is_transient_error(err):
                    raise
                pause = READ_RETRY_PAUSES[attempt]
                # Home Assistant logs the outage once; retries stay in debug
                _LOGGER.debug(
                    "Diagral read failed (%s), retrying in %s s",
                    type(err).__name__,
                    pause,
                )
                await asyncio.sleep(pause)
        return None

    async def _async_read(self) -> dict[str, Any] | None:
        """Read everything the entities need, or None when the payload is invalid."""
        alarm_config: AlarmConfiguration = await self.api.get_configuration()
        devices_infos: DeviceInfos = await self.api.get_devices_info()
        system_status: SystemStatus = await self.api.get_system_status()
        anomalies = await self._async_read_anomalies()
        if not (alarm_config and system_status):
            return None
        return {
            "alarm_config": alarm_config,
            "devices_infos": devices_infos,
            "groups": alarm_config.groups,
            "system_status": system_status,
            "anomalies": anomalies,
        }

    async def _async_read_anomalies(self) -> Anomalies | None:
        """Read the anomalies, or None when Diagral fails to give them."""
        try:
            async with asyncio.timeout(ANOMALIES_READ_TIMEOUT):
                anomalies = await self.api.get_anomalies()
        except (DiagralAPIError, TimeoutError) as err:
            if not is_transient_error(err):
                raise
            _LOGGER.debug("Diagral anomalies unreadable (%s)", type(err).__name__)
            self.anomalies_available = False
            return None
        self.anomalies_available = True
        return anomalies

    def get_alarm_central_device(self) -> DeviceInfo:
        """Return the device info for the alarm."""
        alarm_config: AlarmConfiguration = self.data.get("alarm_config")

        return DeviceInfo(
            identifiers={(DOMAIN, alarm_config.alarm.central.serial)},
            name=alarm_config.alarm.name.title()
            if alarm_config.alarm.name
            else "Diagral Central",
            manufacturer=BRAND,
            model=f"{BRAND} Alarm",
            serial_number=alarm_config.alarm.central.serial,
            sw_version=f"{alarm_config.alarm.central.firmwares.central} / Radio:{alarm_config.alarm.central.firmwares.centralradio}",
        )

    async def _update_device_info(self) -> None:
        """Update device info."""
        alarm_config: AlarmConfiguration = self.data.get("alarm_config")
        dev_reg = dr.async_get(self.hass)
        hadevice = dev_reg.async_get_device_by_identifier(
            (DOMAIN, alarm_config.alarm.central.serial), self.config_entry.entry_id
        )
        if hadevice and hadevice.sw_version is not None:
            _LOGGER.debug("Actual sw_version: %s", hadevice.sw_version)
            new_sw_version = f"{alarm_config.alarm.central.firmwares.central} / Radio:{alarm_config.alarm.central.firmwares.centralradio}"
            if new_sw_version != hadevice.sw_version:
                _LOGGER.info("Updated sw_version to %s", new_sw_version)
                dev_reg.async_update_device(hadevice.id, sw_version=new_sw_version)
