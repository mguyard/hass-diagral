"""Tests for pure validation functions in config_flow.py (Tier 2).

Tests is_valid_email(), is_valid_pin(), and is_valid_alarmpanel_code()
which have no side effects and require only Home Assistant to be importable.
"""

import inspect
import json
import logging
import pathlib
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.diagral.api_keys import AccessLostError, ClockOffsetError
from custom_components.diagral.config_flow import (
    AccessLost,
    CannotConnect,
    ClockRefused,
    DiagralConfigFlow,
    DiagralOptionsFlow,
    InvalidAuth,
    InvalidPin,
    is_valid_alarmpanel_code,
    is_valid_email,
    is_valid_pin,
    list_serials,
    normalize_serial,
    validate_account,
)
from custom_components.diagral.const import (
    CONF_ALARMPANEL_ACTIONTYPE_CODE,
    CONF_ALARMPANEL_CODE,
    CONF_API_KEY,
    CONF_PIN_CODE,
    CONF_SECRET_KEY,
    CONF_SERIAL_ID,
    DIAGRAL_VENDOR,
    INTERACTIVE_REQUEST_TIMEOUT,
    LIST_SERIALS_ATTEMPTS,
    SERIAL_GUIDE_URL,
    SERIAL_IMAGE_URL,
)
from custom_components.diagral.models import AccountInfoData
from pydiagral.exceptions import (
    AuthenticationError,
    ClientError,
    ConfigurationError,
    DiagralAPIError,
    PinCodeError,
    ServerError,
)
from pydiagral.models import ApiKeyWithSecret, TryConnectResult
import pytest

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.typing import UNDEFINED

TRANSLATIONS = pathlib.Path(__file__).parent.parent / "translations"


@pytest.fixture(autouse=True)
def client_session():
    """Hand each client the session of the Home Assistant it is given."""
    with patch(
        "custom_components.diagral.config_flow.async_get_clientsession",
        lambda hass: hass.http_session,
    ):
        yield


class TestIsValidEmail:
    """Tests for is_valid_email()."""

    def test_valid_simple_email(self):
        """Standard email address must be valid."""
        assert is_valid_email("user@example.com") is True

    def test_valid_email_with_subdomain(self):
        """Email with subdomain must be valid."""
        assert is_valid_email("user@mail.example.com") is True

    def test_valid_email_with_plus(self):
        """Email with plus tag must be valid."""
        assert is_valid_email("user+tag@example.com") is True

    def test_valid_email_with_dots_in_local(self):
        """Email with dots in local part must be valid."""
        assert is_valid_email("first.last@example.com") is True

    def test_invalid_email_missing_at(self):
        """String without @ must be invalid."""
        assert is_valid_email("userexample.com") is False

    def test_invalid_email_missing_domain(self):
        """Email without domain must be invalid."""
        assert is_valid_email("user@") is False

    def test_invalid_email_missing_tld(self):
        """Email without TLD must be invalid."""
        assert is_valid_email("user@example") is False

    def test_invalid_email_empty_string(self):
        """Empty string must be invalid."""
        assert is_valid_email("") is False

    def test_invalid_email_spaces(self):
        """Email with spaces must be invalid."""
        assert is_valid_email("user @example.com") is False


class TestIsValidPin:
    """Tests for is_valid_pin()."""

    def test_valid_pin_four_digits(self):
        """4-digit string pin must be valid."""
        assert is_valid_pin("1234") is True

    def test_valid_pin_single_zero(self):
        """Single '0' is a valid pin (>= 0)."""
        assert is_valid_pin("0") is True

    def test_valid_pin_long(self):
        """Long numeric pin must be valid."""
        assert is_valid_pin("123456789") is True

    def test_invalid_pin_with_letters(self):
        """Pin containing letters must be invalid."""
        assert is_valid_pin("123a") is False

    def test_invalid_pin_empty(self):
        """Empty string must be invalid."""
        assert is_valid_pin("") is False

    def test_invalid_pin_float_string(self):
        """Decimal string must be invalid (not all digits)."""
        assert is_valid_pin("12.34") is False

    def test_invalid_pin_negative_string(self):
        """Negative string must be invalid (contains '-')."""
        assert is_valid_pin("-123") is False

    def test_invalid_pin_integer_type(self):
        """Integer (not string) must be invalid."""
        assert is_valid_pin(1234) is False


class TestIsValidAlarmPanelCode:
    """Tests for is_valid_alarmpanel_code()."""

    def test_valid_code_four_digits(self):
        """4-digit integer code must be valid."""
        assert is_valid_alarmpanel_code(1234) is True

    def test_valid_code_six_digits(self):
        """6-digit code must be valid."""
        assert is_valid_alarmpanel_code(123456) is True

    def test_valid_code_minimum_boundary(self):
        """Exactly 4-digit boundary (1000) must be valid."""
        assert is_valid_alarmpanel_code(1000) is True

    def test_invalid_code_three_digits(self):
        """3-digit code (999) must be invalid (less than 4 digits)."""
        assert is_valid_alarmpanel_code(999) is False

    def test_invalid_code_zero(self):
        """0 must be invalid (only 1 digit)."""
        assert is_valid_alarmpanel_code(0) is False

    def test_invalid_code_string(self):
        """String type must be invalid."""
        assert is_valid_alarmpanel_code("1234") is False

    def test_invalid_code_none(self):
        """None must be invalid."""
        assert is_valid_alarmpanel_code(None) is False


class TestAlarmPanelFlowValidation:
    """Simulate the alarm panel code validation logic from async_step_options / async_step_init.

    These tests cover the coercion + validation path without requiring a live HA flow context.
    """

    def _validate(self, typecode: str, code) -> str | None:
        """Replicate the core validation logic from the config/options flow steps.

        Returns the error key string, or None when no error.
        """
        alarmpanelcode = code
        # Coercion: float from HA frontend → int (mirrors the fix in both flow methods)
        if alarmpanelcode is not None:
            alarmpanelcode = int(alarmpanelcode)

        # "never" + non-None code → code is cleared, no error
        if typecode == "never" and alarmpanelcode is not None:
            return None
        # non-"never" + None code → missing code error
        elif typecode != "never" and alarmpanelcode is None:
            return "missing_alarmpanel_code"

        # Validate code length / type
        if alarmpanelcode is not None and not is_valid_alarmpanel_code(alarmpanelcode):
            return "invalid_alarmpanel_code"

        return None

    def test_never_type_with_none_code_no_error(self):
        """'never' type with None code must not raise an error."""
        assert self._validate("never", None) is None

    def test_always_type_with_none_code_raises_missing(self):
        """'always' type with None code must raise missing_alarmpanel_code."""
        assert self._validate("always", None) == "missing_alarmpanel_code"

    def test_disarm_only_type_with_none_code_raises_missing(self):
        """'disarm_only' type with None code must raise missing_alarmpanel_code."""
        assert self._validate("disarm_only", None) == "missing_alarmpanel_code"

    def test_always_type_with_valid_int_code_no_error(self):
        """'always' type with valid 4-digit int code must not raise an error."""
        assert self._validate("always", 1234) is None

    def test_always_type_with_float_code_is_coerced_and_valid(self):
        """Float code from HA frontend (1234.0) must be coerced to int and pass validation."""
        assert self._validate("always", 1234.0) is None

    def test_disarm_only_type_with_float_code_is_coerced_and_valid(self):
        """Float code from HA frontend must be coerced and pass validation for 'disarm_only'."""
        assert self._validate("disarm_only", 5678.0) is None

    def test_always_type_with_short_code_raises_invalid(self):
        """'always' type with 3-digit code must raise invalid_alarmpanel_code."""
        assert self._validate("always", 123) == "invalid_alarmpanel_code"

    def test_float_coercion_preserves_value(self):
        """int(1234.0) must equal 1234 (basic coercion sanity check)."""
        assert int(1234.0) == 1234

    def test_float_without_coercion_fails_alarmpanel_validation(self):
        """Float 1234.0 without coercion must fail is_valid_alarmpanel_code (not isinstance int)."""
        assert is_valid_alarmpanel_code(1234.0) is False


class TestDiagralOptionsFlowRegression:
    """Regression tests for options flow input handling."""

    async def test_async_step_init_missing_alarmpanel_code_key_returns_missing_error(
        self,
    ):
        """Missing alarm panel code key must return missing_alarmpanel_code instead of raising KeyError."""
        flow = object.__new__(DiagralOptionsFlow)
        flow.handler = "entry_id"

        config_entry = MagicMock()
        config_entry.options = {
            "alarmpanel_options": {
                CONF_ALARMPANEL_ACTIONTYPE_CODE: "never",
                CONF_ALARMPANEL_CODE: None,
            }
        }

        flow.hass = MagicMock()
        flow.hass.config_entries.async_get_known_entry.return_value = config_entry

        result = await flow.async_step_init(
            {
                "alarmpanel_options": {
                    CONF_ALARMPANEL_ACTIONTYPE_CODE: "always",
                }
            }
        )

        assert result["type"] == "form"
        assert result["errors"]["base"] == "missing_alarmpanel_code"


class TestValidateAccount:
    """Tests for validate_account()."""

    async def test_unchanged_credentials_skip_validation(self):
        """Credentials identical to the stored ones must not reach the API."""
        account = AccountInfoData(
            username="user@example.com",
            password="secret",
            serial_id="SERIAL123",
            pin_code="1234",
        )
        previous = {
            CONF_USERNAME: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_PIN_CODE: "1234",
        }
        with patch("custom_components.diagral.config_flow.DiagralAPI") as api_cls:
            result = await validate_account(
                MagicMock(), account, previous_data=previous
            )
        assert result is None
        api_cls.assert_not_called()

    async def test_no_previous_data_validates_against_api(self):
        """Without stored data, the credentials must be checked against the API."""
        account = AccountInfoData(
            username="user@example.com",
            password="secret",
            serial_id="SERIAL123",
            pin_code="1234",
        )
        diagral = MagicMock()
        diagral.try_connection = AsyncMock(return_value=MagicMock(keys="KEYS"))
        with patch("custom_components.diagral.config_flow.DiagralAPI") as api_cls:
            api_cls.return_value.__aenter__ = AsyncMock(return_value=diagral)
            api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
            result = await validate_account(MagicMock(), account)
        diagral.try_connection.assert_awaited_once_with(ephemeral=True)
        assert result.keys == "KEYS"

    async def test_client_uses_home_assistant_session(self):
        """The client shares Home Assistant's HTTP session, closed by HA alone."""
        hass = MagicMock()
        diagral = MagicMock()
        diagral.try_connection = AsyncMock(return_value=MagicMock(keys="KEYS"))
        with patch("custom_components.diagral.config_flow.DiagralAPI") as api_cls:
            api_cls.return_value.__aenter__ = AsyncMock(return_value=diagral)
            api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
            await validate_account(hass, ACCOUNT)
        assert api_cls.call_args.kwargs["session"] is hass.http_session

    async def test_client_logs_in_as_diagral(self):
        """The client states the vendor instead of relying on pydiagral's default."""
        diagral = MagicMock()
        diagral.try_connection = AsyncMock(return_value=MagicMock(keys="KEYS"))
        with patch("custom_components.diagral.config_flow.DiagralAPI") as api_cls:
            api_cls.return_value.__aenter__ = AsyncMock(return_value=diagral)
            api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
            await validate_account(MagicMock(), ACCOUNT)
        assert api_cls.call_args.kwargs["vendor"] == DIAGRAL_VENDOR

    @pytest.mark.parametrize(
        ("alarm_name", "expected_title"),
        [("Home", "Home (FACADE00C0FFEE)"), (None, "Diagral (FACADE00C0FFEE)")],
        ids=["named", "unnamed"],
    )
    async def test_title_names_the_alarm(self, alarm_name, expected_title):
        """The entry title uses the alarm name, or Diagral when it has none."""
        diagral = MagicMock()
        diagral.try_connection = AsyncMock(return_value=MagicMock(keys="KEYS"))
        diagral.get_alarm_name = AsyncMock(return_value=alarm_name)
        with patch("custom_components.diagral.config_flow.DiagralAPI") as api_cls:
            api_cls.return_value.__aenter__ = AsyncMock(return_value=diagral)
            api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
            result = await validate_account(MagicMock(), ACCOUNT, ephemeral=False)
        assert result.title == expected_title


class TestConfigFlowLogs:
    """The config flow must never log credentials or the panel code."""

    @staticmethod
    def make_flow() -> DiagralConfigFlow:
        """Return a config flow bound to a mocked Home Assistant."""
        flow = DiagralConfigFlow()
        flow.hass = MagicMock()
        flow.serialid = "FACADE00C0FFEE"
        flow.serials = ["FACADE00C0FFEE"]
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = MagicMock()
        flow._async_current_entries = MagicMock(return_value=[])
        return flow

    async def test_user_step_hides_credentials(self, caplog):
        """Submitting the account step does not log the password."""
        caplog.set_level(logging.DEBUG, logger="custom_components.diagral")
        flow = self.make_flow()
        with (
            patch(
                "custom_components.diagral.config_flow.list_serials",
                AsyncMock(return_value=["FACADE00C0FFEE"]),
            ),
            patch.object(flow, "async_step_central", AsyncMock()),
        ):
            await flow.async_step_user(
                {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "SECRETPASSWORD"}
            )
        assert "SECRETPASSWORD" not in caplog.text

    async def test_central_step_hides_the_pin(self, caplog):
        """Submitting the central step does not log the PIN."""
        caplog.set_level(logging.DEBUG, logger="custom_components.diagral")
        flow = self.make_flow()
        with (
            patch(
                "custom_components.diagral.config_flow.validate_account",
                AsyncMock(side_effect=CannotConnect),
            ),
        ):
            await flow.async_step_central(
                {CONF_SERIAL_ID: "FACADE00C0FFEE", CONF_PIN_CODE: "97531"}
            )
        assert "97531" not in caplog.text

    async def test_reconfigure_step_hides_credentials(self, caplog):
        """Submitting the reconfigure step logs neither password nor PIN."""
        caplog.set_level(logging.DEBUG, logger="custom_components.diagral")
        flow = self.make_flow()
        flow.context = {"entry_id": "entry"}
        flow.hass.config_entries.async_get_entry.return_value.data = {
            "serial_id": "FACADE00C0FFEE",
            CONF_USERNAME: "user@example.com",
            CONF_PASSWORD: "old",
            CONF_PIN_CODE: "1111",
        }
        with patch(
            "custom_components.diagral.config_flow.validate_account",
            AsyncMock(side_effect=CannotConnect),
        ):
            await flow.async_step_reconfigure_credentials(
                {
                    CONF_USERNAME: "user@example.com",
                    CONF_PASSWORD: "SECRETPASSWORD",
                    CONF_PIN_CODE: "97531",
                }
            )
        assert "SECRETPASSWORD" not in caplog.text
        assert "97531" not in caplog.text

    async def test_options_step_hides_panel_code(self, caplog):
        """Submitting the options step does not log the alarm panel code."""
        caplog.set_level(logging.DEBUG, logger="custom_components.diagral")
        flow = self.make_flow()
        with patch(
            "custom_components.diagral.config_flow.validate_account",
            AsyncMock(side_effect=CannotConnect),
        ):
            await flow.async_step_options(
                {
                    "alarmpanel_options": {
                        CONF_ALARMPANEL_ACTIONTYPE_CODE: "always",
                        CONF_ALARMPANEL_CODE: 24680,
                    }
                }
            )
        assert "24680" not in caplog.text


ACCOUNT = AccountInfoData(
    username="user@example.com",
    password="secret",
    serial_id="FACADE00C0FFEE",
    pin_code="1234",
)


class TestValidateAccountErrors:
    """validate_account() tells a refused login from a failed connection."""

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (AuthenticationError("Authentication rejected by Diagral"), InvalidAuth),
            (PinCodeError("Diagral rejected the PIN code (HTTP 401)"), InvalidPin),
            (ServerError("Diagral service error (HTTP 503)"), CannotConnect),
            (ClientError("Diagral request timed out"), CannotConnect),
            (DiagralAPIError("Diagral API error (HTTP 400)"), CannotConnect),
            (
                AuthenticationError(
                    "x", status_code=401, detail="Timestamp is too old or invalid"
                ),
                ClockRefused,
            ),
            (
                AuthenticationError(
                    "x", status_code=401, detail="Invalid API key for this system"
                ),
                AccessLost,
            ),
            (
                ConfigurationError("serial_id must be 14 hexadecimal characters"),
                CannotConnect,
            ),
        ],
        ids=[
            "refused-login",
            "refused-pin",
            "server-error",
            "network-error",
            "other-api-error",
            "clock-refused",
            "access-lost",
            "malformed-value",
        ],
    )
    async def test_error_is_classified(self, error, expected):
        """Only a refused login is reported as invalid authentication."""
        diagral = MagicMock()
        diagral.try_connection = AsyncMock(side_effect=error)
        with patch("custom_components.diagral.config_flow.DiagralAPI") as api_cls:
            api_cls.return_value.__aenter__ = AsyncMock(return_value=diagral)
            api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
            with pytest.raises(expected):
                await validate_account(MagicMock(), ACCOUNT)


def make_step(step: str) -> tuple[DiagralConfigFlow, dict]:
    """Return a config flow ready to submit the given step, and its input."""
    flow = TestConfigFlowLogs.make_flow()
    flow.account_username = ACCOUNT.username
    flow.account_password = ACCOUNT.password
    flow.account_pincode = ACCOUNT.pin_code
    credentials = {
        CONF_USERNAME: ACCOUNT.username,
        CONF_PASSWORD: "new-secret",
        CONF_PIN_CODE: ACCOUNT.pin_code,
    }
    if step == "options":
        return flow, {"alarmpanel_options": {CONF_ALARMPANEL_ACTIONTYPE_CODE: "never"}}
    if step in ("central", "serial"):
        return flow, {CONF_SERIAL_ID: ACCOUNT.serial_id, CONF_PIN_CODE: "4321"}
    if step == "reconfigure_credentials":
        flow.context = {"entry_id": "entry"}
        flow.hass.config_entries.async_get_entry.return_value.data = {
            "serial_id": ACCOUNT.serial_id,
            CONF_USERNAME: ACCOUNT.username,
            CONF_PASSWORD: ACCOUNT.password,
            CONF_PIN_CODE: ACCOUNT.pin_code,
        }
    return flow, credentials


class TestFlowErrorMessages:
    """Each step shows a translated error, never the exception text."""

    @pytest.mark.parametrize(
        ("step", "raised", "errors"),
        [
            ("central", InvalidPin, {CONF_PIN_CODE: "pin_refused"}),
            ("options", InvalidPin, {"base": "pin_refused"}),
            ("central", ClockRefused, {"base": "clock_refused"}),
            ("reconfigure_credentials", ClockRefused, {"base": "clock_refused"}),
            ("options", AccessLost, {"base": "access_lost"}),
            ("reconfigure_credentials", AccessLost, {"base": "access_lost"}),
        ],
        ids=[
            "pin-on-its-field",
            "pin-without-field",
            "clock-central",
            "clock-reconfigure",
            "access-options",
            "access-reconfigure",
        ],
    )
    async def test_refusal_reason_is_shown(self, step, raised, errors):
        """Diagral's reason says what to fix, rather than "invalid credentials"."""
        flow, user_input = make_step(step)

        async def fail(*_, **__):
            raise raised

        with patch("custom_components.diagral.config_flow.validate_account", fail):
            result = await getattr(flow, f"async_step_{step}")(user_input)

        assert result["errors"] == errors

    @pytest.mark.parametrize(
        "step", ["central", "serial", "options", "reconfigure_credentials"]
    )
    @pytest.mark.parametrize(
        ("raised", "key"),
        [
            (CannotConnect, "cannot_connect"),
            (InvalidAuth, "invalid_auth"),
            (RuntimeError, "unknown"),
        ],
        ids=["cannot-connect", "invalid-auth", "unexpected"],
    )
    async def test_error_shows_translation_key(self, step, raised, key):
        """The form error is a translation key present in both languages."""
        flow, user_input = make_step(step)

        async def fail(*_, **__):
            raise raised from DiagralAPIError("Diagral API error (HTTP 401)")

        with patch("custom_components.diagral.config_flow.validate_account", fail):
            result = await getattr(flow, f"async_step_{step}")(user_input)

        assert result["errors"] == {"base": key}


def account_input() -> dict:
    """Return a valid submission of the account step."""
    return {CONF_USERNAME: ACCOUNT.username, CONF_PASSWORD: ACCOUNT.password}


def form_fields(result: dict) -> set[str]:
    """Return the names of the fields a form step asks for."""
    return {str(key) for key in result["data_schema"].schema}


CONFIGURED_ENTRY = SimpleNamespace(
    unique_id="FACADE00C0FFEE", title="fake home (FACADE00C0FFEE)"
)


def central_choices(result: dict) -> list[str]:
    """Return the serials the central step offers."""
    return result["data_schema"].schema[CONF_SERIAL_ID].config["options"]


class TestListSerials:
    """list_serials() asks the account for its centrals, without a serial."""

    @staticmethod
    def make_api(**get_systems) -> MagicMock:
        """Return a DiagralAPI class whose client answers get_systems()."""
        diagral = MagicMock()
        diagral.get_systems = AsyncMock(**get_systems)
        api_cls = MagicMock()
        api_cls.return_value.__aenter__ = AsyncMock(return_value=diagral)
        api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
        return api_cls

    async def test_lists_the_serials_without_a_serial(self, caplog):
        """The client has no serial; the serials are returned, never logged."""
        caplog.set_level(logging.DEBUG, logger="custom_components.diagral")
        hass = MagicMock()
        api_cls = self.make_api(
            return_value=[
                SimpleNamespace(serial_id="FACADE00C0FFEE", api_keys=["SECRETKEY"]),
                SimpleNamespace(serial_id="FACADE00C0FFEF", api_keys=[]),
            ]
        )
        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            serials = await list_serials(hass, ACCOUNT.username, ACCOUNT.password)

        assert serials == ["FACADE00C0FFEE", "FACADE00C0FFEF"]
        kwargs = api_cls.call_args.kwargs
        assert "serial_id" not in kwargs
        assert kwargs["vendor"] == DIAGRAL_VENDOR
        assert kwargs["session"] is hass.http_session
        assert kwargs["request_timeout"] == INTERACTIVE_REQUEST_TIMEOUT
        assert "FAKECENTRAL0" not in caplog.text
        assert "SECRETKEY" not in caplog.text

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (AuthenticationError("Authentication rejected by Diagral"), InvalidAuth),
            (ServerError("Diagral service error (HTTP 503)"), CannotConnect),
            (ClientError("Diagral request timed out"), CannotConnect),
        ],
        ids=["refused-login", "server-error", "network-error"],
    )
    async def test_error_is_classified(self, error, expected):
        """A refused login stays an authentication error, anything else a failure."""
        api_cls = self.make_api(side_effect=error)
        with (
            patch("custom_components.diagral.config_flow.DiagralAPI", api_cls),
            pytest.raises(expected),
        ):
            await list_serials(MagicMock(), ACCOUNT.username, ACCOUNT.password)

    async def test_a_stalled_listing_is_tried_again(self):
        """Diagral stalls now and then: a second try is made before falling back."""
        api_cls = self.make_api(
            side_effect=[
                ClientError("Diagral request timed out"),
                [SimpleNamespace(serial_id="FACADE00C0FFEE", api_keys=[])],
            ]
        )
        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            serials = await list_serials(
                MagicMock(), ACCOUNT.username, ACCOUNT.password
            )

        assert serials == ["FACADE00C0FFEE"]

    @pytest.mark.parametrize(
        ("error", "expected", "attempts"),
        [
            (
                ClientError("Diagral request timed out"),
                CannotConnect,
                LIST_SERIALS_ATTEMPTS,
            ),
            (AuthenticationError("Authentication rejected by Diagral"), InvalidAuth, 1),
        ],
        ids=["stalled-twice", "refused-login"],
    )
    async def test_attempts_are_bounded(self, error, expected, attempts):
        """A stall is tried again up to the limit; refused credentials are not."""
        api_cls = self.make_api(side_effect=error)
        with (
            patch("custom_components.diagral.config_flow.DiagralAPI", api_cls),
            pytest.raises(expected),
        ):
            await list_serials(MagicMock(), ACCOUNT.username, ACCOUNT.password)

        diagral = api_cls.return_value.__aenter__.return_value
        assert diagral.get_systems.await_count == attempts


class TestAccountStep:
    """The account step lists the centrals, or falls back to typing the serial."""

    async def test_lists_only_the_centrals_not_in_home_assistant(self):
        """Centrals already set up are left out and named above, as Name (Serial)."""
        flow = TestConfigFlowLogs.make_flow()
        flow._async_current_entries = MagicMock(return_value=[CONFIGURED_ENTRY])
        with patch(
            "custom_components.diagral.config_flow.list_serials",
            AsyncMock(return_value=["FACADE00C0FFEE", "FACADE00C0FFEF"]),
        ):
            result = await flow.async_step_user(account_input())

        assert result["step_id"] == "central"
        assert central_choices(result) == ["FACADE00C0FFEF"]
        assert result["description_placeholders"]["configured"] == (
            "fake home (FACADE00C0FFEE)"
        )

    async def test_central_step_shows_where_the_serial_is(self):
        """No name before a key exists: the step helps check the serial instead."""
        flow = TestConfigFlowLogs.make_flow()
        with patch(
            "custom_components.diagral.config_flow.list_serials",
            AsyncMock(return_value=["FACADE00C0FFEE"]),
        ):
            result = await flow.async_step_user(account_input())

        placeholders = result["description_placeholders"]
        assert placeholders["setup_guide_url"] == SERIAL_GUIDE_URL
        assert placeholders["serial_id_image_url"] == SERIAL_IMAGE_URL

    async def test_pin_is_asked_with_the_central(self):
        """Each central has its own PIN: the account step asks for none."""
        flow = TestConfigFlowLogs.make_flow()
        account = await flow.async_step_user()
        with patch(
            "custom_components.diagral.config_flow.list_serials",
            AsyncMock(return_value=["FACADE00C0FFEE"]),
        ):
            central = await flow.async_step_user(account_input())
        serial = await flow.async_step_serial()

        assert form_fields(account) == {CONF_USERNAME, CONF_PASSWORD}
        assert form_fields(central) == {CONF_SERIAL_ID, CONF_PIN_CODE}
        assert form_fields(serial) == {CONF_SERIAL_ID, CONF_PIN_CODE}

    async def test_single_central_is_still_shown(self):
        """A single available central is listed, so the user sees what is added."""
        flow = TestConfigFlowLogs.make_flow()
        with patch(
            "custom_components.diagral.config_flow.list_serials",
            AsyncMock(return_value=["FACADE00C0FFEE"]),
        ):
            result = await flow.async_step_user(account_input())

        assert result["step_id"] == "central"
        assert central_choices(result) == ["FACADE00C0FFEE"]
        assert result["description_placeholders"]["configured"] == "-"

    async def test_every_central_already_set_up_aborts(self):
        """Nothing left to add: the flow stops, without asking for anything."""
        flow = TestConfigFlowLogs.make_flow()
        flow._async_current_entries = MagicMock(return_value=[CONFIGURED_ENTRY])
        with patch(
            "custom_components.diagral.config_flow.list_serials",
            AsyncMock(return_value=["FACADE00C0FFEE"]),
        ):
            result = await flow.async_step_user(account_input())

        assert result["type"] == "abort"
        assert result["reason"] == "already_configured"

    @pytest.mark.parametrize(
        "listing",
        [AsyncMock(side_effect=CannotConnect), AsyncMock(return_value=[])],
        ids=["listing-failed", "no-central-listed"],
    )
    async def test_falls_back_to_typing_the_serial(self, listing):
        """When the account's centrals cannot be listed, the serial is typed."""
        flow = TestConfigFlowLogs.make_flow()
        with patch("custom_components.diagral.config_flow.list_serials", listing):
            result = await flow.async_step_user(account_input())

        assert result["step_id"] == "serial"

    async def test_refused_login_stays_on_the_account_step(self):
        """Wrong credentials are reported on the form, not hidden by a fallback."""
        flow = TestConfigFlowLogs.make_flow()
        with patch(
            "custom_components.diagral.config_flow.list_serials",
            AsyncMock(side_effect=InvalidAuth),
        ):
            result = await flow.async_step_user(account_input())

        assert result["step_id"] == "user"
        assert result["errors"] == {"base": "invalid_auth"}


class TestSerialStep:
    """The manual serial step shows where to find the serial."""

    @pytest.mark.parametrize(
        ("typed", "expected"),
        [
            ("FACADE00C0FFEE", "FACADE00C0FFEE"),
            (" facade00c0ffee ", "FACADE00C0FFEE"),
            ("FAKECENTRAL01", None),
            ("FACADE00C0FFE", None),
            ("FACADE00C0FFEEE", None),
            ("", None),
        ],
        ids=["upper", "lower-spaced", "not-hex", "too-short", "too-long", "empty"],
    )
    def test_serial_is_normalized(self, typed, expected):
        """Diagral wants 14 hexadecimal characters, upper case."""
        assert normalize_serial(typed) == expected

    async def test_malformed_serial_is_refused_before_any_call(self):
        """No claim and no API key for a serial Diagral would refuse."""
        flow = TestConfigFlowLogs.make_flow()
        with patch(
            "custom_components.diagral.config_flow.validate_account"
        ) as validate:
            result = await flow.async_step_serial(
                {CONF_SERIAL_ID: "FAKECENTRAL01", CONF_PIN_CODE: "4321"}
            )

        assert result["errors"] == {CONF_SERIAL_ID: "invalid_serial"}
        validate.assert_not_called()
        flow.async_set_unique_id.assert_not_awaited()

    async def test_lower_case_serial_is_claimed_upper_case(self):
        """A lower-case serial cannot claim the central a second time."""
        flow = TestConfigFlowLogs.make_flow()
        with patch(
            "custom_components.diagral.config_flow.validate_account", AsyncMock()
        ) as validate:
            await flow.async_step_serial(
                {CONF_SERIAL_ID: "facade00c0ffee", CONF_PIN_CODE: "4321"}
            )

        flow.async_set_unique_id.assert_awaited_once_with("FACADE00C0FFEE")
        assert validate.call_args.kwargs["account_info"].serial_id == "FACADE00C0FFEE"
        assert flow.serialid == "FACADE00C0FFEE"

    async def test_guide_points_to_the_serial_section(self):
        """The link opens the docs section on the serial, under its real anchor."""
        flow = TestConfigFlowLogs.make_flow()

        result = await flow.async_step_serial()

        assert result["description_placeholders"]["setup_guide_url"].endswith(
            "/integration/setup#finding-your-system-serial-id"
        )


class TestCentralChoice:
    """Choosing a central claims it before any API key is created."""

    @pytest.mark.parametrize("step", ["central", "serial"])
    async def test_chosen_central_is_claimed_then_checked(self, step):
        """The unique id is set first, then the account is checked on that central."""
        flow, user_input = make_step(step)
        validate = AsyncMock(return_value=None)
        with (
            patch("custom_components.diagral.config_flow.validate_account", validate),
            patch.object(flow, "async_step_options", AsyncMock()) as options,
        ):
            await getattr(flow, f"async_step_{step}")(user_input)

        flow.async_set_unique_id.assert_awaited_once_with(ACCOUNT.serial_id)
        assert validate.call_args.kwargs["account_info"].serial_id == ACCOUNT.serial_id
        assert validate.call_args.kwargs["account_info"].pin_code == "4321"
        assert flow.account_pincode == "4321"
        assert validate.call_args.kwargs["ephemeral"] is True
        assert flow.serialid == ACCOUNT.serial_id
        options.assert_awaited_once()

    @pytest.mark.parametrize("step", ["central", "serial"])
    async def test_central_already_set_up_aborts_before_any_key(self, step):
        """A duplicate stops before the account is checked: no key is created."""
        flow, user_input = make_step(step)
        flow._abort_if_unique_id_configured = MagicMock(
            side_effect=AbortFlow("already_configured")
        )
        validate = AsyncMock()
        with (
            patch("custom_components.diagral.config_flow.validate_account", validate),
            pytest.raises(AbortFlow),
        ):
            await getattr(flow, f"async_step_{step}")(user_input)

        validate.assert_not_awaited()


class TestPinRefused:
    """A refused PIN is shown under the PIN field, where it can be fixed."""

    @staticmethod
    async def refuse_pin(*_, **__):
        """Fail the validation as a central refusing the PIN does."""
        raise InvalidPin from PinCodeError("Diagral rejected the PIN code (HTTP 401)")

    @pytest.mark.parametrize("step", ["central", "serial"])
    async def test_central_step_flags_its_pin_field(self, step):
        """The PIN belongs to the central: it is fixed on the step that asks for it."""
        flow, user_input = make_step(step)
        with patch(
            "custom_components.diagral.config_flow.validate_account", self.refuse_pin
        ):
            result = await getattr(flow, f"async_step_{step}")(user_input)

        assert result["step_id"] == step
        assert result["errors"] == {CONF_PIN_CODE: "pin_refused"}

    @pytest.mark.parametrize("step", ["central", "serial"])
    async def test_malformed_pin_is_refused_before_any_call(self, step):
        """A PIN that is not digits is flagged without asking Diagral."""
        flow, user_input = make_step(step)
        validate = AsyncMock()
        with patch("custom_components.diagral.config_flow.validate_account", validate):
            result = await getattr(flow, f"async_step_{step}")(
                {**user_input, CONF_PIN_CODE: "12ab"}
            )

        assert result["step_id"] == step
        assert result["errors"] == {CONF_PIN_CODE: "invalid_pin"}
        validate.assert_not_awaited()

    async def test_reconfigure_flags_the_pin_field(self):
        """Reconfiguring with a refused PIN flags that field, not the account."""
        flow, user_input = make_step("reconfigure_credentials")
        with patch(
            "custom_components.diagral.config_flow.validate_account", self.refuse_pin
        ):
            result = await flow.async_step_reconfigure_credentials(user_input)

        assert result["errors"] == {CONF_PIN_CODE: "pin_refused"}

    @pytest.mark.parametrize("language", ["en", "fr"])
    def test_is_translated(self, language):
        """Both languages explain a refused PIN, apart from a malformed one."""
        translations = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )
        errors = translations["config"]["error"]
        assert errors["pin_refused"]
        assert errors["pin_refused"] != errors["invalid_pin"]


class TestReconfigureSecrets:
    """The reconfigure form never shows the stored password or PIN."""

    async def test_form_does_not_prefill_secrets(self):
        """Password and PIN are blank, only the username is pre-filled."""
        flow, _ = make_step("reconfigure_credentials")
        result = await flow.async_step_reconfigure_credentials()

        defaults = {
            str(key): key.default()
            for key in result["data_schema"].schema
            if callable(getattr(key, "default", None))
        }
        assert defaults == {CONF_USERNAME: ACCOUNT.username}

    async def test_blank_secrets_keep_stored_values(self):
        """Leaving password and PIN empty keeps them, so only the email changes."""
        flow, _ = make_step("reconfigure_credentials")
        validate = AsyncMock(return_value=None)
        with patch("custom_components.diagral.config_flow.validate_account", validate):
            await flow.async_step_reconfigure_credentials(
                {CONF_USERNAME: "new@example.com"}
            )

        account = validate.call_args.kwargs["account_info"]
        assert account.username == "new@example.com"
        assert account.password == ACCOUNT.password
        assert account.pin_code == ACCOUNT.pin_code


class TestReauthMissingApiKey:
    """The native reauth flow renews only a confirmed missing API key."""

    @staticmethod
    def make_flow() -> tuple[DiagralConfigFlow, MagicMock, MagicMock, MagicMock]:
        """Bind a reauth flow to one existing entry and an offline Diagral client."""
        entry = MagicMock()
        entry.entry_id = "entry"
        entry.unique_id = ACCOUNT.serial_id
        entry.title = f"fake home ({ACCOUNT.serial_id})"
        entry.update_listeners = []
        entry.data = {
            CONF_SERIAL_ID: ACCOUNT.serial_id,
            CONF_USERNAME: ACCOUNT.username,
            CONF_PASSWORD: ACCOUNT.password,
            CONF_PIN_CODE: ACCOUNT.pin_code,
            CONF_API_KEY: "OLDAPIKEY",
            CONF_SECRET_KEY: "OLDSECRETKEY",
            "webhook_id": "EXISTINGWEBHOOK",
        }
        entry.options = {
            "alarmpanel_options": {CONF_ALARMPANEL_ACTIONTYPE_CODE: "never"}
        }
        flow = DiagralConfigFlow()
        flow.hass = MagicMock()
        flow.hass.config_entries.async_get_known_entry.return_value = entry
        flow.context = {"source": SOURCE_REAUTH, "entry_id": entry.entry_id}

        api = MagicMock()
        api.get_systems = AsyncMock(
            return_value=[SimpleNamespace(serial_id=ACCOUNT.serial_id, api_keys=[])]
        )
        api.try_connection = AsyncMock(
            return_value=TryConnectResult(
                result=True,
                keys=ApiKeyWithSecret(api_key="NEWAPIKEY", secret_key="NEWSECRETKEY"),
            )
        )
        api_cls = MagicMock()
        api_cls.return_value.__aenter__ = AsyncMock(return_value=api)
        api_cls.return_value.__aexit__ = AsyncMock(return_value=None)
        return flow, entry, api_cls, api

    @staticmethod
    def add_signed_client(api_cls: MagicMock) -> MagicMock:
        """Answer the second SDK connection with the entry's stored keys."""
        signed_api = MagicMock()
        signed_api.get_configuration = AsyncMock(return_value=MagicMock(groups=[]))
        signed_api.get_system_status = AsyncMock(return_value=MagicMock())
        signed_context = MagicMock()
        signed_context.__aenter__ = AsyncMock(return_value=signed_api)
        signed_context.__aexit__ = AsyncMock(return_value=None)
        api_cls.side_effect = [api_cls.return_value, signed_context]
        return signed_api

    async def test_reauth_asks_for_confirmation_before_creating_a_key(self):
        """Opening the repair neither uses stored secrets in the form nor creates a key."""
        flow, entry, api_cls, _ = self.make_flow()

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth(entry.data)

        assert result["type"] == "form"
        assert result["step_id"] == "reauth_confirm"
        assert form_fields(result) == {CONF_PASSWORD, CONF_PIN_CODE}
        assert all(
            secret not in str(result)
            for secret in ("secret", "1234", "OLDAPIKEY", "OLDSECRETKEY")
        )
        api_cls.assert_not_called()

    async def test_confirmed_absence_replaces_keys_on_the_same_entry(self):
        """Renewal changes only the two keys and reloads the existing entry."""
        flow, entry, api_cls, api = self.make_flow()
        original_data = dict(entry.data)

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["type"] == "abort"
        assert result["reason"] == "reauth_successful"
        api.get_systems.assert_awaited_once_with()
        api.try_connection.assert_awaited_once_with(ephemeral=False)
        updated = flow.hass.config_entries.async_update_entry.call_args.kwargs
        assert updated["entry"] is entry
        assert updated["data"] == {
            **original_data,
            CONF_API_KEY: "NEWAPIKEY",
            CONF_SECRET_KEY: "NEWSECRETKEY",
        }
        assert updated["unique_id"] is UNDEFINED
        assert updated["options"] is UNDEFINED
        assert entry.data == original_data
        flow.hass.config_entries.async_schedule_reload.assert_called_once_with(
            entry.entry_id
        )
        assert api_cls.call_args.kwargs["serial_id"] == ACCOUNT.serial_id
        assert "apikey" not in api_cls.call_args.kwargs
        assert "secret_key" not in api_cls.call_args.kwargs

    async def test_recovered_key_clears_stale_reauth_without_creating_one(self):
        """A listed key that still supports signed reads can be reloaded as is."""
        flow, entry, api_cls, api = self.make_flow()
        api.get_systems.return_value = [
            SimpleNamespace(serial_id=ACCOUNT.serial_id, api_keys=["OLDAPIKEY"])
        ]
        signed_api = self.add_signed_client(api_cls)

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["reason"] == "reauth_successful"
        api.get_systems.assert_awaited_once_with()
        signed_api.get_configuration.assert_awaited_once_with()
        signed_api.get_system_status.assert_awaited_once_with()
        api.try_connection.assert_not_awaited()
        updated = flow.hass.config_entries.async_update_entry.call_args.kwargs
        assert updated["entry"] is entry
        assert updated["data"] is UNDEFINED
        flow.hass.config_entries.async_schedule_reload.assert_called_once_with(
            entry.entry_id
        )
        assert api_cls.call_args_list[1].kwargs["apikey"] == "OLDAPIKEY"
        assert api_cls.call_args_list[1].kwargs["secret_key"] == "OLDSECRETKEY"
        assert api_cls.call_args_list[1].kwargs["pincode"] == ACCOUNT.pin_code

    async def test_listed_but_unusable_key_does_not_create_another(self):
        """A listed key with failing signed reads needs diagnosis, not replacement."""
        flow, _, api_cls, api = self.make_flow()
        api.get_systems.return_value = [
            SimpleNamespace(serial_id=ACCOUNT.serial_id, api_keys=["OLDAPIKEY"])
        ]
        signed_api = self.add_signed_client(api_cls)
        signed_api.get_system_status.side_effect = AuthenticationError(
            "HTTP 401", status_code=401
        )

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": "key_still_listed"}
        signed_api.get_configuration.assert_awaited_once_with()
        signed_api.get_system_status.assert_awaited_once_with()
        api.try_connection.assert_not_awaited()
        flow.hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "form_error"),
        [
            (
                PinCodeError("x", status_code=401, detail="Invalid PIN code"),
                {CONF_PIN_CODE: "reauth_pin_refused"},
            ),
            (
                AuthenticationError(
                    "x", status_code=401, detail="Timestamp is too old or invalid"
                ),
                {"base": "clock_refused"},
            ),
            (
                AuthenticationError(
                    "x", status_code=401, detail="Invalid API key for this system"
                ),
                {"base": "access_lost"},
            ),
        ],
        ids=["pin-refused", "clock-refused", "access-lost"],
    )
    async def test_listed_key_refused_for_a_known_reason_says_it(
        self, error, form_error
    ):
        """The read that failed names what to fix, and no key is created."""
        flow, _, api_cls, api = self.make_flow()
        api.get_systems.return_value = [
            SimpleNamespace(serial_id=ACCOUNT.serial_id, api_keys=["OLDAPIKEY"])
        ]
        signed_api = self.add_signed_client(api_cls)
        signed_api.get_system_status.side_effect = error

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["errors"] == form_error
        api.try_connection.assert_not_awaited()
        flow.hass.config_entries.async_update_entry.assert_not_called()

    async def test_missing_central_does_not_create_a_key(self):
        """A different central on the account cannot receive this entry's renewal."""
        flow, _, api_cls, api = self.make_flow()
        api.get_systems.return_value = [
            SimpleNamespace(serial_id="OTHERCENTRAL99", api_keys=[])
        ]

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": "central_not_found"}
        api.try_connection.assert_not_awaited()
        flow.hass.config_entries.async_update_entry.assert_not_called()

    async def test_missing_key_list_does_not_create_a_key(self):
        """An incomplete account response cannot justify replacing credentials."""
        flow, _, api_cls, api = self.make_flow()
        api.get_systems.return_value = [
            SimpleNamespace(serial_id=ACCOUNT.serial_id, api_keys=None)
        ]

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": "cannot_connect"}
        api.try_connection.assert_not_awaited()
        flow.hass.config_entries.async_update_entry.assert_not_called()

    async def test_replacement_without_keys_keeps_stored_credentials(self):
        """A failed SDK renewal cannot erase the entry's usable credentials."""
        flow, entry, api_cls, api = self.make_flow()
        original_data = dict(entry.data)
        api.try_connection.return_value = TryConnectResult(result=False, keys=None)

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": "cannot_connect"}
        api.try_connection.assert_awaited_once_with(ephemeral=False)
        assert entry.data == original_data
        flow.hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "form_error"),
        [
            (PinCodeError("PIN refused"), {CONF_PIN_CODE: "reauth_pin_refused"}),
            (
                AuthenticationError("Account refused"),
                {CONF_PASSWORD: "reauth_invalid_auth"},
            ),
            (ClientError("Cloud unavailable"), {"base": "cannot_connect"}),
            (
                AuthenticationError(
                    "x", status_code=401, detail="Timestamp is too old or invalid"
                ),
                {"base": "clock_refused"},
            ),
            (
                AuthenticationError(
                    "x", status_code=401, detail="Invalid API key for this system"
                ),
                {"base": "access_lost"},
            ),
        ],
        ids=[
            "pin-refused",
            "account-refused",
            "cloud-unavailable",
            "clock-refused",
            "access-lost",
        ],
    )
    async def test_renewal_failure_keeps_stored_credentials(self, error, form_error):
        """Credential and cloud failures leave the existing entry untouched."""
        flow, entry, api_cls, api = self.make_flow()
        original_data = dict(entry.data)
        api.try_connection.side_effect = error

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({})

        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == form_error
        api.try_connection.assert_awaited_once_with(ephemeral=False)
        assert entry.data == original_data
        flow.hass.config_entries.async_update_entry.assert_not_called()


class TestReauthCredentials:
    """Reauthentication also takes a new password or PIN."""

    async def test_new_password_and_pin_are_used_and_saved(self):
        """Typed values replace the stored ones, with the renewed key."""
        flow, entry, api_cls, _ = TestReauthMissingApiKey.make_flow()
        original_data = dict(entry.data)

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm(
                {CONF_PASSWORD: "NEWPASSWORD", CONF_PIN_CODE: "8642"}
            )

        assert result["reason"] == "reauth_successful"
        assert api_cls.call_args.kwargs["password"] == "NEWPASSWORD"
        assert api_cls.call_args.kwargs["pincode"] == "8642"
        updated = flow.hass.config_entries.async_update_entry.call_args.kwargs
        assert updated["data"] == {
            **original_data,
            CONF_PASSWORD: "NEWPASSWORD",
            CONF_PIN_CODE: "8642",
            CONF_API_KEY: "NEWAPIKEY",
            CONF_SECRET_KEY: "NEWSECRETKEY",
        }

    async def test_new_password_is_saved_when_the_key_still_works(self):
        """No key is created, but the corrected password is kept."""
        flow, entry, api_cls, api = TestReauthMissingApiKey.make_flow()
        original_data = dict(entry.data)
        api.get_systems.return_value = [
            SimpleNamespace(serial_id=ACCOUNT.serial_id, api_keys=["OLDAPIKEY"])
        ]
        TestReauthMissingApiKey.add_signed_client(api_cls)

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm(
                {CONF_PASSWORD: "NEWPASSWORD"}
            )

        assert result["reason"] == "reauth_successful"
        api.try_connection.assert_not_awaited()
        updated = flow.hass.config_entries.async_update_entry.call_args.kwargs
        assert updated["data"] == {**original_data, CONF_PASSWORD: "NEWPASSWORD"}

    async def test_malformed_pin_is_refused_before_any_call(self):
        """A PIN that is not only digits never reaches Diagral."""
        flow, _, api_cls, _ = TestReauthMissingApiKey.make_flow()

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm({CONF_PIN_CODE: "12a4"})

        assert result["errors"] == {CONF_PIN_CODE: "invalid_pin"}
        api_cls.assert_not_called()

    @pytest.mark.parametrize("language", ["en", "fr"])
    def test_fields_are_translated(self, language):
        """Both fields are named and say that empty keeps the stored value."""
        step = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )["config"]["step"]["reauth_confirm"]
        assert set(step["data"]) == {CONF_PASSWORD, CONF_PIN_CODE}
        assert set(step["data_description"]) == {CONF_PASSWORD, CONF_PIN_CODE}

    async def test_secrets_are_never_sent_back_to_the_form(self):
        """After an error, the typed password and PIN are not shown again."""
        flow, _, api_cls, api = TestReauthMissingApiKey.make_flow()
        api.get_systems.side_effect = AuthenticationError("Account refused")

        with patch("custom_components.diagral.config_flow.DiagralAPI", api_cls):
            result = await flow.async_step_reauth_confirm(
                {CONF_PASSWORD: "TYPEDPASSWORD", CONF_PIN_CODE: "8642"}
            )

        assert result["errors"] == {CONF_PASSWORD: "reauth_invalid_auth"}
        assert "TYPEDPASSWORD" not in str(result)
        assert "8642" not in str(result)


def _flow_strings(pattern: str) -> set[str]:
    """Return the strings the config flow passes as abort reasons or errors."""
    source = inspect.getsource(DiagralConfigFlow)
    return set(re.findall(pattern, source))


class TestFlowStringsAreTranslated:
    """Every abort reason and error the config flow can show has a translation."""

    # async_update_reload_and_abort uses it by default when the flow is a reauth
    IMPLICIT_ABORT_REASONS = frozenset({"reauth_successful"})

    @pytest.mark.parametrize("language", ["en", "fr"])
    def test_every_abort_reason_is_translated(self, language):
        """An untranslated reason would show its raw key in the frontend."""
        reasons = _flow_strings(r'reason="(\w+)"') | self.IMPLICIT_ABORT_REASONS
        translations = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )
        missing = reasons - set(translations["config"]["abort"])
        assert not missing

    @pytest.mark.parametrize("language", ["en", "fr"])
    def test_every_error_is_translated(self, language):
        """Every error key put in a form is translated."""
        errors = _flow_strings(r'errors\[[^\]]+\] = "(\w+)"')
        assert errors
        translations = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )
        missing = errors - set(translations["config"]["error"])
        assert not missing


class TestReconfigureMenu:
    """Reconfiguring offers the credentials form or renewing the API key."""

    async def test_reconfigure_opens_a_menu(self):
        """The first reconfigure step is a menu, not the credentials form."""
        flow, _ = make_step("reconfigure_credentials")

        result = await flow.async_step_reconfigure()

        assert result["type"] == "menu"
        assert result["step_id"] == "reconfigure"
        assert result["menu_options"] == [
            "reconfigure_credentials",
            "renew_api_key",
            "manage_api_keys",
        ]

    @pytest.mark.parametrize("language", ["en", "fr"])
    def test_menu_and_steps_are_translated(self, language):
        """Every menu option and the renewal step have their texts."""
        steps = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )["config"]["step"]
        options = steps["reconfigure"]["menu_options"]
        assert set(options) == {
            "reconfigure_credentials",
            "renew_api_key",
            "manage_api_keys",
        }
        assert set(steps["reconfigure"]["menu_option_descriptions"]) == set(options)
        assert steps["reconfigure_credentials"]["data"][CONF_PIN_CODE]
        assert steps["renew_api_key"]["description"]
        assert steps["manage_api_keys"]["data"]["api_keys"]
        assert steps["manage_api_keys"]["data"]["all_others"]
        assert steps["manage_api_keys_confirm"]["description"]

    @pytest.mark.parametrize("language", ["en", "fr"])
    def test_deleted_key_counts_read_right_for_one_key(self, language):
        """A number before a plural noun reads "1 API keys": counts come after."""
        config = json.loads(
            (TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8")
        )["config"]
        texts = [
            *config["step"]["manage_api_keys_confirm"].values(),
            config["abort"]["api_keys_deleted"],
            config["abort"]["api_keys_partially_deleted"],
        ]
        assert not [text for text in texts if re.search(r"\{\w+\} \w", text)]


class TestRenewApiKeyStep:
    """The renewal step asks for confirmation, then renews the entry's key."""

    @staticmethod
    def make_flow() -> tuple[DiagralConfigFlow, MagicMock]:
        """Return a reconfigure flow bound to one entry."""
        flow, _ = make_step("reconfigure_credentials")
        entry = flow.hass.config_entries.async_get_entry.return_value
        return flow, entry

    async def test_opening_asks_for_confirmation_only(self):
        """No field and no key is created before the user confirms."""
        flow, _ = self.make_flow()
        renew = AsyncMock()

        with patch("custom_components.diagral.config_flow.async_renew_api_key", renew):
            result = await flow.async_step_renew_api_key()

        assert result["type"] == "form"
        assert result["step_id"] == "renew_api_key"
        assert form_fields(result) == set()
        renew.assert_not_awaited()

    async def test_confirming_renews_the_key_of_this_entry(self):
        """Confirmation renews the key and ends the flow."""
        flow, entry = self.make_flow()
        renew = AsyncMock()

        with patch("custom_components.diagral.config_flow.async_renew_api_key", renew):
            result = await flow.async_step_renew_api_key({})

        renew.assert_awaited_once_with(flow.hass, entry)
        assert result["type"] == "abort"
        assert result["reason"] == "api_key_renewed"

    @pytest.mark.parametrize(
        ("error", "key"),
        [
            (PinCodeError("refused", status_code=401), "renew_pin_refused"),
            (AuthenticationError("refused", status_code=401), "invalid_auth"),
            (DiagralAPIError("down"), "cannot_connect"),
            (RuntimeError("bug"), "unknown"),
        ],
        ids=["pin-refused", "account-refused", "cloud-error", "unexpected"],
    )
    async def test_failure_stays_on_the_step_with_an_error(self, error, key):
        """A failed renewal explains why and lets the user try again."""
        flow, _ = self.make_flow()

        with patch(
            "custom_components.diagral.config_flow.async_renew_api_key",
            AsyncMock(side_effect=error),
        ):
            result = await flow.async_step_renew_api_key({})

        assert result["type"] == "form"
        assert result["step_id"] == "renew_api_key"
        assert result["errors"] == {"base": key}


LISTED_KEYS = ["OTHERKEYAAAA1111", "CURRENTKEY9999", "OTHERKEYBBBB2222"]


class TestRenewStepClock:
    """A far clock is named on the renewal step, with its offset."""

    async def test_far_clock_error_shows_the_offset(self):
        """The error says the clock is the cause and by how much."""
        flow, _ = TestRenewApiKeyStep.make_flow()

        with patch(
            "custom_components.diagral.config_flow.async_renew_api_key",
            AsyncMock(side_effect=ClockOffsetError(42.0)),
        ):
            result = await flow.async_step_renew_api_key({})

        assert result["errors"] == {"base": "clock_offset"}
        assert result["description_placeholders"] == {"clock_offset": "+42 s"}

    @pytest.mark.parametrize(
        ("raised", "error"),
        [(ClockOffsetError(None), "clock_refused"), (AccessLostError(), "access_lost")],
        ids=["clock-refused", "access-lost"],
    )
    async def test_known_refusal_is_named(self, raised, error):
        """No offset to show: Diagral's reason alone says what to fix."""
        flow, _ = TestRenewApiKeyStep.make_flow()

        with patch(
            "custom_components.diagral.config_flow.async_renew_api_key",
            AsyncMock(side_effect=raised),
        ):
            result = await flow.async_step_renew_api_key({})

        assert result["errors"] == {"base": error}
        assert result["description_placeholders"] is None


class TestManageApiKeys:
    """The user picks keys of the central to delete, never the entry's own."""

    @staticmethod
    def make_flow(
        listed: list[str] | None = None,
    ) -> tuple[DiagralConfigFlow, MagicMock]:
        """Return a reconfigure flow whose entry runs with CURRENTKEY9999."""
        flow, _ = make_step("reconfigure_credentials")
        entry = flow.hass.config_entries.async_get_entry.return_value
        entry.data = {**entry.data, CONF_API_KEY: "CURRENTKEY9999"}
        flow._listing = AsyncMock(
            return_value=list(LISTED_KEYS if listed is None else listed)
        )
        return flow, entry

    async def open(self, flow: DiagralConfigFlow) -> dict:
        """Open the key list step."""
        with patch(
            "custom_components.diagral.config_flow.async_list_api_keys", flow._listing
        ):
            return await flow.async_step_manage_api_keys()

    @staticmethod
    def offered(result: dict) -> dict[str, str]:
        """Return the choices the key list offers, value to label."""
        options = result["data_schema"].schema["api_keys"].config["options"]
        return {option["value"]: option["label"] for option in options}

    async def test_lists_the_other_keys_masked(self):
        """Only the other keys can be ticked, shown by their last characters."""
        flow, _ = self.make_flow()

        result = await self.open(flow)

        assert result["type"] == "form"
        assert result["step_id"] == "manage_api_keys"
        labels = list(self.offered(result).values())
        assert labels == ["#1 · …1111", "#2 · …2222"]
        assert result["description_placeholders"]["current_key"] == "…9999"
        assert result["description_placeholders"]["count"] == "3"

    async def test_the_browser_never_receives_a_key(self):
        """Choice values are positions, so no key leaves Home Assistant."""
        flow, _ = self.make_flow()

        result = await self.open(flow)

        for key in LISTED_KEYS:
            assert key not in str(result)

    async def test_no_other_key_ends_the_flow(self):
        """With only the entry's key, there is nothing to clean up."""
        flow, _ = self.make_flow(["CURRENTKEY9999"])

        result = await self.open(flow)

        assert result["type"] == "abort"
        assert result["reason"] == "no_other_api_keys"

    async def test_unlisted_current_key_is_flagged(self):
        """If the entry's key is gone, the user is told to renew it first."""
        flow, _ = self.make_flow(["OTHERKEYAAAA1111"])

        result = await self.open(flow)

        assert result["errors"] == {"base": "current_key_not_listed"}
        assert list(self.offered(result).values()) == ["#1 · …1111"]

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (AuthenticationError("refused", status_code=401), "invalid_auth"),
            (DiagralAPIError("down"), "cannot_connect"),
        ],
        ids=["account-refused", "cloud-error"],
    )
    async def test_listing_failure_ends_the_flow(self, error, reason):
        """No list, no choice: the flow stops with the reason."""
        flow, _ = self.make_flow()
        flow._listing.side_effect = error

        result = await self.open(flow)

        assert result["type"] == "abort"
        assert result["reason"] == reason

    async def test_nothing_ticked_is_refused(self):
        """Submitting without any key asks the user to choose."""
        flow, _ = self.make_flow()
        await self.open(flow)

        result = await flow.async_step_manage_api_keys(
            {"api_keys": [], "all_others": False}
        )

        assert result["errors"] == {"base": "no_api_key_selected"}

    @pytest.mark.parametrize(
        ("user_input", "expected"),
        [
            ({"api_keys": ["1"], "all_others": False}, ["OTHERKEYBBBB2222"]),
            (
                {"api_keys": [], "all_others": True},
                ["OTHERKEYAAAA1111", "OTHERKEYBBBB2222"],
            ),
        ],
        ids=["ticked", "all-others"],
    )
    async def test_confirmation_comes_before_any_deletion(self, user_input, expected):
        """The choice leads to a warning; deleting waits for the confirmation."""
        flow, entry = self.make_flow()
        await self.open(flow)
        delete = AsyncMock(return_value=0)

        with patch(
            "custom_components.diagral.config_flow.async_delete_api_keys", delete
        ):
            result = await flow.async_step_manage_api_keys(user_input)
            assert result["step_id"] == "manage_api_keys_confirm"
            assert result["description_placeholders"]["count"] == str(len(expected))
            delete.assert_not_awaited()

            result = await flow.async_step_manage_api_keys_confirm({})

        delete.assert_awaited_once_with(flow.hass, entry, expected)
        assert result["type"] == "abort"
        assert result["reason"] == "api_keys_deleted"

    async def test_partial_failure_is_reported(self):
        """Keys that could not be deleted are counted in the outcome."""
        flow, _ = self.make_flow()
        await self.open(flow)
        await flow.async_step_manage_api_keys({"api_keys": [], "all_others": True})

        with patch(
            "custom_components.diagral.config_flow.async_delete_api_keys",
            AsyncMock(return_value=1),
        ):
            result = await flow.async_step_manage_api_keys_confirm({})

        assert result["reason"] == "api_keys_partially_deleted"
        assert result["description_placeholders"] == {"deleted": "1", "failed": "1"}
