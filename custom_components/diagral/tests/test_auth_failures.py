"""Tests for auth_failures.py — the repair for a lasting HTTP 401."""

from datetime import UTC, datetime, timedelta
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.diagral.auth_failures import (
    clear_auth_failures,
    record_auth_failure,
)
from custom_components.diagral.const import (
    AUTH_FAILURE_MIN_DURATION,
    AUTH_FAILURE_THRESHOLD,
    DOMAIN,
    ISSUE_AUTH_FAILURE,
)
import pytest

START = datetime(2026, 12, 22, 20, 0, tzinfo=UTC)
ENTRY = SimpleNamespace(entry_id="entry1", title="fake home (FAKECENTRAL01)")
ISSUE_ID = f"{ISSUE_AUTH_FAILURE}_entry1"


@pytest.fixture
def ir():
    """Replace the issue registry helpers."""
    with patch("custom_components.diagral.auth_failures.ir") as mock:
        yield mock


def record_at(hass: MagicMock, *moments: datetime) -> None:
    """Record one refused update at each moment."""
    for moment in moments:
        with patch(
            "custom_components.diagral.auth_failures.dt_util.utcnow",
            return_value=moment,
        ):
            record_auth_failure(hass, ENTRY)


def make_hass() -> MagicMock:
    """Return a Home Assistant whose data is a real dictionary."""
    hass = MagicMock()
    hass.data = {}
    return hass


class TestRecordAuthFailure:
    """The repair waits for refusals that are both repeated and lasting."""

    def test_threshold_and_duration_are_the_agreed_ones(self):
        """Three refusals over at least ten minutes, as decided."""
        assert AUTH_FAILURE_THRESHOLD == 3
        assert timedelta(minutes=10) == AUTH_FAILURE_MIN_DURATION

    def test_fewer_refusals_raise_nothing(self, ir):
        """Two refusals, however far apart, are not enough."""
        hass = make_hass()

        record_at(hass, START, START + timedelta(hours=1))

        ir.async_create_issue.assert_not_called()

    def test_quick_refusals_raise_nothing(self, ir):
        """Setup retries refuse three times in seconds: wait for the duration."""
        hass = make_hass()

        record_at(
            hass, START, START + timedelta(seconds=5), START + timedelta(minutes=9)
        )

        ir.async_create_issue.assert_not_called()

    def test_lasting_refusals_raise_a_fixable_repair(self, ir):
        """The third refusal ten minutes after the first raises the repair."""
        hass = make_hass()

        record_at(
            hass,
            START,
            START + timedelta(minutes=5),
            START + timedelta(minutes=10),
        )

        ir.async_create_issue.assert_called_once_with(
            hass,
            DOMAIN,
            ISSUE_ID,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_AUTH_FAILURE,
            translation_placeholders={"entry_title": ENTRY.title},
            data={"entry_id": "entry1"},
        )

    def test_the_repair_is_logged_once(self, ir, caplog):
        """Later refusals keep the repair without repeating the warning."""
        hass = make_hass()

        record_at(
            hass,
            *(START + timedelta(minutes=5 * step) for step in range(5)),
        )

        assert caplog.text.count("refused") == 1

    def test_streaks_are_counted_per_entry(self, ir):
        """Another entry's refusals do not count."""
        hass = make_hass()
        other = SimpleNamespace(entry_id="entry2", title="other (OTHER)")

        record_at(hass, START, START + timedelta(minutes=5))
        with patch(
            "custom_components.diagral.auth_failures.dt_util.utcnow",
            return_value=START + timedelta(minutes=10),
        ):
            record_auth_failure(hass, other)

        ir.async_create_issue.assert_not_called()


class TestClearAuthFailures:
    """A success or a reauthentication ends the streak and its repair."""

    def test_clearing_restarts_the_count(self, ir):
        """After a success, three new refusals are needed again."""
        hass = make_hass()
        record_at(hass, START, START + timedelta(minutes=5))

        clear_auth_failures(hass, "entry1")
        record_at(hass, START + timedelta(minutes=10))

        ir.async_create_issue.assert_not_called()
        ir.async_delete_issue.assert_called_once_with(hass, DOMAIN, ISSUE_ID)

    def test_nothing_to_clear_touches_nothing(self, ir):
        """Each successful update calls it: without a streak it does nothing."""
        hass = make_hass()

        clear_auth_failures(hass, "entry1")

        ir.async_delete_issue.assert_not_called()


@pytest.mark.parametrize("language", ["en", "fr"])
def test_repair_is_translated(language):
    """The repair, its form, errors and abort have their texts."""
    translations = json.loads(
        (
            pathlib.Path(__file__).parent.parent / "translations" / f"{language}.json"
        ).read_text(encoding="utf-8")
    )
    issue = translations["issues"][ISSUE_AUTH_FAILURE]
    assert "{entry_title}" in issue["title"]
    fix_flow = issue["fix_flow"]
    assert fix_flow["step"]["confirm"]["description"]
    assert set(fix_flow["error"]) == {
        "renew_pin_refused",
        "invalid_auth",
        "cannot_connect",
    }
    assert fix_flow["abort"]["entry_removed"]
