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

    def predict(
        self, gap_c: float, outdoor_c: float | None, max_minutes: int | None = None
    ) -> float | None:
        """Predict the uncapped non-negative warm-up duration, if trained."""
        use_weather = self.has_weather_model(outdoor_c)
        model = self._fit_model(use_weather)
        if model is None:
            return None
        if use_weather:
            features = [1.0, gap_c, self._weather_load(gap_c, float(outdoor_c))]
        else:
            features = [1.0, gap_c]
        estimate = sum(
            coefficient * feature
            for coefficient, feature in zip(model["coefficients"], features)
        ) + model["residual_correction"]
        return max(0.0, estimate)

    def describe_model(
        self, outdoor_c: float | None, max_minutes: int, language: str = "en"
    ) -> dict[str, Any]:
        """Describe the currently applicable equation and its in-sample fit."""
        is_dutch = language.lower().startswith("nl")
        use_weather = self.has_weather_model(outdoor_c)
        model = self._fit_model(use_weather)
        result: dict[str, Any] = {
            "status": "ready" if model is not None else "insufficient_data",
            "model_type": "weather_interaction" if use_weather else "indoor_gap",
            "sample_count": self.sample_count,
            "minimum_samples": MIN_SAMPLES,
            "weather_model_available": self._supports_weather_model(),
            "maximum_preheat_minutes": max_minutes,
            "outdoor_temperature_c": outdoor_c,
            "equation_variables": (
                {
                    "y": "voorspelde opwarmtijd in minuten",
                    "ΔT": "doeltemperatuur min kamertemperatuur, in °C",
                    "T_out": "buitentemperatuur in °C",
                }
                if is_dutch
                else {
                    "y": "predicted warm-up time in minutes",
                    "ΔT": "target temperature minus room temperature, in °C",
                    "T_out": "outdoor temperature in °C",
                }
            ),
            "equation_explanation": (
                "De regressie heeft minimaal 8 volledige warm-upvoorbeelden nodig. "
                "Tot die tijd gebruikt de schatter een historische stijgsnelheid, "
                "een actuele meting of de ingestelde terugvaltijd."
                if is_dutch
                else "Regression needs at least 8 completed warm-up examples. "
                "Until then, the estimator uses a historical heating rate, a recent "
                "measurement, or the configured fallback."
            ),
        }
        if model is None:
            if self.sample_count < MIN_SAMPLES:
                result["equation"] = (
                    (
                        f"Nog {MIN_SAMPLES} voorbeelden nodig "
                        f"({self.sample_count}/{MIN_SAMPLES})"
                        if is_dutch
                        else f"Need {MIN_SAMPLES} samples ({self.sample_count}/{MIN_SAMPLES})"
                    )
                )
            else:
                result["status"] = "fit_unavailable"
                result["equation"] = (
                    "Model niet beschikbaar; terugvalschatting actief"
                    if is_dutch
                    else "Model fit unavailable; using fallback estimator"
                )
            return result

        coefficients = model["coefficients"]
        correction = model["residual_correction"]
        terms = [f"{coefficients[0]:.3f}"]
        terms.append(f"{coefficients[1]:.3f} × ΔT")
        if use_weather:
            terms.append(
                f"{coefficients[2]:.3f} × ΔT × max(0, 18 − T_out)/10"
            )
        if correction > 0:
            terms.append(f"{correction:.3f}")
        training_gaps = [float(sample["gap_c"]) for sample in model["training"]]
        training_durations = [float(sample["minutes"]) for sample in model["training"]]
        outdoor_samples = [
            float(sample["outdoor_c"])
            for sample in self.samples
            if sample["outdoor_c"] is not None
        ]
        result.update(
            {
                "equation": "y = max(0, " + " + ".join(terms) + ")",
                "equation_explanation": (
                    (
                        f"y is de voorspelde opwarmtijd in minuten. Begin met "
                        f"{coefficients[0]:.1f} minuten en tel {coefficients[1]:.1f} "
                        "minuten op voor elke °C tussen doel- en kamertemperatuur. "
                    )
                    if is_dutch
                    else (
                        f"y is the predicted warm-up time in minutes. Start with "
                        f"{coefficients[0]:.1f} minutes and add {coefficients[1]:.1f} "
                        "minutes for each °C between target and room temperature. "
                    )
                )
                + (
                    (
                        f"Tel de koude-term op: {coefficients[2]:.1f} × ΔT × "
                        "max(0, 18 − T_out)/10. "
                    )
                    if is_dutch and use_weather
                    else (
                        f"Add the cold-weather term: {coefficients[2]:.1f} × ΔT × "
                        "max(0, 18 − T_out)/10. "
                    )
                    if use_weather
                    else ""
                )
                + (
                    (
                        f"Tel {correction:.1f} minuten op voor de typische "
                        "onderschatting van het model. "
                    )
                    if is_dutch and correction > 0
                    else (
                        f"Add {correction:.1f} minutes for the model's typical "
                        "underestimate. "
                    )
                    if correction > 0
                    else ""
                )
                + (
                    "Negatieve uitkomsten worden 0. De maximale opwarmtijd begrenst "
                    "alleen hoe vroeg een schema start."
                    if is_dutch
                    else "Negative results become 0. The maximum preheat setting only "
                    "limits how early a schedule starts."
                ),
                "intercept_minutes": coefficients[0],
                "gap_coefficient_minutes_per_c": coefficients[1],
                "weather_interaction_coefficient": coefficients[2] if use_weather else None,
                "positive_residual_correction_minutes": correction,
                "training_sample_count": len(model["training"]),
                "training_gap_range_c": [min(training_gaps), max(training_gaps)],
                "training_duration_range_minutes": [
                    min(training_durations), max(training_durations)
                ],
                "weather_sample_count": len(outdoor_samples),
                "outdoor_temperature_range_c": (
                    [min(outdoor_samples), max(outdoor_samples)]
                    if outdoor_samples
                    else None
                ),
                "training_mae_minutes": model["mae"],
                "training_rmse_minutes": model["rmse"],
                "fit_scope": "in_sample",
                "fit_scope_explanation": (
                    "De MAE en RMSE zijn berekend op dezelfde voorbeelden waarmee "
                    "het model is getraind; dit is geen onafhankelijke nauwkeurigheidstest."
                    if is_dutch
                    else "MAE and RMSE are measured on the same examples used to fit "
                    "the model; they are not an independent accuracy test."
                ),
                "intercept_explanation": (
                    f"Beginwaarde: {coefficients[0]:.1f} minuten, vóór de temperatuurkloof wordt toegepast."
                    if is_dutch
                    else f"Starting value: {coefficients[0]:.1f} minutes before applying the temperature gap."
                ),
                "gap_coefficient_explanation": (
                    f"Elke 1 °C grotere kloof telt {coefficients[1]:.1f} minuten op."
                    if is_dutch
                    else f"Each additional 1 °C of gap adds {coefficients[1]:.1f} minutes."
                ),
                "residual_correction_explanation": (
                    f"Er wordt {correction:.1f} minuut toegevoegd om de typische onderschatting van het model te corrigeren."
                    if is_dutch
                    else f"Adds {correction:.1f} minutes to correct the model's typical underestimation."
                ),
                "weather_interaction_explanation": (
                    (
                        f"Bij buitentemperaturen onder 18 °C voegt de koude-term "
                        f"{coefficients[2]:.1f} minuten toe per 1 °C kloof en per "
                        "10 °C dat het buiten kouder is dan 18 °C."
                    )
                    if is_dutch and use_weather
                    else (
                        f"Below 18 °C outdoors, the cold-weather term adds "
                        f"{coefficients[2]:.1f} minutes per 1 °C gap and per "
                        "10 °C that it is colder than 18 °C."
                    )
                    if use_weather
                    else None
                ),
                "clamp_explanation": (
                    "Negatieve uitkomsten worden 0. De maximale opwarmtijd begrenst alleen hoe vroeg een schema start."
                    if is_dutch
                    else "Negative results become 0. The maximum preheat setting only limits how early a schedule starts."
                ),
                "maximum_preheat_applies_to": "scheduled_start_only",
            }
        )
        return result

    def _fit_model(self, use_weather: bool) -> dict[str, Any] | None:
        """Fit the same monotonic model used by predictions."""
        valid = [sample for sample in self.samples if sample["gap_c"] is not None]
        if len(valid) < MIN_SAMPLES:
            return None
        weather_samples = [sample for sample in valid if sample["outdoor_c"] is not None]
        if use_weather and not self._supports_weather_model():
            return None
        training = weather_samples if use_weather else valid
        if len(training) < MIN_SAMPLES:
            return None

        if use_weather:
            rows = [
                [
                    1.0,
                    float(sample["gap_c"]),
                    self._weather_load(float(sample["gap_c"]), float(sample["outdoor_c"])),
                ]
                for sample in training
            ]
        else:
            rows = [[1.0, float(sample["gap_c"])] for sample in training]
        coefficients = _ridge_fit(
            rows, [float(sample["minutes"]) for sample in training]
        )
        if coefficients is None:
            return None
        # More temperature gap or colder weather must never lower the lead time.
        for index in range(1, len(coefficients)):
            coefficients[index] = max(0.0, coefficients[index])

        residuals = [
            float(sample["minutes"])
            - sum(coefficient * feature for coefficient, feature in zip(coefficients, row))
            for sample, row in zip(training, rows)
        ]
        correction = max(0.0, median(residuals))
        errors = [
            max(
                0.0,
                sum(coefficient * feature for coefficient, feature in zip(coefficients, row))
                + correction,
            )
            - float(sample["minutes"])
            for sample, row in zip(training, rows)
        ]
        mae = sum(abs(error) for error in errors) / len(errors)
        rmse = (sum(error * error for error in errors) / len(errors)) ** 0.5
        return {
            "training": training,
            "coefficients": coefficients,
            "residual_correction": correction,
            "mae": mae,
            "rmse": rmse,
        }

    def has_weather_model(self, outdoor_c: float | None) -> bool:
        """Whether the available training set supports an outdoor-temperature fit."""
        return outdoor_c is not None and self._supports_weather_model()

    def _supports_weather_model(self) -> bool:
        """Whether enough outdoor samples span the range needed for weather fitting."""
        samples = [sample for sample in self.samples if sample["outdoor_c"] is not None]
        return (
            len(samples) >= MIN_SAMPLES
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
