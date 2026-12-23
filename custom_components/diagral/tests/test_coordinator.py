"""Tests for coordinator.py — progressive retries of Diagral reads."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from custom_components.diagral import coordinator as coordinator_module
from custom_components.diagral.const import (
    ANOMALIES_READ_TIMEOUT,
    CONF_API_KEY,
    CONF_SERIAL_ID,
    DIAGRAL_VENDOR,
    INTERACTIVE_REQUEST_TIMEOUT,
    PING_TIMEOUT,
    READ_ATTEMPT_TIMEOUTS,
    READ_RETRY_BUDGET,
    READ_RETRY_PAUSES,
)
from custom_components.diagral.coordinator import (
    DiagralDataUpdateCoordinator,
    is_transient_error,
)
from pydiagral.exceptions import (
    AuthenticationError,
    ClientError,
    DiagralAPIError,
    PinCodeError,
    ServerError,
    ValidationError,
)
import pytest

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

OLD_DATA = {"system_status": "old"}

TRANSIENT_ERRORS = [
    ServerError("HTTP 500"),
    DiagralAPIError("HTTP 502", status_code=502),
    ClientError("Network error"),
    TimeoutError(),
]
TRANSIENT_IDS = ["server-error", "bad-gateway", "network", "timeout"]


def make_coordinator(data=OLD_DATA):
    """Return a coordinator whose API answers with valid data."""
    coordinator = object.__new__(DiagralDataUpdateCoordinator)
    coordinator.data = data
    coordinator.api = MagicMock()
    coordinator.api.ping = AsyncMock(return_value=SimpleNamespace(status="we're alive"))
    coordinator.api.get_connection_state = AsyncMock(
        return_value=SimpleNamespace(connected=True)
    )
    coordinator.api.get_configuration = AsyncMock(return_value=MagicMock(groups=[]))
    coordinator.api.get_devices_info = AsyncMock(return_value=MagicMock())
    coordinator.api.get_system_status = AsyncMock(return_value=MagicMock())
    coordinator.api.get_anomalies = AsyncMock(return_value={})
    coordinator._update_device_info = AsyncMock()
    coordinator.hass = MagicMock()
    coordinator.hass.data = {}
    coordinator.config_entry = SimpleNamespace(
        entry_id="entry1", title="fake home (FAKECENTRAL01)", data={}
    )
    return coordinator


@pytest.fixture
def sleep():
    """Skip the pauses between attempts and record them."""
    with patch.object(coordinator_module.asyncio, "sleep", AsyncMock()) as mock:
        yield mock


class TestRetries:
    """Tests for the retry policy of _async_update_data()."""

    async def test_success_needs_no_retry(self, sleep):
        """A successful read returns fresh data at the first attempt."""
        coordinator = make_coordinator()
        data = await coordinator._async_update_data()
        assert data["system_status"] is not OLD_DATA["system_status"]
        assert coordinator.api.get_system_status.await_count == 1
        sleep.assert_not_awaited()

    @pytest.mark.parametrize("error", TRANSIENT_ERRORS, ids=TRANSIENT_IDS)
    async def test_transient_error_is_retried(self, sleep, error):
        """A transient failure is retried after the first pause."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = [error, MagicMock()]
        await coordinator._async_update_data()
        assert coordinator.api.get_system_status.await_count == 2
        sleep.assert_awaited_once_with(READ_RETRY_PAUSES[0])

    async def test_persistent_failure_uses_every_attempt(self, sleep):
        """Each attempt is used, with growing pauses, before giving up."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = ServerError("HTTP 503")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert coordinator.api.get_system_status.await_count == len(
            READ_ATTEMPT_TIMEOUTS
        )
        assert sleep.await_args_list == [call(pause) for pause in READ_RETRY_PAUSES]

    @pytest.mark.parametrize(
        "error",
        [
            AuthenticationError("Unauthorized"),
            ValidationError("Invalid JSON response"),
            DiagralAPIError("HTTP 404", status_code=404),
        ],
        ids=["auth", "validation", "not-found"],
    )
    async def test_permanent_error_is_not_retried(self, sleep, error):
        """An error that a retry cannot fix fails at once."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = error
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert coordinator.api.get_system_status.await_count == 1
        sleep.assert_not_awaited()

    async def test_first_refresh_is_not_retried(self, sleep):
        """Setup fails fast: Home Assistant retries a failed setup itself."""
        coordinator = make_coordinator(data=None)
        coordinator.api.get_system_status.side_effect = ServerError("HTTP 500")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert coordinator.api.get_system_status.await_count == 1
        sleep.assert_not_awaited()

    async def test_invalid_payload_keeps_old_data(self, sleep):
        """A payload without a status keeps the previous data, without retry."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.return_value = None
        assert await coordinator._async_update_data() is OLD_DATA
        sleep.assert_not_awaited()


class TestMissingApiKey:
    """Only a confirmed missing key should start Home Assistant reauthentication."""

    @staticmethod
    def make_refused_coordinator() -> DiagralDataUpdateCoordinator:
        """Return a refused read for an entry with a stored key."""
        coordinator = make_coordinator()
        coordinator.config_entry = SimpleNamespace(
            entry_id="entry1",
            title="fake home (FAKECENTRAL01)",
            data={
                CONF_SERIAL_ID: "FAKECENTRAL01",
                CONF_USERNAME: "user@example.com",
                CONF_PASSWORD: "PASSWORD",
                CONF_API_KEY: "STOREDAPIKEY",
            },
        )
        coordinator.api.session = object()
        coordinator.api.get_system_status.side_effect = AuthenticationError(
            "HTTP 401", status_code=401
        )
        return coordinator

    @staticmethod
    def account_client(systems: list) -> tuple[MagicMock, MagicMock]:
        """Return an offline fresh account client and its class."""
        account_api = MagicMock()
        account_api.get_systems = AsyncMock(return_value=systems)
        api_cls = MagicMock()
        api_cls.return_value.__aenter__ = AsyncMock(return_value=account_api)
        api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
        return api_cls, account_api

    async def test_http_401_with_absent_key_requests_reauthentication(self, sleep):
        """A refused read and absent key identify a credential the user can renew."""
        coordinator = self.make_refused_coordinator()
        api_cls, account_api = self.account_client(
            [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=["OTHERKEY"])]
        )

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(ConfigEntryAuthFailed),
        ):
            await coordinator._async_update_data()

        account_api.get_systems.assert_awaited_once_with()
        assert coordinator.api.get_system_status.await_count == 1
        assert api_cls.call_args.kwargs == {
            "username": "user@example.com",
            "password": "PASSWORD",
            "session": coordinator.api.session,
            "vendor": DIAGRAL_VENDOR,
            "request_timeout": INTERACTIVE_REQUEST_TIMEOUT,
        }
        sleep.assert_not_awaited()

    async def test_http_401_with_still_valid_key_remains_update_failure(self, sleep):
        """A 401 alone cannot prove that the stored API key needs replacing."""
        coordinator = self.make_refused_coordinator()
        api_cls, account_api = self.account_client(
            [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=["STOREDAPIKEY"])]
        )

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        account_api.get_systems.assert_awaited_once_with()
        sleep.assert_not_awaited()

    @pytest.mark.parametrize(
        "systems",
        [
            [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=None)],
            [
                SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=[]),
                SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=[]),
            ],
        ],
        ids=["missing-key-list", "ambiguous-central"],
    )
    async def test_inconclusive_key_list_does_not_request_reauth(self, sleep, systems):
        """Malformed or ambiguous account data cannot prove key absence."""
        coordinator = self.make_refused_coordinator()
        api_cls, account_api = self.account_client(systems)

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        account_api.get_systems.assert_awaited_once_with()
        sleep.assert_not_awaited()

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            (CONF_SERIAL_ID, None),
            (CONF_API_KEY, ""),
            (CONF_API_KEY, None),
        ],
        ids=["missing-serial", "empty-key", "missing-key"],
    )
    async def test_malformed_stored_key_cannot_trigger_reauth(
        self, sleep, field, value
    ):
        """An incomplete entry cannot prove that the cloud removed its key."""
        coordinator = self.make_refused_coordinator()
        coordinator.config_entry.data[field] = value
        api_cls, account_api = self.account_client(
            [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=["OTHERKEY"])]
        )

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        account_api.get_systems.assert_awaited_once_with()
        sleep.assert_not_awaited()

    async def test_failed_account_lookup_cannot_trigger_reauth(self, sleep):
        """A 401 followed by an account outage does not prove a missing key."""
        coordinator = self.make_refused_coordinator()
        api_cls, account_api = self.account_client([])
        account_api.get_systems.side_effect = ClientError("Account lookup failed")

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        account_api.get_systems.assert_awaited_once_with()
        assert coordinator.last_error == "AuthenticationError"
        sleep.assert_not_awaited()

    @pytest.mark.parametrize(
        "error",
        [
            AuthenticationError("HTTP 403", status_code=403),
            AuthenticationError(
                "HTTP 401", status_code=401, detail="Timestamp is too old or invalid"
            ),
            AuthenticationError(
                "HTTP 401", status_code=401, detail="Invalid API key for this system"
            ),
        ],
        ids=["not-401", "clock-refused", "access-lost"],
    )
    async def test_other_auth_failures_do_not_check_api_key(self, sleep, error):
        """Only an account 401 calls the independent key check."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = error
        api_cls = MagicMock()

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        api_cls.assert_not_called()
        sleep.assert_not_awaited()


@pytest.fixture
def streak():
    """Record the calls that count refusals or end their streak."""
    with (
        patch("custom_components.diagral.coordinator.record_auth_failure") as record,
        patch("custom_components.diagral.coordinator.clear_auth_failures") as clear,
    ):
        yield SimpleNamespace(record=record, clear=clear)


class TestAuthFailureStreak:
    """Refusals that a renewal may fix are counted; a success ends them."""

    @staticmethod
    async def refresh(coordinator, systems=None, lookup_error=None):
        """Run one refresh whose account lookup answers systems or fails."""
        api_cls, account_api = TestMissingApiKey.account_client(systems or [])
        if lookup_error is not None:
            account_api.get_systems.side_effect = lookup_error
        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises((UpdateFailed, ConfigEntryAuthFailed)) as raised,
        ):
            await coordinator._async_update_data()
        return raised.value

    @pytest.mark.parametrize(
        ("systems", "lookup_error"),
        [
            (
                [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=["STOREDAPIKEY"])],
                None,
            ),
            (None, ClientError("Account lookup failed")),
        ],
        ids=["key-still-listed", "list-unreadable"],
    )
    async def test_refusal_with_a_doubtful_key_is_counted(
        self, sleep, streak, systems, lookup_error
    ):
        """The key may be fine or not: count the refusal toward the repair."""
        coordinator = TestMissingApiKey.make_refused_coordinator()

        error = await self.refresh(coordinator, systems, lookup_error)

        assert isinstance(error, UpdateFailed)
        streak.record.assert_called_once_with(
            coordinator.hass, coordinator.config_entry, None, None
        )
        streak.clear.assert_not_called()

    async def test_refusal_passes_the_measured_clock_offset(self, sleep, streak):
        """The offset pydiagral measured on the refused answer goes along."""
        coordinator = TestMissingApiKey.make_refused_coordinator()
        coordinator.api.clock_offset = 42.0

        await self.refresh(
            coordinator,
            [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=["STOREDAPIKEY"])],
        )

        streak.record.assert_called_once_with(
            coordinator.hass, coordinator.config_entry, 42.0, None
        )

    @pytest.mark.parametrize(
        "detail",
        ["Timestamp is too old or invalid", "Invalid API key for this system"],
        ids=["clock-refused", "access-lost"],
    )
    async def test_refusal_reason_is_counted_without_asking_the_account(
        self, sleep, streak, detail
    ):
        """Diagral said why: the account is not asked, the reason goes along."""
        coordinator = make_coordinator()
        coordinator.api.clock_offset = 3.0
        coordinator.api.get_system_status.side_effect = AuthenticationError(
            "HTTP 401", status_code=401, detail=detail
        )
        api_cls = MagicMock()

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()

        api_cls.assert_not_called()
        streak.record.assert_called_once_with(
            coordinator.hass, coordinator.config_entry, 3.0, detail
        )

    async def test_refused_pin_hands_over_to_reauthentication(self, sleep, streak):
        """Only the user knows the new PIN: the reauth asks for it, at once."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = PinCodeError(
            "PIN refused", status_code=401, detail="Invalid PIN code"
        )
        api_cls = MagicMock()

        with (
            patch("custom_components.diagral.coordinator.DiagralAPI", api_cls),
            pytest.raises(ConfigEntryAuthFailed),
        ):
            await coordinator._async_update_data()

        api_cls.assert_not_called()
        streak.clear.assert_called_once_with(coordinator.hass, "entry1")
        streak.record.assert_not_called()
        sleep.assert_not_awaited()

    async def test_refused_account_hands_over_to_reauthentication(self, sleep, streak):
        """Key and password both refused: only a new password can fix it."""
        coordinator = TestMissingApiKey.make_refused_coordinator()

        error = await self.refresh(
            coordinator, lookup_error=AuthenticationError("Login", status_code=401)
        )

        assert isinstance(error, ConfigEntryAuthFailed)
        streak.clear.assert_called_once_with(coordinator.hass, "entry1")
        streak.record.assert_not_called()

    async def test_absent_key_hands_over_to_reauthentication(self, sleep, streak):
        """Home Assistant raises its own repair: ours is withdrawn."""
        coordinator = TestMissingApiKey.make_refused_coordinator()

        error = await self.refresh(
            coordinator,
            [SimpleNamespace(serial_id="FAKECENTRAL01", api_keys=["OTHERKEY"])],
        )

        assert isinstance(error, ConfigEntryAuthFailed)
        streak.clear.assert_called_once_with(coordinator.hass, "entry1")
        streak.record.assert_not_called()

    async def test_success_ends_the_streak(self, sleep, streak):
        """A successful read withdraws the repair."""
        coordinator = make_coordinator()

        await coordinator._async_update_data()

        streak.clear.assert_called_once_with(coordinator.hass, "entry1")

    @pytest.mark.parametrize(
        "error",
        [
            TimeoutError(),
            ServerError("HTTP 500"),
            AuthenticationError("HTTP 403", status_code=403),
        ],
        ids=["timeout", "server-error", "forbidden"],
    )
    async def test_other_failures_leave_the_streak(self, sleep, streak, error):
        """Neither counted nor ended: they say nothing about the credentials."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = error

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        streak.record.assert_not_called()
        streak.clear.assert_not_called()


class TestDeadlines:
    """Tests for the per-attempt deadlines and the overall budget."""

    async def test_each_attempt_gets_a_longer_deadline(self, sleep):
        """After the ping and connection check, attempts run under 30, 45, 60 s."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = ServerError("HTTP 500")
        real_timeout = asyncio.timeout
        with (
            patch.object(
                coordinator_module.asyncio, "timeout", side_effect=real_timeout
            ) as timeout,
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()
        assert [args.args[0] for args in timeout.call_args_list] == [
            PING_TIMEOUT,
            PING_TIMEOUT,
            READ_RETRY_BUDGET,
            *READ_ATTEMPT_TIMEOUTS,
        ]

    async def test_slow_attempt_is_cut_and_retried(self, sleep):
        """An attempt that outlives its deadline is abandoned and retried."""
        coordinator = make_coordinator()
        attempts = []

        async def hang_first_attempt():
            attempts.append(None)
            if len(attempts) == 1:
                await asyncio.Event().wait()
            return MagicMock()

        coordinator.api.get_system_status.side_effect = hang_first_attempt
        with patch.object(coordinator_module, "READ_ATTEMPT_TIMEOUTS", (0.01, 0.01)):
            await coordinator._async_update_data()
        assert coordinator.api.get_system_status.await_count == 2

    async def test_budget_bounds_the_whole_refresh(self, sleep):
        """Retries never outlast the overall budget."""
        coordinator = make_coordinator()

        async def hang():
            await asyncio.Event().wait()

        coordinator.api.get_system_status.side_effect = hang
        with (
            patch.object(coordinator_module, "READ_ATTEMPT_TIMEOUTS", (10, 10)),
            patch.object(coordinator_module, "READ_RETRY_BUDGET", 0.01),
            pytest.raises(UpdateFailed),
        ):
            await coordinator._async_update_data()
        assert coordinator.api.get_system_status.await_count == 1


class TestOutageLogging:
    """An outage is logged once by Home Assistant, not on every poll."""

    async def test_retries_stay_out_of_the_log(self, sleep, caplog):
        """Retrying a failed read writes nothing at INFO or above."""
        caplog.set_level(logging.INFO, logger="custom_components.diagral")
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = ServerError("HTTP 503")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert not caplog.records

    async def test_invalid_payload_stays_out_of_the_log(self, sleep, caplog):
        """Keeping the old data on an invalid payload writes nothing either."""
        caplog.set_level(logging.INFO, logger="custom_components.diagral")
        coordinator = make_coordinator()
        coordinator.api.get_system_status.return_value = None
        await coordinator._async_update_data()

        assert not caplog.records


class TestHealth:
    """The coordinator keeps what the diagnostic entities report."""

    async def test_success_and_failure_are_recorded(self, sleep):
        """A read records its time on success, the error kind on failure."""
        coordinator = make_coordinator()
        await coordinator._async_update_data()
        assert coordinator.last_success is not None
        assert coordinator.last_error is None

        coordinator.api.get_system_status.side_effect = ServerError("HTTP 503")
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert coordinator.last_error == "ServerError"

    async def test_unusable_answer_keeps_the_last_valid_read_time(self, sleep):
        """Old data kept after an unusable answer is not a new reading."""
        coordinator = make_coordinator()
        await coordinator._async_update_data()
        valid_read, valid_data = coordinator.last_success, coordinator.data

        coordinator.api.get_system_status.return_value = None
        assert await coordinator._async_update_data() is valid_data

        assert coordinator.last_success == valid_read

    async def test_answered_ping_marks_the_cloud_reachable(self, sleep):
        """Each refresh pings the cloud, whatever the credentials."""
        coordinator = make_coordinator()

        await coordinator._async_update_data()

        coordinator.api.ping.assert_awaited_once()
        assert coordinator.cloud_reachable is True

    @pytest.mark.parametrize(
        "error",
        [ServerError("HTTP 503"), ClientError("Network error")],
        ids=["server-error", "network"],
    )
    async def test_failed_ping_does_not_stop_the_reads(self, sleep, error):
        """An unanswered ping is recorded, and the data is still read."""
        coordinator = make_coordinator()
        coordinator.api.ping.side_effect = error

        await coordinator._async_update_data()

        assert coordinator.cloud_reachable is False
        coordinator.api.get_system_status.assert_awaited()

    async def test_hung_ping_is_cut_short(self, sleep):
        """A ping that never answers gives up instead of holding the refresh."""
        coordinator = make_coordinator()

        async def hang() -> None:
            await asyncio.Event().wait()

        coordinator.api.ping.side_effect = hang
        with patch.object(coordinator_module, "PING_TIMEOUT", 0.01):
            await coordinator._async_update_data()

        assert coordinator.cloud_reachable is False

    def test_webhook_status_and_reception_notify_entities(self):
        """Webhook state changes reach the entities at once."""
        coordinator = make_coordinator()
        coordinator.async_update_listeners = MagicMock()

        coordinator.async_set_webhook_status("connected")
        coordinator.async_webhook_received()

        assert coordinator.webhook_status == "connected"
        assert coordinator.last_webhook is not None
        assert coordinator.async_update_listeners.call_count == 2


def make_device_coordinator(sw_version: str | None) -> tuple[MagicMock, MagicMock]:
    """Return a coordinator holding a central and the registry it reads."""
    coordinator = object.__new__(DiagralDataUpdateCoordinator)
    coordinator.hass = MagicMock()
    coordinator.config_entry = MagicMock(entry_id="entry1")
    central = SimpleNamespace(
        serial="SERIAL123",
        firmwares=SimpleNamespace(central="2.1", centralradio="1.4"),
    )
    coordinator.data = {
        "alarm_config": SimpleNamespace(alarm=SimpleNamespace(central=central))
    }
    registry = MagicMock()
    registry.async_get_device_by_identifier.return_value = (
        None
        if sw_version is None
        else SimpleNamespace(id="device1", sw_version=sw_version)
    )
    return coordinator, registry


def central_offline() -> ServerError:
    """Return Diagral's answer once it knows the central is offline."""
    return ServerError(
        "Diagral service error (HTTP 500): could not establish connection to system",
        status_code=500,
        detail="could not establish connection to system",
    )


class TestCentralConnection:
    """Each refresh asks Diagral whether the central itself is connected."""

    @pytest.mark.parametrize(
        "connected", [True, False, None], ids=["online", "offline", "unknown"]
    )
    async def test_answer_is_kept(self, sleep, connected):
        """Diagral's answer is kept as is: a missing value stays unknown."""
        coordinator = make_coordinator()
        coordinator.api.get_connection_state.return_value = SimpleNamespace(
            connected=connected
        )

        await coordinator._async_update_data()

        coordinator.api.get_connection_state.assert_awaited_once()
        assert coordinator.central_connected is connected

    @pytest.mark.parametrize(
        "error",
        [
            ServerError("HTTP 503"),
            ClientError("Network error"),
            AuthenticationError("HTTP 401", status_code=401),
        ],
        ids=["server-error", "network", "refused"],
    )
    async def test_unanswered_question_is_unknown(self, sleep, error):
        """A failed answer says nothing about the central, and the reads go on."""
        coordinator = make_coordinator()
        coordinator.api.get_connection_state.side_effect = error

        await coordinator._async_update_data()

        assert coordinator.central_connected is None
        coordinator.api.get_system_status.assert_awaited()

    async def test_hung_question_is_cut_short(self, sleep):
        """An answer that never comes gives up instead of holding the refresh."""
        coordinator = make_coordinator()

        async def hang() -> None:
            await asyncio.Event().wait()

        coordinator.api.get_connection_state.side_effect = hang
        with patch.object(coordinator_module, "PING_TIMEOUT", 0.01):
            await coordinator._async_update_data()

        assert coordinator.central_connected is None

    async def test_answer_survives_failed_reads(self, sleep):
        """Asked before the reads, the answer is kept when they fail."""
        coordinator = make_coordinator()
        coordinator.api.get_connection_state.return_value = SimpleNamespace(
            connected=False
        )
        coordinator.api.get_system_status.side_effect = central_offline()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert coordinator.central_connected is False

    async def test_offline_central_is_not_retried(self, sleep):
        """Retrying cannot reach an offline central: the update fails at once."""
        coordinator = make_coordinator()
        coordinator.api.get_system_status.side_effect = central_offline()

        with pytest.raises(UpdateFailed, match="not connected"):
            await coordinator._async_update_data()

        coordinator.api.get_system_status.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_offline_answer_marks_the_central_offline(self, sleep):
        """Diagral saying so outright outweighs an unanswered question."""
        coordinator = make_coordinator()
        coordinator.api.get_connection_state.side_effect = ClientError("Network")
        coordinator.api.get_system_status.side_effect = central_offline()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert coordinator.central_connected is False

    @pytest.mark.parametrize(
        ("error", "transient"),
        [
            (central_offline(), False),
            (
                ServerError(
                    "Diagral service error (HTTP 503)",
                    status_code=503,
                    detail="SOAP service temporarily unavailable.",
                ),
                True,
            ),
        ],
        ids=["offline", "not-noticed-yet"],
    )
    def test_only_a_known_offline_central_is_final(self, error, transient):
        """The 503 may also be a Diagral fault, so it is still retried."""
        assert is_transient_error(error) is transient


class TestAnomaliesApart:
    """A failed anomaly read hides the anomalies, not the alarm."""

    @pytest.mark.parametrize("error", TRANSIENT_ERRORS, ids=TRANSIENT_IDS)
    async def test_failed_read_keeps_the_alarm(self, sleep, error):
        """The refresh succeeds without retrying; only the anomalies are unknown."""
        coordinator = make_coordinator()
        coordinator.api.get_anomalies.side_effect = error

        data = await coordinator._async_update_data()

        assert data["anomalies"] is None
        assert coordinator.anomalies_available is False
        assert data["system_status"] is coordinator.api.get_system_status.return_value
        coordinator.api.get_system_status.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_slow_read_is_cut_short(self, sleep):
        """A stalled anomaly read gives up on its own deadline."""
        coordinator = make_coordinator()

        async def hang() -> None:
            await asyncio.Event().wait()

        coordinator.api.get_anomalies.side_effect = hang
        with patch.object(coordinator_module, "ANOMALIES_READ_TIMEOUT", 0.01):
            data = await coordinator._async_update_data()

        assert data["anomalies"] is None
        assert coordinator.anomalies_available is False

    async def test_next_read_brings_them_back(self, sleep):
        """Anomalies are available again as soon as they are read."""
        coordinator = make_coordinator()
        coordinator.api.get_anomalies.side_effect = ServerError("HTTP 503")
        await coordinator._async_update_data()

        coordinator.api.get_anomalies.side_effect = None
        await coordinator._async_update_data()

        assert coordinator.anomalies_available is True

    async def test_refusal_still_fails_the_refresh(self, sleep):
        """A refused request is not an outage: it stays visible."""
        coordinator = make_coordinator()
        coordinator.api.get_anomalies.side_effect = ValidationError(
            "HTTP 400", status_code=400
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    def test_deadline_leaves_room_for_the_state(self):
        """The anomaly read can never use up the first attempt on its own."""
        assert READ_ATTEMPT_TIMEOUTS[0] > ANOMALIES_READ_TIMEOUT


class TestDeviceInfo:
    """The central's firmware follows what Diagral reports."""

    async def test_device_is_looked_up_within_its_config_entry(self):
        """The lookup is scoped to the entry, never the deprecated global one."""
        coordinator, registry = make_device_coordinator("2.1 / Radio:1.4")
        with patch.object(coordinator_module.dr, "async_get", return_value=registry):
            await coordinator._update_device_info()

        registry.async_get_device_by_identifier.assert_called_once_with(
            (coordinator_module.DOMAIN, "SERIAL123"), "entry1"
        )
        registry.async_get_device.assert_not_called()

    @pytest.mark.parametrize(
        ("sw_version", "expected"),
        [
            ("2.0 / Radio:1.4", [call("device1", sw_version="2.1 / Radio:1.4")]),
            ("2.1 / Radio:1.4", []),
            (None, []),
        ],
        ids=["firmware-changed", "firmware-unchanged", "no-device"],
    )
    async def test_firmware_is_updated_only_when_it_changed(self, sw_version, expected):
        """A new firmware is written once; an unknown device is left alone."""
        coordinator, registry = make_device_coordinator(sw_version)
        with patch.object(coordinator_module.dr, "async_get", return_value=registry):
            await coordinator._update_device_info()

        assert registry.async_update_device.call_args_list == expected
