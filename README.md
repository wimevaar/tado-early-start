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

Requires Home Assistant 2026.8 or newer for the supported Hijack setup.

Enable automatic heating per room in **Options**. Early Start detects tado
Home/Away through Hijack. If those signals are unavailable, select one fallback
presence entity. An optional heating-permission switch must be on to allow
automatic heating. Automatic heating requires one
enabled Hijack home with unambiguous climate entity names. Calendar starts
require a matching fresh native weekly plan. Manual schedules can work without one.

## v0.3.0.1

Accept Hijack's valid `22:00–00:00` final daily block as ending at midnight,
report stale calendar data separately from a current plan that fails parsing,
and allow an explicit **Synchronize Calendar** request to refresh a stale plan
even when automatic refresh is disabled. The normal refresh budget still applies.

The learned estimate and configured maximum determine when heating starts.
Early Start requests a relative tado timer. On Away during the planned warm-up,
Early Start requests the regular schedule immediately by default. Choose **Let
the timer finish** to keep the timer instead. Early Start does not track who
set the override. Hijack may deliver an accepted command after reconnecting.
Pause and Cancel stop future requests, and Dry run only calculates proposals.

## Install through HACS

[![Open this repository in Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=wimevaar&repository=tado-early-start&category=integration)
[![Set up tado Early Start in Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tado_early_start)

Open HACS, choose **Custom repositories**, add
`https://github.com/wimevaar/tado-early-start`, and select **Integration**. Then
install **tado Early Start** and restart Home Assistant.

## Updating from 0.2.10

Install over the existing integration files and restart Home Assistant. Keep the
existing entries. Early Start retains future manual schedules, configuration,
entity IDs, cancellation records, and the original stores. The new model uses a
separate store and may use a fallback while gathering verifiable observations.

Previous training samples are left in their original store. v0.3.0 learns
from scratch. Recorder import is available on request if enabled in Options.
Before downgrading, pause automatic heating and review tado and the old
version's stored schedules before reactivation.

## Manual install and configure

Copy `custom_components/tado_early_start` into the Home Assistant
`config/custom_components/` directory, restart Home Assistant, then add **tado
Early Start** from **Settings → Devices & services → Add integration**. Add one
entry per room and select that room's tado climate entity and a room temperature
sensor. Optionally select an outdoor temperature source in the setup form or
integration options: any temperature sensor or weather entity can be used,
regardless of provider (for example Buienradar or yr.no). For weather entities,
the integration reads the standard `temperature` attribute. Choose whether to
enable on-demand Recorder import and choose its lookback period (30 days by
default, up to 90). The query runs in the background after you press **Retrain
from history**. The **Historical training** sensor shows
its status and processing progress. All model temperatures are converted to °C
internally.

For scheduled early starts, select the room's native Hijack weekly-plan calendar.
Early Start reads the cached plan when its timestamp is within 24 hours. To let
**Synchronize Calendar** fetch a stale plan on request, also select the matching
room **Fetch Weekly Plan** button. Automatic refresh remains separately
optional; enable it only if you want scheduled plan fetches. Manual sync can
discover the matching room button if none was selected.
The refresh budget permits at most four requests per tado home in 24 hours and
at least one hour between attempts on the same button. The calendar timestamp
shows when Hijack actually updated its cache.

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

If another heater can warm the same room, select its switch or climate entity
as the supplemental heater status. A cycle is eligible after ten continuous
minutes of confirmed off or idle status. Active, unknown, and unsupported
statuses interrupt clean collection. Temperature reports from those periods
remain in the archive with quality flags. Recorder replay applies the same
rules using recorded state changes.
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

## How it learns

Early Start records actual room-temperature reports during manual heating,
scheduled heating, Early Start and idle periods. A known positive Tado heating
percentage starts or continues a cycle when the room sensor and auxiliary
status qualify. When the heating percentage is unavailable, the climate mode
and HVAC action supply demand evidence. Zero demand closes a cycle after 15
continuous minutes, with the cycle end set to the first zero. Shorter pauses
count toward elapsed time. Setpoint changes and reaching the target leave the
heating cycle open.

Clean cycles supply non-overlapping rate windows of 15 to 360 minutes.
Duration labels use the measured time to reach within 0.1 °C of a stable target,
between 1 and 720 minutes. Flat, falling, interrupted, and contaminated evidence
is retained with the available context. Recorder replay and live collection
share these rules. Recorder import adds available evidence within the configured
lookback. Early Start keeps its existing archives across imports and restarts,
with unlimited age and row count.

Each live cycle closure requests training once and a complete Recorder import
requests training once. Held-out day groups determine whether regression
improves on the existing rate estimate or fallback. Outdoor effects require
sufficient variation and held-out examples. The last qualified model remains
available across restarts. The **Historical training** sensor shows cycle
details, archive counts, rejection reasons and the latest fit result. The
**Warm-up model** sensor shows the fitted equation and validation error.

### Upgrade and rollback for 0.4.2

Before upgrading, back up Home Assistant, including its `.storage` directory.
On restart, Early Start upgrades each room's `tado_early_start_<entry_id>_model_v3`
archive in place and retains earlier source bindings. Any older v2 store is
also preserved. Recorder can supply additional evidence only where Home
Assistant still has history. To roll back, pause automatic heating, back up
the 0.4.2 archive separately, restore the 0.4.1 integration files and the
pre-upgrade model-store backup with Home Assistant stopped, then restart.

Until there are enough training observations, it falls back to the recent
observed heating rate, then the median of historical Tado-only temperature-rise
measurements, then the configurable default (12 minutes per °C by default).
The historical rate requires at least three clean rises across two days.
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

## Run the tests

The pure tests run without Home Assistant. CI also runs the service and room tests on Home Assistant 2026.8 and 2026.12. From the repository root, run:

```sh
python3 -m unittest discover -s tests -v
```
