"""Shared cycle state machine for live and Recorder temperature evidence."""

from collections import Counter
from datetime import datetime, timedelta, timezone

from .training_data import MAX_RATE, MIN_RATE, RATE_EPSILON, valid

DATASET_SCHEMA_VERSION = 4
AUX_COOLDOWN = timedelta(minutes=10)
ZERO_GRACE = timedelta(minutes=15)
TEMPERATURE_EPSILON = 1e-9


def demand_state(percent, climate_mode, action):
    """Return true, false or unknown; an explicit off conflict is unknown."""
    if valid(percent, 0, 100):
        return None if percent > 0 and climate_mode == "off" else percent > 0
    if climate_mode == "off":
        return False
    if climate_mode in ("heat", "auto"):
        if action == "heating":
            return True
        if action in ("idle", "off"):
            return False
    return None


def auxiliary_state(entity_id, state, action=None):
    """Return False only when a configured supported auxiliary is known off."""
    if not entity_id or state in (None, "unknown", "unavailable"):
        return None
    if entity_id.startswith("switch."):
        return False if state == "off" else True if state == "on" else None
    if entity_id.startswith("climate."):
        if action == "heating":
            return True
        if state == "off":
            return False
        if state in ("heat", "auto", "heat_cool", "cool", "dry", "fan_only") and action in ("idle", "off"):
            return False
    return None


class CycleCollector:
    """Consume time-ordered states; observations are only explicit measurements."""

    def __init__(self, source, fingerprint, has_auxiliary=False, observation_source=None,
                 *, defer_derivation=False):
        self.source = source
        self.fingerprint = fingerprint
        self.observation_source = observation_source
        self.has_auxiliary = has_auxiliary
        self.defer_derivation = defer_derivation
        self.pending_derivations = []
        self.aux_off_since = None
        self.current = None
        self.pending_zero = None
        self.observations = []
        self.cycles = []
        self.rates = []
        self.durations = []
        self.last_observation = None
        self.last_at = None
        self.context = (None, None)
        self.target = None
        self.target_epoch = 0

    def _record(self, kind, start, end, **values):
        return {
            "id": f"{kind}:{self.fingerprint}:{start.isoformat()}:{end.isoformat()}",
            "source": self.source,
            "fingerprint": self.fingerprint,
            "dataset_version": DATASET_SCHEMA_VERSION,
            "started_at": start.isoformat(),
            "ended_at": end.isoformat(),
            **values,
        }

    def _start(self, at):
        self.current = {"start": at, "observations": []}

    @property
    def deadline(self):
        if self.pending_zero is not None:
            return self.pending_zero + ZERO_GRACE
        indoor, demand = self.context
        if self.current is None and self.aux_off_since and demand is True and indoor is not None:
            deadline = self.aux_off_since + AUX_COOLDOWN
            if self.last_at < deadline:
                return deadline
        return None

    def advance(self, at, *, before_event=False):
        """Apply deadlines using existing state, without measuring temperature."""
        deadline = self.deadline
        if deadline is None or at < deadline:
            return
        if self.pending_zero is not None:
            self._close(self.pending_zero, "demand_ended")
        elif at > deadline or not before_event:
            self._start(deadline)
        else:
            return
        self.last_at = deadline

    def update(self, at, indoor, target, outdoor, demand, auxiliary=None, *, measured=False,
               demand_percent=None, hvac_action=None):
        at = at.astimezone(timezone.utc)
        if self.last_at is not None and at < self.last_at:
            raise ValueError("events must be ordered")
        self.advance(at, before_event=True)
        self.last_at = at
        if not valid(indoor, -10, 50):
            indoor = None
        self.context = indoor, demand
        target = target if valid(target, 0, 40) else None
        if target != self.target:
            self.target = target
            self.target_epoch += 1
        if self.has_auxiliary and auxiliary is False:
            if self.aux_off_since is None:
                self.aux_off_since = at
        else:
            self.aux_off_since = None
        clean = not self.has_auxiliary or (
            self.aux_off_since is not None and at - self.aux_off_since >= AUX_COOLDOWN
        )
        flags = []
        if not clean:
            flags.append("auxiliary_on" if auxiliary is True else
                         "auxiliary_cooldown" if auxiliary is False else "auxiliary_unknown")
        if demand is None:
            flags.append("unknown_demand")
        if indoor is None:
            flags.append("invalid_indoor")
            self.last_observation = None
        if self.current and flags:
            self._close(self.pending_zero or at, "interrupted", flags)
        if self.current:
            if demand is False:
                self.pending_zero = self.pending_zero or at
            else:
                self.pending_zero = None
        elif not flags and demand is True:
            self._start(at)

        if not measured or indoor is None:
            return
        if self.current is None:
            flags.append("outside_cycle")
        if self.last_observation:
            previous_at, previous_indoor = self.last_observation
            if at - previous_at <= timedelta(minutes=5) and abs(indoor - previous_indoor) > 2:
                flags.append("sensor_jump")
        self.last_observation = at, indoor
        outdoor = outdoor if valid(outdoor, -60, 65) else None
        row = self._record(
            "observation", at, at, indoor_c=indoor, target_temperature_c=target,
            outdoor_c=outdoor, demand_percent=demand_percent, demand=demand,
            hvac_action=hvac_action, auxiliary_status=auxiliary, quality_flags=flags,
            observation_source=self.observation_source, target_epoch=self.target_epoch,
            cycle_id=self.current["start"].isoformat() if self.current else None,
            pending_zero=self.pending_zero.isoformat() if self.pending_zero else None,
        )
        if self.observation_source:
            row["id"] = f'{row["id"]}:{self.observation_source}:{float(indoor).hex()}'
        self.observations.append(row)
        if self.current:
            self.current["observations"].append(row)

    def open_cycle(self):
        """Return the boundary metadata needed to recover an interrupted cycle."""
        if self.current is None:
            return None
        return {
            "started_at": self.current["start"].isoformat(),
            "last_evidence_at": self.last_at.isoformat(),
            "pending_zero": self.pending_zero.isoformat() if self.pending_zero else None,
            "source": self.source,
        }

    def recover_interrupted(self, metadata, observations):
        """Recover committed observations without assuming continuity across a restart."""
        if not metadata:
            return
        start = metadata["started_at"]
        self.current = {
            "start": datetime.fromisoformat(start),
            "observations": [
                row for row in observations
                if row.get("cycle_id") == start and row.get("source") == self.source
            ],
        }
        end = datetime.fromisoformat(metadata["pending_zero"] or metadata["last_evidence_at"])
        self._close(end, "interrupted", ["restart"])

    def interrupt(self, at, flag, *, known_until_boundary):
        """Break continuity across a known Recorder outage."""
        if known_until_boundary:
            self.advance(at, before_event=True)
        if self.current:
            boundary = at if known_until_boundary else self.last_at
            self._close(self.pending_zero or boundary, "interrupted", [flag])
        self.aux_off_since = None
        self.last_observation = None
        self.context = None, None
        self.last_at = at

    def _close(self, end, reason, flags=()):
        cycle = self.current
        closed = cycle["start"], end, reason, flags, cycle["observations"]
        self.current = None
        self.pending_zero = None
        if self.defer_derivation:
            self.pending_derivations.append(closed)
        else:
            self.derive_closed_cycle(*closed)

    def derive_closed_cycle(self, start, end, reason, flags, observations):
        """Generate labels and metadata from a sealed list of measurements."""
        end_text = end.isoformat()
        points = [row for row in observations if row["ended_at"] <= end_text]
        rejections = self._derive(points, start.isoformat())
        if len(points) < len(observations):
            rejections["trailing_zero_demand"] = len(observations) - len(points)
        trusted = [point for point in points if not point["quality_flags"]]
        delta = (trusted[-1]["indoor_c"] - trusted[0]["indoor_c"]) if len(trusted) > 1 else None
        observed_minutes = (
            (datetime.fromisoformat(trusted[-1]["ended_at"]) -
             datetime.fromisoformat(trusted[0]["ended_at"])).total_seconds() / 60
            if delta is not None else 0
        )
        # End-to-end change remains descriptive across jumps; do not report a rate.
        cycle_flags = sorted(set(flags).union(*(p["quality_flags"] for p in points)))
        self.cycles.append(self._record(
            "cycle", start, end, reason=reason, cycle_id=start.isoformat(),
            duration_minutes=(end - start).total_seconds() / 60,
            observation_count=len(points), delta_c=delta,
            observed_rate_c_per_minute=delta / observed_minutes
            if observed_minutes > 0 and "sensor_jump" not in cycle_flags else None,
            quality_flags=cycle_flags, rejections=dict(rejections),
        ))

    def _derive(self, points, cycle_id):
        rejected = Counter()
        segment = []
        for point in points:
            if point["quality_flags"]:
                self._derive_rates(segment, cycle_id, rejected)
                segment = []
            else:
                segment.append((datetime.fromisoformat(point["ended_at"]), point))
        self._derive_rates(segment, cycle_id, rejected)
        self._derive_durations(points, cycle_id, rejected)
        return rejected

    def _derive_rates(self, points, cycle_id, rejected):
        start, end = 0, 1
        while end < len(points):
            start_at, a = points[start]
            end_at, b = points[end]
            minutes = (end_at - start_at).total_seconds() / 60
            if minutes > 360:
                rejected["rate_window_expired"] += 1
                start += 1
                end = start + 1
                continue
            if minutes >= 15:
                rise = b["indoor_c"] - a["indoor_c"]
                rate = rise / minutes
                if rise >= 0.1 - TEMPERATURE_EPSILON and MIN_RATE - RATE_EPSILON <= rate <= MAX_RATE + RATE_EPSILON:
                    self.rates.append(self._record(
                        "rate", start_at, end_at, cycle_id=cycle_id, rate_c_per_minute=rate,
                        outdoor_c=a["outdoor_c"], start_temperature_c=a["indoor_c"],
                        target_temperature_c=a["target_temperature_c"],
                    ))
                    start = end
                else:
                    rejected["rate_rise_or_bounds"] += 1
            end += 1

    def _derive_durations(self, points, cycle_id, rejected):
        epoch = None
        baseline = None
        target = None
        segment_seen = False
        for point in points:
            if point["target_epoch"] != epoch:
                if baseline is not None:
                    rejected["duration_target_changed"] += 1
                epoch = point["target_epoch"]
                target = point["target_temperature_c"]
                baseline = None
                segment_seen = False
            if point["quality_flags"]:
                if baseline is not None:
                    rejected["duration_sensor_jump"] += 1
                    baseline = None
                continue
            indoor = point["indoor_c"]
            at = datetime.fromisoformat(point["ended_at"])
            if not segment_seen:
                segment_seen = True
                gap = target - indoor if target is not None else None
                if gap is not None and 0.1 + TEMPERATURE_EPSILON < gap <= 20:
                    baseline = at, point, gap
                else:
                    rejected["duration_target_or_gap"] += 1
                continue
            if baseline is None:
                continue
            start_at, first, gap = baseline
            minutes = (at - start_at).total_seconds() / 60
            if minutes > 720:
                rejected["duration_window_expired"] += 1
                baseline = None
            elif indoor >= target - 0.1 - TEMPERATURE_EPSILON and indoor > first["indoor_c"]:
                if minutes >= 1:
                    self.durations.append(self._record(
                        "duration", start_at, at, cycle_id=cycle_id, gap_c=gap, minutes=minutes,
                        start_temperature_c=first["indoor_c"], target_temperature_c=target,
                        outstanding_gap_c=target - indoor, outdoor_c=first["outdoor_c"],
                    ))
                    baseline = None
                else:
                    rejected["duration_below_minimum"] += 1
        if baseline is not None:
            rejected["duration_incomplete"] += 1
