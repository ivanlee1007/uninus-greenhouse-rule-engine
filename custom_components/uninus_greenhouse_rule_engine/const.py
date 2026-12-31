"""Constants for the UNiNUS Greenhouse Rule Engine integration."""
from __future__ import annotations

import re

DOMAIN = "uninus_greenhouse_rule_engine"

# --- Storage / transport envelope ------------------------------------------
ENGINE_FORMAT = f"{DOMAIN}.rules"
ENGINE_VERSION = 1

# --- Condition model ---------------------------------------------------------
CONDITION_KINDS = ("compare", "band", "state", "attribute")
RULE_OPS = ("gt", "lt", "ge", "le", "eq", "ne")
STATE_OPS = ("eq", "ne")
RULE_LOGIC = ("all", "any")
BAND_ZONES = ("below", "in", "above")
MAX_CONDITION_DEPTH = 8

# --- Triggers / timing --------------------------------------------------------
TRIGGERS = ("level", "edge")
EDGE_DIRECTIONS = ("rising", "falling")
DEFAULT_RULE_COOLDOWN = 180

# --- Actions --------------------------------------------------------------------
ACTION_KINDS = (
    "cover_open", "cover_close", "cover_stop", "cover_set_position",
    "device_turn_on", "device_turn_off", "device_toggle",
    "shared_demand_on", "shared_demand_off",
    "service_call", "fire_event",
)
# Kinds that drive a physical entity: control-lane classification,
# cross-group exclusivity claims and max-runtime eligibility all key off this.
ACTUATION_KINDS = (
    "cover_open", "cover_close", "cover_stop", "cover_set_position",
    "device_turn_on", "device_turn_off", "device_toggle",
    "shared_demand_on", "shared_demand_off",
)
# Shared-demand kinds are multi-group BY DESIGN (M2-E aggregation; M4-D
# irrigation zones sharing one pump) — exempt from the one-target-one-group
# exclusivity gate that device/cover kinds are subject to.
SHARED_DEMAND_KINDS = ("shared_demand_on", "shared_demand_off")
# Actuation kinds that leave a target running ("on") vs. the ones that end
# a run — max-runtime tracking keys off these (the engine only cuts runs
# IT started; an observed stable OFF state also ends the tracking).
ON_KINDS = ("cover_open", "device_turn_on", "shared_demand_on")
OFF_KINDS = ("cover_close", "device_turn_off", "shared_demand_off")
# Episode-reset polarity (v0.12.0): kinds that ask for the target OPEN vs.
# the kinds that ask for it CLOSED. When a control-lane rule FIRES, the match
# episodes of same-group rules carrying the OPPOSITE polarity on OVERLAPPING
# drive targets are reset (since/fired_episode) — a rival rule physically
# interrupting the target must not leave a latched episode suppressing
# re-assertion (2026-12-31 production incident: a rain-close fire latched
# every zone-open episode shut for 17+ hours while its condition stayed true).
# Shared-demand kinds are EXCLUDED (multi-group aggregation routes separately
# and never resets device episodes); neutral kinds (cover_stop,
# cover_set_position, device_toggle) carry no polarity.
OPEN_REQUEST_KINDS = ("cover_open", "device_turn_on")
CLOSE_REQUEST_KINDS = ("cover_close", "device_turn_off")
# State-aware re-assertion (v0.13.0): the settled state each actuation kind
# expects on its target. Kinds absent from this map (cover_stop,
# cover_set_position, device_toggle, shared_demand_*) never re-assert.
EXPECTED_TARGET_STATE = {
    "cover_open": "open",
    "cover_close": "closed",
    "device_turn_on": "on",
    "device_turn_off": "off",
}
# Cover states meaning the target is already moving toward the request —
# the divergence check must not re-fire while a cover is in transit.
COVER_MOVING_STATES = ("opening", "closing")
ON_FAILURE_MODES = ("stop", "continue")
SOURCE_LOSS_POLICIES = ("hold", "stop", "alarm")

# Placeholders allowed inside service_call / fire_event string data.
PLACEHOLDER_KEYS = frozenset({
    "sensor", "value", "current", "threshold", "unit",
    "direction", "state", "rule", "group", "time",
})
PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# --- Id formats (same as the family nutrient-tank schema) ---------------------
ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
SERVICE_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
# Entity-group ids (v3 storage / action.group references) — same charset
# as rule-group ids so both surfaces share one format.
GROUP_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
EVENT_TYPE_RE = re.compile(r"^[a-z0-9_]+$")

# --- Evaluation safety -----------------------------------------------------------
# States that mean "no reading" — a condition over one never matches and a
# rule never drives (M8 safety rule, carried over).
NO_READING = (None, "", "unknown", "unavailable", "none")

# Threshold default bounds (M8 parity: wide when unset).
WIDE_MIN = -1000000.0
WIDE_MAX = 1000000.0
DEFAULT_STEP = 0.1

# --- Entry / config flow ------------------------------------------------------
CONF_NAME = "name"
DEFAULT_NAME = "溫室規則引擎"
# D5 (user decision 2026-12-21): entry-level actuation switch, stored in
# entry options, default OFF. M1 is the read path — the option is read and
# surfaced but gates nothing until M2's executor lands.
CONF_ACTUATION_ENABLED = "actuation_enabled"
# State-aware re-assertion: entry option, default OFF since v0.14.0 (user
# decision 2026-12-31 — the assertive behaviour is opt-in during the
# dual-control transition; v0.13.0 shipped default ON). When a control
# rule's condition keeps matching but its drive target sits in the settled
# WRONG state (manual/legacy intervention), the engine may re-fire that
# rule — gated by its own duration/cooldown — to restore the rule's intent.
# OFF restores the v0.12.0 episode-latch behavior exactly.
CONF_REASSERT_ENABLED = "reassert_enabled"

# Auto-backup (v0.5.0): periodic full-file snapshots of the engine storage
# payload to a config-relative directory, rotating the newest `keep` per
# entry. Degraded/partial storage is NEVER backed up (EngineStore guard).
CONF_BACKUP_ENABLED = "backup_enabled"
CONF_BACKUP_INTERVAL_MINUTES = "backup_interval_minutes"
CONF_BACKUP_KEEP = "backup_keep"
CONF_BACKUP_DIR = "backup_dir"
DEFAULT_BACKUP_INTERVAL_MINUTES = 360
DEFAULT_BACKUP_KEEP = 5
DEFAULT_BACKUP_DIR = "backups/uninus_greenhouse_rule_engine"


def clamp_int_option(value, default: int, lo: int, hi: int) -> int:
    """Clamp a user-entered int option into [lo, hi]; non-ints → default.

    Shared by the options flow (box-mode number widgets accept out-of-range
    typing) and the runtime properties (hand-edited options)."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))

# --- Runtime / events ---------------------------------------------------------
# Bus event fired for every rule fire (M8 parity: the audit trail is not
# gated by D5 — only device actuation is, and that lands in M2).
EVENT_RULE_FIRED = f"{DOMAIN}_rule_fired"
# A max-runtime cutoff fired (plan §4.4): the engine cut a run it started.
# Carries the same record shape as EVENT_RULE_FIRED plus a "cutoff" verdict.
EVENT_RULE_CUTOFF = f"{DOMAIN}_rule_cutoff"
# Shared-demand aggregate transition or suppression (M2-E, plan §4.4).
# Payload: {entry_id, target, transition (on|off|suppressed|owner_lost),
# status (executed|failed|tracked), members, demand_on, armed, group_id,
# group, detail?} — the audit trail for demand outputs.
EVENT_DEMAND = f"{DOMAIN}_demand"
# Convergence tick: re-evaluate every enabled group — covers missed state
# events and duration/cooldown elapse between events (15 s granularity for
# M1; precise deadline scheduling can land with M2 feedback verification).
CONVERGENCE_TICK_SECONDS = 15
# Debounce for fire-driven persistence (bursts coalesce into one write).
SAVE_DEBOUNCE_SECONDS = 10.0
# Feedback confirmation window for dispatched actuations (plan §4.4): the
# target must report the expected state within this window or the record
# says unconfirmed — the engine never claims a stop it did not observe.
FEEDBACK_TIMEOUT_SECONDS = 15.0
# Deferred entity refresh after a rebuild: freshly added entities are not
# hass-ready yet (v0.4.1 lesson — an immediate write would be skipped).
REBUILD_REFRESH_DELAY = 1.5

