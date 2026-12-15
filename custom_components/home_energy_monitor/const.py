"""Constants for Home Energy Monitor."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "home_energy_monitor"
PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SWITCH)

CONF_BATTERY_CAPACITY_KWH = "battery_capacity_kwh"
CONF_BATTERY_RESERVE_PERCENT = "battery_reserve_percent"
CONF_PEAK_IMPORT_THRESHOLD_KW = "peak_import_threshold_kw"
CONF_MIN_DISCHARGE_KW = "minimum_discharge_kw"
CONF_PLANNING_DISCHARGE_KW = "planning_discharge_kw"

DEFAULT_BATTERY_CAPACITY_KWH = 28.0
DEFAULT_BATTERY_RESERVE_PERCENT = 20.0
DEFAULT_PEAK_IMPORT_THRESHOLD_KW = 5.0
DEFAULT_MIN_DISCHARGE_KW = 0.3
DEFAULT_PLANNING_DISCHARGE_KW = 7.0

HELPER_BATTERY_CAPACITY = "input_number.home_energy_battery_capacity_kwh"
HELPER_BATTERY_RESERVE = "input_number.home_energy_battery_reserve_percent"
HELPER_PEAK_IMPORT_THRESHOLD = "input_number.home_energy_peak_import_threshold_kw"
HELPER_PLANNING_DISCHARGE = "input_number.home_energy_planning_discharge_kw"

# Winter weekday grid-charge rate (kW) for both AC windows (21:00-05:00 and
# 15:00-17:00), default 8 kW. An unreadable helper keeps the inverter's current
# rate (2 kW, the uploaded screenshot recipe, if that is out of range); only an
# explicit Home Assistant setting changes the inverter. The
# minimum is also 2 kW, so a just-created helper (HA starts it at its minimum)
# never asks for less than the screenshot recipe before its default is set.
HELPER_WINTER_GRID_CHARGE = "input_number.home_energy_winter_grid_charge_kw"
WINTER_GRID_CHARGE_MIN_KW = 2
WINTER_GRID_CHARGE_MAX_KW = 10

# "Car charges first, battery tops up last" overnight before a morning peak.
# The EG4 stops grid-charging the battery once the whole service draws about
# 11.6 kW (its 12 kW AC-input rating), so a 40 A car charger starves the
# refill. The cars pause at the peak start minus the time the battery needs to
# reach the target, plus a margin.
HELPER_EV_WAIT_ENABLED = "input_boolean.home_energy_ev_wait_for_battery"
HELPER_EV_WAIT_SOC = "input_number.home_energy_ev_wait_soc_percent"
HELPER_EV_WAIT_MARGIN = "input_number.home_energy_ev_wait_margin_minutes"
EV_WAIT_SOC_MIN = 25
EV_WAIT_SOC_MAX = 100
# Cars are only held while the automatic EG4 schedule is on and was verified
# this recently, and they are released for the morning if the battery shows no
# grid charging (at least EV_WAIT_MIN_CHARGE_W) for EV_WAIT_GRACE while held.
EV_WAIT_SCHEDULE_MAX_AGE = timedelta(minutes=30)
EV_WAIT_GRACE = timedelta(minutes=15)
EV_WAIT_MIN_CHARGE_W = 500
# How long a pause restored after an HA restart holds before the controller
# has read the inverter back (it does so within a minute or two).
EV_WAIT_RESTART_GRACE = timedelta(minutes=10)

PEAK_ON = "input_boolean.juicebox_srp_on_peak"
PEAK_SCHEDULE_VALID = "input_boolean.juicebox_srp_schedule_valid"
PEAK_HOLIDAY = "input_boolean.juicebox_srp_holiday"
PEAK_SUMMER_START_MONTH = "input_number.juicebox_srp_summer_start_month"
PEAK_SUMMER_END_MONTH = "input_number.juicebox_srp_summer_end_month"
PEAK_SUMMER_START = "input_datetime.juicebox_srp_summer_start"
PEAK_SUMMER_END = "input_datetime.juicebox_srp_summer_end"
PEAK_WINTER_1_START = "input_datetime.juicebox_srp_winter_window_1_start"
PEAK_WINTER_1_END = "input_datetime.juicebox_srp_winter_window_1_end"
PEAK_WINTER_2_START = "input_datetime.juicebox_srp_winter_window_2_start"
PEAK_WINTER_2_END = "input_datetime.juicebox_srp_winter_window_2_end"

UPDATE_INTERVAL = timedelta(minutes=1)
BATTERY_SMOOTHING_WINDOW = timedelta(minutes=15)
BATTERY_MINIMUM_SAMPLE_SPAN = timedelta(minutes=5)
RECONCILIATION_INTERVAL = timedelta(hours=4)

EG4_STALE_AFTER = timedelta(minutes=10)
ENPHASE_STALE_AFTER = timedelta(minutes=5)
TIGO_STALE_AFTER = timedelta(minutes=45)

CALCULATION_VERSION = "1.0"
MODEL_NAME = "EG4 CT + Enphase AC correction"

UNKNOWN_STATES = frozenset({"", "unknown", "unavailable", "none", "null"})
