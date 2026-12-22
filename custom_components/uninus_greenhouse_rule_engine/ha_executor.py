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
    EVENT_DEMAND,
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
    disarm_demand_state,
    demand_drive_service,
    demand_members,
    demand_step,
    expected_feedback_state,
    rearm_demand_state,
    restart_disarm_state,
    service_call_for,
    step_result,
)

_LOGGER = logging.getLogger(__name__)


class EntryExecutor:
    """Per-entry actuation executor. One instance per RuleRuntime."""

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime
        self._tasks: set = set()
        self._demand_running = False  # reconciliation mutex (M2-E)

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
        runtime = self._runtime
        kind = step["kind"]
        index = step["index"]
        try:
            if kind == "fire_event":
                hass.bus.async_fire(step["event_type"], step["data"] or {})
                outcome = step_result(index, kind, "executed")
            elif kind == "shared_demand_on":
                # M2-E: the aggregate owns the target — this step registers
                # the hit and evaluates the demand IMMEDIATELY (never a
                # bare turn_on that would bypass the OR-aggregate).
                outcome = await self._run_demand_on(step, index)
            else:
                call = service_call_for(action)
                if call is None:
                    outcome = step_result(index, kind, "failed",
                                          "no service mapping")
                else:
                    domain, service, data = call
                    await hass.services.async_call(
                        domain, service, data, blocking=True)
                    detail = ""
                    if kind == "shared_demand_off":
                        # Forced off + disarm (M2-E): the demand ends and
                        # never resumes without an explicit re-arm.
                        runtime._file.demands[action.target] = (
                            disarm_demand_state(
                                runtime._file.demands.get(action.target) or {}
                            )
                        )
                        detail = ("demand forced off + disarmed — "
                                  "re-arm required")
                    outcome = step_result(index, kind, "executed", detail)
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
        kind = step["kind"]
        if kind.startswith("shared_demand"):
            # The aggregate owns a demand target — per-rule max-runtime
            # tracking would cut a run other members still demand (M2-E;
            # demand-level cutoff is an M4 water-parity concern).
            return
        row = self._runtime._file.runtime.setdefault(rule.id, {})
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

    # -------------------------------------------------- shared demand (M2-E)
    def demand_tick(self, now: float) -> None:
        """Convergence-tick hook: reconcile every shared-demand aggregate
        (plan §4.4). Member holds come from FRESH level matches, so a
        filtered evaluate pass stays correct; gated demands freeze."""
        self._spawn(self._async_demand_tick(None, now))

    def demand_tick_for(self, target: str, now: float) -> None:
        """Immediate single-target reconciliation (operator re-arm)."""
        self._spawn(self._async_demand_tick(target, now))

    def demand_set_armed(self, target: str, armed: bool, now: float) -> None:
        """Operator re-arm / disarm (M2-E race fix).

        The flip runs INSIDE the executor's serialization: an in-flight
        reconciliation holds ``_demand_running`` and would otherwise save
        over the operator's write (lost update — observed live: a disarm
        during a reconcile got overwritten back to armed). We wait the
        mutex out (bounded), flip, then re-evaluate in one synchronous
        stretch — no yield between the flip and the reconcile's state
        read, so the operator's flag always survives.
        """
        self._spawn(self._async_demand_set_armed(target, armed, now))

    async def _async_demand_set_armed(self, target: str, armed: bool,
                                      now: float) -> None:
        runtime = self._runtime
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20.0
        while self._demand_running and loop.time() < deadline:
            await asyncio.sleep(0.05)
        prev = dict(runtime._file.demands.get(target) or {})
        runtime._file.demands[target] = (
            rearm_demand_state(prev) if armed else restart_disarm_state(prev)
        )
        runtime._schedule_save()
        # No await between the flip and the reconcile entry → the
        # reconcile reads the flag we just persisted.
        await self._async_demand_tick(target, now)

    def _member_hits(self, member_list) -> dict:
        """Fresh level match per member rule (snapshot_for recomputes from
        live states — correct for any evaluate path)."""
        hits: dict = {}
        for _gid, rid in member_list:
            try:
                hits[rid] = bool(self._runtime.snapshot_for(rid)[0])
            except Exception:  # noqa: BLE001 — a dead rule must not stall
                hits[rid] = False  # the sweep; structural faults report it
        return hits

    def _gate_open(self, member_list) -> tuple:
        """(gated, group) — a demand is gated unless D5, its group and the
        group's auto_master are all on (fire-membership symmetry)."""
        runtime = self._runtime
        gid = member_list[0][0] if member_list else ""
        group = next((g for g in runtime.groups if g.id == gid), None)
        gated = not (
            runtime.actuation_enabled
            and group is not None
            and group.enabled
            and group.auto_master
        )
        return gated, group

    async def _async_demand_tick(self, only_target, now) -> None:
        runtime = self._runtime
        if self._demand_running:
            return  # a reconciliation is in flight — the next tick catches up
        self._demand_running = True
        changed = False
        try:
            members = demand_members(runtime.groups)
            for target, member_list in members.items():
                if only_target is not None and target != only_target:
                    continue
                gated, group = self._gate_open(member_list)
                prev_state = dict(runtime._file.demands.get(target) or {})
                out = demand_step(
                    self._member_hits(member_list), prev_state, gated=gated)
                if not out["applied"]:
                    continue  # frozen — gate closed: no state, no calls
                runtime._file.demands[target] = out["state"]
                changed = True
                await self._apply_demand(
                    target, member_list, prev_state, out, group)
        finally:
            self._demand_running = False
        if changed:
            runtime._schedule_save()

    async def _apply_demand(self, target, member_list, prev_state, out,
                            group) -> None:
        """Persist-then-act with rollback: a failed transition call reverts
        the aggregate so the next evaluation retries (self-healing); every
        outcome lands on the bus as an audit event."""
        runtime = self._runtime
        hass = runtime._hass
        transition = out["transition"]
        state = out["state"]
        if transition not in ("on", "off"):
            # suppressed / owner_lost / quiet — audit only, no service call
            for ev in out["events"]:
                if ev["kind"] in ("suppressed", "owner_lost"):
                    self._fire_demand_event(
                        target, member_list, state, ev["kind"], "tracked",
                        group=group)
            return
        domain, service = demand_drive_service(target, transition)
        try:
            await hass.services.async_call(
                domain, service, {"entity_id": target},
                blocking=True)
        except Exception as err:  # noqa: BLE001
            runtime._file.demands[target] = prev_state  # rollback → retry
            _LOGGER.error(
                "Shared demand %s failed for %s: %s", transition, target, err)
            self._fire_demand_event(
                target, member_list, prev_state, transition, "failed",
                group=group, detail=str(err)[:200])
            return
        self._fire_demand_event(
            target, member_list, state, transition, "executed", group=group)
        _LOGGER.info(
            "Shared demand %s: %s (members %s)",
            transition, target, state.get("members"))

    async def _run_demand_on(self, step: dict, index: int) -> dict:
        """A shared_demand_on step registers the hit into its aggregate and
        evaluates it IMMEDIATELY (plan §4.4: 任一命中規則→共用開關 ON — an
        alarm must not wait for the convergence tick). The hit path is
        already gated (fire membership IS the authorization), so
        ``gated=False`` here. Persist-then-act: the aggregate state lands
        BEFORE the service call, so a concurrent tick sees the transition
        and never double-fires; a failed call rolls the state back so the
        next hit/tick retries (self-healing)."""
        runtime = self._runtime
        hass = runtime._hass
        target = step["target"]
        member_list = demand_members(runtime.groups).get(target) or []
        prev_state = dict(runtime._file.demands.get(target) or {})
        out = demand_step(self._member_hits(member_list), prev_state,
                          gated=False)
        if out["applied"]:
            runtime._file.demands[target] = out["state"]
        state = out["state"]
        gid = member_list[0][0] if member_list else ""
        group = next((g for g in runtime.groups if g.id == gid), None)
        if out["transition"] != "on":
            for ev in out["events"]:
                if ev["kind"] in ("suppressed", "owner_lost"):
                    self._fire_demand_event(
                        target, member_list, state, ev["kind"], "tracked",
                        group=group)
            if not state.get("armed"):
                reason = "disarmed — suppressed (re-arm required)"
            elif state.get("demand_on"):
                reason = "demand already on"
            else:
                reason = "no active members"
            return step_result(index, step["kind"], "tracked", reason)
        domain, service = demand_drive_service(target, "on")
        try:
            await hass.services.async_call(
                domain, service, {"entity_id": target},
                blocking=True)
        except Exception:
            if out["applied"]:
                runtime._file.demands[target] = prev_state  # rollback → retry
            raise  # the outer handler marks the step failed
        active = state.get("members") or []
        return step_result(
            index, step["kind"], "executed",
            f"demand on — members {len(active)}/{len(member_list)}")

    def _fire_demand_event(self, target, member_list, state, transition,
                           status, *, group=None, detail="") -> None:
        """One audit event on the bus (M2-E): demand transitions,
        suppressions and failures are visible to automations/debuggers."""
        payload = {
            "entry_id": self._runtime._entry.entry_id,
            "target": target,
            "transition": transition,
            "status": status,
            "members": list(state.get("members") or []),
            "demand_on": bool(state.get("demand_on")),
            "armed": bool(state.get("armed")),
            "group_id": member_list[0][0] if member_list else "",
            "group": group.name if group is not None else "",
        }
        if detail:
            payload["detail"] = detail
        self._runtime._hass.bus.async_fire(EVENT_DEMAND, payload)