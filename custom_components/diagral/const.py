"""Constants for the Diagral integration."""

from datetime import timedelta

DOMAIN = "diagral"
BRAND = "Diagral"
# Bus event fired for every webhook; a public contract used in automations
DIAGRAL_EVENT = "DIAGRAL_EVENT"
# Dispatcher signals of a webhook: the global one is kept for existing listeners,
# the entities of an entry only listen to their own central.
WEBHOOK_SIGNAL = "signal-" + DOMAIN + "-webhook-{alarm_type}"
ENTRY_WEBHOOK_SIGNAL = "signal-" + DOMAIN + "-{entry_id}-webhook-{alarm_type}"

CONFIG_VERSION = 2
CONFIG_MINOR_VERSION = 1

CONF_SERIAL_ID = "serial_id"
CONF_PIN_CODE = "pin_code"
CONF_API_KEY = "api_key"
CONF_SECRET_KEY = "secret_key"
# SHA-256 of the webhook URL this entry registered, to recognise its subscription
CONF_WEBHOOK_URL_HASH = "webhook_url_hash"
CONF_ALARMPANEL_ACTIONTYPE_CODE = "alarmpanel_actiontype_code"
CONF_ALARMPANEL_ACTIONTYPE_CODE_OPTIONS = [
    "never",
    "disarm",
    "always",
]
CONF_ALARMPANEL_CODE = "alarmpanel_code"
ALARMPANEL_CODE_MIN_LENGTH = 4

# Diagral alert codes that mean an intrusion:
# 1130 INTRUSION, 1139 INTRUSION-CONFIRMED, 1141 PREALARM-CONFIRMED
ALARM_INTRUSION_CODES = frozenset({1130, 1139, 1141})

DEFAULT_SCAN_INTERVAL = 300
# A transient read failure is retried with a longer deadline, after a longer
# pause, and the whole refresh never runs into the next poll.
READ_ATTEMPT_TIMEOUTS = (30, 45, 60)
READ_RETRY_PAUSES = (5, 10)
READ_RETRY_BUDGET = DEFAULT_SCAN_INTERVAL // 2
HTTP_SERVER_ERROR = 500
# pydiagral's per-request ceiling: a caller can shorten a deadline, never extend it.
DIAGRAL_REQUEST_TIMEOUT = max(READ_ATTEMPT_TIMEOUTS)
# Stated rather than left to pydiagral's default: only DIAGRAL is supported.
DIAGRAL_VENDOR = "DIAGRAL"
# A user is waiting on these calls: Diagral stalls now and then, so fail fast.
INTERACTIVE_REQUEST_TIMEOUT = 10
# Anomalies are secondary: a stalled read must not hold the alarm state back
ANOMALIES_READ_TIMEOUT = 20
LIST_SERIALS_ATTEMPTS = 2

SERIAL_GUIDE_URL = "https://docs.page/mguyard/hass-diagral/integration/setup#finding-your-system-serial-id"
SERIAL_IMAGE_URL = "https://raw.githubusercontent.com/mguyard/pydiagral/main/docs/how-to-find-diagral-serial.png"

# The ping only tells whether the cloud answers: it must not hold the refresh.
PING_TIMEOUT = 10

# A hung cloud must not hold the diagnostics download for a full request timeout.
DIAGNOSTICS_CLOUD_TIMEOUT = 10

HA_CLOUD_DOMAIN = ".nabu.casa"

# Diagral system statuses, as `SystemStatus.status` reports them in lower case
STATUS_OFF = "off"
STATUS_GROUP = "group"
STATUS_TEMPO_GROUP = "tempo_group"
STATUS_PRESENCE = "presence"
# A command is never resent: past this deadline, one status read decides.
COMMAND_TIMEOUT = 30

SERVICE_ARM_GROUP = "arm_groups"
SERVICE_DISARMGROUP = "disarm_groups"
SERVICE_REGISTER_WEBHOOK = "register_webhook"
SERVICE_UNREGISTER_WEBHOOK = "unregister_webhook"

INPUT_GROUPS = "group_ids"

ISSUE_WEBHOOK_OWNED_ELSEWHERE = "webhook_owned_elsewhere"
ISSUE_WEBHOOK_REGISTRATION_FAILED = "webhook_registration_failed"
# Its wording when Diagral says why it refused the URL, shown to the user
ISSUE_WEBHOOK_REGISTRATION_REFUSED = "webhook_registration_refused"
ISSUE_WEBHOOK_NO_URL = "webhook_no_url"
WEBHOOK_ISSUES = (
    ISSUE_WEBHOOK_OWNED_ELSEWHERE,
    ISSUE_WEBHOOK_REGISTRATION_FAILED,
    ISSUE_WEBHOOK_NO_URL,
)
# Diagral kept refusing the entry's credentials with HTTP 401
ISSUE_AUTH_FAILURE = "auth_failure"
# Every repair issue of an entry, deleted when the entry is disabled or removed
ENTRY_ISSUES = (*WEBHOOK_ISSUES, ISSUE_AUTH_FAILURE)
# The lasting-401 repair needs this many refused updates in a row, the first at
# least this long ago, so setup retries a few seconds apart do not raise it. The
# minute of margin lets scheduled polls that land a few ms early still reach it.
AUTH_FAILURE_THRESHOLD = 3
AUTH_FAILURE_MIN_DURATION = timedelta(
    seconds=DEFAULT_SCAN_INTERVAL * (AUTH_FAILURE_THRESHOLD - 1)
) - timedelta(minutes=1)
# The same repair when the host clock is this many seconds or more from Diagral's:
# a request dated out of Diagral's window gets the same 401. pydiagral measures the
# offset to about 2 s; a host kept on time by NTP is off by milliseconds.
ISSUE_AUTH_FAILURE_CLOCK = "auth_failure_clock"
CLOCK_OFFSET_THRESHOLD = 10
# Diagral said the request time is refused, but the offset was not measured as large
ISSUE_AUTH_FAILURE_CLOCK_REFUSED = "auth_failure_clock_refused"
# Diagral said the account that created the key lost access to the central
ISSUE_AUTH_FAILURE_ACCESS = "auth_failure_access"

# Messages Diagral gives with a refusal, as pydiagral keeps them in `detail`
DETAIL_NO_SUBSCRIPTION = "No subscription found for"
DETAIL_CLOCK_REFUSED = "Timestamp is too old or invalid"
DETAIL_ACCESS_LOST = "Invalid API key for this system"
# Diagral knows the central is offline; its 503 before noticing may be a cloud fault
DETAIL_CENTRAL_OFFLINE = "could not establish connection to system"
# Every reason Diagral gives for refusing a webhook URL starts with this
WEBHOOK_REFUSAL_PREFIX = "Webhook "

# State of an entry's webhook, reported by its diagnostic entities
WEBHOOK_CONNECTED = "connected"
WEBHOOK_OWNED_ELSEWHERE = "owned_elsewhere"
WEBHOOK_REGISTRATION_FAILED = "registration_failed"
WEBHOOK_NO_URL = "no_url"
WEBHOOK_UNREGISTERED = "unregistered"
WEBHOOK_STATUSES = (
    WEBHOOK_CONNECTED,
    WEBHOOK_OWNED_ELSEWHERE,
    WEBHOOK_REGISTRATION_FAILED,
    WEBHOOK_NO_URL,
    WEBHOOK_UNREGISTERED,
)
WEBHOOK_STATUS_OF_ISSUE = {
    ISSUE_WEBHOOK_REGISTRATION_FAILED: WEBHOOK_REGISTRATION_FAILED,
    ISSUE_WEBHOOK_NO_URL: WEBHOOK_NO_URL,
}
# A subscription can be taken over or deleted between restarts: check it hourly
WEBHOOK_CHECK_INTERVAL = 3600

# Notifications kept in memory for the diagnostics, with what was done with them
RECENT_WEBHOOKS_MAX = 20
WEBHOOK_PROCESSED = "processed"
WEBHOOK_IGNORED = "ignored"
WEBHOOK_FAILED = "failed"
WEBHOOK_INVALID_JSON = "invalid_json"
WEBHOOK_INVALID_PAYLOAD = "invalid_payload"
WEBHOOK_OTHER_CENTRAL = "other_central"
