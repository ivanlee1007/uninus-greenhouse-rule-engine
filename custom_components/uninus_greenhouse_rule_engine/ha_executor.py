"""M2 HA executor shell — dispatches planned action steps, verifies
feedback, enforces max-runtime cutoffs.

Thin by design: every decision lives in the pure ``executor`` core (plan
building, placeholder resolution, cutoff eligibility, feedback verdicts,
service mappings). This module owns only what needs Home Assistant: the
service/bus calls, the feedback state tracking, the run markers (persisted
in the engine file's runtime rows) and the record mutation.

Gating contract (M1, committed): fire membership IS the authorization —
control-lane hits only fire when D5 (``actuation_enabled``) and the group's
``auto_master`` are on; judgment-lane hits fire always (they carry no
actuation kinds by definition, so nothing physical is driven without D5).
This matches ``serialize_hit``'s ``would_execute`` projection exactly, so
the card's dry-run and the live dispatch can never disagree.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    EVENT_RULE_CUTOFF,
    FEEDBACK_TIMEOUT_SECONDS,
    OFF_KINDS,
    ON_KINDS,
)
from .engine_store import append_record
from .executor import (
    build_dispatch_plan,
    check_max_runtime,
    cutoff_call_for,
    expected_feedback_state,
    service_call_for,
    step_result,
)

_LOGGER = logging.getLogger(__name__)


class EntryExecutor:
    """Per-entry actuation executor. One instance per RuleRuntime."""

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime
        self._tasks: set = set()

    # ----------------------------------------------------------- lifecycle
    def async_shutdown(self) -> None:
        """Cancel in-flight dispatch/cutoff tasks (entry unload/stop)."""
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    def _spawn(self, coro) -> None:
        task = self._runtime._hass.async_create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ----------------------------------------------------------- dispatch
    def schedule_hit(self, group, hit, record: dict, now: float) -> None:
        """Dispatch one fired hit's action sequence as a background task.

        The synchronous fire path stays synchronous: the audit record and
        the EVENT_RULE_FIRED bus event land FIRST, then the sequence runs
        behind them. The record's action entries are replaced live
        (pending → executed/failed/skipped, plus feedback verdicts), so the
        ring buffer always shows dispatch PROGRESS, never stale intent.
        """
        self._spawn(self._run_hit(group, hit, record, now))

    async def _run_hit(self, group, hit, record: dict, now: float) -> None:
        runtime = self._runtime
        rule = hit.rule
        results = [
            step_result(i, action.kind, "pending")
            for i, action in enumerate(rule.actions)
        ]
        record["actions"] = results
        if not rule.actions:
            return
        plan = build_dispatch_plan(
            rule, hit, group.name,
            now_iso=datetime.fromtimestamp(now).astimezone().isoformat(
                timespec="seconds"),
            unit_by_threshold=runtime.unit_by_threshold(),
        )
        aborted = False
        for step, action in zip(plan, rule.actions):
            if aborted:
                results[step["index"]] = step_result(
                    step["index"], step["kind"], "skipped", "sequence aborted")
                continue
            outcome = await self._run_step(step, action)
            results[step["index"]] = outcome
            if outcome["status"] == "executed":
                self._track_run(rule, step)
            if outcome["status"] == "failed" and step["on_failure"] == "stop":
                aborted = True
                continue
            delay = float(step.get("delay_after") or 0.0)
            if delay > 0:
                await asyncio.sleep(delay)
        runtime._schedule_save()

    async def _run_step(self, step: dict, action) -> dict:
        hass = self._runtime._hass
        kind = step["kind"]
        index = step["index"]
        try:
            if kind == "fire_event":
                hass.bus.async_fire(step["event_type"], step["data"] or {})
                outcome = step_result(index, kind, "executed")
            else:
                call = service_call_for(action)
                if call is None:
                    outcome = step_result(index, kind, "failed",
                                          "no service mapping")
                else:
                    domain, service, data = call
                    await hass.services.async_call(
                        domain, service, data, blocking=True)
                    outcome = step_result(index, kind, "executed")
        except Exception as err:  # noqa: BLE001 — one bad step must not
            # kill the whole sequence; on_failure decides what happens next
            outcome = step_result(index, kind, "failed", str(err)[:200])
        # Feedback verification (plan §4.4) — deterministic kinds only.
        expected = expected_feedback_state(kind)
        if outcome["status"] == "executed" and expected and step["target"]:
            confirmed = await self._await_feedback(step["target"], expected)
            outcome["feedback"] = confirmed
            if confirmed != "confirmed":
                # Never claim a stop that was not observed.
                _LOGGER.warning(
                    "Actuation feedback unconfirmed: %s expected %s (%s)",
                    step["target"], expected, confirmed)
        return outcome

    async def _await_feedback(self, target: str, expected: str,
                              timeout: float | None = None) -> str:
        """Wait for the target to report ``expected``.

        ``confirmed`` when it does (including "already there" before the
        call), ``unconfirmed`` after the timeout window. The engine never
        claims a stop it did not observe — unconfirmed is the only negative
        terminal and callers record it as such.
        """
        timeout = FEEDBACK_TIMEOUT_SECONDS if timeout is None else timeout
        hass = self._runtime._hass
        state = hass.states.get(target)
        if state is not None and state.state == expected:
            return "confirmed"
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        @callback
        def _check(event) -> None:
            data = event.data or {}
            if data.get("entity_id") != target or future.done():
                return
            new = data.get("new_state")
            if new is not None and new.state == expected:
                future.set_result(True)

        unsub = async_track_state_change_event(hass, [target], _check)
        try:
            await asyncio.wait_for(future, timeout)
            return "confirmed"
        except asyncio.TimeoutError:
            return "unconfirmed"
        finally:
            unsub()

    # ------------------------------------------- max-runtime bookkeeping
    def _track_run(self, rule, step: dict) -> None:
        """Set/clear the persisted run marker for max-runtime tracking.

        Only rules with a ``max_runtime_seconds`` limit are tracked, and
        only runs the engine ITSELF started are cut (a manual on/off is
        not the engine's to judge). The marker lives in the engine file's
        runtime row, so a restart mid-run keeps the elapsed count — cutting
        a run that is still over its limit after a restart is the safe
        side. An observed stable OFF state also ends the run (see the
        cutoff sweep); a released condition ends it without a fault.
        """
        if getattr(rule, "max_runtime_seconds", None) is None:
            return
        row = self._runtime._file.runtime.setdefault(rule.id, {})
        kind = step["kind"]
        if kind in ON_KINDS:
            row["on_since"] = time.time()
            row["on_target"] = step["target"]
            row["on_kind"] = kind
        elif kind in OFF_KINDS and step["target"] == row.get("on_target"):
            self._clear_run(row)

    def _clear_run(self, row: dict) -> None:
        for key in ("on_since", "on_target", "on_kind"):
            row.pop(key, None)

    # ------------------------------------------------------ cutoff sweep
    def schedule_cutoff_check(self, passes, now: float) -> None:
        """Convergence-tick hook: cut runs that exceeded their limit while
        the driving condition still holds (plan §4.4 — the generalized
        water-control cutoff)."""
        self._spawn(self._async_cutoffs(passes, now))

    async def _async_cutoffs(self, passes, now: float) -> None:
        runtime = self._runtime
        hass = runtime._hass
        changed = False
        for group, evaluation, _fires in passes:
            levels = evaluation.levels or {}
            for rule in group.rules:
                if getattr(rule, "max_runtime_seconds", None) is None:
                    continue
                row = runtime._file.runtime.get(rule.id) or {}
                on_since = row.get("on_since")
                target = row.get("on_target")
                if not on_since or not target:
                    continue
                if not bool(levels.get(rule.id, False)):
                    # Condition released — a normal end, not a fault.
                    self._clear_run(row)
                    changed = True
                    continue
                verdict = check_max_runtime(
                    rule, on_since=on_since, now=now, still_holds=True)
                if verdict is None:
                    # Under the limit — but an observed stable OFF state
                    # ends the run too (manual off, or the device reset).
                    off_state = ("closed"
                                 if row.get("on_kind") == "cover_open"
                                 else "off")
                    state = hass.states.get(target)
                    if state is not None and state.state == off_state:
                        self._clear_run(row)
                        changed = True
                    continue
                # Over the limit while the condition holds → CUT.
                on_action = next(
                    (a for a in rule.actions
                     if a.kind in ON_KINDS and a.target == target), None)
                if on_action is None:
                    self._clear_run(row)
                    changed = True
                    continue
                # Clear BEFORE the service call: a slow/failed cut must
                # never double-fire on the next tick.
                self._clear_run(row)
                changed = True
                call = cutoff_call_for(on_action)
                status, detail = "executed", "max-runtime cutoff"
                if call is not None:
                    try:
                        await hass.services.async_call(
                            call[0], call[1], call[2], blocking=True)
                    except Exception as err:  # noqa: BLE001
                        status, detail = "failed", str(err)[:200]
                        _LOGGER.error(
                            "Max-runtime cutoff call failed for %s: %s",
                            target, err)
                record = {
                    "ts": now,
                    "group_id": group.id,
                    "group": group.name,
                    "rule_id": rule.id,
                    "rule": rule.name,
                    "lane": "control",
                    "edge": False,
                    "cooldown_skipped": False,
                    "conditions": [],
                    "cutoff": verdict,
                    "actions": [step_result(0, on_action.kind, status,
                                            detail)],
                    "fired_count": int(row.get("fired_count", 0)),
                }
                append_record(runtime._file.records, record)
                hass.bus.async_fire(
                    EVENT_RULE_CUTOFF,
                    {"entry_id": runtime._entry.entry_id, **record},
                )
                _LOGGER.warning(
                    "Max-runtime cutoff: rule %s ran %.0fs (limit %.0fs) "
                    "on %s — %s",
                    rule.name, verdict["elapsed"], verdict["limit"],
                    target, status)
        if changed:
            runtime._schedule_save()