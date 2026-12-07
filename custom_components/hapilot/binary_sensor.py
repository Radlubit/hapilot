from __future__ import annotations

import json

from homeassistant.components import mqtt
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_DEVICE_UPDATE, SIGNAL_NEW_DEVICE


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    prefix = hass.data[DOMAIN][entry.entry_id]["prefix"]
    battery_created: set[str] = set()

    @callback
    def _add_device(dev: dict) -> None:
        entities: list[BinarySensorEntity] = [
            HAPilotStatusSensor(prefix, dev),
            HAPilotSystemBinarySensor(
                prefix, dev,
                key="activity",
                name="Активность",
                field="active",
                device_class=BinarySensorDeviceClass.OCCUPANCY,
                icon_on="mdi:account-check",
                icon_off="mdi:account-clock",
                attr_fields=("idle_sec", "media_override"),
            ),
            HAPilotSystemBinarySensor(
                prefix, dev,
                key="screen_locked",
                name="Экран заблокирован",
                field="locked",
                device_class=None,
                icon_on="mdi:lock",
                icon_off="mdi:lock-open-variant",
            ),
            HAPilotSystemBinarySensor(
                prefix, dev,
                key="microphone",
                name="Микрофон",
                field="mic_active",
                device_class=None,
                icon_on="mdi:microphone",
                icon_off="mdi:microphone-off",
                attr_fields=("mic_apps", "mic_sites", "mic_all_apps"),
            ),
            HAPilotSystemBinarySensor(
                prefix, dev,
                key="webcam",
                name="Веб-камера",
                field="cam_active",
                device_class=None,
                icon_on="mdi:webcam",
                icon_off="mdi:webcam-off",
                attr_fields=("cam_apps", "cam_sites", "cam_all_apps"),
            ),
            HAPilotSystemBinarySensor(
                prefix, dev,
                key="in_call",
                name="На созвоне",
                field="call_active",
                device_class=None,
                icon_on="mdi:phone-in-talk",
                icon_off="mdi:phone-off",
                attr_fields=("mic_apps", "mic_sites", "cam_apps", "cam_sites"),
            ),
        ]
        if dev.get("has_battery") and dev["slug"] not in battery_created:
            battery_created.add(dev["slug"])
            entities.append(
                HAPilotSystemBinarySensor(
                    prefix, dev,
                    key="battery_charging",
                    name="Зарядка батареи",
                    field="battery_charging",
                    device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
                    icon_on="mdi:battery-charging",
                    icon_off="mdi:battery",
                    attr_fields=("battery_status",),
                )
            )
        async_add_entities(entities)

    @callback
    def _on_update(dev: dict) -> None:
        if not dev.get("has_battery") or dev["slug"] in battery_created:
            return
        battery_created.add(dev["slug"])
        async_add_entities([
            HAPilotSystemBinarySensor(
                prefix, dev,
                key="battery_charging",
                name="Зарядка батареи",
                field="battery_charging",
                device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
                icon_on="mdi:battery-charging",
                icon_off="mdi:battery",
                attr_fields=("battery_status",),
            )
        ])

    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_NEW_DEVICE}_{entry.entry_id}", _add_device)
    )
    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_DEVICE_UPDATE}_{entry.entry_id}", _on_update)
    )


class HAPilotStatusSensor(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Статус"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:desktop-classic"

    def __init__(self, prefix: str, dev: dict) -> None:
        self._prefix = prefix
        self._slug = dev["slug"]
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_status"
        self._attr_is_on = False
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._slug)})

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_avail(msg) -> None:
            self._attr_is_on = msg.payload.strip().lower() == "online"
            self.async_write_ha_state()

        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/availability", _on_avail)
        )


class HAPilotSystemBinarySensor(BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        prefix: str,
        dev: dict,
        key: str,
        name: str,
        field: str,
        device_class: BinarySensorDeviceClass | None,
        icon_on: str,
        icon_off: str,
        attr_fields: tuple[str, ...] = (),
    ) -> None:
        self._prefix = prefix
        self._slug = dev["slug"]
        self._field = field
        self._icon_on = icon_on
        self._icon_off = icon_off
        self._attr_fields = attr_fields
        self._online = False
        self._permitted = True

        self._attr_name = name
        self._attr_device_class = device_class
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._slug)})
        self._attr_is_on = False
        self._attr_extra_state_attributes = {}

    @property
    def available(self) -> bool:
        return self._online and self._permitted

    @property
    def icon(self) -> str:
        return self._icon_on if self._attr_is_on else self._icon_off

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_avail(msg) -> None:
            self._online = msg.payload.strip().lower() == "online"
            if not self._online:
                self._attr_is_on = False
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
                    self._attr_is_on = False
                else:
                    self._permitted = True
                    self._attr_is_on = bool(val)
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