"""Small dependency-free linear model for room warm-up durations."""

from __future__ import annotations

from statistics import median
from math import isfinite
from typing import Any

MIN_SAMPLES = 8
MAX_SAMPLES = 200


class WarmupRegression:
    """Fit minutes-to-target from indoor temperature gap and outdoor temperature.

    With outdoor observations, the model uses an intercept, indoor-to-target gap,
    and a weather interaction (gap multiplied by coldness). Without enough
    weather variation it falls back to a two-feature indoor-only fit.
    """

    def __init__(self, samples: list[dict[str, Any]] | None = None, fallback: float = 12.0, rates: list[dict] | None = None) -> None:
        self.samples: list[dict[str, Any]] = []
        self.fallback = fallback
        self.rates = rates or []
        self._validated = None
        self._start_temperature_fit = None
        for sample in samples or []:
            try:
                gap = float(sample["gap_c"])
                minutes = float(sample["minutes"])
                outdoor = sample.get("outdoor_c")
                if 0.3 <= gap <= 20 and 1 <= minutes <= 360:
                    self._append(gap, None if outdoor is None else float(outdoor), minutes)
                    self.samples[-1].update(
                        {key: sample[key] for key in ("started_at", "ended_at", "source", "start_temperature_c") if key in sample}
                    )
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
        self._validated = None
        self._start_temperature_fit = None
        self.samples.append({
            "gap_c": gap_c, "outdoor_c": outdoor_c if outdoor_c is not None and -60 <= outdoor_c <= 65 else None,
            "minutes": minutes,
        })
        self.samples = self.samples[-MAX_SAMPLES:]

    def predict(
        self, gap_c: float, outdoor_c: float | None, max_minutes: int | None = None
    ) -> float | None:
        """Predict the uncapped non-negative warm-up duration, if trained."""
        use_weather = self.has_weather_model(outdoor_c)
        model = self._fit_model(use_weather)
        if model is None:
            return None
        lower, upper = model["gap_range"]
        if not lower <= gap_c <= upper:
            if use_weather:
                return self.predict(gap_c, None, max_minutes)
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

    def start_temperature_prediction(self, gap, temperature):
        """Use the richer fit only after validation on later, whole days."""
        if self._start_temperature_fit is None:
            self._start_temperature_fit = self._validate_start_temperature() or False
        model = self._start_temperature_fit
        if not model or not all(low <= value <= high for value, (low, high) in zip(
            (gap, temperature), model["ranges"],
        )):
            return None
        return _start_temperature_estimate(model["coefficients"], gap, temperature)

    @property
    def start_temperature_diagnostics(self):
        return self._start_temperature_fit or {}

    def _validate_start_temperature(self):
        rows = [
            row for row in self.samples
            if isinstance(row.get("ended_at"), str)
            and isinstance(row.get("start_temperature_c"), (float, int))
            and -10 <= row["start_temperature_c"] <= 50
        ]
        dates = sorted({row["ended_at"][:10] for row in rows})
        if len(dates) < 4:
            return None
        cutoff = dates[-2]
        training = [row for row in rows if row["ended_at"][:10] < cutoff]
        testing = [row for row in rows if row["ended_at"][:10] >= cutoff]
        if len(training) < 8 or len(testing) < 4:
            return None
        ranges = _start_temperature_ranges(training)
        if ranges[1][1] - ranges[1][0] < 1:
            return None
        fitted = _robust_start_temperature_fit(training)
        baseline = WarmupRegression(
            training, self.fallback,
            [rate for rate in self.rates if rate["ended_at"][:10] < cutoff],
        )
        if fitted is None:
            return None
        errors, reference, late, reference_late = [], [], [], []
        for row in testing:
            gap, start, actual = row["gap_c"], row["start_temperature_c"], row["minutes"]
            known_rates = [rate["rate_c_per_minute"] for rate in baseline.rates]
            simple = baseline.predict(gap, row["outdoor_c"])
            if simple is None:
                simple = gap / median(known_rates) if len(known_rates) >= 3 else gap * self.fallback
            prediction = simple
            if all(low <= value <= high for value, (low, high) in zip((gap, start), ranges)):
                prediction = _start_temperature_estimate(fitted, gap, start)
            errors.append(abs(actual - prediction))
            reference.append(abs(actual - simple))
            late.append(max(0, actual - prediction))
            reference_late.append(max(0, actual - simple))
        if not sum(reference) or sum(errors) > 0.9 * sum(reference) or sum(late) > sum(reference_late):
            return None
        final = _robust_start_temperature_fit(rows)
        if final is None:
            return None
        return {
            "coefficients": final, "ranges": _start_temperature_ranges(rows),
            "holdout_mae_minutes": sum(errors) / len(errors),
            "holdout_count": len(errors),
        }

    def describe_model(
        self, outdoor_c: float | None, max_minutes: int, language: str = "en"
    ) -> dict[str, Any]:
        """Describe the currently applicable equation and its in-sample fit."""
        is_dutch = language.lower().startswith("nl")
        use_weather = self.has_weather_model(outdoor_c)
        model = self._fit_model(use_weather)
        result: dict[str, Any] = {
            "holdout_mae": model.get("holdout_mae") if model else None,
            "holdout_count": model.get("holdout_count", 0) if model else 0,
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
        if self._validated is None:
            self._validated = self._validate_models()
        return self._validated.get(use_weather)

    def _evaluate_fit(self, model, gap, outdoor):
        features = [1.0, gap]
        if len(model["coefficients"]) == 3:
            features.append(self._weather_load(gap, outdoor))
        return sum(coefficient * feature for coefficient, feature in zip(model["coefficients"], features)) + model["residual_correction"]

    def _validate_models(self):
        groups = {}
        for sample in self.samples:
            if isinstance(sample.get("ended_at"), str):
                groups.setdefault(sample["ended_at"][:10], []).append(sample)
        dates = sorted(groups)
        if len(dates) < 4:
            return {}
        cut = len(dates) - 2
        while cut > 0 and sum(len(groups[day]) for day in dates[cut:]) < 4:
            cut -= 1
        train = [sample for day in dates[:cut] for sample in groups[day]]
        test = [sample for day in dates[cut:] for sample in groups[day]]
        if len(train) < 8 or len(test) < 4:
            return {}
        cutoff = max(row["ended_at"] for row in train)
        known_rates = [row for row in self.rates if row["ended_at"] <= cutoff]
        training_rates = []
        for source in ("live", "recorder"):
            subset = [row for row in known_rates if row["source"] == source]
            if len(subset) >= 3 and len({row["ended_at"][:10] for row in subset}) >= 2:
                training_rates = [row["rate_c_per_minute"] for row in subset]
                break
        baseline_factor = 1 / median(training_rates) if training_rates else self.fallback
        selected = {}
        simpler = None
        for weather in (False, True):
            training = [row for row in train if not weather or row["outdoor_c"] is not None]
            testing = [row for row in test if not weather or row["outdoor_c"] is not None]
            if len(training) < 8 or len(testing) < 4 or len({row["ended_at"][:10] for row in testing}) < 2:
                continue
            fitted = self._fit(training, weather)
            if fitted is None:
                continue
            errors, baseline_errors = [], []
            for row in testing:
                gap, outdoor, minutes = row["gap_c"], row["outdoor_c"], row["minutes"]
                baseline = gap * baseline_factor
                if simpler and simpler["gap_range"][0] <= gap <= simpler["gap_range"][1]:
                    baseline = self._evaluate_fit(simpler, gap, outdoor)
                lower, upper = fitted["gap_range"]
                in_range = lower <= gap <= upper
                if weather:
                    cold, warm = fitted["outdoor_range"]
                    in_range = in_range and cold <= outdoor <= warm
                predicted = self._evaluate_fit(fitted, gap, outdoor) if in_range else baseline
                if not isfinite(predicted) or predicted <= 0:
                    break
                errors.append(abs(minutes - predicted))
                baseline_errors.append(abs(minutes - baseline))
            if len(errors) != len(testing):
                continue
            mae = sum(errors) / len(errors)
            baseline_mae = sum(baseline_errors) / len(baseline_errors)
            if baseline_mae <= 0 or mae > 20 or mae > 0.9 * baseline_mae:
                continue
            qualified = [row for row in self.samples if not weather or row["outdoor_c"] is not None]
            final = self._fit(qualified, weather)
            if final is None:
                continue
            final["holdout_mae"] = mae
            final["holdout_count"] = len(testing)
            selected[weather] = final
            if not weather:
                simpler = fitted
        return selected

    def _fit(self, valid, use_weather):
        """Fit a monotonic model on caller-provided observations."""
        if len(valid) < MIN_SAMPLES:
            return None
        weather_samples = [sample for sample in valid if sample["outdoor_c"] is not None]
        outdoors = [row["outdoor_c"] for row in weather_samples]
        if use_weather and (len(outdoors) < MIN_SAMPLES or max(outdoors) - min(outdoors) < 3):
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
        gap_range = min(row["gap_c"] for row in training), max(row["gap_c"] for row in training)
        outdoor_range = (min(outdoors), max(outdoors)) if use_weather else None
        min_features = [1, gap_range[0]]
        if use_weather:
            min_features.append(self._weather_load(gap_range[0], outdoor_range[1]))
        if sum(coefficient * feature for coefficient, feature in zip(coefficients, min_features)) + correction <= 0:
            return None
        return {
            "gap_range": gap_range, "outdoor_range": outdoor_range,
            "training": training,
            "coefficients": coefficients,
            "residual_correction": correction,
            "mae": mae,
            "rmse": rmse,
        }

    def has_weather_model(self, outdoor_c: float | None) -> bool:
        """Whether the available training set supports an outdoor-temperature fit."""
        model = self._fit_model(True)
        return bool(model and outdoor_c is not None and model["outdoor_range"][0] <= outdoor_c <= model["outdoor_range"][1])

    def _supports_weather_model(self) -> bool:
        """Whether enough outdoor samples span the range needed for weather fitting."""
        return self._fit_model(True) is not None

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


def _start_temperature_ranges(rows):
    return [(min(row[key] for row in rows), max(row[key] for row in rows))
            for key in ("gap_c", "start_temperature_c")]


def _start_temperature_estimate(coefficients, gap, temperature):
    return max(1.0, sum(coefficient * feature for coefficient, feature in zip(
        coefficients, (1.0, gap, temperature - 18.0),
    )))


def _robust_start_temperature_fit(samples):
    features = [[1.0, row["gap_c"], row["start_temperature_c"] - 18.0] for row in samples]
    targets = [row["minutes"] for row in samples]
    coefficients = _ridge_fit(features, targets)
    if coefficients is None:
        return None
    for _ in range(3):
        errors = [target - _start_temperature_estimate(coefficients, row[1], row[2] + 18.0)
                  for row, target in zip(features, targets)]
        center = median(errors)
        scale = max(2.0, 1.4826 * median(abs(error - center) for error in errors))
        weights = [min(1.0, 1.5 * scale / max(0.001, abs(error - center))) ** 0.5
                   for error in errors]
        coefficients = _ridge_fit(
            [[weight * value for value in row] for row, weight in zip(features, weights)],
            [weight * target for weight, target in zip(weights, targets)],
        )
        if coefficients is None:
            return None
    return coefficients if coefficients[1] >= 0 else None
