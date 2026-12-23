"""Tests for auth_failures.py — the repair for a lasting HTTP 401."""

from datetime import UTC, datetime, timedelta
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.diagral.auth_failures import (
    auth_failure_cause,
    clear_auth_failures,
    format_clock_offset,
    read_clock_offset,
    record_auth_failure,
)
from custom_components.diagral.const import (
    AUTH_FAILURE_MIN_DURATION,
    AUTH_FAILURE_THRESHOLD,
    CLOCK_OFFSET_THRESHOLD,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ISSUE_AUTH_FAILURE,
    ISSUE_AUTH_FAILURE_ACCESS,
    ISSUE_AUTH_FAILURE_CLOCK,
    ISSUE_AUTH_FAILURE_CLOCK_REFUSED,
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


def record_at(
    hass: MagicMock,
    *moments: datetime,
    clock_offset: float | None = None,
    detail: str | None = None,
) -> None:
    """Record one refused update at each moment."""
    for moment in moments:
        with patch(
            "custom_components.diagral.auth_failures.dt_util.utcnow",
            return_value=moment,
        ):
            record_auth_failure(hass, ENTRY, clock_offset, detail)


def make_hass() -> MagicMock:
    """Return a Home Assistant whose data is a real dictionary."""
    hass = MagicMock()
    hass.data = {}
    return hass


class TestRecordAuthFailure:
    """The repair waits for refusals that are both repeated and lasting."""

    def test_threshold_and_duration_are_the_agreed_ones(self):
        """Three refusals, so three scheduled polls: about ten minutes."""
        assert AUTH_FAILURE_THRESHOLD == 3
        assert timedelta(minutes=9) == AUTH_FAILURE_MIN_DURATION

    def test_three_scheduled_polls_raise_it_despite_jitter(self, ir):
        """Polls 5 min apart land a few ms early: the third must still raise it."""
        hass = make_hass()
        early = timedelta(milliseconds=400)

        record_at(
            hass,
            START,
            START + timedelta(seconds=DEFAULT_SCAN_INTERVAL) - early,
            START + timedelta(seconds=2 * DEFAULT_SCAN_INTERVAL) - early,
        )

        ir.async_create_issue.assert_called_once()

    def test_fewer_refusals_raise_nothing(self, ir):
        """Two refusals, however far apart, are not enough."""
        hass = make_hass()

        record_at(hass, START, START + timedelta(hours=1))

        ir.async_create_issue.assert_not_called()

    def test_quick_refusals_raise_nothing(self, ir):
        """Setup retries refuse three times in seconds: wait for the duration."""
        hass = make_hass()

        record_at(
            hass,
            START,
            START + timedelta(seconds=5),
            START + AUTH_FAILURE_MIN_DURATION - timedelta(seconds=1),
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
        "clock_offset",
        "clock_refused",
        "access_lost",
        "invalid_auth",
        "cannot_connect",
    }
    assert fix_flow["abort"]["entry_removed"]
    # Repairs without a fix flow: the issue itself says what to do
    for cause in (ISSUE_AUTH_FAILURE_CLOCK_REFUSED, ISSUE_AUTH_FAILURE_ACCESS):
        assert "{entry_title}" in translations["issues"][cause]["title"]
        assert translations["issues"][cause]["description"]


LASTING = (START, START + timedelta(minutes=5), START + timedelta(minutes=10))


class TestClockOffset:
    """A host clock far from Diagral's is named as the cause."""

    def test_threshold_is_the_agreed_one(self):
        """Ten seconds: far above the 2 s accuracy, far below any sane window."""
        assert CLOCK_OFFSET_THRESHOLD == 10

    @pytest.mark.parametrize(
        ("offset", "shown"),
        [(42.4, "+42 s"), (-30.6, "-31 s"), (10.0, "+10 s")],
        ids=["ahead", "behind", "at-threshold"],
    )
    def test_far_clock_raises_the_clock_repair(self, ir, offset, shown):
        """The repair names the offset and offers no renewal: it would not help."""
        hass = make_hass()

        record_at(hass, *LASTING, clock_offset=offset)

        kwargs = ir.async_create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "auth_failure_clock"
        assert kwargs["is_fixable"] is False
        assert kwargs["translation_placeholders"] == {
            "entry_title": ENTRY.title,
            "clock_offset": shown,
        }

    @pytest.mark.parametrize(
        "offset", [None, 9.9, -2.0], ids=["unknown", "near", "small"]
    )
    def test_close_or_unknown_clock_keeps_the_renewal_repair(self, ir, offset):
        """Unknown is not "fine", but nothing points at the clock either."""
        hass = make_hass()

        record_at(hass, *LASTING, clock_offset=offset)

        kwargs = ir.async_create_issue.call_args.kwargs
        assert kwargs["translation_key"] == ISSUE_AUTH_FAILURE
        assert kwargs["is_fixable"] is True

    @pytest.mark.parametrize(
        ("api", "expected"),
        [
            (SimpleNamespace(clock_offset=1.5), 1.5),
            (SimpleNamespace(clock_offset=None), None),
            (SimpleNamespace(), None),
            (MagicMock(), None),
        ],
        ids=["measured", "not-yet", "older-pydiagral", "not-a-number"],
    )
    def test_reading_the_offset_tolerates_any_client(self, api, expected):
        """Pydiagral before clock_offset, or a mock, reads as unknown."""
        assert read_clock_offset(api) == expected

    def test_format_shows_the_sign(self):
        """Positive is ahead of Diagral, negative behind."""
        assert format_clock_offset(3.2) == "+3 s"
        assert format_clock_offset(-3.7) == "-4 s"


CLOCK_REFUSED = "Timestamp is too old or invalid"
ACCESS_LOST = "Invalid API key for this system"


class TestRefusalReason:
    """Diagral's reason for a 401 picks the repair."""

    @pytest.mark.parametrize(
        ("offset", "detail", "cause"),
        [
            (None, None, ISSUE_AUTH_FAILURE),
            (42.0, None, ISSUE_AUTH_FAILURE_CLOCK),
            (42.0, CLOCK_REFUSED, ISSUE_AUTH_FAILURE_CLOCK),
            (1.0, CLOCK_REFUSED, ISSUE_AUTH_FAILURE_CLOCK_REFUSED),
            (None, CLOCK_REFUSED, ISSUE_AUTH_FAILURE_CLOCK_REFUSED),
            (42.0, ACCESS_LOST, ISSUE_AUTH_FAILURE_ACCESS),
            (None, "Something else", ISSUE_AUTH_FAILURE),
        ],
        ids=[
            "no-reason",
            "far-clock",
            "far-clock-said",
            "close-clock-said",
            "unmeasured-clock-said",
            "access-lost-wins",
            "unknown-reason",
        ],
    )
    def test_cause(self, offset, detail, cause):
        """A lost access wins: no clock fix would restore it."""
        assert auth_failure_cause(offset, detail) == cause

    @pytest.mark.parametrize(
        ("detail", "cause"),
        [
            (CLOCK_REFUSED, ISSUE_AUTH_FAILURE_CLOCK_REFUSED),
            (ACCESS_LOST, ISSUE_AUTH_FAILURE_ACCESS),
        ],
        ids=["clock-refused", "access-lost"],
    )
    def test_reason_raises_its_repair_without_renewal(self, ir, detail, cause):
        """A new key would be refused as well: no fix flow is offered."""
        hass = make_hass()

        record_at(hass, *LASTING, detail=detail)

        kwargs = ir.async_create_issue.call_args.kwargs
        assert kwargs["translation_key"] == cause
        assert kwargs["is_fixable"] is False
        assert kwargs["translation_placeholders"] == {"entry_title": ENTRY.title}


@pytest.mark.parametrize("language", ["en", "fr"])
def test_clock_repair_is_translated(language):
    """The clock variant says the offset and has no fix flow."""
    issues = json.loads(
        (
            pathlib.Path(__file__).parent.parent / "translations" / f"{language}.json"
        ).read_text(encoding="utf-8")
    )["issues"]
    issue = issues["auth_failure_clock"]
    assert "{entry_title}" in issue["title"]
    assert "{clock_offset}" in issue["description"]
    assert "fix_flow" not in issue
    assert (
        "{clock_offset}"
        in issues[ISSUE_AUTH_FAILURE]["fix_flow"]["error"]["clock_offset"]
    )
