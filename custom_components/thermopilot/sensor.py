from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN

DEFAULT_ENABLED_SENSORS = {
    "estimated_room_warmup_minutes",
    "energy_today_kwh",
    "expected_electricity_today_kwh",
    "expected_electricity_tomorrow_kwh",
    "forecast_accuracy_30d",
    "model_status",
}

SENSORS = [
    ("energy_total_kwh", "Samlet energimåler", "kWh", "energy", "total"),
    ("energy_today_kwh", "Brugt energi i dag", "kWh", "energy", "measurement"),
    ("outdoor_temperature", "Udetemperatur", "°C", "temperature", "measurement"),
    ("outdoor_average_today", "Gennemsnitlig udetemperatur i dag", "°C", "temperature", "measurement"),
    ("indoor_average", "Gennemsnitlig rumtemperatur", "°C", "temperature", "measurement"),
    ("indoor_average_today", "Gennemsnitlig rumtemperatur i dag", "°C", "temperature", "measurement"),
    ("room_sensor_count", "Aktive rumfølere", None, None, None),
    ("supply_temperature", "Fremløbstemperatur", "°C", "temperature", "measurement"),
    ("return_temperature", "Returtemperatur", "°C", "temperature", "measurement"),
    ("temperature_difference", "Temperaturforskel fremløb/retur", "°C", "temperature", "measurement"),
    ("thermostat_active_count", "Aktive termostater", None, None, None),
    ("room_heat_demand_c", "Samlet temperaturunderskud i rum", "°C", None, "measurement"),
    ("estimated_room_warmup_minutes", "Estimeret opvarmningstid for rum", "min", "duration", "measurement"),
    ("expected_electricity_today_kwh", "Forventet elforbrug i dag", "kWh", "energy", "measurement"),
    ("expected_electricity_tomorrow_kwh", "Forventet elforbrug i morgen", "kWh", "energy", "measurement"),
    ("forecast_electricity_next_24h_kwh", "Forventet elforbrug næste 24 timer (intern)", "kWh", "energy", "measurement"),
    ("weather_dependent_electricity_today", "Vejrafhængigt elforbrug i dag", "kWh/døgn", None, "measurement"),
    ("estimated_total_electricity_today", "Estimeret samlet elforbrug i dag", "kWh/døgn", None, "measurement"),
    ("model_slope", "Modelkoefficient", "kWh pr. graddøgn", None, "measurement"),
    ("model_intercept", "Modelgrundlast", "kWh/døgn", None, "measurement"),
    ("model_days", "Dage i beregningsmodel", "dage", None, "measurement"),
    ("forecast_accuracy_30d", "Prognosenøjagtighed – 30 dage", "%", None, "measurement"),
    ("forecast_source_status", "Datakilde for dagens prognose", None, None, None),
    ("model_status", "Status for varmebehovsmodel", None, None, None),
]


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        ThermoPilotSensor(coordinator, entry, *description)
        for description in SENSORS
    ])


class ThermoPilotSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, key, name, unit, device_class, state_class):
        super().__init__(coordinator)
        self.key = key
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        # Keep the normal entity list focused on user-facing results.
        # Diagnostic/input entities remain available and can be enabled manually.
        self._attr_entity_registry_enabled_default = key in DEFAULT_ENABLED_SENSORS
        self._attr_native_unit_of_measurement = unit

        if device_class == "temperature":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
        elif device_class == "energy":
            self._attr_device_class = SensorDeviceClass.ENERGY
        elif device_class == "duration":
            self._attr_device_class = SensorDeviceClass.DURATION

        if state_class == "measurement":
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif state_class == "total":
            self._attr_state_class = SensorStateClass.TOTAL

        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "ThermoPilot",
            "manufacturer": "Custom",
            "model": "ThermoPilot heating optimizer",
        }

    @property
    def native_value(self):
        return self.coordinator.data.get(self.key) if self.coordinator.data else None

    @property
    def extra_state_attributes(self):
        if not self.coordinator.data:
            return {}
        if self.key in ("room_heat_demand_c", "estimated_room_warmup_minutes"):
            return {
                "rooms": self.coordinator.data.get("room_thermal_details", []),
                "explanation": "Setpunkt minus aktuel rumtemperatur. Opvarmningstiden bygger på den indlærte temperaturstigning for hver valgt climate-entitet.",
                "note": "Estimaterne er foreløbige og påvirkes af udetemperatur, varmekildens drift og måleusikkerhed.",
            }
        if self.key in ("weather_dependent_electricity_today", "estimated_total_electricity_today"):
            return {
                "explanation": "Adaptivt estimat baseret på dagligt samlet elforbrug, graddøgn og en estimeret grundlast.",
                "warning": "Det er et estimat af samlet elforbrug, ikke isoleret rumopvarmning eller målt varmeenergi. Varmtvandsproduktion og elpatronforbrug kan indgå.",
                "model_days": self.coordinator.data.get("model_days"),
                "model_status": self.coordinator.data.get("model_status"),
                "model_type": "Recency-weighted linear regression, 45-day half-life",
            }
        if self.key in ("forecast_electricity_next_24h_kwh", "expected_electricity_today_kwh", "expected_electricity_tomorrow_kwh"):
            return {
                "method": "Døgnmodellen evalueres med timeprognosen for den relevante lokale kalenderdag. Dagens prognose kombinerer målt temperatur indtil nu med prognosen for resten af dagen.",
                "forecast_source": self.coordinator.data.get("forecast_source"),
                "forecast_mean_temperature": self.coordinator.data.get("forecast_temperature_mean_24h"),
                "temperature_bias_c": self.coordinator.data.get("forecast_temperature_bias_c"),
                "consumption_correction_factor": self.coordinator.data.get("forecast_consumption_factor"),
                "expected_today_includes_actual_so_far": True,
                "limitation": "Hvis timeprognosen mangler eller har utilstrækkelig dækning, falder beregningen tilbage til den senest målte udetemperatur.",
                "model_days": self.coordinator.data.get("model_days"),
                "model_status": self.coordinator.data.get("model_status"),
            }
        if self.key == "forecast_source_status":
            return {
                "today_source": self.coordinator.data.get("forecast_source_status"),
                "tomorrow_source": self.coordinator.data.get("tomorrow_forecast_source"),
                "today_forecast_hours_available": self.coordinator.data.get("today_forecast_hours"),
                "tomorrow_forecast_hours_available": self.coordinator.data.get("tomorrow_forecast_hours"),
                "note": "Status viser datakilden, der faktisk blev brugt til dagens og morgendagens temperaturgrundlag.",
            }
        if self.key == "forecast_accuracy_30d":
            return {
                "samples": self.coordinator.data.get("forecast_accuracy_samples_30d"),
                "mean_error_percent": self.coordinator.data.get("forecast_accuracy_mean_error_percent_30d"),
                "method": "Gennemsnitlig absolut procentafvigelse mellem gemt dagsprognose og faktisk døgnforbrug. Prognosen gemmes dagen før og evalueres, når Recorder har dagens faktiske forbrug.",
                "learning": "Temperaturprognosefejl og forbrugsafvigelse bruges til gradvis korrektion. Korrektionerne begrænses for at undgå store udsving.",

            }
        if self.key == "energy_today_kwh":
            return {
                "source": self.coordinator.config.get("energy_entity"),
                "note": "Beregnes som aktuel kumulativ energimåler minus målerstanden ved lokal midnat. Midnatsværdien hentes fra Home Assistant Recorder.",
                "day_start_meter_kwh": self.coordinator.history.get("day_start_energy_kwh"),
                "history_imported_at": self.coordinator.history.get("history_imported_at"),
                "history_imported_days": self.coordinator.history.get("history_import_days"),
                "history_import_start": self.coordinator.history.get("history_import_start"),
            }
        return {"last_updated": self.coordinator.data.get("last_updated")}
