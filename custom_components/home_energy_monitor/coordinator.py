"""Live aggregation and historical reconciliation coordinator."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from functools import partial
from math import isfinite
from statistics import mean
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import (
    get_metadata,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_MINIMUM_SAMPLE_SPAN,
    BATTERY_SMOOTHING_WINDOW,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_RESERVE_PERCENT,
    CONF_MIN_DISCHARGE_KW,
    CONF_PEAK_IMPORT_THRESHOLD_KW,
    CONF_PLANNING_DISCHARGE_KW,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_BATTERY_RESERVE_PERCENT,
    DEFAULT_MIN_DISCHARGE_KW,
    DEFAULT_PEAK_IMPORT_THRESHOLD_KW,
    DEFAULT_PLANNING_DISCHARGE_KW,
    DOMAIN,
    EG4_STALE_AFTER,
    ENPHASE_STALE_AFTER,
    EV_WAIT_GRACE,
    EV_WAIT_MIN_CHARGE_W,
    EV_WAIT_RESTART_GRACE,
    EV_WAIT_SCHEDULE_MAX_AGE,
    EV_WAIT_SOC_MAX,
    EV_WAIT_SOC_MIN,
    HELPER_BATTERY_CAPACITY,
    HELPER_BATTERY_RESERVE,
    HELPER_EV_WAIT_ENABLED,
    HELPER_EV_WAIT_MARGIN,
    HELPER_EV_WAIT_SOC,
    HELPER_PEAK_IMPORT_THRESHOLD,
    HELPER_PLANNING_DISCHARGE,
    HELPER_WINTER_GRID_CHARGE,
    PEAK_ON,
    PEAK_SCHEDULE_VALID,
    PEAK_SUMMER_END,
    PEAK_SUMMER_END_MONTH,
    PEAK_SUMMER_START,
    PEAK_SUMMER_START_MONTH,
    PEAK_WINTER_1_END,
    PEAK_WINTER_1_START,
    PEAK_WINTER_2_END,
    PEAK_WINTER_2_START,
    RECONCILIATION_INTERVAL,
    TIGO_STALE_AFTER,
    UNKNOWN_STATES,
    UPDATE_INTERVAL,
)
from .discovery import SourceEntities
from .models import (
    LiveCalculation,
    LiveInputs,
    LiveOptions,
    Reconciliation,
    calculate_live,
    calculate_reconciliation,
)
from .seasonal_policy import EvBatteryWait, ev_battery_wait

_LOGGER = logging.getLogger(__name__)

# Cloud production is a timestamped estimate, never a replacement for the
# Envoy's cumulative energy series. Its normal publication cadence is slower.
ENPHASE_CLOUD_STALE_AFTER = timedelta(minutes=10)
TIGO_MAXIMUM_ALIGNMENT_SKEW = timedelta(minutes=3)
MAXIMUM_FUTURE_SKEW = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class HomeEnergySnapshot:
    """All values exposed by this integration."""

    calculation: LiveCalculation
    reconciliation: Reconciliation | None
    source_health: str
    telemetry_healthy: bool
    source_ages_minutes: dict[str, float | None]
    issues: tuple[str, ...]
    tigo_power_w: float | None
    tigo_reporting_modules: int | None
    tigo_configured_modules: int | None
    tigo_cloud_age_minutes: float | None
    tigo_aligned_eg4_power_w: float | None
    tigo_to_eg4_percent: float | None
    tigo_problem: bool
    enphase_problem: bool
    enphase_active_microinverters: int | None
    srp_available: bool
    srp_data_through: str | None
    current_srp_demand_kw: float | None
    billed_srp_peak_kw: float | None
    srp_bill_projection_usd: float | None
    peak_minutes_remaining: float | None
    options: LiveOptions
    enphase_power_source: str = "unavailable"
    enphase_power_entity: str | None = None
    enphase_power_w: float | None = None
    enphase_sample_at: datetime | None = None
    enphase_cloud_fallback: bool = False
    tigo_sample_at: datetime | None = None
    tigo_aligned_sample_at: datetime | None = None
    tigo_alignment_skew_seconds: float | None = None
    tigo_alignment_reason: str = "Not sampled"
    reconciliation_refreshed_at: datetime | None = None
    reconciliation_error: str | None = None
    ev_battery_wait: EvBatteryWait | None = None


def _percentile_80(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[int((len(ordered) - 1) * 0.8)]


def _state_time(state: State) -> datetime:
    return getattr(state, "last_reported", None) or state.last_updated


def _is_valid_state(state: State | None) -> bool:
    return bool(state and state.state.strip().casefold() not in UNKNOWN_STATES)


def _to_number(state: State | None) -> float | None:
    if not _is_valid_state(state):
        return None
    try:
        value = float(state.state)
        return value if isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _power_w(state: State | None) -> float | None:
    value = _to_number(state)
    if value is None:
        return None
    unit = str(state.attributes.get("unit_of_measurement", "")).strip()
    factors = {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0, "mW": 0.001}
    factor = factors.get(unit)
    return value * factor if factor is not None else None


def _energy_kwh(state: State | None) -> float | None:
    value = _to_number(state)
    if value is None:
        return None
    unit = str(state.attributes.get("unit_of_measurement", "")).strip()
    factors = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0, "mWh": 0.000001}
    factor = factors.get(unit)
    return value * factor if factor is not None else None


def _timestamp(value: object) -> datetime | None:
    """Accept explicit timezone-bearing source timestamps only."""
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class EnphasePowerSelection:
    """Exactly one selected power source, with its actual sample time."""

    power_w: float | None
    entity_id: str | None
    sampled_at: datetime | None
    source: str
    cloud_fallback: bool = False


def _bool_state(state: State | None) -> bool | None:
    if not _is_valid_state(state):
        return None
    value = state.state.strip().casefold()
    if value in {"on", "true", "yes", "1", "allowed"}:
        return True
    if value in {"off", "false", "no", "0", "blocked"}:
        return False
    return None


def _parse_time(state: State | None) -> time | None:
    if not _is_valid_state(state):
        return None
    try:
        return time.fromisoformat(state.state)
    except ValueError:
        return None


def _contains(current: time, start: time, end: time) -> bool:
    if start < end:
        return start <= current < end
    return current >= start or current < end


class HomeEnergyCoordinator(DataUpdateCoordinator[HomeEnergySnapshot]):
    """Read existing integrations and publish one coherent energy model."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        sources: SourceEntities,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.entry = entry
        self.sources = sources
        self._battery_samples: deque[tuple[datetime, float]] = deque()
        self._last_battery_report: datetime | None = None
        self._last_reconciliation_update: datetime | None = None
        self._reconciliation: Reconciliation | None = None
        self._reconciliation_refreshed_at: datetime | None = None
        self._reconciliation_error: str | None = None
        self._last_tigo_sample: str | None = None
        self._tigo_aligned_eg4_w: float | None = None
        self._tigo_ratio_percent: float | None = None
        self._tigo_sample_at: datetime | None = None
        self._tigo_aligned_sample_at: datetime | None = None
        # Morning peak start for which the home battery already reached its
        # overnight target; cars are not held again before that peak.
        self._ev_wait_released_for: datetime | None = None
        self._ev_wait_release_reason: str | None = None
        self._ev_wait_released_target: float | None = None
        # Morning peak for which the cars already paused; the pause holds until
        # the target even if the recomputed top-up start moves later.
        self._ev_wait_started_for: datetime | None = None
        self._ev_wait_started_target: float | None = None
        # Both latches survive an HA restart, so a restart mid-top-up does not
        # replan and briefly restart a paused car.
        self._ev_wait_store: Store = Store(hass, 1, f"{DOMAIN}_ev_wait_{entry.entry_id}")
        self._ev_wait_saved: dict[str, Any] | None = None
        self._ev_wait_restored_for: datetime | None = None
        self._ev_wait_loaded_at: datetime | None = None
        self._ev_wait_since: datetime | None = None
        self._ev_wait_last_charge: datetime | None = None
        self._tigo_alignment_skew_seconds: float | None = None
        self._tigo_alignment_reason = "Not sampled"

    def _state(self, entity_id: str | None) -> State | None:
        return self.hass.states.get(entity_id) if entity_id else None

    def _option(self, helper: str, key: str, default: float) -> float:
        helper_value = _to_number(self._state(helper))
        if helper_value is not None:
            return helper_value
        value = self.entry.options.get(key, self.entry.data.get(key, default))
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _ev_wait_rate_kw(self) -> float | None:
        """Planning rate: the lower of the requested and the last verified rate.

        The rate helper is applied within a minute, but a blocked or failed
        write leaves the older rate in the inverter. None (no hold) when
        neither is known, rather than a guess that could hold a car all night.
        """
        helper = _to_number(self._state(HELPER_WINTER_GRID_CHARGE))
        requested = float(round(helper)) if helper is not None and 2 <= helper <= 10 else None
        applied = getattr(getattr(self, "energy_control", None), "applied_winter_ac_kw", None)
        usable = isinstance(applied, (int, float)) and not isinstance(applied, bool)
        verified = float(applied) if usable and applied > 0 else None
        known = [rate for rate in (requested, verified) if rate is not None]
        return min(known) if known else None

    def _ev_wait_latches(self) -> dict[str, Any]:
        def stamp(value: datetime | None) -> str | None:
            return value.isoformat() if value is not None else None

        return {
            "started_for": stamp(self._ev_wait_started_for),
            "started_target": self._ev_wait_started_target,
            "released_for": stamp(self._ev_wait_released_for),
            "release_reason": self._ev_wait_release_reason,
            "released_target": self._ev_wait_released_target,
        }

    async def async_load_ev_wait(self) -> None:
        """Restore tonight's pause and release latches after an HA restart."""
        try:
            data = await self._ev_wait_store.async_load() or {}
        except Exception:  # noqa: BLE001 - a bad file only loses the latches
            _LOGGER.warning("Could not read the EV wait latches; starting fresh")
            data = {}
        if not isinstance(data, dict):
            data = {}

        def when(key: str) -> datetime | None:
            value = data.get(key)
            parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
            return parsed if parsed is not None and parsed.tzinfo is not None else None

        def number(key: str) -> float | None:
            value = data.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            return float(value)

        reason = data.get("release_reason")
        self._ev_wait_started_for = when("started_for")
        self._ev_wait_started_target = number("started_target")
        self._ev_wait_released_for = when("released_for")
        self._ev_wait_release_reason = reason if isinstance(reason, str) else None
        self._ev_wait_released_target = number("released_target")
        self._ev_wait_restored_for = self._ev_wait_started_for
        self._ev_wait_loaded_at = dt_util.utcnow()
        self._ev_wait_saved = self._ev_wait_latches()

    async def _async_save_ev_wait(self) -> None:
        latches = self._ev_wait_latches()
        if latches == self._ev_wait_saved:
            return
        try:
            await self._ev_wait_store.async_save(latches)
        except Exception:  # noqa: BLE001 - retried on the next change
            _LOGGER.warning("Could not save the EV wait latches")
            return
        self._ev_wait_saved = latches

    def _ev_restart_grace(self, now: datetime) -> bool:
        """Keep a pause restored from storage while the controller re-verifies.

        After an HA restart the controller first reads the inverter back within
        a minute or two; the inverter keeps its schedule meanwhile. Without
        this the restored pause would drop and the car restart briefly. The
        no-charging release still applies.
        """
        control = getattr(self, "energy_control", None)
        return bool(
            self._ev_wait_restored_for is not None
            and self._ev_wait_restored_for == self._ev_wait_started_for
            and self._ev_wait_loaded_at is not None
            and timedelta(0) <= now - self._ev_wait_loaded_at <= EV_WAIT_RESTART_GRACE
            and (
                control is None
                or (
                    getattr(control, "enabled", False) is True
                    and getattr(control, "recovery_required", False) is not True
                    and getattr(control, "last_verified", None) is None
                )
            )
        )

    def _ev_schedule_verified(self, now: datetime) -> bool:
        """The automatic EG4 schedule is on and its settings were read back recently.

        "Blocked" is accepted because it means no write was attempted (for
        example the shared on-peak flag lagging the 21:00 boundary) and the
        last verified settings are still in the inverter; a failed write clears
        ``last_verified``. Either way the verification must be under 30 minutes old.
        """
        control = getattr(self, "energy_control", None)
        verified = getattr(control, "last_verified", None)
        return bool(
            control is not None
            and getattr(control, "enabled", False) is True
            and getattr(control, "recovery_required", False) is not True
            and getattr(control, "status", None) in ("Applied and verified", "Blocked")
            and isinstance(verified, datetime)
            and timedelta(0) <= now - verified <= EV_WAIT_SCHEDULE_MAX_AGE
        )

    def _ev_battery_wait(
        self,
        now: datetime,
        soc: float | None,
        soc_fresh: bool,
        battery_w: float | None = None,
        capacity_kwh: float | None = None,
    ) -> EvBatteryWait:
        """Overnight request for car chargers to let the home battery top up.

        ``battery_w`` is the raw EG4 battery power (positive = charging).
        The planning rate is the lower of the winter grid-charge helper and the
        rate last verified in the inverter (see :meth:`_ev_wait_rate_kw`).
        """
        target = _to_number(self._state(HELPER_EV_WAIT_SOC))
        if target is not None and not EV_WAIT_SOC_MIN <= target <= EV_WAIT_SOC_MAX:
            target = None
        # The wait keeps its own E-15 calendar. It deliberately does not require
        # the shared on-peak flag to agree: that flag flips up to a minute after
        # 21:00, and a disagreement would drop the wait just as peak ends and
        # let the car start for a minute. The chargers keep their own gate.
        tariff_valid = (
            _bool_state(self._state("input_boolean.juicebox_srp_schedule_enabled")) is True
            and _bool_state(self._state(PEAK_SCHEDULE_VALID)) is True
            and self.hass.config.time_zone == "America/Phoenix"
        )
        if (
            self._ev_wait_released_for is not None
            and target is not None
            and target != self._ev_wait_released_target
        ):
            # A changed target re-opens tonight's decision.
            self._ev_wait_released_for = self._ev_wait_release_reason = None
        enabled = _bool_state(self._state(HELPER_EV_WAIT_ENABLED))
        # Only an explicit off or a valid new target replans the night: a helper
        # still loading at boot must not erase a restored pause.
        if enabled is False:
            self._ev_wait_started_for = self._ev_wait_started_target = None
            self._ev_wait_released_for = self._ev_wait_release_reason = None
            self._ev_wait_released_target = None
        elif (
            self._ev_wait_started_for is not None
            and target is not None
            and target != self._ev_wait_started_target
        ):
            self._ev_wait_started_for = self._ev_wait_started_target = None
        decision = ev_battery_wait(
            now,
            enabled=enabled,
            soc=soc,
            soc_fresh=soc_fresh,
            target_soc=target,
            capacity_kwh=(
                capacity_kwh
                if capacity_kwh is not None
                else self._options().battery_capacity_kwh
            ),
            rate_kw=self._ev_wait_rate_kw(),
            margin_minutes=_to_number(self._state(HELPER_EV_WAIT_MARGIN)),
            tariff_valid=tariff_valid,
            schedule_verified=(
                self._ev_schedule_verified(now) or self._ev_restart_grace(now)
            ),
            released_for=self._ev_wait_released_for,
            released_reason=self._ev_wait_release_reason,
            started_for=self._ev_wait_started_for,
        )
        if decision.active and decision.refill_expected:
            self._ev_wait_started_for = decision.next_peak_start
            self._ev_wait_started_target = target
        if decision.target_reached:
            self._ev_wait_released_for = decision.next_peak_start
            self._ev_wait_release_reason = None
            self._ev_wait_released_target = target
        if not decision.refill_expected:
            self._ev_wait_since = self._ev_wait_last_charge = None
            return decision
        # Holding a car is only worth it while the battery actually refills.
        # Charge now keeps a car charging through the wait and starves the
        # refill, so the no-charging timer restarts until it ends.
        if self._ev_wait_since is None or any(
            _is_valid_state(timer) and timer is not None and timer.state == "active"
            for timer in (
                self._state("timer.openevse_charge_override"),
                self._state("timer.juicebox_charge_override"),
            )
        ):
            self._ev_wait_since, self._ev_wait_last_charge = now, None
        if battery_w is not None and battery_w >= EV_WAIT_MIN_CHARGE_W:
            self._ev_wait_last_charge = now
        last = self._ev_wait_last_charge or self._ev_wait_since
        if now - last >= EV_WAIT_GRACE:
            reason = "Released: the home battery is not grid-charging"
            self._ev_wait_released_for = decision.next_peak_start
            self._ev_wait_release_reason = reason
            self._ev_wait_released_target = target
            self._ev_wait_since = self._ev_wait_last_charge = None
            return replace(decision, active=False, refill_expected=False, reason=reason)
        return decision

    def _options(self) -> LiveOptions:
        return LiveOptions(
            battery_capacity_kwh=self._option(
                HELPER_BATTERY_CAPACITY,
                CONF_BATTERY_CAPACITY_KWH,
                DEFAULT_BATTERY_CAPACITY_KWH,
            ),
            reserve_percent=self._option(
                HELPER_BATTERY_RESERVE,
                CONF_BATTERY_RESERVE_PERCENT,
                DEFAULT_BATTERY_RESERVE_PERCENT,
            ),
            peak_import_threshold_kw=self._option(
                HELPER_PEAK_IMPORT_THRESHOLD,
                CONF_PEAK_IMPORT_THRESHOLD_KW,
                DEFAULT_PEAK_IMPORT_THRESHOLD_KW,
            ),
            minimum_discharge_kw=float(
                self.entry.options.get(
                    CONF_MIN_DISCHARGE_KW,
                    self.entry.data.get(CONF_MIN_DISCHARGE_KW, DEFAULT_MIN_DISCHARGE_KW),
                )
            ),
            planning_discharge_kw=self._option(
                HELPER_PLANNING_DISCHARGE,
                CONF_PLANNING_DISCHARGE_KW,
                DEFAULT_PLANNING_DISCHARGE_KW,
            ),
        )

    def _age_minutes(self, entity_id: str | None, now: datetime) -> float | None:
        state = self._state(entity_id)
        if not _is_valid_state(state) or _to_number(state) is None:
            return None
        # This is HA report age, not a vendor measurement acquisition time.
        if entity_id == self.sources.eg4_battery_soc:
            value = _to_number(state)
            if (
                value is None
                or not 0 <= value <= 100
                or str(state.attributes.get("unit_of_measurement", "")).strip() != "%"
            ):
                return None
        elif _power_w(state) is None:
            return None
        elapsed = now - _state_time(state)
        if elapsed < -MAXIMUM_FUTURE_SKEW:
            return None
        return max(0.0, elapsed.total_seconds() / 60.0)

    def _fresh(self, entity_id: str | None, now: datetime, maximum: timedelta) -> bool:
        state = self._state(entity_id)
        return bool(
            _is_valid_state(state)
            and state is not None
            and -MAXIMUM_FUTURE_SKEW <= now - _state_time(state) <= maximum
        )

    def _enphase_power(self, now: datetime) -> EnphasePowerSelection:
        """Prefer local production; use one explicitly fresh cloud sample if needed."""
        local = self._state(self.sources.enphase_power)
        local_w = _power_w(local)
        if (
            local_w is not None
            and local_w >= 0
            and local is not None
            and self._fresh(self.sources.enphase_power, now, ENPHASE_STALE_AFTER)
        ):
            return EnphasePowerSelection(
                local_w, local.entity_id, _state_time(local), "Local Envoy"
            )

        # Cloud API semantics must first be checked against this installation's
        # whole-array Envoy reading. A well-formed timestamp alone does not
        # establish that the cloud endpoint represents the same equipment.
        allow_cloud = self.entry.options.get(
            "allow_enphase_cloud_power_fallback",
            self.entry.data.get("allow_enphase_cloud_power_fallback", False),
        )
        if allow_cloud is not True:
            return EnphasePowerSelection(None, None, None, "unavailable")

        cloud = self._state(self.sources.enphase_cloud_power)
        cloud_w = _power_w(cloud)
        if cloud is not None and cloud_w is not None and cloud_w >= 0:
            attrs = cloud.attributes
            sampled_at = _timestamp(attrs.get("sampled_at_utc"))
            freshness_at = _timestamp(attrs.get("freshness_reference_utc"))
            if (
                attrs.get("source") == "app-api:get_latest_power"
                and attrs.get("using_stale") is False
                and attrs.get("using_cached") is False
                and sampled_at is not None
                and freshness_at is not None
                and -MAXIMUM_FUTURE_SKEW <= now - sampled_at <= ENPHASE_CLOUD_STALE_AFTER
                and -MAXIMUM_FUTURE_SKEW <= now - freshness_at <= ENPHASE_CLOUD_STALE_AFTER
                and abs(sampled_at - freshness_at) <= ENPHASE_CLOUD_STALE_AFTER
                and self._fresh(
                    self.sources.enphase_cloud_power, now, ENPHASE_CLOUD_STALE_AFTER
                )
            ):
                return EnphasePowerSelection(
                    cloud_w, cloud.entity_id, sampled_at, "Enphase cloud estimate", True
                )
        return EnphasePowerSelection(None, None, None, "unavailable")

    def _peak_minutes_remaining(self, now: datetime) -> float | None:
        if _bool_state(self._state(PEAK_ON)) is not True:
            return None
        if _bool_state(self._state(PEAK_SCHEDULE_VALID)) is not True:
            return None
        local = dt_util.as_local(now)
        start_month = int(_to_number(self._state(PEAK_SUMMER_START_MONTH)) or 5)
        end_month = int(_to_number(self._state(PEAK_SUMMER_END_MONTH)) or 10)
        summer = (
            start_month <= local.month <= end_month
            if start_month <= end_month
            else local.month >= start_month or local.month <= end_month
        )
        windows: list[tuple[time | None, time | None]]
        if summer:
            windows = [
                (
                    _parse_time(self._state(PEAK_SUMMER_START)),
                    _parse_time(self._state(PEAK_SUMMER_END)),
                )
            ]
        else:
            windows = [
                (
                    _parse_time(self._state(PEAK_WINTER_1_START)),
                    _parse_time(self._state(PEAK_WINTER_1_END)),
                ),
                (
                    _parse_time(self._state(PEAK_WINTER_2_START)),
                    _parse_time(self._state(PEAK_WINTER_2_END)),
                ),
            ]
        for start, end in windows:
            if start is None or end is None or not _contains(local.time(), start, end):
                continue
            end_at = datetime.combine(local.date(), end, tzinfo=local.tzinfo)
            if end <= start and local.time() >= start:
                end_at += timedelta(days=1)
            return max(0.0, (end_at - local).total_seconds() / 60.0)
        return None

    def _update_battery_samples(self, now: datetime, raw_battery_w: float | None) -> None:
        state = self._state(self.sources.eg4_battery_power)
        if state is not None and raw_battery_w is not None:
            reported = _state_time(state)
            if self._last_battery_report is None or reported > self._last_battery_report:
                self._battery_samples.append((reported, max(-raw_battery_w, 0.0)))
                self._last_battery_report = reported
        cutoff = now - BATTERY_SMOOTHING_WINDOW
        while self._battery_samples and self._battery_samples[0][0] < cutoff:
            self._battery_samples.popleft()

    def _battery_window(self) -> tuple[float | None, float | None, int, float]:
        if not self._battery_samples:
            return None, None, 0, 0.0
        values = [value for _, value in self._battery_samples]
        span = (
            self._battery_samples[-1][0] - self._battery_samples[0][0]
        ).total_seconds() / 60.0
        if span < BATTERY_MINIMUM_SAMPLE_SPAN.total_seconds() / 60.0:
            return None, None, len(values), span
        return mean(values), _percentile_80(values), len(values), span

    async def _async_refresh_reconciliation(self, now: datetime) -> None:
        retry_interval = (
            timedelta(minutes=5) if self._reconciliation_error else RECONCILIATION_INTERVAL
        )
        if (
            self._last_reconciliation_update is not None
            and now - self._last_reconciliation_update < retry_interval
        ):
            return
        self._last_reconciliation_update = now
        try:
            recorder = get_instance(self.hass)
            metadata = await recorder.async_add_executor_job(
                partial(get_metadata, self.hass, statistic_source="srp_energy_monitor")
            )
            srp_ids = [
                statistic_id
                for statistic_id in metadata
                if statistic_id.endswith("_energy_net")
            ]
            if len(srp_ids) != 1:
                self._reconciliation = None
                self._reconciliation_error = "SRP net statistic is missing or ambiguous"
                _LOGGER.warning(
                    "Expected one SRP net statistic for reconciliation; found %s",
                    len(srp_ids),
                )
                return
            start = now - timedelta(days=21)
            srp = await recorder.async_add_executor_job(
                partial(
                    statistics_during_period,
                    self.hass,
                    start,
                    now,
                    {srp_ids[0]},
                    "hour",
                    None,
                    {"state"},
                )
            )
            eg4 = await recorder.async_add_executor_job(
                partial(
                    statistics_during_period,
                    self.hass,
                    start,
                    now,
                    {
                        self.sources.eg4_grid_import_lifetime,
                        self.sources.eg4_grid_export_lifetime,
                    },
                    "hour",
                    None,
                    {"change"},
                )
            )
            self._reconciliation = calculate_reconciliation(
                srp_hourly=list(srp.get(srp_ids[0], [])),
                eg4_import_hourly=list(eg4.get(self.sources.eg4_grid_import_lifetime, [])),
                eg4_export_hourly=list(eg4.get(self.sources.eg4_grid_export_lifetime, [])),
                today=dt_util.as_local(now).date(),
                absolute_tolerance_kwh=float(
                    self.entry.options.get(
                        "reconciliation_absolute_tolerance_kwh",
                        self.entry.data.get("reconciliation_absolute_tolerance_kwh", 1.0),
                    )
                ),
                relative_tolerance_percent=float(
                    self.entry.options.get(
                        "reconciliation_relative_tolerance_percent",
                        self.entry.data.get("reconciliation_relative_tolerance_percent", 2.0),
                    )
                ),
            )
            if self._reconciliation is None:
                self._reconciliation_error = (
                    "No common day with 24 valid hours from both meters"
                )
            else:
                self._reconciliation_refreshed_at = now
                self._reconciliation_error = None
        except Exception:  # Recorder availability must not break live power.
            self._reconciliation = None
            self._reconciliation_error = "Settled meter comparison could not be refreshed"
            _LOGGER.exception("Could not refresh the settled SRP/EG4 reconciliation")

    def _clear_tigo_alignment(self, reason: str) -> None:
        self._last_tigo_sample = None
        self._tigo_aligned_eg4_w = None
        self._tigo_ratio_percent = None
        self._tigo_aligned_sample_at = None
        self._tigo_alignment_skew_seconds = None
        self._tigo_alignment_reason = reason

    async def _async_refresh_tigo_alignment(self, now: datetime) -> None:
        sample_state = self._state(self.sources.tigo_last_cloud_update)
        tigo_power = _power_w(self._state(self.sources.tigo_power))
        self._tigo_sample_at = _timestamp(sample_state.state) if sample_state else None
        sample_time = self._tigo_sample_at
        if (
            not _is_valid_state(sample_state)
            or tigo_power is None
            or tigo_power < 0
            or sample_time is None
        ):
            self._clear_tigo_alignment("Tigo power or sample timestamp is unavailable")
            return
        if not -MAXIMUM_FUTURE_SKEW <= now - sample_time <= TIGO_STALE_AFTER:
            self._clear_tigo_alignment("Tigo sample is stale or its clock is ahead")
            return
        sample_text = sample_state.state
        if sample_text == self._last_tigo_sample and self._tigo_aligned_eg4_w is not None:
            # A provider can revise power without changing its sample timestamp.
            aligned = self._tigo_aligned_eg4_w
            self._tigo_ratio_percent = 100.0 * tigo_power / aligned if aligned > 50 else None
            return
        try:
            recorder = get_instance(self.hass)
            history = await recorder.async_add_executor_job(
                partial(
                    get_significant_states,
                    self.hass,
                    sample_time - TIGO_MAXIMUM_ALIGNMENT_SKEW,
                    sample_time + TIGO_MAXIMUM_ALIGNMENT_SKEW,
                    [self.sources.eg4_pv_power],
                    include_start_time_state=True,
                    significant_changes_only=False,
                    no_attributes=False,
                )
            )
            candidates = history.get(self.sources.eg4_pv_power, [])
            numeric = [
                (
                    abs((_state_time(state) - sample_time).total_seconds()),
                    _power_w(state),
                    _state_time(state),
                )
                for state in candidates
                if isinstance(state, State)
                and _power_w(state) is not None
                and _power_w(state) >= 0
                and abs(_state_time(state) - sample_time) <= TIGO_MAXIMUM_ALIGNMENT_SKEW
            ]
            if not numeric:
                self._clear_tigo_alignment("No EG4 sample within three minutes of Tigo")
                return
            skew_seconds, aligned, aligned_at = min(numeric, key=lambda item: item[0])
            assert aligned is not None
            self._tigo_aligned_eg4_w = aligned
            self._tigo_ratio_percent = 100.0 * tigo_power / aligned if aligned > 50 else None
            self._tigo_aligned_sample_at = aligned_at
            self._tigo_alignment_skew_seconds = skew_seconds
            self._tigo_alignment_reason = (
                "Comparable samples"
                if aligned > 50
                else "Too little EG4 production for a meaningful ratio"
            )
            self._last_tigo_sample = sample_text
        except Exception:
            self._clear_tigo_alignment("EG4 sample history could not be read")
            _LOGGER.exception("Could not align the Tigo sample to EG4 Recorder history")

    async def _async_update_data(self) -> HomeEnergySnapshot:
        now = datetime.now(UTC)
        try:
            enphase = self._enphase_power(now)
            core_sources = {
                "EG4 PV": (self.sources.eg4_pv_power, EG4_STALE_AFTER),
                "EG4 AC": (self.sources.eg4_ac_power, EG4_STALE_AFTER),
                "EG4 rectifier": (self.sources.eg4_rectifier_power, EG4_STALE_AFTER),
                "EG4 metered load": (
                    self.sources.eg4_metered_load_power,
                    EG4_STALE_AFTER,
                ),
                "EG4 grid CT": (self.sources.eg4_grid_power, EG4_STALE_AFTER),
                "EG4 battery": (self.sources.eg4_battery_power, EG4_STALE_AFTER),
                "EG4 battery SOC": (self.sources.eg4_battery_soc, EG4_STALE_AFTER),
                "Enphase local": (self.sources.enphase_power, ENPHASE_STALE_AFTER),
                "Enphase cloud": (
                    self.sources.enphase_cloud_power,
                    ENPHASE_CLOUD_STALE_AFTER,
                ),
            }
            source_ages = {
                name: self._age_minutes(entity_id, now)
                for name, (entity_id, _) in core_sources.items()
            }
            runtime = _bool_state(self._state(self.sources.eg4_runtime_data))
            connection_lost = _bool_state(self._state(self.sources.eg4_connection_lost))
            eg4_runtime_ok = runtime is not False and connection_lost is not True
            model_sources_fresh = (
                eg4_runtime_ok
                and enphase.power_w is not None
                and all(
                    self._fresh(entity_id, now, maximum)
                    and _power_w(self._state(entity_id)) is not None
                    for entity_id, maximum in (
                        core_sources["EG4 AC"],
                        core_sources["EG4 rectifier"],
                        core_sources["EG4 metered load"],
                        core_sources["EG4 grid CT"],
                    )
                )
            )
            solar_sources_fresh = bool(
                eg4_runtime_ok
                and enphase.power_w is not None
                and self._fresh(self.sources.eg4_pv_power, now, EG4_STALE_AFTER)
                and _power_w(self._state(self.sources.eg4_pv_power)) is not None
            )
            grid_source_fresh = bool(
                eg4_runtime_ok
                and self._fresh(self.sources.eg4_grid_power, now, EG4_STALE_AFTER)
                and _power_w(self._state(self.sources.eg4_grid_power)) is not None
            )
            battery_source_fresh = eg4_runtime_ok and all(
                self._fresh(entity_id, now, maximum)
                for entity_id, maximum in (
                    core_sources["EG4 battery"],
                    core_sources["EG4 battery SOC"],
                )
            )

            raw_battery_w = _power_w(self._state(self.sources.eg4_battery_power))
            soc_percent = _to_number(self._state(self.sources.eg4_battery_soc))
            battery_source_fresh = bool(
                battery_source_fresh
                and raw_battery_w is not None
                and soc_percent is not None
                and 0 <= soc_percent <= 100
            )
            self._update_battery_samples(now, raw_battery_w)
            average_discharge, p80_discharge, sample_count, sample_span = self._battery_window()
            battery_age = source_ages.get("EG4 battery")
            bms_allowed = _bool_state(self._state(self.sources.eg4_bms_discharge_allowed))
            if (
                not battery_source_fresh
                or battery_age is None
                or battery_age > 3.5
                or bms_allowed is False
            ):
                average_discharge = None
                p80_discharge = None

            peak_remaining = self._peak_minutes_remaining(now)
            options = self._options()
            # Stricter than the model: both runtime health flags must be known
            # good before a battery level can hold a car.
            ev_wait = self._ev_battery_wait(
                now,
                soc_percent,
                bool(battery_source_fresh and runtime is True and connection_lost is False),
                raw_battery_w if battery_source_fresh else None,
                options.battery_capacity_kwh,
            )
            await self._async_save_ev_wait()
            calculation = calculate_live(
                LiveInputs(
                    eg4_pv_w=_power_w(self._state(self.sources.eg4_pv_power)),
                    eg4_ac_w=_power_w(self._state(self.sources.eg4_ac_power)),
                    eg4_rectifier_w=_power_w(self._state(self.sources.eg4_rectifier_power)),
                    eg4_metered_load_w=_power_w(
                        self._state(self.sources.eg4_metered_load_power)
                    ),
                    grid_net_w=_power_w(self._state(self.sources.eg4_grid_power)),
                    battery_raw_w=raw_battery_w,
                    battery_soc_percent=_to_number(self._state(self.sources.eg4_battery_soc)),
                    eg4_yield_lifetime_kwh=_energy_kwh(
                        self._state(self.sources.eg4_yield_lifetime)
                    ),
                    enphase_power_w=enphase.power_w,
                    enphase_lifetime_kwh=_energy_kwh(
                        self._state(self.sources.enphase_lifetime)
                    ),
                    model_sources_fresh=model_sources_fresh,
                    solar_sources_fresh=solar_sources_fresh,
                    grid_source_fresh=grid_source_fresh,
                    battery_source_fresh=battery_source_fresh,
                    average_battery_discharge_w=average_discharge,
                    p80_battery_discharge_w=p80_discharge,
                    battery_sample_count=sample_count,
                    battery_sample_span_minutes=sample_span,
                    on_peak=_bool_state(self._state(PEAK_ON)),
                    peak_schedule_valid=_bool_state(self._state(PEAK_SCHEDULE_VALID)),
                    peak_minutes_remaining=peak_remaining,
                    eg4_load_source_fresh=bool(
                        eg4_runtime_ok
                        and self._fresh(
                            self.sources.eg4_metered_load_power, now, EG4_STALE_AFTER
                        )
                    ),
                ),
                options,
                now=now,
            )

            await self._async_refresh_reconciliation(now)
            await self._async_refresh_tigo_alignment(now)

            tigo_reporting = _to_number(self._state(self.sources.tigo_reporting_modules))
            tigo_configured = _to_number(self._state(self.sources.tigo_configured_modules))
            tigo_age = (
                max(0.0, (now - self._tigo_sample_at).total_seconds() / 60.0)
                if self._tigo_sample_at is not None
                else None
            )
            tigo_problem = bool(
                tigo_reporting is not None
                and tigo_configured is not None
                and tigo_reporting < tigo_configured
            )
            srp_state = self._state(self.sources.srp_daily_net)
            srp_available = _is_valid_state(srp_state)
            enphase_service = self._state(self.sources.enphase_service_status)
            enphase_gateway = self._state(self.sources.enphase_gateway_status)
            enphase_problem = any(
                _is_valid_state(state)
                and state is not None
                and state.state.casefold() not in {"online", "normal", "ok", "healthy"}
                for state in (enphase_service, enphase_gateway)
            )

            issues: list[str] = []
            if enphase.cloud_fallback:
                issues.append(
                    "Local Envoy unavailable; using timestamped Enphase cloud estimate"
                )
            if not model_sources_fresh:
                issues.append("Whole-home balance sources are unavailable or stale")
            if not solar_sources_fresh:
                issues.append("Combined solar sources are unavailable or stale")
            if not grid_source_fresh:
                issues.append("The EG4 whole-property grid CT is unavailable or stale")
            if not battery_source_fresh:
                issues.append("Battery power or SOC telemetry is unavailable or stale")
            if model_sources_fresh and not calculation.model_valid:
                issues.append("The internal EG4 AC-bus consistency check is outside tolerance")
            if tigo_problem:
                issues.append(
                    f"Tigo reports {int(tigo_reporting or 0)} of "
                    f"{int(tigo_configured or 0)} modules; C4 is the known outage"
                )
            if tigo_age is not None and tigo_age > TIGO_STALE_AFTER.total_seconds() / 60:
                issues.append("Tigo cloud data is stale")
            if enphase_problem:
                issues.append("Enphase reports a degraded gateway/service state")
            if not srp_available:
                issues.append(
                    "SRP settled data is unavailable; check the SRP integration state and logs"
                )
            if self._reconciliation is not None:
                age = dt_util.as_local(now).date() - self._reconciliation.day
                if age.days > 2:
                    issues.append("SRP settled reconciliation is stale")
                if not self._reconciliation.matches:
                    issues.append(
                        "EG4 and SRP net energy differ outside the configured tolerance "
                        f"for {self._reconciliation.day.isoformat()}"
                    )
            if self._reconciliation_error:
                issues.append(self._reconciliation_error)

            telemetry_healthy = (
                model_sources_fresh
                and solar_sources_fresh
                and grid_source_fresh
                and battery_source_fresh
                and calculation.model_valid
                and not enphase.cloud_fallback
            )
            source_health = (
                "unavailable"
                if not (model_sources_fresh and solar_sources_fresh and calculation.model_valid)
                else "healthy"
                if not issues
                else "degraded"
            )
            return HomeEnergySnapshot(
                calculation=calculation,
                reconciliation=self._reconciliation,
                source_health=source_health,
                telemetry_healthy=telemetry_healthy,
                source_ages_minutes=source_ages,
                issues=tuple(issues),
                tigo_power_w=(
                    _power_w(self._state(self.sources.tigo_power))
                    if self._tigo_sample_at is not None
                    and -MAXIMUM_FUTURE_SKEW <= now - self._tigo_sample_at <= TIGO_STALE_AFTER
                    else None
                ),
                tigo_reporting_modules=(
                    int(tigo_reporting) if tigo_reporting is not None else None
                ),
                tigo_configured_modules=(
                    int(tigo_configured) if tigo_configured is not None else None
                ),
                tigo_cloud_age_minutes=tigo_age,
                tigo_aligned_eg4_power_w=self._tigo_aligned_eg4_w,
                tigo_to_eg4_percent=self._tigo_ratio_percent,
                tigo_problem=tigo_problem,
                enphase_problem=enphase_problem,
                enphase_active_microinverters=(
                    int(value)
                    if (
                        value := _to_number(
                            self._state(self.sources.enphase_active_microinverters)
                        )
                    )
                    is not None
                    else None
                ),
                srp_available=srp_available,
                srp_data_through=(
                    str(srp_state.attributes.get("data_through"))
                    if srp_state and srp_state.attributes.get("data_through")
                    else None
                ),
                current_srp_demand_kw=_to_number(self._state(self.sources.srp_current_demand)),
                billed_srp_peak_kw=_to_number(self._state(self.sources.srp_billed_cycle_peak)),
                srp_bill_projection_usd=_to_number(
                    self._state(self.sources.srp_bill_projection)
                ),
                peak_minutes_remaining=peak_remaining,
                options=options,
                enphase_power_source=enphase.source,
                enphase_power_entity=enphase.entity_id,
                enphase_power_w=enphase.power_w,
                enphase_sample_at=enphase.sampled_at,
                enphase_cloud_fallback=enphase.cloud_fallback,
                tigo_sample_at=self._tigo_sample_at,
                tigo_aligned_sample_at=self._tigo_aligned_sample_at,
                tigo_alignment_skew_seconds=self._tigo_alignment_skew_seconds,
                tigo_alignment_reason=self._tigo_alignment_reason,
                reconciliation_refreshed_at=self._reconciliation_refreshed_at,
                reconciliation_error=self._reconciliation_error,
                ev_battery_wait=ev_wait,
            )
        except Exception as err:
            raise UpdateFailed(f"Could not calculate whole-home energy: {err}") from err
