"""Pure E-15 calendar checks and proposed EG4 profiles; no device writes.

The existing shared HA tariff helpers remain the operational authority. The E-15
calendar here detects disagreement and selects a proposed inverter profile; it
never updates helpers or releases a charger independently. Parameters and native
weekly scheduling must be backed up and verified by the separate apply layer.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from math import floor, isfinite
from typing import Literal
from zoneinfo import ZoneInfo

PHOENIX = ZoneInfo("America/Phoenix")
Season = Literal["summer", "winter"]
DayKind = Literal["weekday", "weekend", "holiday"]


def _minute(value: str) -> int:
    """Parse an unambiguous 24-hour, minute-resolution boundary."""
    if (
        not isinstance(value, str)
        or len(value) != 5
        or value[2] != ":"
        or not value.replace(":", "").isdigit()
    ):
        raise ValueError("Schedule times must use HH:MM")
    hour, minute = int(value[:2]), int(value[3:])
    if hour > 23 or minute > 59:
        raise ValueError("Schedule time is outside the local day")
    return hour * 60 + minute


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """A start-inclusive/end-exclusive window, including overnight windows."""

    start: str
    end: str

    def __post_init__(self) -> None:
        if _minute(self.start) == _minute(self.end):
            raise ValueError("Equal boundaries are not an explicit full-day window")

    def contains_minute(self, minute: int) -> bool:
        """Evaluate reference time windows, never an undocumented firmware rule."""
        if not 0 <= minute < 1440:
            raise ValueError("Minute must be within the local day")
        start, end = _minute(self.start), _minute(self.end)
        return start <= minute < end if start < end else minute >= start or minute < end


WINTER_PEAK = (TimeWindow("05:00", "09:00"), TimeWindow("17:00", "21:00"))
SUMMER_PEAK = (TimeWindow("14:00", "20:00"),)


@dataclass(frozen=True, slots=True)
class SharedSchedule:
    """Observed shared-helper values, not a replacement tariff controller."""

    enabled: bool | None
    valid: bool | None
    on_peak: bool | None
    time_zone: str | None


@dataclass(frozen=True, slots=True)
class TariffState:
    """Reference calendar plus any shared-helper validation result."""

    local_now: datetime | None
    season: Season | None
    day_kind: DayKind | None
    holiday_name: str | None
    expected_on_peak: bool | None
    on_peak: bool | None
    valid: bool
    shared_validated: bool
    peak_windows: tuple[TimeWindow, ...]
    next_transition: datetime | None
    reason: str

    @property
    def ev_charging_allowed(self) -> bool:
        """A valid shared off-peak state is necessary, not sufficient, to charge."""
        return self.valid and self.shared_validated and self.on_peak is False

    @property
    def minutes_to_transition(self) -> float | None:
        if self.local_now is None or self.next_transition is None:
            return None
        return (self.next_transition - self.local_now).total_seconds() / 60


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def srp_holidays(year: int) -> dict[date, str]:
    """Return the six E-15 holidays, including observed fixed-date holidays.

    Adjacent years matter: next year's New Year's Day can be observed on
    December 31 of the requested year. Actual weekend dates are included for
    descriptive status; weekends are off peak independently.
    """
    holidays: dict[date, str] = {}
    for current in (year - 1, year, year + 1):
        for month, day, name in (
            (1, 1, "New Year's Day"),
            (7, 4, "Independence Day"),
            (12, 25, "Christmas Day"),
        ):
            actual = date(current, month, day)
            for item in (actual, _observed(actual)):
                if item.year == year:
                    holidays[item] = name
        may_last = date(current, 5, 31)
        memorial = may_last - timedelta(days=may_last.weekday())
        september_first = date(current, 9, 1)
        labor = september_first + timedelta(days=(-september_first.weekday()) % 7)
        november_first = date(current, 11, 1)
        thanksgiving = november_first + timedelta(days=(3 - november_first.weekday()) % 7 + 21)
        for item, name in (
            (memorial, "Memorial Day"),
            (labor, "Labor Day"),
            (thanksgiving, "Thanksgiving Day"),
        ):
            if item.year == year:
                holidays[item] = name
    return holidays


def _day_info(day: date) -> tuple[Season, DayKind, str | None]:
    season: Season = "summer" if 5 <= day.month <= 10 else "winter"
    holiday = srp_holidays(day.year).get(day)
    kind: DayKind = "holiday" if holiday else "weekend" if day.weekday() >= 5 else "weekday"
    return season, kind, holiday


def _windows(day: date) -> tuple[TimeWindow, ...]:
    season, kind, _ = _day_info(day)
    return () if kind != "weekday" else SUMMER_PEAK if season == "summer" else WINTER_PEAK


def _next_transition(local_now: datetime) -> datetime:
    """Find the next actual peak boundary, skipping weekends and holidays."""
    # Fourteen days comfortably spans the longest gap in this fixed six-holiday
    # calendar. No model or network polling participates in this calculation.
    for offset in range(15):
        day = local_now.date() + timedelta(days=offset)
        for window in _windows(day):
            for boundary in (window.start, window.end):
                minute = _minute(boundary)
                candidate = datetime.combine(day, time(minute // 60, minute % 60), PHOENIX)
                if candidate > local_now:
                    return candidate
    raise ValueError("No peak transition in the E-15 calendar horizon")


def evaluate_tariff(
    now: datetime,
    *,
    schedule_valid: bool | None = True,
    shared: SharedSchedule | None = None,
) -> TariffState:
    """Check the E-15 reference calendar against optional shared HA evidence.

    A naive timestamp is unknown, not silently interpreted in the host timezone.
    Without shared evidence this returns reference status only: the charging
    permission remains false and an apply plan will refuse activation.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        return TariffState(
            None,
            None,
            None,
            None,
            None,
            None,
            False,
            False,
            (),
            None,
            "A timezone-aware timestamp is required",
        )
    local_now = now.astimezone(PHOENIX)
    season, kind, holiday = _day_info(local_now.date())
    windows = _windows(local_now.date())
    minute = local_now.hour * 60 + local_now.minute
    expected = any(window.contains_minute(minute) for window in windows)
    reasons = []
    if schedule_valid is not True:
        reasons.append("Tariff configuration is unknown or invalid")
    if shared is not None:
        if shared.enabled is not True:
            reasons.append("Shared tariff schedule is disabled or unreadable")
        if shared.valid is not True:
            reasons.append("Shared tariff schedule is invalid or unreadable")
        if shared.time_zone != "America/Phoenix":
            reasons.append("Home Assistant timezone must be America/Phoenix")
        if not isinstance(shared.on_peak, bool):
            reasons.append("Shared on-peak state is unreadable")
        elif shared.on_peak != expected:
            reasons.append("Shared on-peak state disagrees with the E-15 calendar")
    valid = not reasons
    return TariffState(
        local_now=local_now,
        season=season,
        day_kind=kind,
        holiday_name=holiday,
        expected_on_peak=expected,
        on_peak=expected if valid else None,
        valid=valid,
        shared_validated=shared is not None and valid,
        peak_windows=windows,
        next_transition=_next_transition(local_now) if valid else None,
        reason="; ".join(reasons) if reasons else "On peak" if expected else "Off peak",
    )


@dataclass(frozen=True, slots=True)
class ChargeWindow:
    """A proposed AC window; per-window power belongs to the weekly table."""

    window: TimeWindow
    power_kw: float
    stop_soc: int
    all_day_intent: bool = False

    def __post_init__(self) -> None:
        if not 0 < self.power_kw <= 12:
            raise ValueError("AC charge power must be positive and bounded")
        # 101 is the literal existing global-profile workaround, not measured SOC.
        if not 1 <= self.stop_soc <= 101:
            raise ValueError("Unsupported AC charge stop setting")
        if self.all_day_intent and self.window != TimeWindow("00:00", "23:59"):
            raise ValueError("Full-day intent requires the documented screenshot shape")


@dataclass(frozen=True, slots=True)
class PeakWindow:
    window: TimeWindow
    grid_limit_kw: float
    start_soc: int

    def __post_init__(self) -> None:
        if not 0 <= self.grid_limit_kw <= 12 or not 0 <= self.start_soc <= 100:
            raise ValueError("Unsupported peak-shaving setting")


@dataclass(frozen=True, slots=True)
class InverterProfile:
    """Desired global daily settings, without transport/register assumptions."""

    name: str
    season: Season
    day_kind: DayKind
    ac_windows: tuple[ChargeWindow, ...]
    pv_windows: tuple[TimeWindow, ...]
    peak_windows: tuple[PeakWindow, ...]
    ac_charge_enabled: bool = True
    ac_charge_basis: str = "time"
    pv_priority_enabled: bool = True
    pv_power_kw: float = 12
    pv_stop_soc: int = 100
    peak_shaving_enabled: bool = True
    backup_enabled: bool = False
    forced_discharge_enabled: bool = False
    export_pv_only: bool = False
    sporadic_charge: bool = False

    @property
    def global_ac_power_kw(self) -> float | None:
        """Never collapse differing native-weekly powers into one global value."""
        powers = {item.power_kw for item in self.ac_windows}
        return next(iter(powers)) if len(powers) == 1 else None


@dataclass(frozen=True, slots=True)
class ProfilePlan:
    """An apply-layer admission result; never an instruction to write blindly."""

    tariff: TariffState
    desired_profile: InverterProfile | None
    can_apply: bool
    disable_native_weekly: bool
    native_weekly_enabled: bool | None
    weekly_ac_reference: tuple[ChargeWindow, ...]
    reasons: tuple[str, ...]


def weekly_ac_reference(now: datetime) -> tuple[ChargeWindow, ...]:
    """Return saved summer AC examples, without asserting all day tabs match.

    The images prove Monday and Saturday only. These values cannot be passed to
    a global daily power setter: weekday T1/T2 have different charge powers.
    """
    tariff = evaluate_tariff(now)
    if tariff.season != "summer":
        return ()
    if tariff.day_kind == "weekday":
        return (
            ChargeWindow(TimeWindow("00:00", "13:55"), 2, 100),
            ChargeWindow(TimeWindow("20:05", "23:59"), 4, 100),
        )
    return (ChargeWindow(TimeWindow("00:00", "23:59"), 4, 100, all_day_intent=True),)


def desired_daily_profile(
    now: datetime,
    *,
    summer_daily_profile: InverterProfile | None = None,
    off_peak_power_kw: float = 4,
    winter_ac_power_kw: float = 2,
) -> InverterProfile | None:
    """Propose a daily profile, preserving a supplied summer live baseline.

    Winter comes from the complete uploaded daily screenshot set. No full
    summer daily baseline was uploaded, so it must be supplied from verified
    live backup instead of inventing a global equivalent of weekly settings.
    Non-peak days use the approved two-window 4 kW preservation recipe.
    Firmware behavior at the midnight endpoint still needs field verification.
    ``winter_ac_power_kw`` is the one global AC-charge rate for both winter
    weekday windows; 2 kW is the uploaded screenshot value.
    """
    tariff = evaluate_tariff(now)
    if not tariff.valid or tariff.season is None or tariff.day_kind is None:
        return None
    if tariff.day_kind != "weekday":
        return InverterProfile(
            name=f"{tariff.season}-{tariff.day_kind}",
            season=tariff.season,
            day_kind=tariff.day_kind,
            ac_windows=(
                ChargeWindow(TimeWindow("00:00", "12:00"), off_peak_power_kw, 101),
                ChargeWindow(TimeWindow("12:00", "00:00"), off_peak_power_kw, 101),
            ),
            pv_windows=(TimeWindow("09:00", "15:00"),),
            peak_windows=(),
            pv_priority_enabled=True,
            peak_shaving_enabled=False,
        )
    if tariff.season == "summer":
        if (
            summer_daily_profile is None
            or summer_daily_profile.season != "summer"
            or summer_daily_profile.day_kind != "weekday"
        ):
            return None
        return replace(
            summer_daily_profile, name="summer-weekday", season="summer", day_kind="weekday"
        )
    return InverterProfile(
        name="winter-weekday",
        season="winter",
        day_kind="weekday",
        ac_windows=(
            ChargeWindow(TimeWindow("21:00", "05:00"), winter_ac_power_kw, 101),
            ChargeWindow(TimeWindow("15:00", "17:00"), winter_ac_power_kw, 101),
        ),
        pv_windows=(TimeWindow("09:00", "15:00"),),
        peak_windows=(
            PeakWindow(TimeWindow("05:00", "09:00"), 0, 21),
            PeakWindow(TimeWindow("17:00", "21:00"), 0, 20),
        ),
    )


def _profile_issues(profile: InverterProfile) -> list[str]:
    """Reject incomplete or contradictory global targets before transport use."""
    reasons = []
    flags = (
        profile.ac_charge_enabled,
        profile.pv_priority_enabled,
        profile.peak_shaving_enabled,
        profile.backup_enabled,
        profile.forced_discharge_enabled,
        profile.export_pv_only,
        profile.sporadic_charge,
    )
    if any(not isinstance(value, bool) for value in flags):
        reasons.append("Every proposed mode flag must be an explicit boolean")
    if not 0 < profile.pv_power_kw <= 12 or not 1 <= profile.pv_stop_soc <= 100:
        reasons.append("The proposed PV charge limit is outside the screenshot-derived bounds")
    if profile.day_kind == "weekday":
        expected = SUMMER_PEAK if profile.season == "summer" else WINTER_PEAK
        if not profile.peak_shaving_enabled or any(
            expected_window.contains_minute(minute)
            and not any(
                item.grid_limit_kw == 0 and item.window.contains_minute(minute)
                for item in profile.peak_windows
            )
            for expected_window in expected
            for minute in range(1440)
        ):
            reasons.append("The zero-grid peak-shaving plan does not cover the E-15 peaks")
    elif profile.peak_shaving_enabled or profile.peak_windows:
        reasons.append("A non-peak day must not schedule battery peak shaving")
    if profile.ac_charge_basis != "time":
        reasons.append("The daily controller requires a verified time-based AC-charge profile")
    if profile.ac_charge_enabled and not profile.ac_windows:
        reasons.append("Enabled AC charging requires an explicit window")
    if profile.ac_windows and profile.global_ac_power_kw is None:
        reasons.append("Per-window weekly AC powers cannot be written as one global power")
    if profile.pv_priority_enabled and not profile.pv_windows:
        reasons.append("Enabled PV priority requires an explicit window")
    if profile.peak_shaving_enabled and not profile.peak_windows:
        reasons.append("Enabled peak shaving requires an explicit window")
    if (
        len(profile.ac_windows) > 3
        or len(profile.pv_windows) > 3
        or len(profile.peak_windows) > 2
    ):
        reasons.append("The profile exceeds the verified daily window counts")
    if profile.backup_enabled or profile.forced_discharge_enabled or profile.export_pv_only:
        reasons.append("This policy does not admit backup or forced-export mode changes")
    if profile.sporadic_charge:
        reasons.append("Sporadic grid charging is outside the screenshot-derived policy")
    if profile.peak_shaving_enabled:
        for minute in range(1440):
            if not any(item.window.contains_minute(minute) for item in profile.peak_windows):
                continue
            if (
                profile.ac_charge_enabled
                and any(item.window.contains_minute(minute) for item in profile.ac_windows)
            ) or (
                profile.pv_priority_enabled
                and any(item.contains_minute(minute) for item in profile.pv_windows)
            ):
                reasons.append("Charging priority overlaps a peak-shaving window")
                break
    return reasons


def build_profile_plan(
    now: datetime,
    *,
    shared: SharedSchedule | None,
    native_weekly_enabled: bool | None,
    weekly_backup_verified: bool = False,
    daily_plan_verified: bool = False,
    summer_daily_profile: InverterProfile | None = None,
    summer_baseline_verified: bool = False,
    off_peak_power_kw: float = 4,
    winter_ac_power_kw: float = 2,
) -> ProfilePlan:
    """Admit a proposed global plan only after shared/authority evidence.

    This function has no API map and never changes native weekly scheduling.
    The apply layer must securely preserve every weekly day before declaring
    ``weekly_backup_verified`` and prove supported global daily mappings before
    declaring ``daily_plan_verified``. Unknown evidence always refuses writes.
    """
    tariff = evaluate_tariff(now, shared=shared)
    reasons = []
    if not tariff.valid:
        reasons.append(tariff.reason)
    if not tariff.shared_validated:
        reasons.append("Validated shared tariff evidence is required")
    if not isinstance(native_weekly_enabled, bool):
        reasons.append("Native weekly scheduling state is unknown")
    elif native_weekly_enabled and not weekly_backup_verified:
        reasons.append("Every native weekly day must be securely backed up before disabling it")
    if not daily_plan_verified:
        reasons.append("The owner daily plan and supported parameter mapping are unverified")
    profile = desired_daily_profile(
        now,
        summer_daily_profile=summer_daily_profile,
        off_peak_power_kw=off_peak_power_kw,
        winter_ac_power_kw=winter_ac_power_kw,
    )
    if profile is None:
        reasons.append("A complete daily profile or verified summer baseline is required")
    elif (
        tariff.season == "summer"
        and tariff.day_kind == "weekday"
        and not summer_baseline_verified
    ):
        reasons.append("The supplied summer daily baseline has not been verified")
    if profile is not None:
        reasons.extend(_profile_issues(profile))
    can_apply = not reasons
    return ProfilePlan(
        tariff=tariff,
        desired_profile=profile,
        can_apply=can_apply,
        disable_native_weekly=can_apply and native_weekly_enabled is True,
        native_weekly_enabled=native_weekly_enabled,
        weekly_ac_reference=weekly_ac_reference(now),
        reasons=tuple(reasons),
    )


def next_peak_start(now: datetime) -> datetime | None:
    """Return the start of the next E-15 peak window after ``now`` (Phoenix)."""
    if now.tzinfo is None or now.utcoffset() is None:
        return None
    local_now = now.astimezone(PHOENIX)
    for offset in range(15):
        day = local_now.date() + timedelta(days=offset)
        for window in _windows(day):
            minute = _minute(window.start)
            candidate = datetime.combine(day, time(minute // 60, minute % 60), PHOENIX)
            if candidate > local_now:
                return candidate
    return None


# The wait is only considered in the night before a morning peak (from 20:00
# before 05:00); the planned top-up start is normally hours later.
EV_WAIT_MAX_LEAD = timedelta(hours=9)
# Planning assumptions for the late-night top-up, deliberately cautious: a
# late start costs a peak-demand charge, an early one only a short car pause
# (the car resumes once the battery reaches the target). The inverter stops
# grid-charging as the whole service nears about 11.5 kW of its 12 kW
# AC-input rating; overnight house load without the car measured 1.9 kW
# median, 3.2 kW p90 and 5.0 kW max (Nov-Dec 2026), so the battery can count
# on about 8 kW with the car paused, and 95% of that reaches the cells. The
# batteries took 7-9 kW even at 90-99% (up to 11.8 kW), slowing only for the
# last percent, which EV_TOP_UP_TAPER covers when the target is 98% or more.
EV_TOP_UP_MAX_KW = 8.0
EV_TOP_UP_DERATE = 0.95
EV_TOP_UP_TAPER = timedelta(minutes=15)
# Weekend and holiday profiles grid-charge at 4 kW all day; before a weekday
# morning peak the controller switches to the weekday rate after midnight,
# within its 15-minute verification cycle.
EV_TOP_UP_OFF_PEAK_PROFILE_KW = 4.0
EV_TOP_UP_PROFILE_SWITCH = timedelta(minutes=15)
# The winter weekday overnight AC charge window opens 8 hours before 05:00.
EV_TOP_UP_WINDOW = timedelta(hours=8)


def _top_up_kw(rate_kw: float) -> float:
    return min(rate_kw, EV_TOP_UP_MAX_KW) * EV_TOP_UP_DERATE


def ev_top_up_start(
    peak_start: datetime,
    soc: float,
    target_soc: float,
    capacity_kwh: float,
    rate_kw: float,
    margin_minutes: float,
) -> datetime:
    """Latest whole minute to pause the cars so the battery reaches the target by the peak.

    The charge must finish ``margin_minutes`` (plus the last-percent allowance
    for targets of 98% or more) before the peak. When the evening before is a
    weekend or holiday, hours before midnight (plus the profile switch) are
    credited at the 4 kW off-peak profile rate, whatever ``rate_kw`` is.
    """
    energy_kwh = max(target_soc - soc, 0.0) / 100 * capacity_kwh
    finish_by = peak_start - timedelta(minutes=margin_minutes)
    if target_soc >= 98:
        finish_by -= EV_TOP_UP_TAPER
    full_kw = _top_up_kw(rate_kw)
    begin = finish_by - timedelta(hours=energy_kwh / full_kw)
    switch = datetime.combine(peak_start.date(), time(0), PHOENIX) + EV_TOP_UP_PROFILE_SWITCH
    if begin < switch and _day_info(peak_start.date() - timedelta(days=1))[:2] != (
        "winter",
        "weekday",
    ):
        after_kwh = max((finish_by - switch).total_seconds() / 3600, 0.0) * full_kw
        before_kw = _top_up_kw(EV_TOP_UP_OFF_PEAK_PROFILE_KW)
        remaining_kwh = max(energy_kwh - after_kwh, 0.0)
        begin = min(finish_by, switch) - timedelta(hours=remaining_kwh / before_kw)
    # Whole minutes, rounded down: earlier is the safe direction.
    return begin.replace(second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class EvBatteryWait:
    """Whether car chargers should pause so the home battery can top up.

    ``active`` is a soft request for the charger policies: Charge now still
    overrides it, and any missing evidence leaves it off so a Home Energy
    fault can never stop a car from charging. ``deadline`` is the peak start
    (the latest the request can matter); ``top_up_start`` is when the cars
    pause so the battery reaches the target by then.
    """

    active: bool
    reason: str
    next_peak_start: datetime | None = None
    deadline: datetime | None = None
    target_soc: float | None = None
    soc: float | None = None
    target_reached: bool = False
    refill_expected: bool = False
    top_up_start: datetime | None = None
    top_up_minutes: float | None = None


def ev_battery_wait(
    now: datetime,
    *,
    enabled: bool | None,
    soc: float | None,
    soc_fresh: bool,
    target_soc: float | None,
    capacity_kwh: float | None,
    rate_kw: float | None,
    margin_minutes: float | None,
    tariff_valid: bool,
    schedule_verified: bool = False,
    released_for: datetime | None = None,
    released_reason: str | None = None,
    started_for: datetime | None = None,
) -> EvBatteryWait:
    """Decide the overnight "car charges first, battery tops up last" request.

    Applies in the 9 hours before a morning peak (winter weekdays). The car
    may charge first; the request turns on at :func:`ev_top_up_start` for the
    current battery level, so the battery reaches the target before the peak. Once on
    for a given morning (``started_for``) it stays on until the target is
    reached, even if the recomputed start moves later. ``target_reached`` (off
    peak only) tells the caller to latch ``released_for`` to that morning, so
    a one-point dip cannot stop the car again. ``schedule_verified`` must
    confirm the automatic EG4 schedule is on and recently verified: holding a
    car is pointless without the refill. ``refill_expected`` marks an active
    off-peak request, when the battery should be grid-charging.
    """
    if enabled is not True:
        return EvBatteryWait(False, "Turned off")
    if now.tzinfo is None or now.utcoffset() is None:
        return EvBatteryWait(False, "No timezone-aware clock")
    if not tariff_valid:
        return EvBatteryWait(False, "SRP schedule not validated; cars are not held")
    if not schedule_verified:
        return EvBatteryWait(
            False, "Automatic EG4 schedule is off or unverified; cars are not held"
        )
    local_now = now.astimezone(PHOENIX)
    minute = local_now.hour * 60 + local_now.minute
    on_peak = any(window.contains_minute(minute) for window in _windows(local_now.date()))
    start = next_peak_start(local_now)
    if start is None or start.hour >= 12:
        return EvBatteryWait(False, "No morning peak next", start)
    if start - local_now > EV_WAIT_MAX_LEAD:
        return EvBatteryWait(False, "Outside the overnight refill window", start)
    if (
        target_soc is None
        or not isfinite(target_soc)
        or not 0 < target_soc <= 100
    ):
        return EvBatteryWait(False, "Target battery level is not set", start, start)
    if not all(
        value is not None and isfinite(value) and low <= value <= high
        for value, low, high in (
            (capacity_kwh, 1, 100),
            (rate_kw, 1, 12),
            (margin_minutes, 0, 240),
        )
    ):
        return EvBatteryWait(False, "Top-up settings are not valid", start, start, target_soc)
    if not soc_fresh or soc is None or not isfinite(soc) or not 0 <= soc <= 100:
        return EvBatteryWait(
            False, "Battery level unknown; cars are not held", start, start, target_soc
        )
    if released_for == start:
        return EvBatteryWait(
            False,
            released_reason or "Battery reached its target for this morning",
            start,
            start,
            target_soc,
            soc,
        )
    if soc >= target_soc:
        return EvBatteryWait(
            False,
            (
                "Battery is above its target"
                if on_peak
                else "Battery reached its target for this morning"
            ),
            start,
            start,
            target_soc,
            soc,
            target_reached=not on_peak,
        )
    top_up_start = ev_top_up_start(
        start, soc, target_soc, capacity_kwh, rate_kw, margin_minutes
    )
    minutes = round((start - top_up_start).total_seconds() / 60)
    if started_for != start and local_now < top_up_start:
        return EvBatteryWait(
            False,
            f"Car charges first; the battery top-up starts at {top_up_start:%-I:%M %p}",
            start,
            start,
            target_soc,
            soc,
            top_up_start=top_up_start,
            top_up_minutes=minutes,
        )
    shown = floor(soc)  # 99.6% toward 100% must not read "100% topping up to 100%"
    return EvBatteryWait(
        True,
        (
            f"Home battery {shown}% needs the whole night to reach {target_soc:.0f}% "
            f"by the {start:%-I:%M %p} peak; cars wait"
            if top_up_start < start - EV_TOP_UP_WINDOW
            else f"Home battery {shown}% is topping up to {target_soc:.0f}% "
            f"before the {start:%-I:%M %p} peak"
        ),
        start,
        start,
        target_soc,
        soc,
        refill_expected=not on_peak,
        top_up_start=top_up_start,
        top_up_minutes=minutes,
    )
