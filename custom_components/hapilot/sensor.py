from __future__ import annotations

import json

from homeassistant.components import mqtt
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_DEVICE_UPDATE, SIGNAL_NEW_DEVICE

SENSOR_DEFS = (
    # (cap_key, unique_suffix, name, field, device_class, state_class, unit, icon, attr_fields)
    (
        "battery", "battery", "Заряд батареи", "battery_level",
        SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT, PERCENTAGE,
        None, ("battery_status", "battery_charging"),
    ),
    (
        "cpu", "cpu", "Загрузка CPU", "cpu_percent",
        None, SensorStateClass.MEASUREMENT, PERCENTAGE,
        "mdi:cpu-64-bit", (),
    ),
    (
        "ram", "ram", "Загрузка RAM", "ram_percent",
        None, SensorStateClass.MEASUREMENT, PERCENTAGE,
        "mdi:memory", ("ram_used_gb", "ram_total_gb"),
    ),
    (
        "disk", "disk", "Использование диска", "disk_percent",
        None, SensorStateClass.MEASUREMENT, PERCENTAGE,
        "mdi:harddisk", ("disk_free_gb", "disk_total_gb", "disk_mount"),
    ),
    (
        "temp", "cpu_temp", "Температура CPU", "cpu_temp",
        SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, UnitOfTemperature.CELSIUS,
        "mdi:thermometer", (),
    ),
    (
        "uptime", "uptime", "Время работы", "uptime_hours",
        SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, UnitOfTime.HOURS,
        "mdi:timer-outline", ("uptime_text",),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    prefix = hass.data[DOMAIN][entry.entry_id]["prefix"]
    created: set[tuple[str, str]] = set()

    @callback
    def _sync_sensors(dev: dict) -> None:
        slug = dev["slug"]
        caps = dev.get("capabilities") or {}
        if dev.get("has_battery"):
            caps = {**caps, "battery": True}

        new_entities: list[SensorEntity] = []
        for cap_key, suffix, name, field, dclass, sclass, unit, icon, attrs in SENSOR_DEFS:
            if not caps.get(cap_key, False):
                continue
            if (slug, suffix) in created:
                continue
            created.add((slug, suffix))
            new_entities.append(
                HAPilotTelemetrySensor(
                    prefix, dev, suffix, name, field, dclass, sclass, unit, icon, attrs
                )
            )
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_NEW_DEVICE}_{entry.entry_id}", _sync_sensors)
    )
    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_DEVICE_UPDATE}_{entry.entry_id}", _sync_sensors)
    )


class HAPilotTelemetrySensor(SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        prefix: str,
        dev: dict,
        suffix: str,
        name: str,
        field: str,
        device_class: SensorDeviceClass | None,
        state_class: SensorStateClass | None,
        unit: str | None,
        icon: str | None,
        attr_fields: tuple[str, ...],
    ) -> None:
        self._prefix = prefix
        self._slug = dev["slug"]
        self._field = field
        self._attr_fields = attr_fields
        self._online = False
        self._permitted = True

        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_{suffix}"
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = unit
        if icon:
            self._attr_icon = icon
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._slug)})
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}

    @property
    def available(self) -> bool:
        return self._online and self._permitted and self._attr_native_value is not None

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_avail(msg) -> None:
            self._online = msg.payload.strip().lower() == "online"
            self.async_write_ha_state()

        @callback
        def _on_sys(msg) -> None:
            try:
                data = json.loads(msg.payload)
            except Exception:
                return
            if self._field in data:
                val = data[self._field]
                if val is None:
                    self._permitted = False
                else:
                    self._permitted = True
                    self._attr_native_value = val
            if self._attr_fields:
                self._attr_extra_state_attributes = {
                    k: data[k] for k in self._attr_fields if k in data and data[k] is not None
                }
            self.async_write_ha_state()

        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/availability", _on_avail)
        )
        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/system/state", _on_sys)
        )