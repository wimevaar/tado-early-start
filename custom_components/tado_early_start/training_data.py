"""Provenanced training observations and conservative segment collection."""

from datetime import timedelta
from math import isfinite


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
                if minutes >= 20 and rise >= 0.2 and 0.003 <= rise / minutes <= 0.3:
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
    """Deduplicate overlapping imports by observation timestamp."""
    ordered = sorted(observations, key=lambda row: (row["ended_at"], row["source"] == "live"))
    return list({row["ended_at"]: row for row in ordered}.values())[-20_000:]


def merge_samples(samples, *, hourly=False):
    """Deduplicate by ID, preferring live evidence on overlapping time ranges."""
    by_id = {}
    for sample in sorted(samples, key=lambda row: (row["ended_at"], row["source"] == "live")):
        key = sample["ended_at"][:13] if hourly else sample["id"]
        by_id[key] = sample
    ordered = list(by_id.values())
    if not hourly:
        live = [sample for sample in ordered if sample["source"] == "live"]
        ordered = [
            sample for sample in ordered
            if sample["source"] == "live" or not any(
                other["started_at"] < sample["ended_at"] and sample["started_at"] < other["ended_at"]
                for other in live
            )
        ]
    return ordered[-200:]
