# tado Early Start

A Home Assistant custom integration that estimates how long a tado X room needs
to reach a temperature, then sends the setpoint early enough for the room to be
near that temperature at a chosen time.

> **HACS availability:** HACS cannot access private GitHub repositories. This
> repository is currently private, so it cannot yet be installed through HACS.
> When the repository is public, add it in HACS as a custom repository of type
> **Integration**. Inclusion in HACS's default store is a separate review process.

## Install through HACS

After the repository is public, open HACS, choose **Custom repositories**, add
`https://github.com/wimevaar/tado-early-start`, and select **Integration**. Then
install **tado Early Start** and restart Home Assistant.

## Manual install and configure

Copy `custom_components/tado_early_start` into the Home Assistant
`config/custom_components/` directory, restart Home Assistant, then add **tado
Early Start** from **Settings → Devices & services → Add integration**. Add one
entry per room and select that room's tado climate entity and a room temperature
sensor. Optionally select an outdoor temperature sensor in the setup form or
integration options. Choose whether to import historical training data and how
many days to inspect (30 by default, up to 90). The query runs in the background
and can take a while; it does not block Home Assistant startup. The **Historical
training** sensor shows its status and processing progress. All model
temperatures are converted to °C internally.

The integration creates an **Estimated heat-up time** sensor for each room.
Its attributes show the estimate source and the number of learned warm-up
observations.

## How it learns

Live collection records actual temperature reports from all heating sources
and tags them with heat demand and auxiliary-heater context. Recorder replay
uses the same rules. Clean cycles start with positive demand and close after
15 continuous minutes of zero demand. Short pauses count toward elapsed time.
Rate windows can span target changes. Duration samples require a measured
arrival within 0.1 °C of a stable target.

Raw observations, cycles, and samples remain available across restarts without
age or count limits. Use **Retrain from history** to import evidence Recorder
still has within the configured lookback. The **Historical training** sensor
shows the current cycle, archive counts, and the last training result. See the
[root README](../../README.md#upgrade-and-rollback-for-042) for storage
migration and rollback.

The **Estimated heat-up time** sensor reports the expected time to the next
valid calendar target when one is available, otherwise to the current Tado
target. This estimate is not capped by the maximum preheat setting; that setting
only limits how early scheduled heating starts.

The **Warm-up model** sensor keeps showing the fitted equation even when the
current target is already reached. It separates the learned equation from the
current estimate status.

The regression predicts duration from the indoor-to-target gap. It can use
an outdoor-temperature interaction when the data has sufficient variation.
Each live cycle closure and completed Recorder import requests validation on
held-out days. The last qualified model remains available when new data does
not qualify.

Until there are enough training observations, it falls back to the recent
observed heating rate, then to the configurable default (12 minutes per °C by
default). The estimate sensor exposes which method currently supplies its
value: `weather_regression`, `regression`, `observed_heating_rate`, or
`fallback`.

## Schedule a room

Each room also has buttons to calculate the next proposed start time from fresh
room readings, synchronize the selected Tado Hijack calendar now, and cancel
pending starts for that room. **Calculate start time now** only updates the
proposal; the normal schedule processing controls Tado when the proposed time
arrives. **Synchronize calendar now** can press the selected Fetch Weekly Plan
button to refresh a stale plan and reads the calendar immediately, even when
automatic refresh is disabled; when no button is selected, Early Start discovers
the matching Hijack button for this room. Dry run reads the available calendar
without pressing the button. **Cancel planned starts**
removes all waiting starts for the room without changing a setpoint that is
already active. Calendar-derived cancellations remain in effect until that
calendar event changes or is removed.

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
The climate setpoint stays active afterward, so the tado schedule or a later
automation can take over. Call `tado_early_start.cancel` with the room's climate
entity to remove its pending schedules.

To submit this integration for inclusion in HACS's default store, the repository
must be public and also pass HACS validation and Home Assistant Hassfest. HACS
requires an OSI-approved license and a published GitHub release for default
store submissions. This repository does not yet include a license; choose one
before making it public or submitting it to the default store.

If the climate entity is off when early start begins, the integration switches
it to heat and then sets the requested temperature. In auto mode, it only sets
the temperature and leaves the mode unchanged.

## Limits

- Duration training uses measured target arrivals. Clean partial rises can
  supply rate samples.
- Outdoor influence requires varied readings. The indoor-only model and
  existing fallback remain available without outdoor measurements.
- Heat-up time also depends on ventilation, occupancy, heating output, and
  thermal mass. The estimate is a guide. Scheduled starts are bounded by the
  maximum lead setting; the diagnostic estimate is not.
