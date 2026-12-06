# Changelog

## 0.3.0 · Safe & Sound

- Use Hijack's existing timed heating action with explicit Home and vacation
  permission, stale-input checks, and a durable one-shot request journal.
- Add a persistent room pause, timer acknowledgment and proposal diagnostics.
- Validate native weekly plans, resolve manual overlaps, and bound calendar reads.
- Keep previous user data and rebuild a separate validated model from live and
  Recorder observations.
- Existing rooms begin in observation mode after upgrade. Enable active heating
  per room after selecting both permission signals. See the README for handling
  an uncertain timer before restarting automatic heating.
