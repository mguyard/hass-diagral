"""Every message the integration raises has its text in both languages."""

import json
import pathlib
import re

from custom_components.diagral.const import (
    ISSUE_WEBHOOK_NO_URL,
    ISSUE_WEBHOOK_REGISTRATION_FAILED,
    ISSUE_WEBHOOK_REGISTRATION_REFUSED,
)
import pytest

PACKAGE = pathlib.Path(__file__).parent.parent
# Modules that raise translated errors: their literal keys name an exception text
RAISING_MODULES = ("__init__.py", "alarm_control_panel.py")
# Keys given through a constant or a variable rather than a literal
KEYS_BY_CONSTANT = {
    ISSUE_WEBHOOK_NO_URL: set(),
    ISSUE_WEBHOOK_REGISTRATION_FAILED: set(),
    ISSUE_WEBHOOK_REGISTRATION_REFUSED: {"refusal"},
}


def literal_keys() -> set[str]:
    """Return the literal exception translation keys of the raising modules."""
    keys: set[str] = set()
    for module in RAISING_MODULES:
        source = (PACKAGE / module).read_text(encoding="utf-8")
        keys |= set(re.findall(r'translation_key="([a-z_]+)"', source))
    return keys


def exceptions(language: str) -> dict:
    """Return the exception texts of one language."""
    path = PACKAGE / "translations" / f"{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))["exceptions"]


def test_literal_keys_are_found():
    """The scan sees the keys of this change, so it checks something."""
    assert {"system_busy", "pin_refused", "invalid_configuration"} <= literal_keys()


@pytest.mark.parametrize("language", ["en", "fr"])
def test_every_raised_error_is_translated(language):
    """A missing text shows the raw key to the user."""
    texts = exceptions(language)
    for key in literal_keys() | set(KEYS_BY_CONSTANT):
        assert texts[key]["message"], key


@pytest.mark.parametrize("language", ["en", "fr"])
def test_placeholders_are_used(language):
    """A placeholder the code fills must appear in the text, and no other."""
    texts = exceptions(language)
    for key, placeholders in KEYS_BY_CONSTANT.items():
        assert set(re.findall(r"{(\w+)}", texts[key]["message"])) == placeholders


@pytest.mark.parametrize("language", ["en", "fr"])
def test_refused_webhook_repair_names_the_reason(language):
    """The repair says Diagral's reason and can be retried like the failed one."""
    path = PACKAGE / "translations" / f"{language}.json"
    issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
    refused = issues[ISSUE_WEBHOOK_REGISTRATION_REFUSED]
    failed = issues[ISSUE_WEBHOOK_REGISTRATION_FAILED]
    assert "{entry_title}" in refused["title"]
    assert "{refusal}" in refused["fix_flow"]["step"]["confirm"]["description"]
    assert set(refused["fix_flow"]["abort"]) == set(failed["fix_flow"]["abort"])
