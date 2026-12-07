from __future__ import annotations

import json

from homeassistant.components import mqtt
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_NEW_DEVICE

# (key, название, иконка, mqtt_action, mqtt_value, permission_key)
DEVICE_BUTTONS = (
    ("shutdown", "Выключить", "mdi:power", "power", "shutdown", "allow_shutdown"),
    ("reboot", "Перезагрузить", "mdi:restart", "power", "reboot", "allow_reboot"),
    ("suspend", "Сон", "mdi:power-sleep", "power", "suspend", "allow_suspend"),
    ("lock", "Заблокировать экран", "mdi:lock", "lock", None, "allow_lock"),
    ("seek_back_10", "Перемотка назад", "mdi:rewind", "seek_relative", -10, "allow_media_control"),
    ("seek_forward_10", "Перемотка вперёд", "mdi:fast-forward", "seek_relative", 10, "allow_media_control"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    prefix = hass.data[DOMAIN][entry.entry_id]["prefix"]

    @callback
    def _add_device(dev: dict) -> None:
        async_add_entities(
            [
                HAPilotActionButton(prefix, dev, key, name, icon, action, value, perm_key)
                for key, name, icon, action, value, perm_key in DEVICE_BUTTONS
            ]
        )

    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_NEW_DEVICE}_{entry.entry_id}", _add_device)
    )


class HAPilotActionButton(ButtonEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        prefix: str,
        dev: dict,
        key: str,
        name: str,
        icon: str,
        action: str,
        value,
        perm_key: str,
    ) -> None:
        self._prefix = prefix
        self._slug = dev["slug"]
        self._action = action
        self._value = value
        self._perm_key = perm_key
        self._online = False
        self._permitted = True

        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._slug)})

    @property
    def available(self) -> bool:
        return self._online and self._permitted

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
            perms = data.get("permissions")
            if isinstance(perms, dict) and self._perm_key in perms:
                self._permitted = bool(perms[self._perm_key])
                self.async_write_ha_state()

        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/availability", _on_avail)
        )
        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/system/state", _on_sys)
        )

    async def async_press(self) -> None:
        payload = {"action": self._action}
        if self._value is not None:
            payload["value"] = self._value
        await mqtt.async_publish(self.hass, f"{self._prefix}/{self._slug}/cmd", json.dumps(payload), qos=1)