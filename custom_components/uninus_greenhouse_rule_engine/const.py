"""Constants for the UNiNUS Greenhouse Rule Engine integration."""
from __future__ import annotations

import re

DOMAIN = "uninus_greenhouse_rule_engine"

# --- Storage / transport envelope ------------------------------------------
ENGINE_FORMAT = f"{DOMAIN}.rules"
ENGINE_VERSION = 1

# --- Condition model ---------------------------------------------------------
CONDITION_KINDS = ("compare", "band", "state")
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
EVENT_TYPE_RE = re.compile(r"^[a-z0-9_]+$")

# --- Evaluation safety -----------------------------------------------------------
# States that mean "no reading" — a condition over one never matches and a
# rule never drives (M8 safety rule, carried over).
NO_READING = (None, "", "unknown", "unavailable", "none")

# Threshold default bounds (M8 parity: wide when unset).
WIDE_MIN = -1000000.0
WIDE_MAX = 1000000.0
DEFAULT_STEP = 0.1
