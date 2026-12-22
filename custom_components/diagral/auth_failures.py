"""Raise a repair when Diagral keeps refusing an entry's credentials."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    AUTH_FAILURE_MIN_DURATION,
    AUTH_FAILURE_THRESHOLD,
    DOMAIN,
    ISSUE_AUTH_FAILURE,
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


@callback
def record_auth_failure(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Count a refused update and raise the repair once refusals last."""
    now = dt_util.utcnow()
    streaks: dict[str, AuthFailureStreak] = hass.data.setdefault(DATA_AUTH_FAILURES, {})
    streak = streaks.setdefault(entry.entry_id, AuthFailureStreak(since=now))
    streak.count += 1
    if (
        streak.count < AUTH_FAILURE_THRESHOLD
        or now - streak.since < AUTH_FAILURE_MIN_DURATION
    ):
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry.entry_id),
        is_fixable=True,
        # The streak is in memory: after a restart, both start over
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_AUTH_FAILURE,
        translation_placeholders={"entry_title": entry.title},
        data={"entry_id": entry.entry_id},
    )
    if not streak.reported:
        streak.reported = True
        _LOGGER.warning(
            "Diagral refused %s %d times in a row with HTTP 401 while its API key "
            "is still listed; see the repair to renew the key",
            entry.title,
            streak.count,
        )


@callback
def clear_auth_failures(hass: HomeAssistant, entry_id: str) -> None:
    """End an entry's streak of refusals and withdraw its repair."""
    streaks: dict[str, AuthFailureStreak] | None = hass.data.get(DATA_AUTH_FAILURES)
    if not streaks or streaks.pop(entry_id, None) is None:
        return
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id))
