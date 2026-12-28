# Omnibattery for Home Assistant

![Logo](assets/logo-github.png)

**Omnibattery** is your one stop Home Assistant integration designed to monitor and control pluggable solar batteries, as of today, the following ones are supported:

- Marstek Venus E and C (v2 and v3), Venus D and Venus A via Modbus TCP
- Zendure SolarFlow 4000 Mix Pro, 4000 Mix AC+, 3000 Mix AC+, 2400 AC+, 2400 AC Pro, 1600 AC+, 800 Pro 2, 800 Pro, 800 Plus and 800 (Local API)
- Anker SOLIX Solarbank Max AC and Solarbank 4 E5000 Pro via Modbus TCP (thanks @wouterbouvy!)
- Sessy Home Battery (Looking for testers!!!)
- Hoymiles MS-A2 and HiBattery MQTT models

> [!NOTE]
> **PCFiL fork (v1.6.21):** This repository includes additional three-phase
> predictive charging, EDF Tempo, AROME forecasting and safety improvements
> beyond the [original ffunes/Omnibattery project](https://github.com/ffunes/Omnibattery).
> See [fork-specific behaviour](#pcfil-fork-three-phase-predictive-charging-v1621)
> and the [changelog](CHANGELOG.md). Features documented on the original
> project's website may differ from this fork.

## Key Features

- **Mix and match different battery brands**: Marstek, Zendure, Anker Solix, Sessy, Hoymiles MQTT and more to come!
- **Zero Export/Import PD Controller**: Keeps grid exchange near zero using a Proportional-Derivative algorithm.
- **Integrated dashboard**: All the controls and adjustments from a single place. Graphs and power flow diagram included!
- **One-Click PD Profiles + Quality Sensor**: Pick a tuning profile (Very smooth → Very aggressive) instead of tuning gains by hand; a control-quality sensor reports whether the result is stable, oscillating or sluggish.
- **Multi-Battery Support**: Manage up to 10 batteries with intelligent load sharing and SOC-based priority.
- **Predictive Grid Charging**: Automatically charges from the grid when solar forecast + battery won't cover tomorrow's consumption. Supports fixed time slots, dynamic pricing, and real-time pricing modes. An optional grid-charge margin (%) tops up the grid amount to hedge optimistic solar forecasts.
- **PCFiL three-phase predictive charging**: In Time Slot mode, each eligible L1/L2/L3 battery can retain its own learned net-demand energy requirement; a full battery on another phase cannot hide that deficit. Physical charge and import limits still apply.
- **PCFiL off-peak re-planning**: The active Time Slot forecast is re-evaluated every 30 minutes (15 minutes when inactive), and may be recalculated sooner after meaningful phase SOC, learned load or dated AROME forecast changes.
- **EDF Tempo and SOC protections (PCFiL)**: Confirmed red-day preparation, configurable weekly full charge, phase-local low-SOC recovery, manual ownership and EV charging pause retain their own priority and safety checks.
- **Negative-price opportunistic charging**: Optional Dynamic Pricing-only charging fills each battery to its configured maximum SOC during negative import-price slots, even without solar panels or a forecast energy deficit.
- **Smart Pre-discharge / Anti-curtailment**: Optional Dynamic Pricing-only planning creates battery headroom before forecast PV surplus at negative-injection prices, then blocks discharge during the protected window while preserving SOC floors and safety ownership.
- **Time Slots**: Per-battery windows with independent charge/discharge ticks, optional SOC and power overrides, and a manual mode that forces a fixed charge or discharge power. Up to 8 slots per integration.
- **Weekly Full Charge**: Forces 100% SOC once a week for LFP cell balancing.
- **Solar-Aware Charge Delay**: Holds back grid charging while solar can still cover the required energy.
- **Peak Shaving**: Reserves battery capacity to cover demand spikes above a configurable power threshold, keeping energy in reserve rather than covering all consumption.
- **Load Exclusion**: Mask high-power devices (e.g. EV chargers) so the battery doesn't try to cover them.

> [!CAUTION]
> **LIABILITY DISCLAIMER:**
> This software is provided "as is", without warranty of any kind, express or implied. By using this integration, you acknowledge and agree that:
> 1.  **Use is at your own risk.** The developer(s) assume **NO RESPONSIBILITY** or **LIABILITY** for any damage, loss, or harm resulting from the use of this software.
> 2.  This includes, but is not limited to: damage to your batteries, inverters, home appliances, electrical system, fire, financial loss, or personal injury.
> 3.  You are solely responsible for ensuring that your hardware is compatible and safely configured.
> 4.  Interacting with high-voltage battery systems and Modbus registers always carries inherent risks. Incorrect settings or commands could potentially damage hardware.
>
> **If you do not agree to these terms, DO NOT install or use this integration.**


![Dashboard](assets/MVEM%20-%20Dashboard.gif)

## Support

If you find this integration useful, you can support my work:

<a href="https://buymeacoffee.com/ffunes" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="40" width="145" ></a>
## Documentation

Full documentation (configuration, features, entities, troubleshooting) is available at:

**[Upstream Omnibattery documentation](https://ffunes.github.io/Omnibattery/)** (general features).

For this fork's additional features, see the [three-phase charging guide below](#pcfil-fork-three-phase-predictive-charging-v1621), [Tempo preview and phase recovery](docs/tempo-preview.md), [EDF Tempo](site-docs/features/edf-tempo.md), [AROME solar forecasts](site-docs/features/arome-solar-forecast.md), and [CHANGELOG.md](CHANGELOG.md).

## Requirements

| Requirement | Details |
|---|---|
| Battery | Marstek Venus E v2/v3, Venus A, Venus D, Zendure SolarFlow 4000 Mix Pro / 4000 Mix AC+ / 3000 Mix AC+, 2400 AC+, 2400 AC Pro, Anker SOLIX Solarbank Max AC / 4 E5000 Pro |
| Modbus bridge | Elfin-EW11 or compatible RS485-to-TCP converter. Venus E v3, Venus A and Venus D can also be connected via Ethernet with native Modbus TCP support. Anker Solarbank Max AC and 4 E5000 Pro use native Modbus TCP (enable in the Anker app under Third-Party Control; only one Modbus client at a time). |
| Wireless connection | Required for Zendure SolarFlow 4000 Mix AC+, 3000 Mix AC+, 2400 AC+ and 2400 AC Pro |
| Grid sensor | HA sensor measuring total grid consumption (e.g. Shelly EM3, Neurio, smart meter) |
| Network | Battery reachable by IP from Home Assistant |
| Home Assistant | HACS declares 2024.4.1 minimum; this backport is tested on 2026.10.4 |
| Solar forecast *(optional)* | Prefer a sensor providing the production remaining today in kWh (Solcast, Forecast.Solar, …); whole-day sensors remain supported during the transition. |

## Installation

**HACS (Recommended)**

[![Open your Home Assistant instance and add this fork as a custom repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=PCFiL&repository=Omnibattery&category=integration)

In HACS, add `https://github.com/PCFiL/Omnibattery` as a **custom Integration repository**, select the **PCFiL fork** and install/update it. Restart Home Assistant after updating. Searching for "Omnibattery" without adding the fork may install the **upstream** repository instead.

> [!TIP]
> Before upgrading a working battery-control installation, make a Home Assistant
> backup and check `custom_components/omnibattery/manifest.json` for the
> installed version. If you use a customized browser panel, hard-refresh
> the page after the upgrade (`Ctrl+F5`).

**Manual**

Download the release zip, extract the `omnibattery` folder, copy it to your Home Assistant `custom_components` directory, and restart.

### Upgrading from Marstek Venus Energy Manager

Everything is preserved: all configuration (PD tuning, time slots, thresholds), entity IDs (`marstek_venus_*`), recorder history, long-term statistics, dashboards, automations, and daily energy counters.

> [!IMPORTANT]
> You must pass through **v2.0.6** of the old *Marstek Venus Energy Manager* integration before switching to Omnibattery. That release writes a configuration backup to HA's `.storage` that survives the domain switch. Skipping it means you may have to reconfigure everything from scratch if HACS deletes the old entries during the switch.

> [!TIP]
> Take a full Home Assistant backup before starting (**Settings → System → Backups → Create backup**).

**Step 1 — Write the backup while still on the old domain**

In HACS, update **Marstek Venus Energy Manager** to **v2.0.6** and restart Home Assistant. The integration loads and silently writes a backup of your entire configuration.

**Step 2 — Switch to Omnibattery**

Add the Omnibattery repository in HACS and install it, then restart.

**Step 3 — Run the migration**

After the restart, the old integration will appear broken or missing — this is expected. Go to:

**Settings → Devices & Services → Add Integration → Omnibattery**

The setup flow detects your existing configuration and presents a confirmation screen. Confirm to run the migration. It will:
- Recreate each config entry under the new `omnibattery` domain
- Repoint the entity registry without changing any entity ID or unique ID
- Copy the integration's `.storage` files (daily energy totals, accumulators, balance history)

**Step 4 — Hard-refresh the browser**

Press **Ctrl+F5** so the renamed sidebar panel loads correctly.

---

**Recovery: if you accidentally deleted the integration entirely**

If the old config entries were deleted from *Settings → Devices & Services* before migrating, the backup written in Step 1 still survives. Go to **Add Integration → Omnibattery** — the flow will detect no live legacy entries but will find the backup and offer to restore it. Confirm to recreate everything from the backup.

---

**Optional: rename system entities to `omnibattery_*`**

After migration, system entities keep their old `marstek_venus_system_*` IDs. If you want to rename them, go to **Settings → Devices & Services → Omnibattery → ⋯ → Recreate entity IDs**. This renames them in-place with history preserved, but any automations, templates, or Energy dashboard entries that reference the old IDs must be updated manually.

## PCFiL fork: three-phase predictive charging (v1.6.21)

The PCFiL fork keeps the original battery integrations and PD regulation while
adding EDF Tempo-aware, per-phase **Time Slot** charging. The scenario is three
independently measured phases with batteries explicitly mapped to **L1, L2,
and L3**. The ordinary global energy balance remains in use, but no longer
limits the plan to a single fleet-wide deficit: a genuine shortfall on L3
can create a phase-local charge reservation even when L2 is already full.

### 1.6.21 — Phase control and charging forecasts

Each phase now tracks its own meter reading while a battery starts. The
planner learns sustained grid charging power per battery. The new
`omnibattery.set_extra_consumption` action adds a one-off demand forecast.
See the [French guide and upstream changes](site-docs/backport-1.6.21.md)
for examples, diagnostics and the dashboard estimates.

### 1.6.20 — House vacation mode

If Home Assistant has `input_boolean.mode_vacances`, use that helper as the
single house switch. Omnibattery reads it at setup, on reload and on state
changes. It never writes to the helper, the thermostats or other appliances.
A missing or temporarily unavailable state preserves the last setting. Without
the helper, the native **Vacation Mode** switch still works independently.

Set **Vacation starting load** in **Control → Common control** or use
`number.omnibattery_vacation_baseline_w` (suggested entity ID). The initial
**400 W** covers the entire house, equivalent to **9.6 kWh over 24 hours**.
The setting accepts 10–5,000 W in 10 W steps. It persists across restarts.
It estimates demand and does not command any battery to charge at that power.

Each valid vacation night contributes one third of the weight given to
measured demand. The measured value is the median of up to three recent
nightly averages, including earlier stays. Each night needs three hours of
valid readings between 01:00 and 05:00. Until a quarter-hour has its own
learned value, a house averaging 250 W on each valid night would use these
estimates with the default starting load.

| Valid nights | Weight of measured demand | Estimated load | 24-hour estimate |
| --- | ---: | ---: | ---: |
| 0 | 0% | 400 W | 9.6 kWh |
| 1 | 33.3% | 350 W | 8.4 kWh |
| 2 | 66.7% | 300 W | 7.2 kWh |
| 3 or more | 100% | 250 W | 6.0 kWh |

The panel shows the learning stage, daily estimate, nights used and learned
intervals. A newly valid night or an effective change in the starting load
triggers a new plan and retires the superseded provisional SOC targets.
Changing the setting leaves the normal plan and learned history intact.

The forecast uses separate vacation history for household demand and for
L1/L2/L3. A fully learned vacation curve has 96 quarter-hours. Each needs usable
data from at least three completed dates.

**From the first vacation night**, Time Slot charging can reserve energy for
each phase independently. With a complete 06:00–22:00 forecast, the planner
uses the timing of solar production to cover the morning and any remaining
evening deficit. It assumes balanced three-phase PV and initially divides the
house load equally. Valid vacation readings gradually replace this split.
Only energy above each battery's minimum SOC is available to its own phase.
If the evening forecast ends at sunrise, the existing net-demand fallback
applies until the planner can evaluate the full day.

Inspect `binary_sensor.omnibattery_predictive_charging_active` or
`data.predictive_charging.decision` in the diagnostics. When
`phase_daytime_minimum_source` is `vacation_phase_timeline`, the following
values explain what the planner requested.

| Attribute | Meaning |
| --- | --- |
| `vacation_phase_reserve_kwh` | Usable energy needed at 06:00 on L1, L2 and L3 |
| `phase_daytime_minimum_kwh` | Minimum to store per battery after accounting for its SOC and remaining room |
| `phase_charge_energy_targets_kwh` | Energy allocated to each battery in the active window after power and time limits |

Departure and return request an immediate new plan. Grid charging still
requires an authorized window. Tempo and weekly full-charge settings, manual
ownership, EV pause and protective limits stay in force. To verify the change,
inspect the native switch (suggested ID `switch.omnibattery_vacation_mode`)
or `data.vacation_learning` in the diagnostics. Look for `active_phase_profile`,
`vacation_learned_intervals`, `vacation_daily_kwh`, `baseline_source`,
`configured_baseline_w`, `baseline_nights_used`, `baseline_measured_weight_pct`
and `vacation_confidence`.
See [how the two profiles learn](site-docs/features/consumption-estimate.md).

### Battery charging while the house or EV is consuming power

Since **1.6.13**, scheduled grid charging separates two existing settings:
each battery's maximum charging power and the total grid contract. Independent
L1/L2/L3 owners each use **one third of the contract** as their total phase
import ceiling, even if fewer than three battery channels are enabled.

For a **30000 W contract** and **3000 W battery charge limits**:

| House + EV on one phase | Maximum battery charging | Total phase import |
| ---: | ---: | ---: |
| 3000 W | 3000 W | 6000 W |
| 7000 W | 3000 W | 10000 W |
| 8500 W | 1500 W | 10000 W |
| 10000 W | 0 W | 10000 W |

These are steady-state ceilings. Increases follow the configured ramp; BMS,
temperature, current/fuse protection and optional system battery-power limits
can reduce the command. The aggregate grid ceiling, including any lower
peak-shaving setting, is also enforced. Ordinary EV consumption uses the
remaining grid headroom; an explicitly enabled **EV pause still stops charging**.

The former Tempo phase-import setting is removed from the form and ignored
in saved configurations. It no longer deducts house/EV demand from a small
battery-sized budget, and it does not become a hidden second battery limit.
The same calculation applies to weekly full charge, Tempo, predictive charging,
low-SOC recovery and their planning/preview paths. See the
[1.6.13 validation report](site-docs/fix-1.6.13-grid-charge-validation.md).

### 1.6.17 — Zendure 4000 MIX AC+ at idle

During ordinary per-phase regulation, the 4000 MIX AC+ can now recover
from a lost setpoint even when the previous command reached its ceiling.
When both AC and pack power remain at zero, the controller stops adding
successive corrections to the pending request. It allows **one** replacement
only after two separate idle reports, at least 15 seconds after the command,
with a fresh phase meter and a zero active device limit. The current phase
demand, previous request and configured step bound that replacement.
It goes through the normal guarded writer. A retained nonzero limit with
no power does not trigger a replacement. MIX PRO regulation and scheduled
grid charging keep their existing rules.

If a battery stays idle, download the Home Assistant integration diagnostics
**before** reloading. Compare the following fields.

- `data.predictive_charging.batteries` gives the phase status, accepted
  command, charge and discharge requests, SOC, limits and measured AC watts.
  Negative watts mean discharge. `normal_no_change` can indicate steady delivery.
- `data.batteries[].driver.control` keeps the last Zendure power write and
  the last poll separate, with their ages. The report uses native units
  (`minSoc` and `socSet` are tenths of a percent). `sent` only describes the
  write. Check actual AC power to verify delivery.
- `idle_limit_retained` means the active limit is still nonzero at zero
  power. `idle_setpoint_not_applied` means the unit still reports a cleared
  limit after a replacement was attempted. Check the report for device faults,
  SOC calibration, off-grid operation and other controllers before restarting.

### 1.6.16 — Weekly charge, local time and thermal status

A scheduled weekly charge waits for each automatically managed battery to
report full. After a disconnect, only the returning battery needs its hardware
ceiling confirmed again. Discharge and incomplete Zendure power reports cannot
count as new BMS refusal samples. The scheduled end and hysteresis still apply.

Pricing and daily counters use Home Assistant local time. Overnight operation
slots belong to their starting weekday. EDF Tempo keeps its Paris calendar and
the exclusive 06:00 end of off-peak charging.

With temperature limiting configured, see
`binary_sensor.omnibattery_temperature_charge_limit_status` in the panel.
Its per-battery percentage describes the thermal curve before other limits.
When enabled, a known reduction takes priority. If readings are incomplete
and no reduction is known, the state is unknown.

See the [audit and comparison with upstream 2.0.1 (French)](site-docs/audit-1.6.16.md).

### 1.6.15: solar outlook and energy cost estimates

The Overview adds two read-only cards. **Weekly solar outlook** evaluates the
remaining dated forecast only up to the configured weekly end time, with
battery/phase deficits and explicit unknown or incomplete coverage. A global
solar estimate never guarantees that all three phases can reach 100%.

**Energy costs and savings** compares measured grid cost with the same periods
without the managed batteries, and without panels when solar measurements
allow it. It shows daily figures, cumulative savings and calendar months with
coverage. Configure the current buy-price sensor (including EDF/RTE Tempo)
and a separate export sensor or fixed export price in **Options → Energy costs
and savings**. An absent export tariff is unknown; enter zero explicitly for
unpaid export. These settings never change charging permissions.

Prices, AC telemetry, restarts and local calendar boundaries are checked.
Missing data is never a free-energy assumption; active/unknown integrated DC
solar or backup-port flows suspend ambiguous comparisons. Estimates cover
observed periods and exclude unprovided fixed charges. See the
[setup, calculation limits and validation](site-docs/backport-1.6.15-observations.md).

### Selected 1.6.14 backports

- **Command reliability (#1030):** a poll that read old setpoints before a
  power command can no longer overwrite the newer command echo. A measurement
  taken after the command still wins; command echoes do not count as fresh
  paired telemetry. The ordering is independent for each battery.
- **SOC reserves (#1030):** conservation blocks discharge while leaving solar
  charging available. The phase runtime applies this decision to the local
  battery, preserves protective discharge and retries an idle command while
  measured discharge persists. Other phases keep their own control.
- **Manual ownership (#1031):** deliberately manual or calibrating batteries
  are no longer reported as missing predictive data. Missing data on an
  automatic battery still raises the error.
- **Energy statistics (#1020/#621):** dual-plane efficiency needs at least
  1 kWh and a physically possible ratio for each conversion used. A lifetime
  counter jump above twice the battery capacity rebases the daily counter
  without adding a false spike. This heuristic can also discard a real gap
  above two full cycles during same-day Home Assistant downtime.

The update retains schema **16**, existing entity IDs, dependencies, HACS
layout, Tempo/AROME, weekly charging windows and absolute EV pause. See the
[1.6.14 validation and upstream sources](site-docs/backport-1.6.14-validation.md).

### Selected 1.6.12 backports

- **Recorder:** volatile diagnostic attributes are excluded from history while
  live attributes, entity states and real power/energy/SOC statistics remain
  available. Phase quality windows and fault/failover indicators keep their
  history. Existing database rows are not deleted.
- **Planning power:** future slots use configured battery charge ceilings,
  still bounded by system and phase limits. The last-percent charging taper
  or current temperature derating cannot shrink an entire later night's plan.
  Live commands continue to obey those instantaneous protections.
- **Dated AROME revisions:** Time Slot and Dynamic Pricing compare the
  remaining dated curve for today and tomorrow at a **0.1 kWh** threshold,
  with a **30-minute cooldown**. Missing coverage remains unknown; explicit
  zero production remains valid data. Midnight does not silence this path.
- **System power limits:** optional charge and discharge budgets apply to each
  independent phase writer, with separate accounting for each direction.
  An import on one phase does not create discharge capacity on another.
  Unconfirmed command reductions do not release capacity for a peer phase.
- **Reserves and weekly charging:** the configured weekly start/end and the
  per-battery 100% maintenance remain authoritative, even if a battery was
  full recently. A predictive planner error suspends reserve top-ups until a
  successful dispatch, retains the stored discharge floor, and leaves
  phase-local low-SOC recovery available.
- **Notifications and excluded devices:** a fixed dynamic-price slot reports
  its own kWh. Its STARTED card is cleared after all exit paths, including EV
  pause, manual takeover and errors. Special devices can be removed one at a
  time and optional sensors can be cleared. Activity states must match a
  recognized whole word (for example `Charging` or `on`); `Discharging`,
  `Ready to Charge` and `Charging (solar)` do not count as active charging.
- **SolarFlow 2400 Pro:** at the SOC floor, fresh measured panel power can
  supply the house with a 20 W margin. Missing solar telemetry cannot retain
  an old allowance; minimum-SOC rebound protection applies on L1/L2/L3.
  This device-specific allowance does not alter MIX PRO/AC+ models.

This is a selective update on configuration schema **16**, with the same HACS
layout, dependencies and existing notification/entity identifiers. It does
not migrate to upstream 2.0's schema 22 or change EV pause priority. See the
[validation and source references](site-docs/backport-1.6.12-validation.md).

### How phase energy requirements are calculated

1. The consumption tracker provides a learned profile, and the predictive
   planner evaluates the current SOC, remaining battery headroom, household
   consumption, solar forecast and safety margin.
2. In normal mode, a fully configured three-phase system with sufficient
   history uses **daytime net demand** after measured PV for each phase.
   Vacation mode uses the forecast and load shares described above.
3. A per-phase minimum is reserved **before** the remaining global energy
   budget is distributed. The same energy is not added twice; an L3 requirement
   cannot be funded by energy stored on L1/L2.
4. The final allocation is bounded by each battery's SOC ceiling, expected
   charging power, permitted window, phase import limit and global import
   headroom. An infeasible target is reported as a shortfall; it is **not**
   silently moved to another phase.

Phase-local reserves must be stored by the end of the **first authorized HC
night**, including after midnight when the planning horizon also contains
the following night's windows. A high aggregate solar forecast cannot cancel
a learned phase-local need that is already net of PV. Household consumption
fed directly by the grid during charging does not replace that stored energy.

Normal phase history is stored for up to 28 days. At least **three completed days**
with at least **10 hours of valid 06:00–22:00 measurements on all three
phases** are required for mature daytime predictions. Up to seven eligible
recent days contribute to the average. EV charging identified by Omnibattery
and **EV charging pause** are excluded from that learning. If complete
phase history is not available, the original global, SOC-headroom-based
allocation remains the fallback.

**Solar accuracy:** Dated AROME periods are used to estimate solar energy and
its timing on the target day. Omnibattery does **not** invent independent
L1/L2/L3 future PV forecasts; its phase-demand history is net of historically
measured solar production.

### Time Slot / off-peak re-evaluation

For the EDF Tempo setup, authorized grid-charging hours are **22:00–06:00
Europe/Paris**, including the period across midnight. Charging is evaluated
at the beginning of the permitted slot and blocked outside that window.

| Situation | Behaviour in v1.6.21 |
| --- | --- |
| Entering a configured HC window | Immediate evaluation with current SOC and forecasts |
| Predictive grid charging **active** | Full re-evaluation after **30 minutes** |
| Predictive grid charging **inactive** inside HC | Re-evaluation after **15 minutes** |
| Monitoring inputs | Check every **60 seconds**, without an automatic power write |
| A single battery loses at least **5 SOC points** | Early re-evaluation, independent of fleet-average SOC |
| Learned daytime demand changes by at least **1.0 kWh** on one phase | Early re-evaluation with updated per-phase allocation |
| Dated solar curve for the remaining today/tomorrow changes by **0.1 kWh** or more | Shared forecast re-evaluation with a **30-minute cooldown**, including changes across midnight |
| Dated AROME 06:00–22:00 curve for the HC-following day changes by **1.5 kWh** or more (sum of hourly differences) | Early re-evaluation, including shifts in production timing |
| Several input changes close together | **5-minute cooldown** between ordinary early recalculations |
| Planning settings change | Re-plan after a **3-second debounce**; safety cutoffs remain immediate |
| Forecast unavailable near midnight | Brief bounded grace for provider publication, without treating a missing value as zero |
| End of HC, at **06:00** | Stop HC grid-charging permission; normal safe control resumes |

The live PD/phase safety controller continues running independently on its
normal, faster control cadence. Re-evaluation does **not** bypass hardware
interlocks, the Shelly/phase meters, import limits or command ownership.
Previously approved per-phase SOC reservations are kept until **06:00**
even if a revised prediction lowers the required *charging target*.
A manual takeover or predictive disable cancels the reservation, while
EV pause suspends charging. Switching between home and vacation retires
the old profile's predictive reservations. Mandatory full charges keep
their existing priority.

If an approved reserve falls below its target, the phase can restore it
within a currently configured Time Slot, using the battery's charge
hysteresis, even after the ordinary predictive quota has finished. This
request survives a reload and ends at 06:00. The obsolete Tempo charging
budget does not release the reserve for discharge. Actual contractual
per-phase import, configured phase-current and global-power protections
take priority, including the import increase caused by stopping a discharge.
Top-ups obey the battery charge ceiling and available grid headroom.

### Tempo, weekly full charge and SOC recovery

- **Confirmed Tempo red day:** The configured preparation can request
  **100% SOC** during permitted off-peak hours. Red-day peak hours do not
  authorize tariff-driven grid charging. At 06:00 the overnight charge is
  stopped before normal phase regulation resumes. Daytime solar surplus can
  then charge each battery up to its configured SOC limit, including on red
  days; an existing solar charge is not repeatedly cancelled by the red-day
  protection.
- **Weekly full charge:** Uses the configured day/start/end times and existing
  hysteresis instead of hard-coded schedules. It retains priority over an
  ordinary predictive target while active.
- **Per-phase low-SOC recovery:** Independently configurable on L1/L2/L3;
  for example, a trigger at **9%** and target of **15%**. This is not
  equivalent to a continuously maintained 15% reserve.
- **Manual and EV charging pause:** Preserve user control; EV pause prevents
  Omnibattery from sending nonzero battery commands. Neither a forecast
  nor a preview grants an exception to the protection/ownership rules.

### Dashboard and diagnostics

The `sensor.tempo_charge_preview` snapshot is **read-only** and shows
the estimated per-phase SOC, energy required, energy feasible and constraints.
Its large headline is currently tied to **`next_window`** (the *following*
HC period), even while the current night is running. The active night is in
`current_window` / **Forecast details**. A missing dated forecast for a
future day is shown as **unavailable / — kWh**, *not* as 0 kWh; this does
**not** mean the current night's charge is blocked.

Inspect the control-owned
`binary_sensor.omnibattery_predictive_charging_active` for an active forecast
or reserve-recharge request. An active request is not proof of delivered
charging power. Useful attributes include:

| Attribute | Meaning |
| --- | --- |
| `time_slot_evaluated_at` | Timestamp of the last accepted active-window evaluation |
| `time_slot_reevaluation_reason` | Window entry, periodic timer, SOC/phase or forecast trigger |
| `time_slot_next_periodic_recheck_at` | Next expected periodic evaluation (early triggers may run sooner) |
| `time_slot_phase_soc_snapshot` | Battery SOCs at that evaluation, by battery name |
| `time_slot_daytime_phase_forecast_kwh` | Learned net daytime demand by phase |
| `time_slot_next_day_solar_kwh` | Available dated solar estimate for the target day, or unavailable |
| `phase_daytime_minimum_kwh` | Minimum storage requirement per battery where phase learning is available |
| `phase_daytime_deadline` | End of the authorized HC night supplying the coming morning's reserve |
| `phase_charge_energy_requested_kwh` | Requested charging energy per battery |
| `phase_charge_energy_targets_kwh` | Physically bounded charging energy per battery |
| `active_slot_energy_target_kwh` | Current executable Time Slot quota |
| `phase_charge_shortfall_kwh` | Unserved part of the active phase allocation; later authorized slots can cover remaining needs |
| `total_shortfall_kwh` / `deadline_shortfall_kwh` | Missing energy across the chronological plan or before its required deadlines |
| `forecast_grid_charging_active` | Original forecast/quota charging request, separate from reserve restoration |
| `predictive_reserve_recharge_requested` | An approved reserve currently needs a permitted top-up |
| `phase_predictive_reserve_recharge` | Battery, approved target SOC and expiry for each eligible top-up |
| `phase_predictive_soc_hold` | Retained SOC target, expiry and holding/safety/pause state per phase |

The control model can choose different targets from the read-only preview.
No kWh value displayed in the preview is a direct battery power command.

### Recent fork versions and validation

- **v1.6.6:** Selected upstream 1.6.1 reliability/performance backports:
  smaller Recorder footprint, safer restore/reload handling, solar computation
  caching, more complete configuration invalidation and physical charging
  limits including household load and unequal phase headroom.
- **v1.6.7:** Corrected the 22:00 zero-remaining-solar guard and phase needs
  hidden by a healthy global energy balance; added phase-local charge
  reservations and better diagnostics.
- **v1.6.8:** Active HC recalculation every 30 minutes, phase SOC/load
  monitoring, dated AROME revision monitoring, and retention of accepted SOC
  holds until 06:00.
- **v1.6.9:** Sustained daytime solar charging during Tempo red peak hours,
  with the acknowledged 06:00 grid-charge handover retained.
- **v1.6.10:** Morning phase reserves survive heavy heating loads and sunny
  replans, use the current night's deadline after midnight, and can be
  restored within an authorized Time Slot if subsequently consumed.

- **v1.6.11:** Selected upstream communication, Recorder and Zendure fixes;
  capped relay cooldown and independent, acknowledged direction-change
  handoffs on all three phases. Tempo, AROME, morning reserves and EV/manual
  ownership keep their existing control rules.

- **v1.6.12:** Recorder history reductions, configured future charging power,
  dated-forecast updates, optional system budgets for independent phases,
  planner-error reserve safety and notification/excluded-device fixes.

- **v1.6.13:** Separate battery charge power from house/EV demand: contractual
  grid allowance per phase, consistent planning/preview and protected SOC
  handovers under high phase load.

- **v1.6.14:** Order poll reads against newer commands, protect SOC reserves
  per phase, remove false manual-battery predictive errors and filter invalid
  efficiency/counter changes without migrating the configuration schema.

Zendure AC+ deep standby requires 15 minutes of confirmed idle telemetry,
no off-grid output, no calibration, and (on MIX AC+) an explicitly disabled
PV-IN port. MPPT/Pro models are excluded. The next authorized power command
wakes the device. Automatic sleep and LED refresh obey EV pause and manual,
backup and scheduled ownership. A delayed or incomplete report cannot grant
permission to sleep. MIX PRO solar and cell measurements are counted once.

The diagnostic **Consumption Profile Capture** no longer publishes long-term
energy statistics because Recorder backfill can correct its value downwards.
The real daily energy counters retain their statistics. Home Assistant may
flag old Capture statistics after this upgrade; review them under
**Developer Tools → Statistics**. This update does not delete history.

Tests and CI jobs are included in the repository, including
`scripts/test_tempo_preview_isolated.py`,
`scripts/test_time_slot_recheck_isolated.py`,
`scripts/test_predictive_soc_hold.py`, and the
`tests/test_time_slot_phase_recheck.py` Home Assistant integration suite.
`tests/test_tempo_daytime_solar.py` covers successive solar-regulation cycles
and the transition from overnight grid charging to daytime operation.
`tests/test_phase_morning_reserve.py` and the
`tests/test_predictive_reserve_*.py` suites cover phase-local planning,
retention, hysteresis, persistence, safety and diagnostic requests.
These tests simulate device I/O; a complete live-Hardware validation is
still required for a production installation.

For detailed changes, see [CHANGELOG.md](CHANGELOG.md).

## Testbed Configuration

- **Batteries**: 1× Marstek Venus E v2, 1x Marstek Venus E v3 and 1x Zendure Solarflow 2400 AC+.
- **Connectivity**: Elfin-EW11 Modbus to WiFi converter.
- **Metering**: Shelly Pro 3EM Energy Meter.

## Acknowledgements

Special thanks to [ViperRNMC/marstek_venus_modbus](https://github.com/ViperRNMC/marstek_venus_modbus) for the Modbus register documentation that made this integration possible.
