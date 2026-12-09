"""Measure time to the comfort threshold and preview a local lead-time model."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil, floor

from .training_data import valid

COMFORT_TOLERANCE_C = 0.2
OBSERVATION_LIMIT = timedelta(hours=6)
AUXILIARY_SETTLE_TIME = timedelta(minutes=30)
MIN_IDLE = timedelta(minutes=15)
MIN_TRAINING_CYCLES = 4
MIN_TRAJECTORIES = 8


@dataclass
class Warmup:
    started: datetime
    indoor: float
    target: float
    recent_demand: float | None
    points: list


class ComfortCollector:
    """Track confirmed starts using the same snapshots live and during import."""

    def __init__(self, source):
        self.source = source
        self.reset()

    def reset(self):
        self.last_at = None
        self.last_target = None
        self.last_indoor = None
        self.last_heating = None
        self.idle_since = None
        self.aux_off_since = None
        self.episode = None

    def observe(self, at, indoor, target, heating, *, clean, has_auxiliary=False, demand=None):
        """Return at most one observed or interrupted comfort cycle."""
        if self.last_at is not None and at <= self.last_at:
            return None
        previous_at = self.last_at
        self.last_at = at

        if not clean:
            self.aux_off_since = None
        elif self.aux_off_since is None:
            self.aux_off_since = at
        clean = clean and (not has_auxiliary or at - self.aux_off_since >= AUXILIARY_SETTLE_TIME)

        valid_inputs = valid(indoor, 5, 35) and valid(target, 5, 40)
        target_increased = valid_inputs and self.last_target is not None and target > self.last_target
        demand_resumed = (
            heating is True and self.last_heating is False and self.idle_since is not None
            and at - self.idle_since >= MIN_IDLE
        )
        self.idle_since = (self.idle_since or at) if heating is False else None
        previous_temp = self.last_indoor
        self.last_target = target if valid_inputs else None
        self.last_indoor = indoor if valid_inputs else None
        self.last_heating = heating

        completed = None
        cycle = self.episode
        if cycle is not None:
            elapsed = at - cycle.started
            interrupted = (
                not clean or not valid_inputs or target != cycle.target
                or elapsed > OBSERVATION_LIMIT
                or (previous_temp is not None and abs(indoor - previous_temp) > 1)
            )
            if interrupted:
                # Censor at the last trustworthy sample before the transition.
                if previous_at is not None and previous_at - cycle.started >= MIN_IDLE:
                    completed = self._result(cycle, previous_at, reached=False)
                self.episode = None
            elif indoor >= cycle.target - COMFORT_TOLERANCE_C - 1e-8:
                cycle.points.append((elapsed.total_seconds() / 60, indoor))
                completed = self._result(cycle, at, reached=True)
                self.episode = None
            elif elapsed.total_seconds() / 60 - cycle.points[-1][0] >= 5:
                cycle.points.append((elapsed.total_seconds() / 60, indoor))
        if (
            self.episode is None and clean and valid_inputs
            and indoor < target - COMFORT_TOLERANCE_C - 1e-8
            and (target_increased or demand_resumed)
        ):
            self.episode = Warmup(at, indoor, target, demand, [(0., indoor)])
        return completed


    def _result(self, cycle, end, *, reached):
        observed = (end - cycle.started).total_seconds() / 60
        return {
            "id": f"comfort:{cycle.started.isoformat()}:{end.isoformat()}",
            "source": self.source,
            "started_at": cycle.started.isoformat(),
            "ended_at": end.isoformat(),
            "minutes": observed if reached else None,
            "observed_minutes": observed,
            "gap_c": cycle.target - COMFORT_TOLERANCE_C - cycle.indoor,
            "recent_demand": cycle.recent_demand,
            "target_c": cycle.target,
            "trajectory": cycle.points,
        }


def trajectory_prediction(cycles, current, target):
    """Fit temperature change per minute against the remaining gap.

    Weight each observed cycle equally. Interrupted cycles contribute every
    valid interval, including flat or cooling intervals.
    """
    moments = [0.] * 5
    initial_gaps = []
    for row in cycles:
        points = row.get("trajectory") or []
        goal = row.get("target_c")
        if not valid(goal, 5, 40) or len(points) < 2:
            continue
        spans = []
        for (start, before), (end, after) in zip(points, points[1:]):
            elapsed = end - start
            if elapsed >= 5:
                spans.append((elapsed, goal - before, (after-before)/elapsed))
        if not spans:
            continue
        initial_gaps.append(goal-points[0][1])
        total = sum(dt for dt, _, _ in spans)
        for dt, gap, rate in spans:
            weight = dt/total
            for index, value in enumerate((1., gap, gap*gap, rate, gap*rate)):
                moments[index] += weight*value
    if len(initial_gaps) < MIN_TRAJECTORIES or min(abs(target-current-g) for g in initial_gaps) > .5:
        return None, len(initial_gaps)
    count, sx, sxx, sy, sxy = moments
    slope = max(0., (sxy-sx*sy/count)/(sxx-sx*sx/count+.5))
    intercept = sy/count-slope*sx/count
    # Integrate to the comfort threshold in one-minute steps. A trajectory
    # with insufficient net warming has no supported lead time.
    for minutes in range(1, 361):
        rate = intercept+slope*(target-current)
        if rate <= 0:
            break
        current += rate
        if current >= target-COMFORT_TOLERANCE_C-1e-8:
            return minutes, len(initial_gaps)
    return None, len(initial_gaps)


def comfort_hint(cycles, current, target):
    """Estimate a conservative observed lead time for diagnostics only."""
    data = {
        "comfort_cycles": len(cycles),
        "comfort_completed_cycles": sum(row.get("minutes") is not None for row in cycles),
        "comfort_shadow_minutes": None,
    }
    if not valid(current, 5, 35) or not valid(target, 5, 40):
        return data
    gap = target - COMFORT_TOLERANCE_C - current
    if gap <= 1e-8:
        return {**data, "comfort_shadow_minutes": 0}
    prediction, count = trajectory_prediction(cycles, current, target)
    data["comfort_training_trajectories"] = count
    if prediction is not None:
        return {**data, "comfort_shadow_minutes": prediction, "comfort_estimator": "comfort_trajectory"}
    samples = [row for row in cycles if valid(row.get("minutes"), 3, 360)
               and valid(row.get("gap_c"), 0, 35)]
    if len(samples) < MIN_TRAINING_CYCLES:
        return data

    # Compare starts near the requested gap. Return no extrapolation when the
    # room has never been observed near that initial condition.
    if min(abs(row["gap_c"] - gap) for row in samples) > 0.5:
        return data
    observed = sorted(row["minutes"] for row in samples)
    index = (len(observed) - 1) * .8
    lower = floor(index)
    upper = min(lower + 1, len(observed) - 1)
    estimate = observed[lower] + (observed[upper] - observed[lower]) * (index - lower)
    return {**data, "comfort_shadow_minutes": ceil(round(estimate, 8))}
