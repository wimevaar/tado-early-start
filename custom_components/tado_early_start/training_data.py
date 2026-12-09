"""Provenanced training observations and conservative segment collection."""

from datetime import timedelta
from bisect import bisect_left
import json
from math import isfinite

MIN_RATE = 0.02 / 60
MAX_RATE = 18 / 60
RATE_EPSILON = 1e-12


def valid(value, lower, upper):
    return type(value) in (int, float) and isfinite(value) and lower <= value <= upper


def heating_observation(climate):
    """Recognize heat evidence independently of who selected the setpoint."""
    return bool(
        climate
        and climate.state in ("auto", "heat")
        and climate.attributes.get("hvac_action") == "heating"
    )


class Collector:
    """Consume only independent indoor observations with contemporaneous HVAC evidence."""

    def __init__(self, source, fingerprint):
        self.source = source
        self.fingerprint = fingerprint
        self.segment = []
        self.target = None
        self.last_rate = None
        self.completed = False
        self.observations = []

    def reset(self):
        self.segment.clear()
        self.target = None
        self.completed = False

    def _record(self, kind, start, end, **values):
        return {
            "id": f"{kind}:{self.fingerprint}:{start.isoformat()}:{end.isoformat()}",
            "source": self.source, "fingerprint": self.fingerprint, "dataset_version": 2,
            "started_at": start.isoformat(), "ended_at": end.isoformat(), **values,
        }

    def observe(self, at, indoor, target, outdoor, heating, *, demand=None):
        if not heating or not valid(indoor, -10, 50) or not valid(target, 0, 40):
            self.reset()
            return None, None
        if self.target != target:
            self.reset()
        if self.segment:
            previous_at, previous_temp, _ = self.segment[-1]
            elapsed = at - previous_at
            if elapsed <= timedelta():
                return None, None
            if elapsed > timedelta(minutes=10) or (elapsed <= timedelta(minutes=5) and abs(indoor - previous_temp) > 2):
                self.reset()
        if not self.segment and indoor >= target:
            return None, None
        outdoor = outdoor if valid(outdoor, -60, 65) else None
        start = self.segment[0][0] if self.segment else at
        self.observations.append(self._record(
            "observation", start, at, indoor_c=indoor, target_temperature_c=target,
            outdoor_c=outdoor, demand_percent=demand if valid(demand, 0, 100) else None,
        ))
        if not self.segment and target - indoor < 0.3:
            return None, None
        self.target = target
        self.segment.append((at, indoor, outdoor))
        started_at, start_temp, start_outdoor = self.segment[0]
        duration = (at - started_at).total_seconds() / 60
        if duration > 360:
            self.reset()
            return None, None
        completed = None
        if not self.completed and indoor >= target - 0.05 and 1 <= duration <= 360:
            self.completed = True
            completed = self._record(
                "duration", started_at, at,
                gap_c=target-start_temp, start_temperature_c=start_temp,
                target_temperature_c=target, outstanding_gap_c=target-indoor,
                outdoor_c=start_outdoor, minutes=duration,
            )
        rate_sample = None
        if self.last_rate is None or at - self.last_rate >= timedelta(minutes=15):
            for prior_at, prior_temp, _ in reversed(self.segment[:-1]):
                minutes = (at - prior_at).total_seconds() / 60
                if minutes > 60:
                    break
                rise = indoor - prior_temp
                if minutes >= 20 and rise >= 0.2 and MIN_RATE - RATE_EPSILON <= rise / minutes <= MAX_RATE + RATE_EPSILON:
                    rate_sample = self._record(
                        "rate", prior_at, at, rate_c_per_minute=rise/minutes, outdoor_c=outdoor,
                        start_temperature_c=prior_temp, target_temperature_c=target,
                    )
                    self.last_rate = at
                    break
        return completed, rate_sample


    def take_observations(self):
        observations, self.observations = self.observations, []
        return observations


def merge_observations(observations):
    """Deduplicate actual reports by sensor, timestamp and measured value."""
    ordered = sorted(observations, key=lambda row: (row["ended_at"], row["source"] == "live"))

    def identity(row):
        if row.get("dataset_version", 0) >= 4:
            return (row.get("fingerprint"), row.get("observation_source"),
                    row["ended_at"], row.get("indoor_c"))
        # Older rows represent spans and carry context that cannot be rebuilt.
        return (row.get("fingerprint"), row.get("started_at"), row["ended_at"],
                row.get("indoor_c"), row.get("target_temperature_c"),
                row.get("outdoor_c"), row.get("demand_percent"),
                row.get("hvac_action"), row.get("auxiliary_status"))

    return list({identity(row): row for row in ordered}.values())


def merge_samples(samples, *, hourly=False):
    """Deduplicate exact archive rows; keep provenance for distinct derivations."""
    ordered = sorted(samples, key=lambda row: (row["ended_at"], row["source"] == "live"))

    def identity(row):
        record_id = row.get("id", "")
        if record_id.startswith("comfort:"):
            return record_id
        if record_id.startswith("cycle:"):
            return record_id, row.get("reason")
        # A cycle reconstructed from a later lookback may start at another
        # boundary. Its identical measured endpoints still yield one label.
        return json.dumps({
            key: value for key, value in row.items() if key not in ("source", "cycle_id")
        }, sort_keys=True)

    return list({identity(row): row for row in ordered}.values())


def training_samples(rows):
    """Select non-overlapping labels, prioritizing the current derivation rules."""
    candidates = sorted(rows, key=lambda row: (
        -row.get("dataset_version", 0), row["ended_at"], row.get("started_at", ""),
        row["source"] != "live", row.get("id", ""),
    ))
    starts, selected, untimed = [], [], []
    for row in candidates:
        start, end = row.get("started_at"), row["ended_at"]
        if not start or start >= end:
            untimed.append(row)
            continue
        index = bisect_left(starts, start)
        if index and selected[index - 1]["ended_at"] > start:
            continue
        if index < len(starts) and starts[index] < end:
            continue
        starts.insert(index, start)
        selected.insert(index, row)
    return sorted(selected + untimed, key=lambda row: row["ended_at"])
