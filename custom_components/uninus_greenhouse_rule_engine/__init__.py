"""UNiNUS Greenhouse Rule Engine — universal greenhouse rule engine.

M0 ships the pure engine core (``const`` / ``rules`` / ``engine`` /
``m8_import``) with unit tests only; runtime wiring (config flow, storage,
WebSocket surface, entities) lands in M1. Pure modules never import
Home Assistant, so the whole semantics core is testable without HA.
"""
