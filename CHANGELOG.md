# Changelog

## 0.4.3 · Data First

- Publish the merged Data First implementation under a new version because the earlier 0.4.2 GitHub release pointed to the pre-Data First commit.

- Use the same cycle rules for live temperature reports and Recorder replay, with a 15-minute zero-demand confirmation and a 10-minute auxiliary cooldown.
- Retain raw evidence, cycle metadata, and training samples without age or count limits. Migrate existing archives with their source bindings.
- Validate observed rate and duration samples after cycle closures and complete imports. Keep the last qualified model across restarts and expose training results in the existing diagnostics.

## 0.4.1

- Learn from temperature changes in completed and partial warm-ups. Require eight usable trajectories before using the fitted model, then fall back to the existing estimates when the fit has insufficient support.

## 0.4.0 · Learning Curve trial

- Learn time to comfort per room from observed Tado starts and Recorder history, including manual heating. Preserve interrupted observations and exclude periods affected by a configured auxiliary heater.
- Preview uncapped comfort lead times based on the 80th percentile of earlier observed warm-ups. Enable the trial in a room's options to use the estimate for real starts. Unsupported temperature gaps and insufficient room history use the existing estimator.
- Keep the trial off by default. Existing start permissions, the maximum preheat time, presence checks and timed Tado requests still apply.
- Clarify in Dutch and English that automatic timed heating grants permission to send a Tado request. Proposal calculation and learning remain available when that control is off.

## 0.3.0.2

- Treat the configured heating-permission switch as an allow signal: on permits automatic heating and training; off or unknown blocks both.
- Clarify the option label and description in English and Dutch.

## 0.3.0 · Safe & Sound

- Use Hijack's existing timer with automatic tado presence and an optional fallback.
- Follow the learned warm-up estimate and configured maximum.
- Resume the regular program on Away by default, with an option to let the timer finish.
- Learn afresh while retaining the existing configuration and future manual schedules.
- Keep pause controls, weekly-plan validation, and budgeted calendar refresh.
