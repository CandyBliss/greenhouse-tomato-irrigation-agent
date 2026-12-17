"""Live simulation: a seeded random process that keeps the simulated greenhouse "alive".

Every tick advances the shared simulation clock and gives each soil/substrate set a new
sensor reading:

  true moisture   = previous - drying (day/night cycle, random walk) + irrigation gain
  sensor reading  = true moisture + Gaussian noise  (+ optional injected faults)

Optional parts, all controlled from the UI or the API:
  * auto controller   - a separate, non-agent controller irrigates when a reading falls
                        below the lower target (auto mode only). It writes receipts that
                        carry the actor "controller", never "agent".
  * random anomalies  - sensor spike, frozen probe, dropout.
  * pump fault        - irrigation receipts say "success" but the soil does not respond,
                        which is exactly what the receipt-conflict check looks for.

Everything is driven by `random.Random(seed)`, so a run can be replayed. This is a model for
logic and safety testing, not a hydrological model.
"""

from __future__ import annotations

import random
import threading
from collections import deque
from datetime import datetime, timedelta

from pydantic import Field

from app.agent.workflow import IrrigationWorkflow
from app.core.models import (
    ActionStatus,
    ControllerMode,
    IrrigationRecord,
    SensorReading,
    SiteProfile,
    StrictModel,
)
from app.services.analysis import analyze_series, expected_moisture_gain
from app.services.drift import diagnose_drift
from app.services.hydrology import step_vwc_loss
from app.services.safety import audit

RETENTION_HOURS = 36
DRIFT_CHECK_EVERY_TICKS = 6
GAIN_RAMP_MIN = 60  # irrigation water reaches the probe over this many simulated minutes
FLUSH_EVERY_TICKS = 20
MAX_CONSECUTIVE_ERRORS = 5


class LiveConfig(StrictModel):
    step_min: int = Field(default=5, ge=1, le=60, description="simulated minutes per tick")
    tick_s: float = Field(default=1.0, ge=0.05, le=10, description="real seconds per tick")
    noise: float = Field(default=0.0006, ge=0, le=0.01, description="sensor noise sigma (VWC)")
    auto_controller: bool = True
    anomalies: bool = False
    pump_fault: bool = False
    freeze_on_pending_plan: bool = True
    auto_protect: bool = Field(
        default=True, description="pause the controller when the newest reading is unreliable or drift is significant"
    )
    sensor_drift_per_hour: float = Field(
        default=0.0, ge=0, le=0.01, description="inject a slow upward probe bias (VWC per simulated hour)"
    )
    seed: int = 20260612


class LivePatch(StrictModel):
    """Partial update. Fields left out keep their current value."""

    step_min: int | None = Field(default=None, ge=1, le=60)
    tick_s: float | None = Field(default=None, ge=0.05, le=10)
    noise: float | None = Field(default=None, ge=0, le=0.01)
    auto_controller: bool | None = None
    anomalies: bool | None = None
    pump_fault: bool | None = None
    freeze_on_pending_plan: bool | None = None
    auto_protect: bool | None = None
    sensor_drift_per_hour: float | None = Field(default=None, ge=0, le=0.01)
    seed: int | None = None


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%MZ")


class LiveSimulator:
    def __init__(
        self,
        workflow: IrrigationWorkflow,
        lock: threading.RLock | None = None,
        config: LiveConfig | None = None,
    ):
        self.workflow = workflow
        self.lock = lock or threading.RLock()
        self.config = config or LiveConfig()
        self.rng = random.Random(self.config.seed)
        self.ticks = 0
        self.errors = 0
        self.frozen: str | None = None
        self.last_now: datetime | None = None
        self.events: deque[dict] = deque(maxlen=60)
        self._true: dict[str, float] = {}
        self._pending: dict[str, list[dict]] = {}
        self._stuck_left: dict[str, int] = {}
        self._missing_left: dict[str, int] = {}
        self._bias: dict[str, float] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ctl = threading.Lock()

    # ------------------------------------------------------------------ control

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def merged(self, patch: LivePatch | None) -> LiveConfig:
        data = self.config.model_dump()
        if patch is not None:
            data.update(patch.model_dump(exclude_none=True))
        return LiveConfig(**data)

    def configure(self, config: LiveConfig) -> None:
        with self.lock:
            if config.seed != self.config.seed:
                self.rng = random.Random(config.seed)
            old = self.config
            self.config = config
            for name in ("auto_controller", "anomalies", "pump_fault", "auto_protect"):
                if getattr(old, name) != getattr(config, name):
                    self._log(f"{name} -> {'开' if getattr(config, name) else '关'}")

    def start(self, patch: LivePatch | None = None) -> None:
        with self._ctl:
            self.configure(self.merged(patch))
            if self.running:
                return
            self._stop.clear()
            self.errors = 0
            self._thread = threading.Thread(target=self._loop, name="live-simulator", daemon=True)
            self._thread.start()
            self._log("仿真开始")

    def stop(self) -> None:
        with self._ctl:
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=5)
        with self.lock:
            if thread is not None:
                self._log("仿真停止")
            self.workflow.store.flush()

    def _loop(self) -> None:
        consecutive = 0
        while not self._stop.wait(self.config.tick_s):
            try:
                self.tick()
                consecutive = 0
            except Exception as exc:  # noqa: BLE001 - a background thread must not die silently
                consecutive += 1
                self.errors += 1
                with self.lock:
                    self._log(f"仿真出错：{type(exc).__name__}")
                if consecutive >= MAX_CONSECUTIVE_ERRORS:
                    break

    # ------------------------------------------------------------------ one step

    def _log(self, message: str) -> None:
        now = self.workflow.store.now()
        self.events.append({"t": _iso(now), "msg": message})

    def _freeze_reason(self) -> str | None:
        if not self.config.freeze_on_pending_plan:
            return None
        store = self.workflow.store
        now = store.now()
        for session in store.sessions.values():
            if session.state != "待确认" or not session.pending_plan_id:
                continue
            plan = store.plans.get(session.pending_plan_id)
            if plan is None or plan.status != ActionStatus.PROPOSED or plan.blocking_reasons:
                continue
            if plan.expires_at is not None and now >= plan.expires_at:
                continue
            return f"等待你确认方案 {plan.plan_id}，仿真已暂停（确认或取消后继续）"
        return None

    def tick(self) -> dict:
        """Advance the whole greenhouse by one step. Safe to call without the thread (tests)."""
        with self.lock:
            store = self.workflow.store
            reason = self._freeze_reason()
            if reason:
                self.frozen = reason
                return {"advanced": False, "frozen": reason}
            self.frozen = None
            external_change = self.last_now is not None and store.now() != self.last_now
            step = self.config.step_min
            now = store.advance_time(step)
            first = self.last_now is None
            for pid, profile in store.profiles.items():
                self._step_profile(pid, profile, now, step, resync=first or external_change)
            if external_change:
                self._log("检测到外部推进了模拟时间，已按最新读数重新对齐")
            self.last_now = now
            self.ticks += 1
            if store.persist_path and self.ticks % FLUSH_EVERY_TICKS == 0:
                store.flush()
            return {"advanced": True, "now": _iso(now), "tick": self.ticks}

    def _step_profile(
        self, pid: str, profile: SiteProfile, now: datetime, step: int, *, resync: bool
    ) -> None:
        store = self.workflow.store
        soil = profile.soil_or_substrate
        readings = store.readings[pid]

        if resync or pid not in self._true:
            valid = [r for r in readings if r.moisture_vwc is not None and r.quality == "ok"]
            if valid:
                self._true[pid] = max(valid, key=lambda r: r.timestamp).moisture_vwc or 0.0
            else:
                self._true[pid] = (soil.target_lower_vwc + soil.target_upper_vwc) / 2

        self._schedule_irrigation_effects(pid, profile)

        # FAO-56 Penman-Monteith ETc root-zone depletion driven by NASA POWER daily weather.
        base_loss = step_vwc_loss(profile, now, step)
        true = self._true[pid] - base_loss * max(0.2, 1 + self.rng.gauss(0, 0.10))

        remaining = []
        for item in self._pending.get(pid, []):
            part = item["left"] * min(1.0, step / item["minutes"])
            true += part
            item["left"] -= part
            item["minutes"] -= step
            if item["minutes"] > 0 and item["left"] > 1e-6:
                remaining.append(item)
        self._pending[pid] = remaining

        true = min(max(true, soil.wilting_point_vwc), soil.field_capacity_vwc)
        self._true[pid] = true

        if self.config.sensor_drift_per_hour > 0:
            self._bias[pid] = self._bias.get(pid, 0.0) + self.config.sensor_drift_per_hour * step / 60
        value, quality = self._observe(pid, true, readings)
        sensor_id = readings[-1].sensor_id if readings else f"{pid}-sensor-live"
        readings.append(
            SensorReading(sensor_id=sensor_id, timestamp=now, moisture_vwc=value, quality=quality)
        )
        cutoff = now - timedelta(hours=RETENTION_HOURS)
        readings[:] = [r for r in readings if r.timestamp >= cutoff]

        self._auto_protect(pid, profile, now)

        if (
            self.config.auto_controller
            and quality == "ok"
            and value is not None
            and store.statuses[pid].controller_mode == ControllerMode.AUTO
        ):
            self._maybe_auto_irrigate(pid, profile, now, value)

    def _auto_protect(self, pid: str, profile: SiteProfile, now: datetime) -> None:
        """Safety-direction reflex: stop auto irrigation when the data can no longer be trusted."""
        if not self.config.auto_protect:
            return
        store = self.workflow.store
        if store.statuses[pid].controller_mode != ControllerMode.AUTO:
            return
        series = analyze_series(
            store.readings[pid],
            store.irrigation_records[pid],
            stale_minutes=profile.safety.sensor_stale_minutes,
            now=now,
        )
        reason = None
        if series.level == "unreliable":
            reason = "auto_protect: 最新读数不可靠（" + "、".join(series.issues) + "）"
        elif (self.ticks + 1) % DRIFT_CHECK_EVERY_TICKS == 0:
            drift = diagnose_drift(
                profile,
                store.readings[pid],
                store.irrigation_records[pid],
                now=now,
                stale_minutes=profile.safety.sensor_stale_minutes,
            )
            if drift.status == "significant_deviation":
                reason = f"auto_protect: 趋势残差显著偏离 FAO-56 预期（{drift.reason}）"
        if reason:
            self.workflow.pause_system(pid, reason, actor="controller")
            self._log(f"{pid}: 自动保护已暂停控制器：{reason}")

    def _observe(self, pid: str, true: float, readings: list[SensorReading]) -> tuple[float | None, str]:
        """Turn the hidden true moisture into what the probe reports."""
        last_ok = next(
            (r.moisture_vwc for r in reversed(readings) if r.moisture_vwc is not None and r.quality == "ok"),
            None,
        )
        if self._missing_left.get(pid, 0) > 0:
            self._missing_left[pid] -= 1
            return None, "missing"
        if self._stuck_left.get(pid, 0) > 0 and last_ok is not None:
            self._stuck_left[pid] -= 1
            return last_ok, "ok"

        value = true + self._bias.get(pid, 0.0) + self.rng.gauss(0, self.config.noise)
        if self.config.anomalies:
            roll = self.rng.random()
            if roll < 0.004:
                self._log(f"{pid}: 注入读数突变")
                value *= 1.42
            elif roll < 0.008 and last_ok is not None:
                self._stuck_left[pid] = self.rng.randint(5, 8)
                self._log(f"{pid}: 注入探头卡住")
                return last_ok, "ok"
            elif roll < 0.012:
                self._missing_left[pid] = self.rng.randint(3, 6)
                self._log(f"{pid}: 注入传感器掉线")
                return None, "missing"
        return round(min(max(value, 0.001), 1.0), 4), "ok"

    def _schedule_irrigation_effects(self, pid: str, profile: SiteProfile) -> None:
        """Pick up executed irrigations (agent-confirmed or controller) and let them wet the soil."""
        for record in self.workflow.store.irrigation_records[pid]:
            if record.status != "executed" or record.effect_applied:
                continue
            record.effect_applied = True
            if self.config.pump_fault:
                self._log(f"{pid}: 回执 {record.operation_id} 显示成功，但水泵故障，土壤没有响应")
                continue
            gain = expected_moisture_gain(profile, record.volume_l)
            if gain > 0:
                self._pending.setdefault(pid, []).append({"left": gain, "minutes": GAIN_RAMP_MIN})

    def _maybe_auto_irrigate(self, pid: str, profile: SiteProfile, now: datetime, value: float) -> None:
        store = self.workflow.store
        soil = profile.soil_or_substrate
        if value >= soil.target_lower_vwc:
            return
        executed = [r for r in store.irrigation_records[pid] if r.status == "executed"]
        cooldown = timedelta(minutes=max(profile.irrigation.cooldown_min, GAIN_RAMP_MIN + 60))
        if executed and now - max(r.timestamp for r in executed) < cooldown:
            return
        irrigation = profile.irrigation
        target = soil.target_lower_vwc + 0.6 * (soil.target_upper_vwc - soil.target_lower_vwc)
        volume = (target - value) * profile.crop.root_depth_m * 1000 * profile.engineering.area_m2 / irrigation.efficiency
        volume = min(volume, irrigation.max_single_volume_l)
        duration = min(volume / irrigation.total_flow_lph * 60, irrigation.max_single_duration_min)
        count = sum(1 for r in store.irrigation_records[pid] if r.operation_id.startswith("auto-")) + 1
        record = IrrigationRecord(
            operation_id=f"auto-{pid}-{count:04d}",
            timestamp=now,
            volume_l=round(volume, 1),
            duration_min=round(duration, 1),
            status="executed",
            note="controller receipt: success",
        )
        store.irrigation_records[pid].append(record)
        self.workflow._emit(
            audit(
                "controller_auto_irrigation",
                pid,
                "controller",
                "executed",
                operation_id=record.operation_id,
                details={"volume_l": record.volume_l, "trigger_vwc": value, "simulated": True},
            )
        )
        self._log(f"{pid}: 控制器自动灌溉 {record.volume_l} L（读数 {value:.4f} 低于下限 {soil.target_lower_vwc}）")

    # ------------------------------------------------------------------ read side for the API

    def snapshot(self) -> dict:
        with self.lock:
            store = self.workflow.store
            profiles = {}
            for pid, profile in store.profiles.items():
                valid = [r for r in store.readings[pid] if r.moisture_vwc is not None and r.quality == "ok"]
                latest = max(valid, key=lambda r: r.timestamp) if valid else None
                soil = profile.soil_or_substrate
                profiles[pid] = {
                    "latest_vwc": latest.moisture_vwc if latest else None,
                    "latest_time": _iso(latest.timestamp) if latest else None,
                    "controller_mode": store.statuses[pid].controller_mode.value,
                    "lower": soil.target_lower_vwc,
                    "upper": soil.target_upper_vwc,
                }
            return {
                "running": self.running,
                "ticks": self.ticks,
                "errors": self.errors,
                "frozen": self.frozen,
                "sim_now": _iso(store.now()),
                "config": self.config.model_dump(),
                "profiles": profiles,
                "events": list(self.events)[-15:][::-1],
            }

    def series(self, profile_id: str, hours: float = 6) -> dict:
        with self.lock:
            store = self.workflow.store
            profile = store.profiles[profile_id]
            now = store.now()
            start = now - timedelta(hours=hours)
            soil = profile.soil_or_substrate
            ordered = sorted(store.readings[profile_id], key=lambda r: r.timestamp)
            analysis = analyze_series(
                ordered,
                store.irrigation_records[profile_id],
                stale_minutes=profile.safety.sensor_stale_minutes,
                now=now,
            )
            spikes = set(analysis.spike_timestamps)
            stuck = set(analysis.stuck_timestamps)
            rows = []
            for r in ordered:
                if r.timestamp < start:
                    continue
                flag = "ok"
                if r.moisture_vwc is None or r.quality != "ok":
                    flag = "missing"
                elif r.timestamp in spikes:
                    flag = "spike"
                elif r.timestamp in stuck:
                    flag = "stuck"
                rows.append({"t": _iso(r.timestamp), "v": r.moisture_vwc, "q": r.quality, "flag": flag})
            true_vwc = self._true.get(profile_id)
            return {
                "profile_id": profile_id,
                "now": _iso(now),
                "lower": soil.target_lower_vwc,
                "upper": soil.target_upper_vwc,
                "true_vwc": round(true_vwc, 4) if true_vwc is not None else None,
                "readings": rows,
                "irrigations": [
                    {"t": _iso(r.timestamp), "volume_l": r.volume_l, "op": r.operation_id}
                    for r in store.irrigation_records[profile_id]
                    if r.status == "executed" and r.timestamp >= start
                ],
            }
