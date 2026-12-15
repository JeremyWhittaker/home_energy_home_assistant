# Home Energy for Home Assistant

This project turns Jeremy's EG4, Enphase, Tigo, battery, and SRP data into one combined whole-property energy view.

The central rule is simple: **EG4's grid CT is the selected live net reading at the utility boundary.** EG4 and Enphase are separate solar arrays. Tigo watches the EG4 panels only, so Tigo must never be added as a third source of solar production. SRP's separate consumption/generation fields have not been verified as independent import/export or array-production measurements. Only its signed net energy is used to check the EG4 grid CT.

## Dashboard

The commissioned dashboard is live at **[Home Energy](http://172.16.106.12:8123/home-energy/whole-home)**.

Views:

- **Whole Home:** `/home-energy/whole-home`
- Solar Arrays: `/home-energy/solar-arrays`
- Battery & Backup: `/home-energy/battery-backup`
- Grid & SRP: `/home-energy/grid-srp`
- Peak Strategy: `/home-energy/peak-strategy`
- **Peak Controls:** `/home-energy/peak-controls`
- Diagnostics: `/home-energy/diagnostics`

**Grid & SRP** separates live grid exchange, daily net-meter comparison and demand/billing.
Its Daily demand check compares SRP's daily maximum with half-hour readings; missing evidence
stays incomplete. Tap the tile for the date and winning half-hour. Reported cycle maximum is
labelled separately from current-cycle demand. Actual bill dollar line items are not imported;
the total bill projection is not a demand-charge amount.

On this installation, the observability owner composes EG4, Enphase, Tigo, SRP and charging details inside Home Energy. Their original direct URLs, including **[EG4 Solar & Battery](http://172.16.106.12:8123/eg4-energy/live)**, remain available. Each equipment project retains its own source configuration.

The dedicated [EG4 project](https://github.com/JeremyWhittaker/eg4_home_assistant) owns inverter and battery detail. This project combines EG4 with the separate Enphase array and utility data. On November 4 the local dongle readings were unavailable; cloud readings supplied the working EG4 monitoring and seasonal controller.

Initial commissioning took place on August 30–31, 2026; the seasonal rebuild was installed November 4. **0.2.2 is installed as of November 5.** Core reports RUNNING, the original entry is loaded and saved inverter/A/C switches are preserved. Dashboard and alert configuration has exact readback, with 11 dashboard and 103 automation template checks; all 28 desktop/mobile light/dark cases passed. Fresh runtime and guarded winter verification passed. The next natural peak start and an unexplained non-schedule parameter difference remain open; see [Commissioning](docs/COMMISSIONING.md).

Restart acceptance requires Core to report **RUNNING** as well as the original integration entry being loaded. An available API can precede completed startup; thermostat and shared-policy readiness are additional live checks.

The November 5 05:00 battery start was not proven: reported charging was followed by unavailable readings. A later watch recorded 109 qualified peak-demand observations with battery support. The 09:00 watch confirmed off-peak non-discharge and charger permission release, but solar had already caused reported battery charging before 09:00, so a timer-caused stop was not isolated. These results do not establish savings or actual EV energy gain.

## The system in one picture

```text
EG4 panels + Tigo ──DC──> EG4 inverter <──> batteries
                              ├──> local backup loads (unmetered separately)
                              └──> shared AC connection <── Enphase array
                                           ├──> main-panel loads (unmetered separately)
                                           └──> service-line CTs <──> SRP meter
```

The November 4 Tigo observation was **43 of 44** modules reporting; position **C4** is the known long-term outage. The two EG4 batteries provide roughly **28 kWh nominal** storage and normally stop supplementing the home at **20% SOC**.

## What the headline numbers mean

| Reading | Meaning | Quality |
| --- | --- | --- |
| Combined solar | EG4 PV DC + local Enphase AC | Estimated; mixed DC/AC basis |
| Combined AC supply | EG4 AC + Enphase AC | Derived |
| Whole-home load | EG4 AC + Enphase AC + signed grid − rectifier | Derived and balance-checked |
| Grid net | EG4 whole-property CT; positive import, negative export | Measured |
| Battery net | Negative of EG4 raw battery power; positive is discharge | Derived sign normalization |
| SRP settled net | Sum of raw SRP hourly net intervals | Utility settled and delayed |

The dashboard does **not** claim separate backup-panel and regular-panel loads. No installed sensor measures that boundary independently. A dedicated CT/submeter is required to add that split honestly.

## Alerts

The reviewed alert configuration and 0.2.2 controller/measurement changes are installed. Natural failure and boundary observations remain separate acceptance.

Three alert automations notify the existing `script.notify_family` targets and create a persistent Home Assistant notification:

1. Battery reaches the commissioned reserve, including the exact 20% floor. It also alerts if a peak window begins while the battery is already at reserve.
2. During an SRP peak, valid central and conservative 15-minute forecasts both predict reserve before peak ends. The central estimate uses recent average discharge; a planning-floor-only shortfall does not warn the household.
3. During that window, whole-property grid import remains above the editable threshold—5 kW by default—for five minutes during peak.

The conservative forecast uses energy above reserve and the greater of recent p80 discharge or the existing 7 kW planning load. It continues to govern the separate HVAC risk response; the household warning and status require the central forecast to agree. Forecasts fail unavailable when telemetry is stale or the sample window is too short.

Four additional automations create persistent Home Assistant diagnostics without adding push recipients or controlling equipment: ten minutes of missing peak battery support despite reported import above 0.5 kW and a load deficit; ten minutes of unusable EG4 battery/SOC/grid values during peak; immediate recovery-required/retry-stop or 30 minutes Blocked; and a saved-profile mismatch at 04:30 or 16:30. Peak diagnostics are limited to one per window, and controller faults to one per continuous status incident. The separate existing 5 kW import threshold and 7 kW planning helper remain unchanged. See [Operations](docs/OPERATIONS.md#peak-failure-diagnostics) for qualification and restart limits.

The **Peak Controls** tab follows every valid SRP peak, including both winter windows. Its optional battery-risk cooling response acts only while the family is home. Defaults are a 25% battery guardrail, a 2°F increase, all three zones selected and an 80°F ceiling. It can respond once per actual morning/evening period when battery reserve is threatened or grid import stays high for five minutes.

The response preserves HVAC modes and snapshots each target before changing it. Manual changes release ownership. At peak end, departure, disabled control or invalid/stale rules, it conditionally restores still-owned targets before reporting inactive. The separate mode-aware household comfort/away scheduler can then take over without racing restoration; old 6–8 PM helpers remain only for existing references.

## Automatic inverter scheduling

The deployed seasonal controller provides a separate **Automatic EG4 schedule** switch. It starts off, persists its choice and uses the existing loaded EG4 cloud client; it stores no additional login. The shared SRP calculator must be enabled, recent, consistent with the E-15 calendar and configured for America/Phoenix. The installed 0.2.2 controller separates the previously combined clock diagnostics: the inverter RTC offset must stay within ±120 seconds of its response receipt. Runtime frames and clock-response receipts must be no older than 120 seconds, with future runtime/receipt timestamps rejected. These are separate readback guards and diagnostics; a recent cloud poll does not prove recent inverter telemetry.

| Calendar | Inverter behavior |
|---|---|
| Winter weekday | Peak shaving 05–09 and 17–21 at 0 kW grid limit; grid charge 21–05 and 15–17 at the **Winter Grid Charge kW** setting (default 8 kW; an unreadable setting keeps the current rate); PV priority 09–15 at 12 kW |
| Summer ordinary weekday/weekend | Restore and preserve the complete verified native weekly summer table, including distinct 2/4 kW weekday and 4 kW weekend charging |
| Winter weekend; SRP holiday in either season | Explicit daily off-peak preservation with 4 kW charging,09–15 PV priority and peak shaving off |

The uploaded winter 101% charging-stop value is preserved as a device workaround, not physical battery capacity. Reserve, protection, forced export and backup settings are preserved. A complete numeric backup and undo journal are saved locally before changes. The controller programs and reads back daily fields before switching from native weekly authority, then verifies again without using cached acknowledgements. Failures trigger bounded rollback. Three consecutive failures after writes, each with successful rollback, stop automatic retries and turn the master off; reviewing the cause and explicitly re-enabling begins a new guarded series. A failed or interrupted partial rollback instead retains **Recovery required** until a verified recovery succeeds.

A preview returns `preview_ready` and `preview_error` separately from operating status; it preserves status, retry timing and any recovery latch while allowing the first private baseline capture. A blocked controller requires a fresh read before it reports recovery, even inside the normal 15-minute verification interval. The pure approved non-peak recipe and the applied recipe now share the same two 4 kW AC windows (00–12 and 12–00), 09–15 PV priority and disabled peak shaving; this source agreement is not live firmware acceptance.

### Overnight battery refill and the car chargers

Both batteries cover both winter weekday peaks (05–09 and 17–21), so they must refill overnight from the grid. The EG4's grid sensors sit on the service entrance, so it sees the whole house, the car chargers included, even though the chargers are not wired through it. It stops grid-charging the battery as the whole house nears its 12 kW AC-input rating: measured December 2026, the refill backs off above about 10 kW and is zero above about 11.5 kW, with or without a car. One 40 A car charge plus the house reaches that, so on 2026-12-14 the refill got 1.3 kWh instead of the usual 12–16 kWh and the battery reached its 20% reserve during the morning peak. Two settings fix this (Settings → Devices & services → Helpers, search "Home Energy"):

| Helper | Default | Effect |
|---|---|---|
| `input_number.home_energy_winter_grid_charge_kw` | 10 kW (2–10, whole kW) | Grid charge rate for both winter weekday AC windows (21–05 and 15–17). The old hard-coded 2 kW came from the May 2026 screenshots. With the car paused, 10 kW is about the most the inverter can give the battery under its 12 kW limit; when the car charges, the inverter cuts the battery's share back on its own. 10 kW is about 0.35C for the ~28 kWh bank. A change is applied within a minute, not at the next 15-minute check. If the helper is missing or briefly unavailable, the controller keeps the inverter's current rate (2 kW if that is outside 2–10) rather than writing anything. |
| `input_boolean.home_energy_ev_wait_for_battery` | on | Car charges first, battery tops up last, before each winter weekday morning peak. |
| `input_number.home_energy_ev_wait_soc_percent` | 100% (25–100) | Battery level to reach by the peak. |
| `input_number.home_energy_ev_wait_margin_minutes` | 30 min (0–120) | Extra time added to the calculated top-up, so it finishes early rather than late. |

**How the night works.** The car charges at full power from 21:00, when the evening peak ends. Every minute, Home Energy works out the latest time the battery can start and still reach the target, finishing the margin (plus 15 minutes for the last percent when the target is 98% or more) before the peak. It needs the missing energy (target − battery level, times the 28 kWh capacity helper) at a deliberately cautious rate: 95% of the lower of the rate helper and 8 kW. The inverter stops grid-charging as the whole house nears about 11.5 kW, and overnight house load without the car measured 1.9 kW typical, 3.2 kW at the 90th percentile and 5 kW at most (Nov–Dec 2026), so about 8 kW is what the battery can count on. The planning rate is the lower of the helper and the rate last verified in the inverter; with neither known, cars are not held. On Sunday nights and holiday eves the weekend profile charges at 4 kW until the controller switches to the weekday rate (allowed 15 minutes after midnight), and the plan credits those hours at 4 kW. At the planned time `binary_sensor.home_energy_ev_wait_for_home_battery` turns on and the car pauses: from 40% to 100% at 10 kW about 2:00 AM, from 20% about 1:20 AM, from empty about 12:35 AM. A late start costs a peak-demand charge while an early one costs only a short pause, so the plan leans early. Once the car has paused it stays paused until the battery reaches the target, then may charge again until the pre-peak stop. If the rate is too slow for the 21:00–05:00 window, the car waits from 21:00 and the reason says the battery needs the whole night. December 2026 data: the batteries took up to 11.8 kW and still 7–9 kW at 90–99%, slowing only for the last percent. The sensor's attributes give the reason, battery level, target, `top_up_starts`, `top_up_minutes` and the peak start (`wait_until`). The Orange JuiceBox page says "Charging allowed, up to 40 A; pauses at 2:02 AM so the home battery can top up", then "Waiting: the home battery tops up to 100% before the 5:00 AM peak".

Safeguards: the wait needs the automatic EG4 schedule on and verified within 30 minutes (a "Blocked" status that attempted no write still counts), the shared SRP schedule enabled and valid (it keeps its own SRP calendar, so the shared on-peak flag lagging a boundary does not matter), and both EG4 runtime health flags good. If the battery shows less than 0.5 kW of charging for 15 minutes while the car waits, it releases the car for the night ("Released: the home battery is not grid-charging"); that timer restarts while either charger's Charge now is running. Missing battery data, an invalid setting, Friday and Saturday nights, nights before an SRP holiday and summer leave it off; it never holds a car on bad data. **Charge now** overrides it, and SRP peak and outage rules still win. The pause and release latches are saved to HA storage, and a restored pause holds for up to 10 minutes while the controller re-reads the inverter after a restart, so a restart mid-top-up does not restart a paused car. Changing the target or turning the wait off and on re-plans the night. The Orange JuiceBox policy (observability `scripts/deploy-ha-openevse.mjs`) follows the sensor; the Grey JuiceBox (public juicebox repo) has been offline since October 2026 and does not follow it yet.

**Summer.** From May through October the SRP E-15 peak is one window, 14:00–20:00 on weekdays, with no morning peak, so this overnight plan does not run; the inverter follows its preserved native weekly summer table and solar charges the battery before the afternoon peak.

The dashboard shows current tariff, profile, last verified time and any error. Turning the master off stops further changes but leaves applied settings in the inverter. [Operations](docs/OPERATIONS.md#inverter-schedule-control) describes dry-run and recovery services. Source tests, deployed configuration and observed power flow are separate acceptance steps.

## Install and deploy

Check actual ownership before installation. The existing component directory on the November 4 appliance is user-writable, while its parent is protected; an owned in-place update needs an exact private backup, configuration check and controlled restart. On a root-owned installation, export an administrator API token, then run the audited privileged installer once from this repository. It stages a recoverable copy, runs Home Assistant's configuration check, waits for authenticated post-restart health, requires any pre-existing Home Energy config entry to return to `loaded`, and restores the prior component automatically if validation or health fails:

```bash
export HA_BASE_URL='http://homeassistant.local:8123'
export HA_TOKEN='your-long-lived-access-token'
./scripts/install-integration-privileged.sh
```

Then deploy the config entry, editable helpers, alert automations, and storage-mode dashboard:

```bash
node deploy.mjs
node deploy.mjs --check
```

The deployer discovers serial-bearing entities semantically, validates every dashboard entity plus every dashboard and automation template against the live server, writes a mode-`0600` backup under `/tmp/home-energy-ha-*`, applies changes transactionally, verifies round trips, and rolls back its site-configuration changes on failure. Tokens are never written to backups.

### Checking a composed Home Energy dashboard

Acceptance checklist for the composition-aware check:

- [x] Keep the seven-view generator and its existing monitoring/template validation authoritative.
- [x] Recompute a declared composite exactly from fresh supported source-dashboard reads and trusted sibling composition/EG4 modules.
- [x] Reject unknown additions, edited overlays, metadata drift and unsupported markers without dashboard writes.
- [x] Keep helper/automation verification and ordinary uncomposed operation unchanged; uncomposed use needs no sibling modules.

`node deploy.mjs --check` recognizes only the declared `x_observability_navigation` schema 1 marker. It first performs the same seven-view entity/card/template validation and helper/automation checks as before. For a declared composite it then reads the exact source dashboards through supported read-only APIs and recomputes the full expected configuration using this repository's current `buildDashboard` output as the base. It loads only the fixed trusted sibling `observability/homeassistant/navigation-composition.mjs` and `eg4_home_assistant/src/deployer.mjs` modules; dashboard content cannot choose an import path or an allowlist. Missing/incompatible dependencies fail clearly. An ordinary uncomposed installation never imports these siblings and retains its original check path/output.

The recomputed full configuration and maintained metadata must match exactly, including imported controls, source/route provenance and generated navigation. Extra views, modified base cards/overlays, stale source snapshots, changed access metadata and unsupported markers fail rather than being ignored. The existing strict EG4 source validator remains active. The final ordinary dashboard roundtrip check reads back that exact composite again. No dashboard, helper, automation, device or Energy-preference write is added to check mode.

For a composed result the check summary reports `dashboard=composed-exact`, separates `base_views`/`base_cards`/`base_entities` from `composed_views`, and counts fresh composition sources. These are source/configuration checks, not physical-device or visual acceptance. This follow-up changes **check mode only**: a normal apply still installs the maintained seven-view base. Run the observability composition check/stage and its required visual review after an owner apply; that tool owns the sidebar composition and rollback. The focused composition-check tests use injected fixture modules, so ordinary development and standalone use do not require sibling checkouts. Actual composite checks do require the trusted siblings.

Validation: all 40 Node tests pass, including 12 focused composite-check regressions. An additional offline run using the actual trusted sibling modules and the parent's saved dashboard snapshot recomputed and matched 39 views from nine source snapshots. That used synthetic entity-presence rows and a saved base, so it does not establish live discovery, device freshness or deployment/visual acceptance.

## Development checks

```bash
node --test
uv run --python 3.12 --extra test ruff check .
uv run --python 3.12 --extra test pytest -q
```

See [Topology](docs/TOPOLOGY.md), [Measurement model](docs/MEASUREMENT_MODEL.md), [Peak strategy](docs/PEAK_STRATEGY.md), [Commissioning](docs/COMMISSIONING.md), and [Operations](docs/OPERATIONS.md).

## Measurement corrections and limits

The utility comparison requires 24 distinct valid hourly intervals from each source. It checks **net energy only**, using the larger of 1 kWh or 2% of the larger absolute net reading. Gross-flow percentages are context, not a second match allowance. Separate SRP import and export remain unvalidated. The newest complete utility day may still be revised; missing or failed comparison data clears the cached result. Agreement does not independently calibrate either meter.

Source ages are labelled **HA report age**, with no age supplied for unusable or incorrectly unit-labelled values. A recent report does not prove a recent vendor frame. Net comparison equality includes only a 1e-9 kWh allowance for binary arithmetic, without changing the 1 kWh/2% physical tolerance.

Tigo-to-EG4 comparisons now expire with their source samples and expose alignment/freshness details. Local Enphase remains preferred; a separately identified cloud power fallback is disabled by default until its whole-array scope is verified, and cumulative energy sources are never spliced. The seasonal controller validates the existing shared SRP helpers and uploaded winter profile. Installation leaves new automatic inverter control off until explicitly enabled and verified.


## Demand review and Jeremy email — source awaiting rollout

The new reporting slice is prepared for HomeEnergy 0.2.3 with SRP 1.2.4; those version labels describe the parent's planned rollout, not a deployment performed by this source change.

The existing 5 kW / five-minute peak-import notice keeps its family/persistent alert and also requests an email through Jeremy's already-configured account. The email includes reported battery power/SOC, controller/profile, EVSE state and each thermostat's mode/action. Those current states do not prove which appliance caused import or what the utility will bill.

The daily SRP review uses the new Demand audit from the same discovered SRP account. After 10 AM it may email a recent completed day's meaningful daily-versus-interval mismatch or a verified daily maximum at/above the existing threshold. Attempts are limited to one per day; unchanged event summaries and old backfills do not generate new emails. Incomplete, unsupported or stale audits remain local diagnostics. Demand-charge dollars are unverified: a bill projection is not a demand-charge line.

The configured email account and registered service must be available; missing capability leaves a local notice. An email action request does not independently confirm inbox delivery. No recipient address, new phone recipient, equipment action or utility-login flow is introduced. See [Operations](docs/OPERATIONS.md#demand-review-email) for qualification and retry limits.
