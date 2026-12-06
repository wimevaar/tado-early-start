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

For automatic early starts, also select that room's Tado weekly-plan calendar.
With Tado Hijack, select the matching **Fetch Weekly Plan** button as well. The
integration presses that button during setup and every 15 minutes by default
(configurable from 5 to 360 minutes), and checks the calendar every five
minutes. Calendar changes are also synchronized immediately when Home Assistant
updates the calendar entity. It recognizes timed events whose
summary is a temperature such as `18 °C`; if the summary has no temperature, it
can read the JSON plan in the event description (`start`, `end`, `temperature`).
Only a rise from the preceding contiguous setpoint creates an early start.
Repeated equal setpoints and falling setpoints do not. Edits and deletions
remove or update starts that have not begun yet. Once heating has started, the
integration leaves the running warm-up alone. Events must include valid start
and end date-times and a Celsius setpoint; all-day or unrecognized events are
ignored. A calendar is optional, so existing entries keep their manual
`schedule` and `cancel` behavior.
The first fetched plan establishes a baseline. If a later fetch changes the
temperature of the currently active block upward by at least the climate's
`target_temp_step` (0.5 °C for the Tado living-room entity observed here), the
new setpoint is sent to Tado immediately; an unchanged, lower, or sub-step
change does not trigger. Future rising changes still use the learned early-start
time.

If another heater can warm the same room, select its climate, switch, or
input-boolean entity as the supplemental heater status. Learning pauses while
it is active: no new rate samples are collected, but clean rates measured before
it activated are retained. After it turns off, the integration waits ten
minutes, takes a fresh temperature baseline, and resumes measuring. Recorder
import applies the same cooldown and starts a new training segment only when it
can confirm from Recorder that the selected entity is off. A historical partial
segment before a boost is not extrapolated into a full-duration regression
sample; it can contribute when the target was reached before the boost. This
avoids discarding clean live rate measurements because of a short supplemental
boost.
The ten-minute cool-down is a heuristic; residual heat can still affect the
later measured rise.
Choose the entity before the first historical import when possible: selecting
it later does not remove previously stored training samples or repeat an
already completed history import. Recorder needs to retain state changes for
the selected entity to exclude past active periods.
The maximum preheat time is adjustable per room in integration options; calendar
and manual schedules use the same setting (60 minutes by default, configurable
from 15 to 360 minutes).
Enable **Dry run** in the integration options to calculate these schedules
without calling the Tado Hijack fetch button or changing a climate mode or
setpoint. The **Next early start proposal** diagnostic timestamp sensor shows
the proposed start; its attributes include the ready-by time, target
temperature, lead time, schedule source, and status. Dry run still reads the
selected HA calendar, but the weekly plan must already be available there.

The integration creates an **Estimated heat-up time** sensor for each room.
Its attributes show the estimate source and the number of learned warm-up
observations. It also creates a **Warm-up model** diagnostic sensor. Its state
shows the active equation, such as `y = clamp(0, 60, 2.4 + 8.1 × ΔT + 1.7)`,
where `ΔT` is the target-to-current indoor temperature gap in °C.
When enough varied outdoor readings are available, the equation includes a
cold-weather interaction term. Attributes show the coefficients, sample count,
and in-sample MAE/RMSE; those error values describe fit to training data, not
performance on unseen warm-ups. Before eight samples, the sensor reports how
many are needed.

## How it learns

When a scheduled setpoint starts, the integration records the indoor
temperature, requested temperature, and (if configured) outdoor temperature.
When the room sensor reaches the target, it stores the elapsed warm-up time.
If the room misses the ready-by time, it estimates the full duration from the
observed rise rate and remaining temperature gap, then stores that estimate.
Training data is saved across Home Assistant restarts and capped at 200 runs
per room.

If historical training is enabled, it also reads the selected entities from
Home Assistant Recorder and tries to identify prior heating cycles and target
crossings. Only cycles with enough recorded state changes can be reconstructed;
history removed by Recorder's retention policy is unavailable.

After eight valid warm-up observations, it fits a small ridge regression in
plain Python. The base model predicts duration from the indoor-to-target gap.
Once there are at least eight runs with outdoor readings spanning at least
3 °C, the model also uses a cold-weather interaction with the indoor-to-target
gap. No external machine-learning package is required. Predictions are capped
at the configured maximum lead time.

Until there are enough training observations, it falls back to the recent
observed heating rate, then to the configurable default (12 minutes per °C by
default). The estimate sensor exposes which method currently supplies its
value: `weather_regression`, `regression`, `observed_heating_rate`, or
`fallback`.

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

- The regression learns from completed early-start schedules and, when enabled,
  reconstructed historical cycles. It does not import history into the database.
- Outdoor influence is learned only when the sensor has supplied enough varied
  readings during historical or scheduled warm-ups. Until then, the indoor-only
  model or fallback is used.
- Missed-deadline runs are approximate labels based on the observed rate, so
  they are less reliable than runs where the target was reached.
- Heat-up time also depends on ventilation, occupancy, heating output, and
  thermal mass. The estimate is a guide, bounded by the maximum lead setting.
