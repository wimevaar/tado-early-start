"""Small dependency-free linear model for room warm-up durations."""

from __future__ import annotations

from statistics import median
from typing import Any

MIN_SAMPLES = 8
MAX_SAMPLES = 200


class WarmupRegression:
    """Fit minutes-to-target from indoor temperature gap and outdoor temperature.

    With outdoor observations, the model uses an intercept, indoor-to-target gap,
    and a weather interaction (gap multiplied by coldness). Without enough
    weather variation it falls back to a two-feature indoor-only fit.
    """

    def __init__(self, samples: list[dict[str, Any]] | None = None) -> None:
        self.samples: list[dict[str, float | None]] = []
        for sample in samples or []:
            try:
                gap = float(sample["gap_c"])
                minutes = float(sample["minutes"])
                outdoor = sample.get("outdoor_c")
                self._append(gap, None if outdoor is None else float(outdoor), minutes)
            except (KeyError, TypeError, ValueError):
                continue

    @property
    def sample_count(self) -> int:
        return len(self.samples)

    def add_sample(self, gap_c: float, outdoor_c: float | None, minutes: float) -> bool:
        """Add a completed or estimated warm-up observation."""
        if not (0.3 <= gap_c <= 20 and 1 <= minutes <= 360):
            return False
        self._append(float(gap_c), outdoor_c, float(minutes))
        return True

    def _append(self, gap_c: float, outdoor_c: float | None, minutes: float) -> None:
        self.samples.append({"gap_c": gap_c, "outdoor_c": outdoor_c, "minutes": minutes})
        self.samples = self.samples[-MAX_SAMPLES:]

    def predict(self, gap_c: float, outdoor_c: float | None, max_minutes: int) -> float | None:
        """Predict a conservative positive duration, or None until trained."""
        valid = [sample for sample in self.samples if sample["gap_c"] is not None]
        if len(valid) < MIN_SAMPLES:
            return None

        weather_samples = [sample for sample in valid if sample["outdoor_c"] is not None]
        use_weather = (
            outdoor_c is not None
            and len(weather_samples) >= MIN_SAMPLES
            and max(float(s["outdoor_c"]) for s in weather_samples)
            - min(float(s["outdoor_c"]) for s in weather_samples)
            >= 3.0
        )
        training = weather_samples if use_weather else valid
        if len(training) < MIN_SAMPLES:
            return None

        if use_weather:
            rows = [
                [1.0, float(sample["gap_c"]), self._weather_load(float(sample["gap_c"]), float(sample["outdoor_c"]))]
                for sample in training
            ]
            features = [1.0, gap_c, self._weather_load(gap_c, float(outdoor_c))]
        else:
            rows = [[1.0, float(sample["gap_c"])] for sample in training]
            features = [1.0, gap_c]

        coefficients = _ridge_fit(rows, [float(sample["minutes"]) for sample in training])
        if coefficients is None:
            return None
        # More temperature gap or colder weather must never lower the lead time.
        for index in range(1, len(coefficients)):
            coefficients[index] = max(0.0, coefficients[index])
        estimate = sum(coefficient * feature for coefficient, feature in zip(coefficients, features))

        # A positive residual correction avoids systematically starting late; bounds prevent
        # unstable early training from producing a negative or extreme duration.
        residuals = [
            float(sample["minutes"]) - sum(c * x for c, x in zip(coefficients, row))
            for sample, row in zip(training, rows)
        ]
        estimate += max(0.0, median(residuals))
        return min(float(max_minutes), max(0.0, estimate))

    def has_weather_model(self, outdoor_c: float | None) -> bool:
        """Whether the available training set supports an outdoor-temperature fit."""
        samples = [sample for sample in self.samples if sample["outdoor_c"] is not None]
        return (
            outdoor_c is not None
            and len(samples) >= MIN_SAMPLES
            and max(float(sample["outdoor_c"]) for sample in samples)
            - min(float(sample["outdoor_c"]) for sample in samples)
            >= 3.0
        )

    @staticmethod
    def _weather_load(gap_c: float, outdoor_c: float) -> float:
        """Scale cold outdoor conditions into a modest interaction feature."""
        return gap_c * max(0.0, 18.0 - outdoor_c) / 10.0


def _ridge_fit(rows: list[list[float]], targets: list[float]) -> list[float] | None:
    """Solve a tiny ridge-regression system with Gaussian elimination."""
    width = len(rows[0])
    matrix = [[0.0 for _ in range(width + 1)] for _ in range(width)]
    for row, target in zip(rows, targets):
        for i in range(width):
            for j in range(width):
                matrix[i][j] += row[i] * row[j]
            matrix[i][width] += row[i] * target
    for index in range(1, width):
        matrix[index][index] += 1e-3

    for pivot in range(width):
        best = max(range(pivot, width), key=lambda row: abs(matrix[row][pivot]))
        if abs(matrix[best][pivot]) < 1e-10:
            return None
        matrix[pivot], matrix[best] = matrix[best], matrix[pivot]
        scale = matrix[pivot][pivot]
        matrix[pivot] = [value / scale for value in matrix[pivot]]
        for row in range(width):
            if row == pivot:
                continue
            factor = matrix[row][pivot]
            matrix[row] = [
                value - factor * pivot_value
                for value, pivot_value in zip(matrix[row], matrix[pivot])
            ]
    return [matrix[index][width] for index in range(width)]
