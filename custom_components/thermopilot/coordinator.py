from __future__ import annotations

from datetime import timedelta
import logging
import math

from homeassistant.config_entries import ConfigEntry
from homeassistant.components.recorder import history as recorder_history
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import DOMAIN, STORAGE_KEY, STORAGE_VERSION, UPDATE_INTERVAL_SECONDS

_LOGGER = logging.getLogger(__name__)


def _float_state(hass, entity_id):
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        value = float(state.state)
        if not math.isfinite(value):
            return None
        return value
    except (ValueError, TypeError):
        return None


def _energy_kwh(hass, entity_id):
    """Read a cumulative energy entity and normalize Wh/kWh/MWh to kWh."""
    value = _float_state(hass, entity_id)
    if value is None:
        return None
    state = hass.states.get(entity_id)
    unit = (state.attributes.get("unit_of_measurement") or "").lower()
    if unit == "wh":
        return value / 1000
    if unit == "kwh":
        return value
    if unit == "mwh":
        return value * 1000
    # Reject instantaneous power (W/kW) and unknown units.
    return None


class ThermoPilotCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )
        self.hass = hass
        self.entry = entry
        self.config = {**entry.data, **entry.options}
        self.config.pop("hp_heater_status_entity", None)
        # Room temperatures now come from the selected climate entities.
        self.config.pop("room_entities", None)
        self.store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}_{entry.entry_id}")
        self.history = {
            "days": [],
            "day_start_energy_kwh": None,
            "day_start_date": None,
            "today_outdoor_mean": None,
            "today_indoor_mean": None,
            "room_thermal": {},
        }

    async def async_setup(self):
        saved = await self.store.async_load()
        if isinstance(saved, dict):
            self.history.update(saved)
        # Remove obsolete incremental-counter fields from versions <= 0.1.x.
        for legacy_key in (
            "last_energy_kwh", "last_date", "day_energy_kwh",
            "outdoor_sum", "outdoor_count", "indoor_sum", "indoor_count",
        ):
            self.history.pop(legacy_key, None)
        # Rebuild recent daily records from Recorder, replacing old bad totals.
        await self._async_import_history(dt_util.now())

    async def async_shutdown(self):
        await self.store.async_save(self.history)

    async def _async_update_data(self):
        now = dt_util.now()
        energy = _energy_kwh(self.hass, self.config.get("energy_entity"))
        outdoor = _float_state(self.hass, self.config.get("outdoor_entity"))
        room_values = []
        for entity_id in self.config.get("climate_entities", []):
            climate_state = self.hass.states.get(entity_id)
            if climate_state is None:
                continue
            try:
                room_temp = float(climate_state.attributes.get("current_temperature"))
                if math.isfinite(room_temp):
                    room_values.append(room_temp)
            except (TypeError, ValueError):
                continue
        indoor_avg = sum(room_values) / len(room_values) if room_values else None

        supply = _float_state(self.hass, self.config.get("supply_entity"))
        return_temp = _float_state(self.hass, self.config.get("return_entity"))

        local_date = now.date().isoformat()
        if self.history.get("day_start_date") != local_date:
            await self._async_import_history(now)
        self._update_today_outdoor_average(now, outdoor)

        day_start_energy = self.history.get("day_start_energy_kwh")
        energy_today = (
            round(energy - float(day_start_energy), 3)
            if energy is not None and day_start_energy is not None
            and energy >= float(day_start_energy)
            else None
        )
        room_thermal = self._update_room_thermal(now)

        days = self.history.get("days", [])
        model = self._fit_model(days, now.date())
        base = float(self.config.get("degree_base", 17.0))
        outdoor_today = self.history.get("today_outdoor_mean")
        if outdoor_today is None:
            outdoor_today = outdoor
        indoor_today = self.history.get("today_indoor_mean")
        if indoor_today is None:
            indoor_today = indoor_avg
        weather_dependent_kwh = None
        estimated_total_kwh = None
        if model and outdoor_today is not None:
            degree_days = max(0.0, base - outdoor_today)
            weather_dependent_kwh = max(0.0, model["slope"] * degree_days)
            estimated_total_kwh = max(
                0.0, model["slope"] * degree_days + model["intercept"]
            )

        # Fetch hourly forecasts once per update; derive calendar-day estimates.
        hourly = await self._async_hourly_forecasts(now)
        today_forecast_mean = self._forecast_day_mean(hourly, now.date(), now)
        from datetime import timedelta as _timedelta
        tomorrow_forecast_mean = self._forecast_day_mean(hourly, now.date() + _timedelta(days=1), now)
        forecast_source = (
            "Vejrudsigt" if today_forecast_mean is not None
            else "Aktuel udetemperatur (fallback)"
        )
        tomorrow_forecast_source = (
            "Vejrudsigt" if tomorrow_forecast_mean is not None
            else "Ingen brugbar vejrudsigt"
        )

        # Learn systematic forecast/consumption bias from completed day-ahead predictions.
        self._evaluate_saved_forecasts(days)
        correction = self._learn_forecast_correction()
        predicted_today = None
        predicted_tomorrow = None
        if model:
            observed_today = outdoor_today if outdoor_today is not None else outdoor
            if observed_today is not None and today_forecast_mean is not None:
                # Blend observed temperature so far with forecast for remaining hours.
                local_now = dt_util.as_local(now)
                elapsed = max(0.0, min(24.0, local_now.hour + local_now.minute / 60.0))
                day_mean = (
                    observed_today * elapsed + (today_forecast_mean * (24.0 - elapsed))
                ) / 24.0 if elapsed < 24 else observed_today
                adjusted_mean = day_mean + correction["temperature_bias_c"]
                dd = max(0.0, base - adjusted_mean)
                predicted_today = max(0.0, model["slope"] * dd + model["intercept"])
            elif observed_today is not None:
                dd = max(0.0, base - observed_today)
                predicted_today = max(0.0, model["slope"] * dd + model["intercept"])
            if tomorrow_forecast_mean is not None:
                dd = max(0.0, base - (tomorrow_forecast_mean + correction["temperature_bias_c"]))
                predicted_tomorrow = max(0.0, model["slope"] * dd + model["intercept"])

        if predicted_tomorrow is not None:
            predicted_tomorrow *= correction["consumption_factor"]
            forecast_date = (now.date() + _timedelta(days=1)).isoformat()
            self.history.setdefault("forecast_predictions", {})[forecast_date] = {
                "predicted_kwh": round(predicted_tomorrow, 3),
                "forecast_temperature": round(tomorrow_forecast_mean, 2),
                "created_at": now.isoformat(),
            }
        if predicted_today is not None:
            predicted_today *= correction["consumption_factor"]
        # Never show a forecast below energy already consumed today.
        expected_today = max(energy_today or 0.0, predicted_today) if predicted_today is not None else None
        accuracy = self._forecast_accuracy()
        data = {
            "energy_total_kwh": energy,
            "energy_today_kwh": energy_today,
            "forecast_electricity_next_24h_kwh": round(predicted_tomorrow, 2) if predicted_tomorrow is not None else None,
            "forecast_temperature_mean_24h": round(tomorrow_forecast_mean, 2) if tomorrow_forecast_mean is not None else None,
            "expected_electricity_today_kwh": round(expected_today, 2) if expected_today is not None else None,
            "expected_electricity_tomorrow_kwh": round(predicted_tomorrow, 2) if predicted_tomorrow is not None else None,
            "forecast_accuracy_30d": accuracy["accuracy_percent"],
            "forecast_accuracy_samples_30d": accuracy["samples"],
            "forecast_accuracy_mean_error_percent_30d": accuracy["mean_error_percent"],
            "forecast_temperature_bias_c": correction["temperature_bias_c"],
            "forecast_consumption_factor": correction["consumption_factor"],
            "forecast_source": forecast_source,
            "forecast_source_status": forecast_source,
            "tomorrow_forecast_source": tomorrow_forecast_source,
            "today_forecast_hours": sum(
                1 for timestamp, _ in hourly
                if timestamp.date() == dt_util.as_local(now).date()
                and timestamp >= dt_util.as_local(now)
            ),
            "tomorrow_forecast_hours": sum(
                1 for timestamp, _ in hourly
                if timestamp.date() == (dt_util.as_local(now).date() + _timedelta(days=1))
            ),
            "outdoor_temperature": outdoor,
            "outdoor_average_today": outdoor_today,
            "indoor_average": indoor_avg,
            "indoor_average_today": indoor_today,
            "room_sensor_count": len(room_values),
            "supply_temperature": supply,
            "return_temperature": return_temp,
            "temperature_difference": (
                supply - return_temp
                if supply is not None and return_temp is not None
                else None
            ),
            "thermostat_active_count": self._climate_heat_call_count(),
            "room_heat_demand_c": round(sum(r["deficit_c"] for r in room_thermal), 2) if room_thermal else None,
            "estimated_room_warmup_minutes": max((r["estimated_minutes"] for r in room_thermal if r["estimated_minutes"] is not None), default=None),
            "room_thermal_details": room_thermal,
            "weather_dependent_electricity_today": weather_dependent_kwh,
            "estimated_total_electricity_today": estimated_total_kwh,
            "model_slope": model["slope"] if model else None,
            "model_intercept": model["intercept"] if model else None,
            "model_days": len(days),
            "model_status": "Klar" if model else f"Indsamler data ({len(days)}/5 dage)",
            "last_updated": now.isoformat(),
        }

        await self.store.async_save(self.history)
        return data



    async def _async_import_history(self, now):
        """Rebuild recent daily learning data from Home Assistant Recorder."""
        energy_entity = self.config.get("energy_entity")
        entity_ids = [
            entity_id for entity_id in [
                energy_entity,
                self.config.get("outdoor_entity"),
                self.config.get("supply_entity"),
                self.config.get("return_entity"),
                *(self.config.get("climate_entities") or []),
            ] if entity_id
        ]
        if not energy_entity or not entity_ids:
            return

        # Home Assistant keeps detailed Recorder history for 10 days by default.
        # The synchronous Recorder query is executed outside the event loop.
        local_now = dt_util.as_local(now)
        today_start_dt = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        first_start_dt = today_start_dt - timedelta(days=10)
        first_date = first_start_dt.date()
        start = first_start_dt
        try:
            states_by_entity = await self.hass.async_add_executor_job(
                recorder_history.get_significant_states,
                self.hass, start, now, entity_ids, None, True, False, False, False,
            )
        except Exception:
            _LOGGER.exception("Unable to import ThermoPilot history from Recorder")
            return

        energy_samples = self._history_samples(
            states_by_entity.get(energy_entity, []), energy=True
        )
        if not energy_samples:
            _LOGGER.warning("No usable energy history found for %s", energy_entity)
            return

        existing_days = [
            day for day in self.history.get("days", [])
            if day.get("date", "") < first_date.isoformat()
        ]
        imported_days = []
        current_date = first_date
        while current_date < now.date():
            day_start = first_start_dt + timedelta(days=(current_date - first_date).days)
            day_end = day_start + timedelta(days=1)
            start_value = self._history_value_at(energy_samples, day_start.timestamp())
            end_value = self._history_value_at(energy_samples, day_end.timestamp())
            outdoor_mean = self._history_time_mean(
                states_by_entity.get(self.config.get("outdoor_entity"), []),
                day_start.timestamp(), day_end.timestamp(),
                lambda state: self._state_float(state),
            )
            if (
                start_value is not None and end_value is not None
                and end_value >= start_value and outdoor_mean is not None
            ):
                row = {
                    "date": current_date.isoformat(),
                    "energy_kwh": round(end_value - start_value, 3),
                    "outdoor_mean": round(outdoor_mean, 2),
                    "data_source": "home_assistant_recorder",
                }
                for key, config_key in (
                    ("supply_mean", "supply_entity"),
                    ("return_mean", "return_entity"),
                ):
                    entity_id = self.config.get(config_key)
                    if entity_id:
                        mean = self._history_time_mean(
                            states_by_entity.get(entity_id, []),
                            day_start.timestamp(), day_end.timestamp(),
                            lambda state: self._state_float(state),
                        )
                        if mean is not None:
                            row[key] = round(mean, 2)

                room_means = []
                heating_hours = 0.0
                for climate_id in self.config.get("climate_entities", []):
                    climate_states = states_by_entity.get(climate_id, [])
                    room_mean = self._history_time_mean(
                        climate_states, day_start.timestamp(), day_end.timestamp(),
                        lambda state: self._attribute_float(state, "current_temperature"),
                    )
                    if room_mean is not None:
                        room_means.append(room_mean)
                    heating_hours += self._history_time_mean(
                        climate_states, day_start.timestamp(), day_end.timestamp(),
                        self._climate_heating_value,
                    ) or 0.0
                if room_means:
                    row["indoor_mean"] = round(sum(room_means) / len(room_means), 2)
                if self.config.get("climate_entities"):
                    row["thermostat_heating_hours"] = round(heating_hours, 2)
                    row["room_count"] = len(room_means)
                imported_days.append(row)
            current_date += timedelta(days=1)

        self.history["days"] = (existing_days + imported_days)[-730:]
        today_start = today_start_dt.timestamp()
        self.history["day_start_date"] = now.date().isoformat()
        self.history["day_start_energy_kwh"] = self._history_value_at(
            energy_samples, today_start
        )
        self.history["today_outdoor_mean"] = self._history_time_mean(
            states_by_entity.get(self.config.get("outdoor_entity"), []),
            today_start, now.timestamp(),
            lambda state: self._state_float(state),
        )
        today_seconds = max(0.0, now.timestamp() - today_start)
        today_mean = self.history["today_outdoor_mean"]
        self.history["today_outdoor_weighted_sum"] = (
            today_mean * today_seconds if today_mean is not None else 0.0
        )
        self.history["today_outdoor_weighted_seconds"] = (
            today_seconds if today_mean is not None else 0.0
        )
        self.history["today_outdoor_last_value"] = _float_state(
            self.hass, self.config.get("outdoor_entity")
        )
        self.history["today_outdoor_last_ts"] = now.timestamp()
        room_means_today = []
        for climate_id in self.config.get("climate_entities", []):
            value = self._history_time_mean(
                states_by_entity.get(climate_id, []),
                today_start, now.timestamp(),
                lambda state: self._attribute_float(state, "current_temperature"),
            )
            if value is not None:
                room_means_today.append(value)
        self.history["today_indoor_mean"] = (
            sum(room_means_today) / len(room_means_today)
            if room_means_today else None
        )
        self.history["history_imported_at"] = now.isoformat()
        self.history["history_import_days"] = len(imported_days)
        self.history["history_import_start"] = first_date.isoformat()
        _LOGGER.info("ThermoPilot imported %s daily records from Recorder", len(imported_days))

    def _update_today_outdoor_average(self, now, outdoor):
        """Maintain a time-weighted outdoor mean using the latest sample."""
        previous_ts = self.history.get("today_outdoor_last_ts")
        previous_value = self.history.get("today_outdoor_last_value")
        now_ts = now.timestamp()
        if previous_ts is not None and previous_value is not None:
            elapsed = now_ts - float(previous_ts)
            if 0 < elapsed <= 1800:
                self.history["today_outdoor_weighted_sum"] = (
                    float(self.history.get("today_outdoor_weighted_sum", 0.0))
                    + float(previous_value) * elapsed
                )
                self.history["today_outdoor_weighted_seconds"] = (
                    float(self.history.get("today_outdoor_weighted_seconds", 0.0))
                    + elapsed
                )
        if outdoor is not None:
            self.history["today_outdoor_last_value"] = outdoor
        self.history["today_outdoor_last_ts"] = now_ts
        seconds = float(self.history.get("today_outdoor_weighted_seconds", 0.0))
        if seconds > 0:
            self.history["today_outdoor_mean"] = (
                float(self.history.get("today_outdoor_weighted_sum", 0.0)) / seconds
            )

    @staticmethod
    def _history_samples(states, energy=False):
        samples = []
        for state in states:
            timestamp = state.last_updated or state.last_changed
            if timestamp is None:
                continue
            try:
                value = (
                    ThermoPilotCoordinator._energy_state_kwh(state)
                    if energy else float(state.state)
                )
                if value is None or not math.isfinite(value):
                    continue
                samples.append((timestamp.timestamp(), value, state))
            except (TypeError, ValueError):
                continue
        return sorted(samples, key=lambda item: item[0])

    @staticmethod
    def _energy_state_kwh(state):
        unit = str(state.attributes.get("unit_of_measurement", "")).lower()
        if unit == "wh":
            return float(state.state) / 1000.0
        if unit == "kwh":
            return float(state.state)
        if unit == "mwh":
            return float(state.state) * 1000.0
        return None

    @staticmethod
    def _history_value_at(samples, timestamp):
        previous = None
        for sample in samples:
            if sample[0] > timestamp:
                break
            previous = sample
        if previous is None or timestamp - previous[0] > 6 * 3600:
            return None
        return previous[1]

    @staticmethod
    def _state_float(state):
        try:
            value = float(state.state)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _attribute_float(state, attribute):
        try:
            value = float(state.attributes.get(attribute))
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _climate_heating_value(state):
        action = str(state.attributes.get("hvac_action", "")).lower()
        if action:
            return 1.0 if action == "heating" else 0.0
        current = ThermoPilotCoordinator._attribute_float(state, "current_temperature")
        target = ThermoPilotCoordinator._attribute_float(state, "temperature")
        return 1.0 if (
            current is not None and target is not None
            and state.state.lower() != "off" and target > current + 0.2
        ) else 0.0

    @staticmethod
    def _history_time_mean(states, start_ts, end_ts, value_getter):
        """Calculate a time-weighted mean from recorded state changes."""
        samples = []
        for state in states:
            timestamp = state.last_updated or state.last_changed
            if timestamp is None:
                continue
            value = value_getter(state)
            if value is not None and math.isfinite(value):
                samples.append((timestamp.timestamp(), value))
        samples.sort(key=lambda item: item[0])
        previous = None
        for sample in samples:
            if sample[0] <= start_ts:
                previous = sample
            else:
                break
        if previous is None or start_ts - previous[0] > 6 * 3600:
            return None
        cursor = start_ts
        weighted_total = 0.0
        covered_seconds = 0.0
        current_value = previous[1]
        for timestamp, value in samples:
            if timestamp <= start_ts:
                continue
            if timestamp >= end_ts:
                break
            duration = timestamp - cursor
            if duration > 0:
                if duration > 6 * 3600:
                    return None
                weighted_total += current_value * duration
                covered_seconds += duration
            cursor = timestamp
            current_value = value
        final_duration = end_ts - cursor
        if final_duration > 0:
            if final_duration > 6 * 3600:
                return None
            weighted_total += current_value * final_duration
            covered_seconds += final_duration
        if covered_seconds < (end_ts - start_ts) * 0.75:
            return None
        return weighted_total / covered_seconds

    async def _async_hourly_forecasts(self, now):
        """Fetch hourly weather forecasts from the configured weather entity."""
        entity_id = self.config.get("weather_entity")
        if not entity_id:
            return []
        try:
            response = await self.hass.services.async_call(
                "weather", "get_forecasts",
                {"entity_id": entity_id, "type": "hourly"},
                blocking=True, return_response=True,
            )
        except Exception as err:
            _LOGGER.debug("Unable to fetch hourly weather forecast: %s", err)
            return []
        result = (response or {}).get(entity_id, {})
        forecasts = []
        for item in result.get("forecast", []):
            forecast_time = dt_util.parse_datetime(item.get("datetime"))
            try:
                temperature = float(item.get("temperature"))
            except (TypeError, ValueError):
                continue
            if forecast_time is None or not math.isfinite(temperature):
                continue
            if forecast_time.tzinfo is None:
                forecast_time = forecast_time.replace(tzinfo=now.tzinfo)
            forecasts.append((dt_util.as_local(forecast_time), temperature))
        return sorted(forecasts, key=lambda item: item[0])

    @staticmethod
    def _forecast_day_mean(hourly, target_date, now):
        """Mean forecast temperature for a local calendar day."""
        values = [
            temp for timestamp, temp in hourly
            if timestamp.date() == target_date
            and (target_date != dt_util.as_local(now).date() or timestamp >= dt_util.as_local(now))
        ]
        # For today the mean is only for remaining hours; callers blend it with
        # the observed mean so far. Require at least 3 hourly points.
        if len(values) < 3:
            return None
        return sum(values) / len(values)

    def _evaluate_saved_forecasts(self, days):
        predictions = self.history.setdefault("forecast_predictions", {})
        actual_by_date = {row.get("date"): row for row in days}
        for forecast_date, prediction in list(predictions.items()):
            if prediction.get("evaluated") or forecast_date not in actual_by_date:
                continue
            row = actual_by_date[forecast_date]
            try:
                actual = float(row["energy_kwh"])
                predicted = float(prediction["predicted_kwh"])
                actual_temp = float(row["outdoor_mean"])
                forecast_temp = float(prediction["forecast_temperature"])
            except (KeyError, TypeError, ValueError):
                continue
            if actual <= 0 or predicted <= 0:
                continue
            prediction["actual_kwh"] = actual
            prediction["actual_temperature"] = actual_temp
            prediction["error_percent"] = (predicted - actual) / actual * 100.0
            prediction["temperature_error_c"] = actual_temp - forecast_temp
            prediction["evaluated"] = True
        # Keep a bounded record; the learning uses only recent completed days.
        if len(predictions) > 90:
            for key in sorted(predictions)[:-90]:
                predictions.pop(key, None)

    def _learn_forecast_correction(self):
        completed = [
            item for item in self.history.get("forecast_predictions", {}).values()
            if item.get("evaluated")
        ][-30:]
        if not completed:
            return {"temperature_bias_c": 0.0, "consumption_factor": 1.0}
        # Exponential smoothing limits the impact of an unusual single day.
        temp_errors = [float(item["temperature_error_c"]) for item in completed[-14:]]
        ratios = [
            float(item["actual_kwh"]) / float(item["predicted_kwh"])
            for item in completed[-14:]
            if float(item.get("predicted_kwh", 0)) > 0
        ]
        temp_bias = sum(temp_errors) / len(temp_errors) if temp_errors else 0.0
        factor = sum(ratios) / len(ratios) if ratios else 1.0
        return {
            "temperature_bias_c": max(-3.0, min(3.0, temp_bias)),
            "consumption_factor": max(0.8, min(1.2, factor)),
        }

    def _forecast_accuracy(self):
        completed = [
            item for item in self.history.get("forecast_predictions", {}).values()
            if item.get("evaluated") and float(item.get("actual_kwh", 0)) > 0
        ][-30:]
        if not completed:
            return {"accuracy_percent": None, "samples": 0, "mean_error_percent": None}
        errors = [
            abs(float(item["predicted_kwh"]) - float(item["actual_kwh"]))
            / float(item["actual_kwh"]) * 100.0
            for item in completed
        ]
        mean_error = sum(errors) / len(errors)
        return {
            "accuracy_percent": round(max(0.0, 100.0 - mean_error), 1),
            "samples": len(errors),
            "mean_error_percent": round(mean_error, 1),
        }

    async def _async_forecast_mean_temperature(self, now):
        """Return the mean hourly outdoor temperature forecast for the next 24h."""
        entity_id = self.config.get("weather_entity")
        if not entity_id:
            return None
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": entity_id, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        except Exception as err:
            _LOGGER.debug("Unable to fetch hourly weather forecast: %s", err)
            return None

        entity_result = (response or {}).get(entity_id, {})
        forecasts = entity_result.get("forecast", [])
        end = now + timedelta(hours=24)
        values = []
        for item in forecasts:
            forecast_time = dt_util.parse_datetime(item.get("datetime"))
            temperature = item.get("temperature")
            if forecast_time is None or temperature is None:
                continue
            if forecast_time.tzinfo is None:
                forecast_time = forecast_time.replace(tzinfo=now.tzinfo)
            if now <= forecast_time < end:
                try:
                    value = float(temperature)
                    if math.isfinite(value):
                        values.append(value)
                except (TypeError, ValueError):
                    continue
        # Require reasonable hourly coverage rather than extrapolating from
        # one or two forecast points.
        if len(values) < 12:
            return None
        return sum(values) / len(values)

    def _update_room_thermal(self, now):
        """Learn each climate circuit's observed warm-up rate and estimate lead time."""
        learned = self.history.setdefault("room_thermal", {})
        results = []
        for entity_id in self.config.get("climate_entities", []):
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            attrs = state.attributes
            current = attrs.get("current_temperature")
            target = attrs.get("temperature")
            try:
                current = float(current)
                target = float(target)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(current) or not math.isfinite(target):
                continue

            room = learned.setdefault(entity_id, {})
            now_ts = now.timestamp()
            previous_temp = room.get("last_current")
            previous_ts = room.get("last_ts")
            if previous_temp is not None and previous_ts is not None:
                elapsed_hours = (now_ts - float(previous_ts)) / 3600.0
                rise = current - float(previous_temp)
                # Learn only plausible positive warm-up observations. A 5-minute
                # sample is noisy, so smooth the rate rather than replacing it.
                previous_target = float(room.get("last_target", previous_temp))
                was_calling_for_heat = previous_target > float(previous_temp) + 0.2
                is_calling_for_heat = target > current + 0.2
                if (
                    0.04 <= elapsed_hours <= 1.0
                    and rise > 0.015
                    and was_calling_for_heat
                    and is_calling_for_heat
                ):
                    rate = rise / elapsed_hours
                    if 0.05 <= rate <= 3.0:
                        old_rate = room.get("warmup_rate")
                        room["warmup_rate"] = (
                            rate if old_rate is None
                            else 0.8 * float(old_rate) + 0.2 * rate
                        )

            room["last_current"] = current
            room["last_ts"] = now_ts
            room["last_target"] = target
            deficit = max(0.0, target - current)
            rate = room.get("warmup_rate")
            estimated_minutes = (
                round(deficit / float(rate) * 60.0)
                if deficit > 0.05 and rate is not None and float(rate) >= 0.05
                else (0 if deficit <= 0.05 else None)
            )
            results.append({
                "entity_id": entity_id,
                "current_temperature": round(current, 2),
                "setpoint": round(target, 2),
                "deficit_c": round(deficit, 2),
                "learned_warmup_rate_c_per_hour": round(float(rate), 3) if rate is not None else None,
                "estimated_minutes": estimated_minutes,
            })
        return results

    def _climate_heat_call_count(self):
        """Count selected climate entities currently requesting heat."""
        count = 0
        for entity_id in self.config.get("climate_entities", []):
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            attrs = state.attributes
            action = str(attrs.get("hvac_action", "")).lower()
            if action == "heating":
                count += 1
                continue
            try:
                current = float(attrs.get("current_temperature"))
                target = float(attrs.get("temperature"))
            except (TypeError, ValueError):
                continue
            if state.state.lower() != "off" and target > current + 0.2:
                count += 1
        return count if self.config.get("climate_entities") else self._active_count(
            self.config.get("thermostat_entities", [])
        )

    def _active_count(self, entity_ids):
        if not entity_ids:
            return None
        count = 0
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state and state.state.lower() in (
                "on", "heat", "heating", "open", "true", "1"
            ):
                count += 1
        return count

    def _mean(self, sum_key, count_key):
        count = int(self.history.get(count_key, 0))
        if count <= 0:
            return None
        return round(float(self.history.get(sum_key, 0)) / count, 2)

    def _calculate_accuracy(self, days, reference_date):
        """Backtest recent daily predictions without training on the target day.

        Uses the target day's observed outdoor mean to isolate consumption-model
        accuracy from weather-forecast error. Each prediction uses only days
        that had already completed before the target day.
        """
        from datetime import date

        valid_days = []
        for day in days:
            try:
                date.fromisoformat(day["date"])
                energy = float(day["energy_kwh"])
                outdoor = float(day["outdoor_mean"])
                if math.isfinite(energy) and math.isfinite(outdoor) and energy > 0:
                    valid_days.append(day)
            except (KeyError, TypeError, ValueError):
                continue

        recent = valid_days[-30:]
        errors = []
        base = float(self.config.get("degree_base", 17.0))
        for target in recent:
            try:
                target_date = date.fromisoformat(target["date"])
                actual = float(target["energy_kwh"])
                outdoor_mean = float(target["outdoor_mean"])
            except (KeyError, TypeError, ValueError):
                continue
            prior_days = [
                day for day in valid_days
                if date.fromisoformat(day["date"]) < target_date
            ]
            model = self._fit_model(prior_days, target_date)
            if model is None or actual <= 0:
                continue
            degree_days = max(0.0, base - outdoor_mean)
            predicted = max(0.0, model["slope"] * degree_days + model["intercept"])
            errors.append(abs(predicted - actual) / actual * 100.0)

        if not errors:
            return {
                "accuracy_percent": None,
                "samples": 0,
                "mean_error_percent": None,
            }
        mean_error = sum(errors) / len(errors)
        return {
            "accuracy_percent": round(max(0.0, 100.0 - mean_error), 1),
            "samples": len(errors),
            "mean_error_percent": round(mean_error, 1),
        }

    def _fit_model(self, days, reference_date):
        """Fit daily electricity against heating degree days.

        Recent observations adapt the model to current behavior. Observations
        from roughly the same calendar period in previous years receive a
        seasonal weight, so the model can reuse comparable seasonal experience.
        """
        from datetime import date
        import math

        base = float(self.config.get("degree_base", 17.0))
        rows = []
        for index, day in enumerate(days):
            if day.get("outdoor_mean") is None or day.get("energy_kwh") is None:
                continue
            try:
                day_date = date.fromisoformat(day["date"])
                x = max(0.0, base - float(day["outdoor_mean"]))
                y = float(day["energy_kwh"])
            except (KeyError, TypeError, ValueError):
                continue
            age_days = max(0, (reference_date - day_date).days)
            recent_weight = 0.5 ** (age_days / 45.0)

            # Seasonal match: compare day-of-year, including year-end wrap.
            day_of_year_delta = abs(day_date.timetuple().tm_yday - reference_date.timetuple().tm_yday)
            day_of_year_delta = min(day_of_year_delta, 365 - day_of_year_delta)
            seasonal_weight = 0.0
            years_old = reference_date.year - day_date.year
            if years_old >= 1 and day_of_year_delta <= 30:
                seasonal_weight = (
                    0.50
                    * math.exp(-day_of_year_delta / 15.0)
                    * (0.5 ** (max(0, years_old - 1) / 2.0))
                )

            weight = max(recent_weight, seasonal_weight)
            rows.append((x, y, weight))

        if len(rows) < 5 or len({round(x, 1) for x, _, _ in rows}) < 3:
            return None

        weight_sum = sum(weight for _, _, weight in rows)
        if weight_sum <= 0:
            return None
        x_mean = sum(x * weight for x, _, weight in rows) / weight_sum
        y_mean = sum(y * weight for _, y, weight in rows) / weight_sum
        denominator = sum(
            weight * (x - x_mean) ** 2 for x, _, weight in rows
        )
        if denominator <= 0:
            return None
        slope = sum(
            weight * (x - x_mean) * (y - y_mean)
            for x, y, weight in rows
        ) / denominator
        intercept = y_mean - slope * x_mean
        if slope < 0:
            return None
        return {"slope": slope, "intercept": max(0.0, intercept)}
