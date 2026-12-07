from __future__ import annotations

import json
import logging

import voluptuous as vol
from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_PREFIX,
    DEFAULT_PREFIX,
    DOMAIN,
    EVENT_NOTIFICATION_ACTION,
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_NEW_DEVICE,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.MEDIA_PLAYER,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.NOTIFY,
]

ACTION_SCHEMA = vol.Schema(
    {
        vol.Required("action"): cv.string,
        vol.Optional("title", default=""): cv.string,
        vol.Optional("url", default=""): cv.string,
    }
)

NOTIFY_SCHEMA = vol.Schema(
    {
        vol.Optional("target", default="all"): cv.string,
        vol.Optional("title", default="Home Assistant"): cv.string,
        vol.Required("message"): cv.string,
        vol.Optional("url", default=""): cv.string,
        vol.Optional("tag", default=""): cv.string,
        vol.Optional("actions", default=[]): vol.All(cv.ensure_list, [ACTION_SCHEMA]),
        vol.Optional("sound", default=True): cv.boolean,
        vol.Optional("urgency", default="normal"): vol.In(["low", "normal", "critical"]),
    }
)

OPEN_URL_SCHEMA = vol.Schema(
    {
        vol.Optional("target", default="all"): cv.string,
        vol.Required("url"): cv.string,
        vol.Optional("in_panel", default=False): cv.boolean,
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    prefix = entry.data.get(CONF_PREFIX, DEFAULT_PREFIX)
    hass.data.setdefault(DOMAIN, {})
    store = {"prefix": prefix, "devices": {}, "unsubs": []}
    hass.data[DOMAIN][entry.entry_id] = store

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    @callback
    def _on_announce(msg) -> None:
        try:
            payload = json.loads(msg.payload)
            slug = str(payload["slug"]).strip()
        except Exception as err:
            _LOGGER.warning("Некорректный announce-пакет %s: %s", msg.topic, err)
            return

        if not slug:
            return

        raw_caps = payload.get("capabilities")
        caps = dict(raw_caps) if isinstance(raw_caps, dict) else {}
        has_battery = bool(caps.get("battery", payload.get("has_battery", False)))
        caps["battery"] = has_battery

        if slug in store["devices"]:
            existing = store["devices"][slug]
            existing["name"] = str(payload.get("name") or existing["name"])
            existing["os"] = str(payload.get("os") or existing["os"])
            existing["version"] = str(payload.get("version") or existing["version"])
            existing["has_battery"] = has_battery
            existing["capabilities"] = caps
            async_dispatcher_send(hass, f"{SIGNAL_DEVICE_UPDATE}_{entry.entry_id}", existing)
            return

        device_info = {
            "slug": slug,
            "name": str(payload.get("name") or slug),
            "os": str(payload.get("os") or "Desktop"),
            "version": str(payload.get("version") or "4.1.0"),
            "has_battery": has_battery,
            "capabilities": caps,
        }
        store["devices"][slug] = device_info
        _LOGGER.info("Обнаружен ПК HAPilot: %s (%s, caps=%s)", device_info["name"], slug, caps)
        async_dispatcher_send(hass, f"{SIGNAL_NEW_DEVICE}_{entry.entry_id}", device_info)

    @callback
    def _on_event(msg) -> None:
        try:
            payload = json.loads(msg.payload)
        except Exception:
            return
        parts = msg.topic.split("/")
        slug = parts[-2] if len(parts) >= 2 else ""
        if payload.get("event") == "notification_action":
            hass.bus.async_fire(
                EVENT_NOTIFICATION_ACTION,
                {
                    "device_slug": slug,
                    "action": str(payload.get("action", "")),
                    "title": str(payload.get("title", "")),
                    "tag": str(payload.get("tag", "")),
                },
            )

    store["unsubs"].append(await mqtt.async_subscribe(hass, f"{prefix}/+/announce", _on_announce, qos=1))
    store["unsubs"].append(await mqtt.async_subscribe(hass, f"{prefix}/+/event", _on_event, qos=1))

    if not hass.services.has_service(DOMAIN, "notify"):
        async def _handle_notify(call: ServiceCall) -> None:
            target = call.data["target"].strip() or "all"
            body = {
                "title": call.data["title"],
                "message": call.data["message"],
                "url": call.data["url"],
                "tag": call.data["tag"],
                "actions": call.data["actions"],
                "sound": call.data["sound"],
                "urgency": call.data["urgency"],
            }
            await mqtt.async_publish(
                hass,
                f"{prefix}/{target}/notify",
                json.dumps(body, ensure_ascii=False),
                qos=1,
            )

        hass.services.async_register(DOMAIN, "notify", _handle_notify, schema=NOTIFY_SCHEMA)

    if not hass.services.has_service(DOMAIN, "open_url"):
        async def _handle_open_url(call: ServiceCall) -> None:
            target = call.data["target"].strip() or "all"
            body = {
                "action": "open_url",
                "value": call.data["url"].strip(),
                "in_panel": call.data["in_panel"],
            }
            await mqtt.async_publish(
                hass,
                f"{prefix}/{target}/cmd",
                json.dumps(body, ensure_ascii=False),
                qos=1,
            )

        hass.services.async_register(DOMAIN, "open_url", _handle_open_url, schema=OPEN_URL_SCHEMA)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    store = hass.data[DOMAIN].get(entry.entry_id, {})
    for unsub in store.get("unsubs", []):
        unsub()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return ok