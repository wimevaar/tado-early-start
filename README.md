[![AI Disclosure: ai-assisted](https://img.shields.io/badge/AI_Disclosure-ai--assisted-6B7280?style=flat-square&labelColor=20232a)](https://github.com/dcondrey/ai-disclosure-badges/blob/main/docs/ai-assisted.md)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](#install-through-hacs)
[![License: Unlicense](https://img.shields.io/badge/License-Unlicense-blue.svg)](LICENSE)


# tado Early Start

A Home Assistant custom integration that estimates how long a tado X room needs
to reach a temperature, then sends the setpoint early enough for the room to be
near that temperature at a chosen time.

Use the repository button to add or open this integration in HACS or the Home
Assistant Marketplace. After installing it, use the setup button to open the
integration's configuration flow in your own Home Assistant instance.

> **HACS:** Add this repository in HACS as a custom repository of type
> **Integration**. Inclusion in HACS's default store is a separate review process.

## v0.3.0 Safe & Sound

Existing entries start in observation mode after upgrade. In **Options**, choose
independent Home permission (**on** permits heating), a vacation/block signal
(**on** blocks heating), and explicitly enable automatic timed heating. Use a
Tado Hijack heating entity in full cloud mode with local proxying disabled. Keep
Hijack polling and diagnostics available. Calendar-based actions require a
matching, fresh native Hijack week plan. Manual schedules may run without one.

Early Start requests a Tado timer for at most 15 minutes before the deadline.
The estimate can suggest a longer warm-up. Pause and Cancel stop future
requests. Hijack can still deliver a request it previously accepted, including
after reconnecting. Early Start never resets another override. If delivery is
uncertain, pause the room, check tado's schedule and the pending Hijack command
outside Early Start, then use **Acknowledge checked tado timer** before resuming.
Dry run only calculates proposals.

## Install through HACS

[![Open this repository in Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=wimevaar&repository=tado-early-start&category=integration)
[![Set up tado Early Start in Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tado_early_start)

Open HACS, choose **Custom repositories**, add
`https://github.com/wimevaar/tado-early-start`, and select **Integration**. Then
install **tado Early Start** and restart Home Assistant.

## Updating

Install new releases over the existing integration files, then restart Home
Assistant when convenient. Keep the existing integration entry in place: its
room settings, schedules, and learned model are stored separately in Home
Assistant's storage and are not reset by a code update. Release 0.2.5 adds saved
historical heating-rate measurements and automatically reprocesses Recorder
data once after upgrading. Release 0.2.6 refines which clean rises are accepted.
Release 0.2.8 shows the integration under Integrations, keeps a durable last
calendar-sync timestamp, and explains the warm-up equation in plain language.
Release 0.2.9 estimates time to the next valid calendar target without applying
the schedule-start limit, and keeps the model equation visible after the target
has been reached. Version 0.2.10 adds room buttons to recalculate the proposed
start time, synchronize the calendar, and cancel pending planned starts.
You can also use the room's **Retrain from history** button to repeat the import
for the configured lookback period. It replaces imported rate measurements
without deleting live or completed warm-up samples.

## Manual install and configure

Copy `custom_components/tado_early_start` into the Home Assistant
`config/custom_components/` directory, restart Home Assistant, then add **tado
Early Start** from **Settings → Devices & services → Add integration**. Add one
entry per room and select that room's tado climate entity and a room temperature
sensor. Optionally select an outdoor temperature source in the setup form or
integration options: any temperature sensor or weather entity can be used,
regardless of provider (for example Buienradar or yr.no). For weather entities,
the integration reads the standard `temperature` attribute. Choose whether to
import historical training data and the maximum lookback period (30 days by
default, up to 90). The query runs in the background and can take a while; it
does not block Home Assistant startup. The **Historical training** sensor shows
its status and processing progress. All model temperatures are converted to °C
internally.

For automatic early starts, select the room's Tado weekly-plan calendar. With
Tado Hijack, also select the matching **Fetch Weekly Plan** button. The
integration presses it during setup and every 15 minutes by default; change the
interval from 5 to 360 minutes in options. Failed presses are recorded and are
not retried more often than that interval. It checks events every five minutes
and also synchronizes when Home Assistant updates the calendar entity. Reusing
one button for multiple rooms is supported; the integration shares a refresh
cooldown to avoid pressing it once per room.

The calendar must expose timed events with a valid start and end. A block is
recognized when its summary is a temperature such as `18 °C`, or when its
description is a JSON array of plan blocks with `start`, `end`, and
`temperature` fields. Plan times are interpreted in the Home Assistant timezone,
including blocks that cross midnight. All-day events, ambiguous overlapping
JSON blocks, invalid local times during daylight-saving changes, and events
without a valid temperature cannot be used. If any returned event is invalid,
the integration keeps existing pending schedules rather than guessing across
incomplete data. The **Calendar last sync** timestamp sensor shows when the
calendar was last read and reconciled successfully. Its `sync_status` and
`message` attributes explain the latest result, including unrecognized events
or failed fetches.

Only a rise from the preceding contiguous setpoint creates an early start.
Repeated equal setpoints and falling setpoints do not. Edits or deletions update
or remove starts that have not begun. Once an early start is running, a later
calendar edit or deletion does not interrupt that warm-up. Tado handles changes to the currently active block. Early Start reconciles future proposals.

The integration asks Hijack to set a timed temperature once per opportunity.
Tado controls the zone again when the timer runs out. A calendar is
optional, so entries without one keep the manual `schedule` and `cancel`
services.

If another heater can warm the same room, select its climate, switch, or
input-boolean entity as the supplemental heater status. Learning pauses while
it is active: no new rate samples are collected, but clean rates measured before
it activated are retained. After it turns off, the integration waits ten
minutes, takes a fresh temperature baseline, and resumes measuring. Recorder
import applies the same cooldown and only keeps temperature rises while the
selected entity is known to be off. A rise can train the historical rate
estimate even if the Tado setpoint was not reached. A measurement interval that
crosses an auxiliary-heater activation or a Tado target change is discarded.
The ten-minute cool-down is a heuristic; residual heat can still affect the
later measured rise.
Choose the entity before the first historical import when possible: selecting
it later does not remove previously stored training samples or repeat an
already completed history import. Use **Retrain from history** after changing
the selected entity so the configured Recorder window is analyzed again.
Recorder needs to retain state changes for the selected entity to exclude past
active periods.
The maximum preheat time is adjustable per room in integration options; calendar
and manual schedules use the same setting (60 minutes by default, configurable
from 15 to 360 minutes).
Enable **Dry run** in integration options to calculate these schedules without
calling the Tado Hijack fetch button or changing a climate mode or setpoint. The
**Next early start proposal** diagnostic timestamp sensor shows
the proposed start; its attributes include the ready-by time, target
temperature, lead time, schedule source, and status. Dry run still reads the
selected HA calendar, but the weekly plan must already be available there.

The **Estimated heat-up time** sensor uses the next valid calendar block's
temperature when a calendar is configured and synchronized. Without a usable
calendar target, it uses the current Tado target. The estimate is the expected
time from the current room temperature to that target and is not capped by the
maximum preheat setting. That setting limits how early the integration starts
heating before a scheduled ready time.

The **Warm-up model** diagnostic sensor shows the fitted model equation even
when the current Tado target is already reached. Its attributes explain the
equation: `y` is predicted warm-up time in minutes, `ΔT` is target temperature
minus room temperature in °C, and `T_out` is outdoor temperature in °C. For a
historical heating-rate model, the minutes-per-degree coefficient is the
reciprocal of the median learned rate. Current estimate status is shown
separately from the model equation.

When enough varied outdoor readings are available, the regression equation
includes a cold-weather interaction term. The attributes show what each
coefficient contributes, the number and range of training samples, and the
in-sample MAE/RMSE. Those error values describe fit to training data, not
performance on unseen warm-ups. Before eight regression samples, the sensor
explains that it is using the historical rate or fallback instead.

## How it learns

When a scheduled setpoint starts, the integration records the indoor
temperature, requested temperature, and (if configured) outdoor temperature.
When the room sensor reaches the target, it stores the elapsed warm-up time.
An incomplete warm-up supplies no duration label.
Training data is saved across Home Assistant restarts and capped at 200 runs
per room.

If historical training is enabled, it also reads the selected entities from
Home Assistant Recorder. It learns from each valid indoor-temperature rise while
Tado is requesting heat and the selected auxiliary heater is off; it does not
need to see the room reach its setpoint. Completed warm-ups still provide
duration samples for the regression model. The selected number of days is a
maximum lookback window: only data Recorder actually retained within that
period can be used. The room device's **Retrain from history** button repeats
the import for that window. History removed by Recorder's retention policy is
unavailable. Temperature-rate samples compare readings over a 20–60 minute
window, rather than relying on one small sensor update, and are limited to one
sample every 15 minutes. This accommodates sensors that report temperature in
small, frequent increments.

After eight valid warm-up observations, it fits a small ridge regression in
plain Python. The base model predicts duration from the indoor-to-target gap.
Once there are at least eight runs with outdoor readings spanning at least
3 °C, the model also uses a cold-weather interaction with the indoor-to-target
gap. No external machine-learning package is required. The maximum lead setting
caps scheduled start times, not the Estimated heat-up time sensor.

Until there are enough training observations, it falls back to the recent
observed heating rate, then the median of historical Tado-only temperature-rise
measurements, then the configurable default (12 minutes per °C by default).
At least three clean historical rises are needed before that historical rate
is used.
The estimate sensor exposes which method currently supplies its value:
`weather_regression`, `regression`, `observed_heating_rate`,
`historical_heating_rate`, or `fallback`.

## Schedule a room manually

Call `tado_early_start.schedule` from an automation. `ready_at` is the time by
which the room should be at the requested temperature. Select one configured
`climate_entity`; if omitted, the schedule is applied to every configured room.

```yaml
alias: Warm the bathroom before 7
trigger:
  - platform: time
    at: "05:00:00"
action:
  - service: tado_early_start.schedule
    data:
      climate_entity: climate.bathroom
      target_temperature: 21
      ready_at: "{{ today_at('07:00') }}"
mode: single
```

The automation can run before the desired time; scheduling starts as soon as
the call is made and the integration waits until the calculated start time.
The heat request expires when its tado timer runs out unless a user or other automation supersedes it. Call `tado_early_start.cancel` with the room's climate entity to
remove its pending schedules.

For HACS default-store inclusion, follow the current HACS submission criteria
and run its validation tools. This repository includes the Unlicense; see
`LICENSE` for its terms.

Automatic requests require the room to be on its schedule. An off room or a room with an override is skipped.

## Limits

- The regression learns from completed early-start schedules and, when enabled,
  reconstructed historical cycles. It does not import history into the database.
- Outdoor influence is learned only when the sensor has supplied enough varied
  readings during historical or scheduled warm-ups. Until then, the indoor-only
  model or fallback is used.
- Heat-up time also depends on ventilation, occupancy, heating output, and
  thermal mass. The estimate is a guide. Scheduled starts are bounded by the
  maximum lead setting; the diagnostic estimate is not.

## Run the calendar logic tests

The calendar parser and transition rules have unit tests that do not need a
running Home Assistant instance. From the repository root, run:

```sh
python3 -m unittest discover -s tests -v
```
