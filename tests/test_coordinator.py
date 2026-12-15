"""Measurement-source selection, freshness, and Recorder failure regressions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import State
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_energy_monitor import coordinator as coordinator_module
from custom_components.home_energy_monitor.const import DOMAIN
from custom_components.home_energy_monitor.coordinator import (
    HomeEnergyCoordinator,
    _energy_kwh,
    _power_w,
)
from custom_components.home_energy_monitor.discovery import SourceEntities
from custom_components.home_energy_monitor.sensor import (
    _enphase_attrs,
    _reconciliation_attrs,
    _tigo_comparison_attrs,
)


def state(entity_id, value, *, sampled_at=None, unit="W", attributes=None):
    """Build a source report whose measurement time can differ from retrieval time."""
    sampled_at = sampled_at or datetime.now(UTC)
    return State(
        entity_id,
        str(value),
        {"unit_of_measurement": unit, **(attributes or {})},
        last_changed=sampled_at,
        last_updated=sampled_at,
        last_reported=sampled_at,
    )


@pytest.fixture
def model(hass, monkeypatch):
    """A real coordinator with controlled integration state reports."""
    sources = SourceEntities(
        eg4_pv_power="sensor.eg4_pv",
        eg4_ac_power="sensor.eg4_ac",
        eg4_rectifier_power="sensor.eg4_rectifier",
        eg4_metered_load_power="sensor.eg4_load",
        eg4_grid_power="sensor.eg4_grid",
        eg4_battery_power="sensor.eg4_battery",
        eg4_battery_soc="sensor.eg4_soc",
        eg4_yield_lifetime="sensor.eg4_yield",
        eg4_grid_import_lifetime="sensor.eg4_import_total",
        eg4_grid_export_lifetime="sensor.eg4_export_total",
        enphase_power="sensor.envoy_power",
        enphase_lifetime="sensor.envoy_energy",
        enphase_cloud_power="sensor.enphase_cloud_power",
        tigo_power="sensor.tigo_power",
        tigo_last_cloud_update="sensor.tigo_sample",
    )
    entry = MockConfigEntry(domain=DOMAIN, data={"allow_enphase_cloud_power_fallback": True})
    entry.add_to_hass(hass)
    coordinator = HomeEnergyCoordinator(hass, entry, sources)
    reports: dict[str, State] = {}
    monkeypatch.setattr(coordinator, "_state", reports.get)
    return coordinator, reports


def cloud_report(now, *, age=timedelta(minutes=4), **changes):
    """The verified cloud integration's normal publication metadata."""
    attributes = {
        "source": "app-api:get_latest_power",
        "sampled_at_utc": (now - age).isoformat(),
        "freshness_reference_utc": (now - age).isoformat(),
        "using_stale": False,
        "using_cached": False,
    }
    attributes.update(changes)
    return state("sensor.enphase_cloud_power", 500, attributes=attributes)


@pytest.mark.parametrize(
    ("unit", "value", "expected"),
    [
        ("kW", "1.5", 1500),
        ("mW", "1000", 1),
        ("kWh", "1", None),
        ("", "1", None),
        ("W", "nan", None),
        ("W", "inf", None),
    ],
)
def test_power_rejects_unknown_units_and_nonfinite_reports(unit, value, expected):
    assert _power_w(state("sensor.power", value, unit=unit)) == expected


def test_cumulative_units_are_converted_without_guessing():
    assert _energy_kwh(state("sensor.energy", "1.5", unit="MWh")) == 1500
    assert _energy_kwh(state("sensor.energy", "1.5", unit="W")) is None
    assert _energy_kwh(state("sensor.energy", "nan", unit="kWh")) is None


async def test_local_enphase_is_selected_once_even_when_cloud_is_present(model):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.envoy_power"] = state("sensor.envoy_power", 1.25, unit="kW")
    reports["sensor.enphase_cloud_power"] = cloud_report(now)

    selected = coordinator._enphase_power(now)

    assert selected.power_w == 1250
    assert selected.entity_id == "sensor.envoy_power"
    assert selected.cloud_fallback is False


async def test_cloud_cannot_fill_outage_before_whole_array_equivalence_is_verified(model, hass):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.enphase_cloud_power"] = cloud_report(now)
    hass.config_entries.async_update_entry(coordinator.entry, data={})

    assert coordinator._enphase_power(now).power_w is None


@pytest.mark.parametrize(
    "changes",
    [
        {"using_stale": True},
        {"using_cached": True},
        {"source": "unverified-provider"},
        {"sampled_at_utc": "2026-11-04T12:00:00"},
        {"freshness_reference_utc": "invalid"},
        {"sampled_at_utc": None},
    ],
)
async def test_unverified_or_cached_cloud_never_fills_a_local_outage(model, changes):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.envoy_power"] = state("sensor.envoy_power", "unavailable")
    reports["sensor.enphase_cloud_power"] = cloud_report(now, **changes)

    selected = coordinator._enphase_power(now)

    assert selected.power_w is None
    assert selected.cloud_fallback is False


async def test_cloud_sample_time_not_recent_ha_retrieval_controls_expiry(model):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.enphase_cloud_power"] = cloud_report(now, age=timedelta(minutes=11))

    assert coordinator._enphase_power(now).power_w is None

    reports["sensor.enphase_cloud_power"] = cloud_report(now, age=timedelta(minutes=-2))
    assert coordinator._enphase_power(now).power_w is None


async def test_outage_fallback_is_estimated_and_never_splices_energy_counters(
    model, monkeypatch
):
    coordinator, reports = model
    now = datetime.now(UTC)
    powers = {
        "sensor.eg4_pv": 10000,
        "sensor.eg4_ac": 9500,
        "sensor.eg4_rectifier": 0,
        "sensor.eg4_load": 5500,
        "sensor.eg4_grid": -4000,
        "sensor.eg4_battery": 0,
    }
    reports.update({entity: state(entity, value) for entity, value in powers.items()})
    reports["sensor.eg4_soc"] = state("sensor.eg4_soc", 80, unit="%")
    reports["sensor.eg4_yield"] = state("sensor.eg4_yield", 1000, unit="kWh")
    reports["sensor.envoy_power"] = state("sensor.envoy_power", "unavailable")
    reports["sensor.envoy_energy"] = state("sensor.envoy_energy", "unavailable", unit="MWh")
    reports["sensor.enphase_cloud_power"] = cloud_report(now)
    monkeypatch.setattr(coordinator, "_async_refresh_reconciliation", AsyncMock())
    monkeypatch.setattr(coordinator, "_async_refresh_tigo_alignment", AsyncMock())

    snapshot = await coordinator._async_update_data()

    assert snapshot.calculation.combined_solar_power_w == 10500
    assert snapshot.calculation.whole_home_load_w == 6000
    assert snapshot.calculation.grid_export_w == 4000
    assert snapshot.calculation.combined_solar_energy_kwh is None
    assert snapshot.enphase_cloud_fallback is True
    assert snapshot.telemetry_healthy is False
    assert snapshot.source_health == "degraded"
    provenance = _enphase_attrs(snapshot)
    assert provenance["enphase_power_entity"] == "sensor.enphase_cloud_power"
    assert "Estimate" in provenance["power_quality"]

    # Local recovery returns to its original history/measurement family.
    reports["sensor.envoy_power"] = state("sensor.envoy_power", 0.75, unit="kW")
    reports["sensor.envoy_energy"] = state("sensor.envoy_energy", 2, unit="MWh")
    recovered = await coordinator._async_update_data()
    assert recovered.enphase_cloud_fallback is False
    assert recovered.enphase_power_entity == "sensor.envoy_power"
    assert recovered.calculation.combined_solar_power_w == 10750
    assert recovered.calculation.combined_solar_energy_kwh == 3000


async def test_tigo_comparison_expires_even_if_provider_timestamp_stays_unchanged(
    model, monkeypatch
):
    coordinator, reports = model
    now = datetime.now(UTC)
    sampled_at = now - timedelta(minutes=5)
    reports["sensor.tigo_power"] = state("sensor.tigo_power", 1000)
    reports["sensor.tigo_sample"] = state("sensor.tigo_sample", sampled_at.isoformat())
    eg4 = state("sensor.eg4_pv", 2000, sampled_at=sampled_at + timedelta(seconds=45))
    recorder = SimpleNamespace(
        async_add_executor_job=AsyncMock(return_value={"sensor.eg4_pv": [eg4]})
    )
    monkeypatch.setattr(coordinator_module, "get_instance", lambda _hass: recorder)

    await coordinator._async_refresh_tigo_alignment(now)
    assert coordinator._tigo_ratio_percent == 50
    assert coordinator._tigo_alignment_skew_seconds == 45
    assert coordinator._tigo_aligned_sample_at == sampled_at + timedelta(seconds=45)

    await coordinator._async_refresh_tigo_alignment(now + timedelta(minutes=41))
    assert coordinator._tigo_ratio_percent is None
    assert coordinator._tigo_aligned_eg4_w is None
    assert "stale" in coordinator._tigo_alignment_reason
    assert recorder.async_add_executor_job.await_count == 1


async def test_tigo_stops_publishing_previous_ratio_when_current_report_is_missing(
    model, monkeypatch
):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.tigo_power"] = state("sensor.tigo_power", 1000)
    reports["sensor.tigo_sample"] = state("sensor.tigo_sample", now.isoformat())
    recorder = SimpleNamespace(
        async_add_executor_job=AsyncMock(
            return_value={"sensor.eg4_pv": [state("sensor.eg4_pv", 2000)]}
        )
    )
    monkeypatch.setattr(coordinator_module, "get_instance", lambda _hass: recorder)
    await coordinator._async_refresh_tigo_alignment(now)
    assert coordinator._tigo_ratio_percent == 50

    reports["sensor.tigo_power"] = state("sensor.tigo_power", "unavailable")
    await coordinator._async_refresh_tigo_alignment(now + timedelta(minutes=1))
    assert coordinator._tigo_ratio_percent is None
    assert coordinator._tigo_aligned_sample_at is None


async def test_tigo_rejects_a_close_looking_ratio_when_time_skew_is_too_large(
    model, monkeypatch
):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.tigo_power"] = state("sensor.tigo_power", 1000)
    reports["sensor.tigo_sample"] = state("sensor.tigo_sample", now.isoformat())
    eg4 = state("sensor.eg4_pv", 1001, sampled_at=now - timedelta(minutes=4))
    recorder = SimpleNamespace(
        async_add_executor_job=AsyncMock(return_value={"sensor.eg4_pv": [eg4]})
    )
    monkeypatch.setattr(coordinator_module, "get_instance", lambda _hass: recorder)

    await coordinator._async_refresh_tigo_alignment(now)

    assert coordinator._tigo_ratio_percent is None
    assert coordinator._tigo_alignment_skew_seconds is None
    assert "three minutes" in coordinator._tigo_alignment_reason


async def test_reconciliation_failure_clears_previously_matching_comparison(model, monkeypatch):
    coordinator, _reports = model
    now = datetime(2026, 11, 4, 15, tzinfo=UTC)
    midnight = datetime(2026, 11, 3, 7, tzinfo=UTC)
    hours = [(midnight + timedelta(hours=hour)).timestamp() for hour in range(24)]
    metadata = {"srp_energy_monitor:test_energy_net": object()}
    srp = {"srp_energy_monitor:test_energy_net": [{"start": t, "state": 1} for t in hours]}
    eg4 = {
        "sensor.eg4_import_total": [{"start": t, "change": 2} for t in hours],
        "sensor.eg4_export_total": [{"start": t, "change": 1} for t in hours],
    }
    recorder = SimpleNamespace(
        async_add_executor_job=AsyncMock(side_effect=[metadata, srp, eg4])
    )
    monkeypatch.setattr(coordinator_module, "get_instance", lambda _hass: recorder)

    await coordinator._async_refresh_reconciliation(now)
    assert coordinator._reconciliation is not None
    assert coordinator._reconciliation.matches is True
    assert (
        _reconciliation_attrs(
            SimpleNamespace(
                reconciliation=coordinator._reconciliation,
                reconciliation_refreshed_at=coordinator._reconciliation_refreshed_at,
                reconciliation_error=coordinator._reconciliation_error,
            )
        )["eg4_hour_count"]
        == 24
    )

    recorder.async_add_executor_job = AsyncMock(
        side_effect=RuntimeError("Recorder unavailable")
    )
    await coordinator._async_refresh_reconciliation(now + timedelta(hours=5))
    assert coordinator._reconciliation is None
    assert coordinator._reconciliation_error is not None
    assert coordinator._reconciliation_refreshed_at == now


def test_tigo_provenance_includes_both_measurement_times():
    sample = datetime(2026, 11, 4, 22, tzinfo=UTC)
    attrs = _tigo_comparison_attrs(
        SimpleNamespace(
            tigo_sample_at=sample,
            tigo_aligned_sample_at=sample + timedelta(seconds=30),
            tigo_cloud_age_minutes=6,
            tigo_alignment_skew_seconds=30,
            tigo_alignment_reason="Comparable samples",
            tigo_to_eg4_percent=50,
        )
    )
    assert attrs["tigo_sample_at"] != attrs["eg4_sample_at"]
    assert attrs["alignment_skew_seconds"] == 30
    assert attrs["ratio_available"] is True


@pytest.mark.parametrize(
    ("value", "unit"),
    [
        ("unavailable", "W"),
        ("unknown", "W"),
        ("nan", "W"),
        ("inf", "W"),
        ("100", "kWh"),
    ],
)
async def test_invalid_power_has_no_ha_report_age_even_when_republished(model, value, unit):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.eg4_battery"] = state(
        "sensor.eg4_battery", value, unit=unit, sampled_at=now
    )
    assert coordinator._age_minutes("sensor.eg4_battery", now) is None


@pytest.mark.parametrize("soc", ["unavailable", "nan", -1, 101])
async def test_invalid_soc_has_no_ha_report_age(model, soc):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.eg4_soc"] = state("sensor.eg4_soc", soc, unit="%", sampled_at=now)
    assert coordinator._age_minutes("sensor.eg4_soc", now) is None


async def test_valid_zero_retains_report_age_and_future_report_is_not_fresh(model):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.eg4_grid"] = state(
        "sensor.eg4_grid", 0, sampled_at=now - timedelta(minutes=2)
    )
    assert coordinator._age_minutes("sensor.eg4_grid", now) == 2
    reports["sensor.eg4_grid"] = state(
        "sensor.eg4_grid", 0, sampled_at=now + timedelta(minutes=2)
    )
    assert coordinator._age_minutes("sensor.eg4_grid", now) is None


async def test_soc_with_wrong_units_has_no_report_age(model):
    coordinator, reports = model
    now = datetime.now(UTC)
    reports["sensor.eg4_soc"] = state("sensor.eg4_soc", 80, unit="W", sampled_at=now)
    assert coordinator._age_minutes("sensor.eg4_soc", now) is None



def _wait_settings(reports, **changes):
    values = {
        "input_boolean.home_energy_ev_wait_for_battery": "on",
        "input_number.home_energy_ev_wait_soc_percent": "70",
        "input_number.home_energy_ev_wait_margin_minutes": "30",
        "input_number.home_energy_winter_grid_charge_kw": "10",
        "input_boolean.juicebox_srp_schedule_enabled": "on",
        "input_boolean.juicebox_srp_schedule_valid": "on",
        "input_boolean.juicebox_srp_on_peak": "off",
    }
    values.update(changes)
    for entity_id, value in values.items():
        reports[entity_id] = state(entity_id, value, unit="")


async def test_ev_wait_plans_from_the_rate_and_releases_once_target_is_reached(model):
    coordinator, reports = model
    await coordinator.hass.config.async_set_time_zone("America/Phoenix")
    control = SimpleNamespace(enabled=True, status="Applied and verified", last_verified=None)
    coordinator.energy_control = control
    _wait_settings(reports)

    def at_time(stamp, soc, battery_w=6000):
        moment = datetime.fromisoformat(stamp + "-07:00")
        control.last_verified = moment
        return coordinator._ev_battery_wait(moment, soc, True, battery_w)

    # 40% -> 70% of 28 kWh at 7.6 kW effective, done 30 min early: pause at 03:23.
    planned = at_time("2026-12-16T01:00:00", 40.0)
    assert not planned.active and planned.top_up_start.strftime("%H:%M") == "03:23"
    assert at_time("2026-12-16T03:23:00", 40.0).active
    # The pause holds while the battery rises, then releases at the target.
    assert at_time("2026-12-16T03:50:00", 55.0).active
    assert not at_time("2026-12-16T04:10:00", 70.0).active
    assert not at_time("2026-12-16T04:12:00", 69.0).active  # latched
    # The next weeknight starts fresh.
    assert at_time("2026-12-17T03:40:00", 40.0).active
    # A changed target re-opens the night's decision.
    assert not at_time("2026-12-18T03:40:00", 72.0).active
    assert not at_time("2026-12-18T03:41:00", 69.0).active
    _wait_settings(reports, **{"input_number.home_energy_ev_wait_soc_percent": "85"})
    replanned = at_time("2026-12-18T03:42:00", 69.0)
    assert not replanned.active and replanned.top_up_start.strftime("%H:%M") == "03:54"
    assert at_time("2026-12-18T03:54:00", 69.0).active
    # The planning rate is the lower of the requested and last verified rates;
    # with neither known the cars are not held at all.
    control.applied_winter_ac_kw = 8.0
    assert coordinator._ev_wait_rate_kw() == 8.0
    _wait_settings(reports, **{"input_number.home_energy_winter_grid_charge_kw": "unavailable"})
    assert coordinator._ev_wait_rate_kw() == 8.0
    del control.applied_winter_ac_kw
    assert coordinator._ev_wait_rate_kw() is None
    unknown = at_time("2026-12-21T03:45:00", 40.0)
    assert not unknown.active and unknown.reason == "Top-up settings are not valid"
    # The shared on-peak flag lagging a boundary does not drop the wait, but an
    # invalid shared schedule, an out-of-range target or a missing margin does.
    _wait_settings(reports, **{"input_boolean.juicebox_srp_on_peak": "on"})
    assert at_time("2026-12-21T03:45:00", 40.0).active
    for change in (
        {"input_boolean.juicebox_srp_schedule_valid": "off"},
        {"input_number.home_energy_ev_wait_soc_percent": "10"},
        {"input_number.home_energy_ev_wait_margin_minutes": "unavailable"},
    ):
        _wait_settings(reports, **change)
        assert not at_time("2026-12-22T03:45:00", 40.0).active
    # Above target during the evening peak never latches the morning release.
    _wait_settings(reports)
    assert not at_time("2026-12-22T20:30:00", 75.0).target_reached


async def test_ev_wait_pause_replans_on_new_target_or_off_and_survives_restart(model):
    coordinator, reports = model
    await coordinator.hass.config.async_set_time_zone("America/Phoenix")
    control = SimpleNamespace(enabled=True, status="Applied and verified", last_verified=None)
    coordinator.energy_control = control
    _wait_settings(reports)

    def at_time(stamp, soc, battery_w=6000):
        moment = datetime.fromisoformat(stamp + "-07:00")
        control.last_verified = moment
        return coordinator._ev_battery_wait(moment, soc, True, battery_w)

    assert at_time("2026-12-16T03:23:00", 40.0).active
    # Lowering the target mid-pause replans: 45% -> 50% needs 11 minutes.
    _wait_settings(reports, **{"input_number.home_energy_ev_wait_soc_percent": "50"})
    lowered = at_time("2026-12-16T03:30:00", 45.0)
    assert not lowered.active and lowered.top_up_start.strftime("%H:%M") == "04:18"
    assert at_time("2026-12-16T04:18:00", 45.0).active
    # Turning the wait off forgets the pause; turning it back on replans.
    _wait_settings(reports, **{"input_boolean.home_energy_ev_wait_for_battery": "off"})
    assert not at_time("2026-12-17T03:30:00", 40.0).active
    _wait_settings(reports)
    assert at_time("2026-12-17T03:30:00", 40.0).active
    assert coordinator._ev_wait_started_for is not None

    # A restart mid-pause restores it instead of replanning (66% -> 70% would
    # replan to 04:21 and restart the car until then).
    await coordinator._async_save_ev_wait()
    saved = coordinator._ev_wait_latches()
    coordinator._ev_wait_started_for = coordinator._ev_wait_started_target = None
    coordinator._ev_wait_released_for = coordinator._ev_wait_release_reason = None
    await coordinator.async_load_ev_wait()
    assert coordinator._ev_wait_latches() == saved
    assert at_time("2026-12-17T04:00:00", 66.0).active
    # A release survives too.
    assert not at_time("2026-12-17T04:20:00", 70.0).active
    await coordinator._async_save_ev_wait()
    coordinator._ev_wait_released_for = None
    await coordinator.async_load_ev_wait()
    assert coordinator._ev_wait_released_for == datetime.fromisoformat(
        "2026-12-17T05:00:00-07:00"
    )
    # A non-object file only loses the latches too.
    await coordinator._ev_wait_store.async_save(["bad"])
    await coordinator.async_load_ev_wait()
    assert coordinator._ev_wait_released_for is None
    # A garbled file only loses the latches.
    await coordinator._ev_wait_store.async_save(
        {"started_for": "nonsense", "started_target": "70", "released_for": 5}
    )
    await coordinator.async_load_ev_wait()
    assert coordinator._ev_wait_latches() == {
        "started_for": None,
        "started_target": None,
        "released_for": None,
        "release_reason": None,
        "released_target": None,
    }


async def test_ev_wait_needs_a_verified_schedule_and_a_battery_that_charges(model):
    coordinator, reports = model
    await coordinator.hass.config.async_set_time_zone("America/Phoenix")
    start = datetime.fromisoformat("2026-12-16T03:45:00-07:00")
    _wait_settings(reports)
    # No controller, a disabled one, or one not verified within 30 minutes.
    assert not coordinator._ev_battery_wait(start, 40.0, True, 0).active
    control = SimpleNamespace(enabled=False, status="Applied and verified", last_verified=start)
    coordinator.energy_control = control
    assert not coordinator._ev_battery_wait(start, 40.0, True, 0).active
    control.enabled, control.last_verified = True, start - timedelta(minutes=31)
    assert not coordinator._ev_battery_wait(start, 40.0, True, 0).active
    control.status, control.last_verified = "Error; prior settings restored", start
    assert not coordinator._ev_battery_wait(start, 40.0, True, 0).active
    # A pre-write "Blocked" keeps a recent verification eligible; a stale one does not.
    control.status = "Blocked"
    assert coordinator._ev_battery_wait(start, 40.0, True, 6000).active
    control.last_verified = start - timedelta(minutes=31)
    assert not coordinator._ev_battery_wait(start, 40.0, True, 6000).active
    control.status = "Applied and verified"
    coordinator._ev_wait_since = coordinator._ev_wait_last_charge = None

    def at_minute(minutes, battery_w):
        moment = start + timedelta(minutes=minutes)
        control.last_verified = moment
        return coordinator._ev_battery_wait(moment, 40.0, True, battery_w)

    # Charging keeps the hold; 15 minutes with no grid charging releases it.
    assert at_minute(0, 5800).active
    assert at_minute(14, 5800).active
    assert at_minute(20, 5800).active
    assert at_minute(25, 100).active
    assert at_minute(34, None).active
    released = at_minute(35, 0)
    assert not released.active
    assert released.reason == "Released: the home battery is not grid-charging"
    later = at_minute(60, 6000)
    assert not later.active and later.reason.startswith("Released:")
    tomorrow = datetime.fromisoformat("2026-12-17T03:40:00-07:00")
    control.last_verified = tomorrow
    assert coordinator._ev_battery_wait(tomorrow, 40.0, True, 6000).active

    # Charge now starves the refill but must not use up the grace period.
    def on_night(minutes, battery_w):
        moment = tomorrow + timedelta(minutes=minutes)
        control.last_verified = moment
        return coordinator._ev_battery_wait(moment, 40.0, True, battery_w)

    reports["timer.openevse_charge_override"] = state(
        "timer.openevse_charge_override", "active", unit=""
    )
    assert on_night(10, 0).active
    assert on_night(40, 0).active  # 30 minutes of no refill under Charge now
    reports["timer.openevse_charge_override"] = state(
        "timer.openevse_charge_override", "idle", unit=""
    )
    assert on_night(41, 0).active  # timer restarted from the override's last minute
    assert on_night(54, 0).active
    assert not on_night(55, 0).active


async def test_ev_wait_restored_pause_survives_boot_and_off_clears_release(model):
    coordinator, reports = model
    await coordinator.hass.config.async_set_time_zone("America/Phoenix")
    _wait_settings(reports)
    peak = datetime.fromisoformat("2026-12-16T05:00:00-07:00")
    await coordinator._ev_wait_store.async_save(
        {"started_for": peak.isoformat(), "started_target": 70.0}
    )
    await coordinator.async_load_ev_wait()
    assert coordinator._ev_wait_loaded_at is not None
    now = datetime.fromisoformat("2026-12-16T04:00:00-07:00")
    coordinator._ev_wait_loaded_at = now  # as if HA had just started at 04:00
    # Helpers still loading at boot leave the restored pause alone.
    _wait_settings(
        reports,
        **{
            "input_boolean.home_energy_ev_wait_for_battery": "unavailable",
            "input_number.home_energy_ev_wait_soc_percent": "unavailable",
        },
    )
    assert not coordinator._ev_battery_wait(now, 66.0, True, 6000).active
    assert coordinator._ev_wait_started_for == peak
    _wait_settings(reports)
    # Before the controller exists or has re-read the inverter, the restored
    # pause holds (66% -> 70% would otherwise replan to 04:21).
    assert coordinator._ev_battery_wait(now, 66.0, True, 6000).active
    control = SimpleNamespace(enabled=True, status="Starting", last_verified=None)
    coordinator.energy_control = control
    assert coordinator._ev_battery_wait(now + timedelta(minutes=9), 67.0, True, 6000).active
    # ...for ten minutes at most, and never with the controller off.
    expired = coordinator._ev_battery_wait(now + timedelta(minutes=11), 67.0, True, 6000)
    assert not expired.active
    control.enabled = False
    assert not coordinator._ev_battery_wait(now + timedelta(minutes=5), 67.0, True, 6000).active
    # An explicit off clears a release too, so on replans the night.
    control.enabled, control.status = True, "Applied and verified"
    later = datetime.fromisoformat("2026-12-17T03:40:00-07:00")
    control.last_verified = later
    coordinator._ev_wait_released_for = datetime.fromisoformat("2026-12-17T05:00:00-07:00")
    coordinator._ev_wait_release_reason = "Released: the home battery is not grid-charging"
    coordinator._ev_wait_released_target = 70.0
    assert not coordinator._ev_battery_wait(later, 40.0, True, 6000).active
    _wait_settings(reports, **{"input_boolean.home_energy_ev_wait_for_battery": "off"})
    coordinator._ev_battery_wait(later, 40.0, True, 6000)
    _wait_settings(reports)
    assert coordinator._ev_battery_wait(later, 40.0, True, 6000).active
