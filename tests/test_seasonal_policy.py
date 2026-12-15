"""Seasonal calendar boundaries and inverter admission policy scenarios."""

from dataclasses import replace
from datetime import UTC, datetime, time

import pytest

from custom_components.home_energy_monitor.seasonal_policy import (
    ChargeWindow,
    InverterProfile,
    PeakWindow,
    SharedSchedule,
    TimeWindow,
    build_profile_plan,
    desired_daily_profile,
    ev_battery_wait,
    evaluate_tariff,
    next_peak_start,
    srp_holidays,
    weekly_ac_reference,
)


def at(value: str) -> datetime:
    return datetime.fromisoformat(value + "-07:00")


def shared(on_peak: bool | None, **changes: object) -> SharedSchedule:
    values = dict(enabled=True, valid=True, on_peak=on_peak, time_zone="America/Phoenix")
    values.update(changes)
    return SharedSchedule(**values)


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-11-04T04:59:59", False),
        ("2026-11-04T05:00:00", True),
        ("2026-11-04T08:59:59", True),
        ("2026-11-04T09:00:00", False),
        ("2026-11-04T16:59:59", False),
        ("2026-11-04T17:00:00", True),
        ("2026-11-04T20:59:59", True),
        ("2026-11-04T21:00:00", False),
        ("2026-07-08T13:59:59", False),
        ("2026-07-08T14:00:00", True),
        ("2026-07-08T19:59:59", True),
        ("2026-07-08T20:00:00", False),
    ],
)
def test_exact_tariff_boundaries(stamp: str, expected: bool) -> None:
    status = evaluate_tariff(at(stamp), shared=shared(expected))
    assert status.valid
    assert status.on_peak is expected
    assert status.ev_charging_allowed is (not expected)


def test_calendar_uses_phoenix_not_host_utc_or_dst() -> None:
    assert evaluate_tariff(datetime(2026, 11, 4, 12, tzinfo=UTC)).on_peak is True
    assert evaluate_tariff(datetime(2026, 7, 8, 21, tzinfo=UTC)).on_peak is True
    assert evaluate_tariff(at("2026-10-30T17:00:00")).season == "summer"
    assert evaluate_tariff(at("2026-11-02T05:00:00")).season == "winter"
    assert evaluate_tariff(at("2027-04-30T17:00:00")).season == "winter"
    assert evaluate_tariff(at("2027-05-03T17:00:00")).season == "summer"


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-01-01T17:30:00",  # New Year's Day
        "2026-05-25T17:30:00",  # Memorial Day
        "2026-07-03T17:30:00",  # Independence Day observed Friday
        "2026-09-07T17:30:00",  # Labor Day
        "2026-11-26T17:30:00",  # Thanksgiving
        "2026-12-25T17:30:00",  # Christmas
        "2027-12-31T17:30:00",  # Next year's New Year's Day observed Friday
    ],
)
def test_six_holidays_and_cross_year_observance(stamp: str) -> None:
    status = evaluate_tariff(at(stamp), shared=shared(False))
    assert status.valid
    assert status.day_kind == "holiday"
    assert status.holiday_name
    assert status.peak_windows == ()
    assert status.ev_charging_allowed
    assert len({name for name in srp_holidays(2026).values()}) == 6


def test_weekend_is_off_peak_and_next_boundary_skips_holiday() -> None:
    status = evaluate_tariff(at("2026-09-04T20:00:00"), shared=shared(False))
    assert status.next_transition == at("2026-09-08T14:00:00")
    weekend = evaluate_tariff(at("2026-11-07T18:00:00"), shared=shared(False))
    assert weekend.day_kind == "weekend"
    assert weekend.next_transition == at("2026-11-09T05:00:00")


def test_remaining_time_includes_seconds_and_skips_current_boundary() -> None:
    status = evaluate_tariff(at("2026-11-04T20:59:30"), shared=shared(True))
    assert status.minutes_to_transition == 0.5
    assert evaluate_tariff(at("2026-11-04T21:00:00")).next_transition == at(
        "2026-11-05T05:00:00"
    )


@pytest.mark.parametrize(
    "evidence",
    [
        shared(None),
        shared(False),  # Mismatch: calendar says peak.
        shared(True, enabled=False),
        shared(True, valid=None),
        shared(True, time_zone="America/Denver"),
    ],
)
def test_shared_unknown_disabled_invalid_or_mismatched_state_blocks(
    evidence: SharedSchedule,
) -> None:
    status = evaluate_tariff(at("2026-11-04T18:00:00"), shared=evidence)
    assert not status.valid
    assert status.expected_on_peak is True
    assert status.on_peak is None
    assert not status.ev_charging_allowed
    assert status.next_transition is None


def test_reference_calendar_alone_cannot_release_charging_or_admit_writes() -> None:
    stamp = at("2026-11-04T10:00:00")
    status = evaluate_tariff(stamp)
    assert status.valid and status.on_peak is False
    assert not status.shared_validated
    assert not status.ev_charging_allowed
    plan = build_profile_plan(
        stamp, shared=None, native_weekly_enabled=False, daily_plan_verified=True
    )
    assert not plan.can_apply


def test_naive_time_and_unknown_configuration_fail_closed() -> None:
    naive = evaluate_tariff(datetime(2026, 11, 4, 18))
    assert not naive.valid and naive.on_peak is None
    status = evaluate_tariff(at("2026-11-04T10:00:00"), schedule_valid=None)
    assert not status.valid and not status.ev_charging_allowed
    assert desired_daily_profile(datetime(2026, 11, 4, 18)) is None


def test_winter_profile_preserves_full_screenshot_combination() -> None:
    profile = desired_daily_profile(at("2026-11-04T10:00:00"))
    assert profile is not None
    assert [
        (x.window.start, x.window.end, x.power_kw, x.stop_soc) for x in profile.ac_windows
    ] == [
        ("21:00", "05:00", 2, 101),
        ("15:00", "17:00", 2, 101),
    ]
    assert profile.pv_windows == (TimeWindow("09:00", "15:00"),)
    assert [
        (x.window.start, x.window.end, x.grid_limit_kw, x.start_soc)
        for x in profile.peak_windows
    ] == [
        ("05:00", "09:00", 0, 21),
        ("17:00", "21:00", 0, 20),
    ]
    assert profile.global_ac_power_kw == 2
    assert profile.pv_power_kw == 12 and profile.pv_stop_soc == 100
    assert not profile.backup_enabled
    assert not profile.forced_discharge_enabled
    assert not profile.export_pv_only
    assert not profile.sporadic_charge
    # Every winter peak minute is excluded from AC/PV charging windows.
    for minute in list(range(5 * 60, 9 * 60)) + list(range(17 * 60, 21 * 60)):
        assert not any(x.window.contains_minute(minute) for x in profile.ac_windows)
        assert not any(x.contains_minute(minute) for x in profile.pv_windows)


@pytest.mark.parametrize(
    "stamp", ["2026-11-07T18:00:00", "2026-11-26T18:00:00", "2026-07-03T18:00:00"]
)
def test_non_peak_day_disables_battery_peak_dispatch_and_preserves_bounded_power(
    stamp: str,
) -> None:
    profile = desired_daily_profile(at(stamp))
    assert profile is not None
    assert not profile.peak_shaving_enabled and profile.peak_windows == ()
    assert profile.pv_priority_enabled and profile.pv_windows == (TimeWindow("09:00", "15:00"),)
    assert [
        (x.window.start, x.window.end, x.power_kw, x.stop_soc) for x in profile.ac_windows
    ] == [
        ("00:00", "12:00", 4, 101),
        ("12:00", "00:00", 4, 101),
    ]
    assert all(
        any(x.window.contains_minute(minute) for x in profile.ac_windows)
        for minute in range(1440)
    )


def test_weekly_authority_requires_full_backup_and_verified_daily_plan() -> None:
    stamp = at("2026-11-04T10:00:00")
    for weekly_state, backup, verified in [
        (None, True, True),
        (True, False, True),
        (True, True, False),
    ]:
        plan = build_profile_plan(
            stamp,
            shared=shared(False),
            native_weekly_enabled=weekly_state,
            weekly_backup_verified=backup,
            daily_plan_verified=verified,
        )
        assert not plan.can_apply and not plan.disable_native_weekly
    plan = build_profile_plan(
        stamp,
        shared=shared(False),
        native_weekly_enabled=True,
        weekly_backup_verified=True,
        daily_plan_verified=True,
    )
    assert plan.can_apply and plan.disable_native_weekly
    daily = build_profile_plan(
        stamp, shared=shared(False), native_weekly_enabled=False, daily_plan_verified=True
    )
    assert daily.can_apply and not daily.disable_native_weekly


def summer_baseline() -> InverterProfile:
    return InverterProfile(
        name="secure-live-backup",
        season="summer",
        day_kind="weekday",
        ac_windows=(ChargeWindow(TimeWindow("20:05", "09:00"), 2, 101),),
        pv_windows=(TimeWindow("09:00", "13:55"),),
        peak_windows=(PeakWindow(TimeWindow("13:55", "20:05"), 0, 21),),
    )


def test_summer_requires_full_verified_daily_baseline_and_preserves_it() -> None:
    stamp = at("2026-07-08T12:00:00")
    assert desired_daily_profile(stamp) is None
    baseline = summer_baseline()
    unverified = build_profile_plan(
        stamp,
        shared=shared(False),
        native_weekly_enabled=False,
        daily_plan_verified=True,
        summer_daily_profile=baseline,
    )
    assert not unverified.can_apply
    plan = build_profile_plan(
        stamp,
        shared=shared(False),
        native_weekly_enabled=False,
        daily_plan_verified=True,
        summer_daily_profile=baseline,
        summer_baseline_verified=True,
    )
    assert plan.can_apply and plan.desired_profile is not None
    assert plan.desired_profile.ac_windows == baseline.ac_windows
    assert plan.desired_profile.pv_windows == baseline.pv_windows
    assert plan.desired_profile.peak_windows == baseline.peak_windows
    assert plan.desired_profile.global_ac_power_kw == 2


def test_weekly_reference_never_silently_turns_weekday_four_kw_into_global_power() -> None:
    weekday = weekly_ac_reference(at("2026-07-06T10:00:00"))
    assert [(x.window.start, x.window.end, x.power_kw, x.stop_soc) for x in weekday] == [
        ("00:00", "13:55", 2, 100),
        ("20:05", "23:59", 4, 100),
    ]
    weekend = weekly_ac_reference(at("2026-07-11T10:00:00"))
    assert weekend[0].power_kw == 4 and weekend[0].all_day_intent
    assert weekly_ac_reference(at("2026-11-04T10:00:00")) == ()
    differing = InverterProfile(
        name="weekly-reference-not-global",
        season="summer",
        day_kind="weekday",
        ac_windows=weekday,
        pv_windows=(),
        peak_windows=(),
    )
    assert differing.global_ac_power_kw is None


def test_overnight_window_and_ambiguous_equal_boundaries() -> None:
    overnight = TimeWindow("21:00", "05:00")
    assert overnight.contains_minute(23 * 60)
    assert overnight.contains_minute(4 * 60 + 59)
    assert not overnight.contains_minute(5 * 60)
    with pytest.raises(ValueError):
        TimeWindow("00:00", "00:00")
    with pytest.raises(ValueError):
        TimeWindow("24:00", "05:00")
    with pytest.raises(ValueError):
        ChargeWindow(TimeWindow("00:00", "23:59"), 2, 102)


@pytest.mark.parametrize(
    "changes",
    [
        {"forced_discharge_enabled": True},
        {"backup_enabled": True},
        {"ac_windows": ()},
        {"peak_shaving_enabled": False},
        {"peak_windows": (PeakWindow(TimeWindow("15:00", "20:05"), 0, 21),)},
        {"ac_charge_enabled": "true"},
        {"pv_power_kw": 13},
        {"ac_charge_basis": "voltage"},
        {"ac_windows": (ChargeWindow(TimeWindow("19:00", "09:00"), 2, 101),)},
        {
            "ac_windows": (
                ChargeWindow(TimeWindow("00:00", "13:55"), 2, 100),
                ChargeWindow(TimeWindow("20:05", "23:59"), 4, 100),
            )
        },
    ],
)
def test_incomplete_or_contradictory_live_baseline_is_not_admitted(changes: dict) -> None:
    plan = build_profile_plan(
        at("2026-07-08T12:00:00"),
        shared=shared(False),
        native_weekly_enabled=False,
        daily_plan_verified=True,
        summer_daily_profile=replace(summer_baseline(), **changes),
        summer_baseline_verified=True,
    )
    assert not plan.can_apply
    assert plan.reasons


def test_winter_grid_charge_rate_sets_both_windows_and_defaults_to_screenshot() -> None:
    default = desired_daily_profile(at("2026-12-15T10:00:00"))
    assert default is not None and default.global_ac_power_kw == 2
    faster = desired_daily_profile(at("2026-12-15T10:00:00"), winter_ac_power_kw=6)
    assert faster is not None
    assert [(x.window.start, x.power_kw) for x in faster.ac_windows] == [
        ("21:00", 6),
        ("15:00", 6),
    ]
    assert faster.global_ac_power_kw == 6
    # Weekends keep their own off-peak recipe.
    weekend = desired_daily_profile(at("2026-12-19T10:00:00"), winter_ac_power_kw=6)
    assert weekend is not None and weekend.global_ac_power_kw == 4
    shared = SharedSchedule(True, True, False, "America/Phoenix")
    plan = build_profile_plan(
        at("2026-12-15T10:00:00"),
        shared=shared,
        native_weekly_enabled=False,
        daily_plan_verified=True,
        winter_ac_power_kw=6,
    )
    assert plan.can_apply and plan.desired_profile.global_ac_power_kw == 6
    with pytest.raises(ValueError):
        desired_daily_profile(at("2026-12-15T10:00:00"), winter_ac_power_kw=13)


def wait(stamp: str, **changes):
    values = {
        "enabled": True,
        "soc": 35.0,
        "soc_fresh": True,
        "target_soc": 70.0,
        "latest": time(23, 30),
        "tariff_valid": True,
        "schedule_verified": True,
    }
    values.update(changes)
    return ev_battery_wait(at(stamp), **values)


def test_next_peak_start_skips_weekends_and_holidays() -> None:
    assert next_peak_start(at("2026-12-15T21:30:00")) == at("2026-12-16T05:00:00")
    assert next_peak_start(at("2026-12-18T21:30:00")) == at("2026-12-21T05:00:00")
    # Christmas Day 2026 is a Friday holiday.
    assert next_peak_start(at("2026-12-24T21:30:00")) == at("2026-12-28T05:00:00")
    assert next_peak_start(datetime(2026, 12, 15, 21)) is None


def test_cars_wait_on_a_weeknight_until_the_battery_reaches_target() -> None:
    decision = wait("2026-12-15T21:30:00")
    assert decision.active
    assert decision.next_peak_start == at("2026-12-16T05:00:00")
    assert decision.deadline == at("2026-12-15T23:30:00")
    assert "35%" in decision.reason and "70%" in decision.reason
    assert not wait("2026-12-15T21:30:00", soc=70.0).active
    assert not wait("2026-12-15T23:30:00").active  # latest wait time reached
    assert not wait("2026-12-16T00:15:00").active
    # Sunday night before a Monday morning peak also counts.
    assert wait("2026-12-20T21:15:00").active
    # Already on in the evening peak's last hour, so 21:00 has no gap, but a
    # still-discharging battery above target on peak never latches the release.
    assert wait("2026-12-15T20:00:00").active
    assert wait("2026-12-15T20:59:00").active
    on_peak_high = wait("2026-12-15T20:30:00", soc=75.0)
    assert not on_peak_high.active and not on_peak_high.target_reached
    assert wait("2026-12-15T21:00:00", soc=70.0).target_reached
    # Only an off-peak wait expects the battery to be grid-charging.
    assert wait("2026-12-15T21:30:00").refill_expected
    assert not wait("2026-12-15T20:30:00").refill_expected


@pytest.mark.parametrize(
    ("stamp", "changes", "reason"),
    [
        ("2026-12-15T18:00:00", {}, "Outside the overnight refill window"),
        ("2026-12-15T19:59:00", {}, "Outside the overnight refill window"),
        ("2026-12-15T20:30:00", {"soc": 75.0}, "Battery is above its target"),
        ("2026-12-15T10:00:00", {}, "No morning peak next"),
        ("2026-12-18T21:30:00", {}, "Outside the overnight refill window"),
        ("2026-12-24T21:30:00", {}, "Outside the overnight refill window"),
        ("2026-12-20T19:30:00", {}, "Outside the overnight refill window"),
        ("2026-07-14T21:30:00", {}, "No morning peak next"),
        ("2026-12-15T21:30:00", {"enabled": False}, "Turned off"),
        ("2026-12-15T21:30:00", {"enabled": None}, "Turned off"),
        ("2026-12-15T21:30:00", {"tariff_valid": False}, "SRP schedule not validated"),
        ("2026-12-15T21:30:00", {"schedule_verified": False}, "Automatic EG4 schedule"),
        ("2026-12-15T21:30:00", {"soc_fresh": False}, "Battery level unknown"),
        ("2026-12-15T21:30:00", {"soc": None}, "Battery level unknown"),
        ("2026-12-15T21:30:00", {"soc": float("nan")}, "Battery level unknown"),
        ("2026-12-15T21:30:00", {"soc": 255.0}, "Battery level unknown"),
        ("2026-12-15T21:30:00", {"target_soc": None}, "Target battery level"),
        ("2026-12-15T21:30:00", {"latest": None}, "Latest wait time"),
        # A latest time at or after the peak resolves to the previous day: never hold.
        ("2026-12-15T21:30:00", {"latest": time(6, 0)}, "Past the latest wait time"),
    ],
)
def test_cars_are_never_held_without_complete_evidence(stamp, changes, reason) -> None:
    decision = wait(stamp, **changes)
    assert not decision.active
    assert decision.reason.startswith(reason)


def test_latest_wait_after_midnight_and_release_latch() -> None:
    early = wait("2026-12-16T00:30:00", latest=time(1, 0))
    assert early.active and early.deadline == at("2026-12-16T01:00:00")
    released = wait(
        "2026-12-15T22:30:00", soc=68.0, released_for=at("2026-12-16T05:00:00")
    )
    assert not released.active
    assert released.reason == "Battery reached its target for this morning"
    custom = wait(
        "2026-12-15T22:30:00",
        released_for=at("2026-12-16T05:00:00"),
        released_reason="Released: the home battery is not grid-charging",
    )
    assert not custom.active and custom.reason.startswith("Released:")
    # A release for an earlier morning does not carry over.
    assert wait("2026-12-15T22:30:00", released_for=at("2026-12-15T05:00:00")).active
    assert not ev_battery_wait(
        datetime(2026, 12, 15, 21, 30),
        enabled=True,
        soc=35.0,
        soc_fresh=True,
        target_soc=70.0,
        latest=time(23, 30),
        tariff_valid=True,
        schedule_verified=True,
    ).active

