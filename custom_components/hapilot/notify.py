from __future__ import annotations

import json

from homeassistant.components import mqtt
from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_NEW_DEVICE


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    prefix = hass.data[DOMAIN][entry.entry_id]["prefix"]

    @callback
    def _add_device(dev: dict) -> None:
        async_add_entities([HAPilotNotifyEntity(prefix, dev)])

    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_NEW_DEVICE}_{entry.entry_id}", _add_device)
    )


class HAPilotNotifyEntity(NotifyEntity):
    _attr_has_entity_name = True
    _attr_name = "Уведомления"
    _attr_icon = "mdi:message-badge"
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(self, prefix: str, dev: dict) -> None:
        self._prefix = prefix
        self._slug = dev["slug"]
        self._attr_unique_id = f"{DOMAIN}_{self._slug}_notify"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._slug)})

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        payload = {
            "title": title or "Home Assistant",
            "message": message,
            "sound": True,
            "urgency": "normal",
        }
        await mqtt.async_publish(
            self.hass,
            f"{self._prefix}/{self._slug}/notify",
            json.dumps(payload, ensure_ascii=False),
            qos=1,
        )