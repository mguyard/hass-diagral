"""Raise a repair when Diagral keeps refusing an entry's credentials."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    AUTH_FAILURE_MIN_DURATION,
    AUTH_FAILURE_THRESHOLD,
    CLOCK_OFFSET_THRESHOLD,
    DETAIL_ACCESS_LOST,
    DETAIL_CLOCK_REFUSED,
    DOMAIN,
    ISSUE_AUTH_FAILURE,
    ISSUE_AUTH_FAILURE_ACCESS,
    ISSUE_AUTH_FAILURE_CLOCK,
    ISSUE_AUTH_FAILURE_CLOCK_REFUSED,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Streaks outlive the coordinator: a refused first refresh makes Home Assistant
# retry the setup with a new one. They live in memory, as the issue does.
DATA_AUTH_FAILURES = f"{DOMAIN}_auth_failures"


@dataclass
class AuthFailureStreak:
    """Refused updates in a row for one entry, since the first of them."""

    since: datetime
    count: int = 0
    reported: bool = False


def _issue_id(entry_id: str) -> str:
    return f"{ISSUE_AUTH_FAILURE}_{entry_id}"


def read_clock_offset(api: Any) -> float | None:
    """Return the clock offset pydiagral measured, or None when unknown.

    Seconds the local clock runs ahead of Diagral's, negative when behind. None
    too with a pydiagral that does not measure it yet.
    """
    offset = getattr(api, "clock_offset", None)
    if isinstance(offset, bool) or not isinstance(offset, int | float):
        return None
    return float(offset)


def clock_is_off(offset: float | None) -> bool:
    """Tell whether a measured offset is large enough to explain a 401."""
    return offset is not None and abs(offset) >= CLOCK_OFFSET_THRESHOLD


def format_clock_offset(offset: float) -> str:
    """Show an offset with its sign: positive is ahead of Diagral."""
    return f"{offset:+.0f} s"


def auth_failure_cause(clock_offset: float | None, detail: str | None) -> str:
    """Return the repair that explains a refused update.

    Only a key Diagral no longer accepts is fixed by renewing it: a lost access
    or a wrong clock would refuse the new key as well.
    """
    if detail == DETAIL_ACCESS_LOST:
        return ISSUE_AUTH_FAILURE_ACCESS
    if clock_is_off(clock_offset):
        return ISSUE_AUTH_FAILURE_CLOCK
    if detail == DETAIL_CLOCK_REFUSED:
        return ISSUE_AUTH_FAILURE_CLOCK_REFUSED
    return ISSUE_AUTH_FAILURE


@callback
def record_auth_failure(
    hass: HomeAssistant,
    entry: ConfigEntry,
    clock_offset: float | None = None,
    detail: str | None = None,
) -> None:
    """Count a refused update and raise the repair once refusals last.

    `detail` is the reason Diagral gave, as pydiagral keeps it.
    """
    now = dt_util.utcnow()
    streaks: dict[str, AuthFailureStreak] = hass.data.setdefault(DATA_AUTH_FAILURES, {})
    streak = streaks.setdefault(entry.entry_id, AuthFailureStreak(since=now))
    streak.count += 1
    if (
        streak.count < AUTH_FAILURE_THRESHOLD
        or now - streak.since < AUTH_FAILURE_MIN_DURATION
    ):
        return

    cause = auth_failure_cause(clock_offset, detail)
    placeholders = {"entry_title": entry.title}
    if cause == ISSUE_AUTH_FAILURE_CLOCK:
        placeholders["clock_offset"] = format_clock_offset(clock_offset)
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry.entry_id),
        is_fixable=cause == ISSUE_AUTH_FAILURE,
        # The streak is in memory: after a restart, both start over
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=cause,
        translation_placeholders=placeholders,
        data={"entry_id": entry.entry_id},
    )
    if not streak.reported:
        streak.reported = True
        _LOGGER.warning(
            "Diagral refused %s %d times in a row with HTTP 401 (%s, host clock "
            "offset: %s); see the repair",
            entry.title,
            streak.count,
            cause,
            format_clock_offset(clock_offset)
            if clock_offset is not None
            else "unknown",
        )


@callback
def clear_auth_failures(hass: HomeAssistant, entry_id: str) -> None:
    """End an entry's streak of refusals and withdraw its repair."""
    streaks: dict[str, AuthFailureStreak] | None = hass.data.get(DATA_AUTH_FAILURES)
    if not streaks or streaks.pop(entry_id, None) is None:
        return
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id))
