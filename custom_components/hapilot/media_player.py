from __future__ import annotations

import json

from homeassistant.components import mqtt
from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_NEW_DEVICE

STATE_MAP = {
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
    "idle": MediaPlayerState.IDLE,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    prefix = hass.data[DOMAIN][entry.entry_id]["prefix"]

    @callback
    def _add_device(dev: dict) -> None:
        async_add_entities([HAPilotMediaPlayer(prefix, dev)])

    entry.async_on_unload(
        async_dispatcher_connect(hass, f"{SIGNAL_NEW_DEVICE}_{entry.entry_id}", _add_device)
    )


class HAPilotMediaPlayer(MediaPlayerEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.TURN_OFF
    )

    def __init__(self, prefix: str, dev: dict) -> None:
        self._prefix = prefix
        self._slug = dev["slug"]
        self._cmd_topic = f"{prefix}/{self._slug}/cmd"
        self._online = False
        self._media_state = MediaPlayerState.IDLE

        self._artwork_bytes: bytes | None = None
        self._artwork_type: str = "image/jpeg"
        self._artwork_hash: str | None = None

        self._attr_unique_id = f"{DOMAIN}_{self._slug}_media_player"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._slug)},
            name=dev["name"],
            manufacturer="HAPilot",
            model=dev["os"],
            sw_version=dev["version"],
        )
        self._attr_volume_level = 0.0
        self._attr_is_volume_muted = False
        self._attr_media_title = None
        self._attr_media_artist = None
        self._attr_media_album_name = None
        self._attr_app_name = None
        self._attr_media_duration = None
        self._attr_media_position = None
        self._attr_media_position_updated_at = None
        self._attr_source = None
        self._attr_source_list = []

    @property
    def state(self) -> MediaPlayerState:
        return self._media_state if self._online else MediaPlayerState.OFF

    @property
    def media_image_hash(self) -> str | None:
        if self._online and self._artwork_bytes and self._artwork_hash:
            return self._artwork_hash
        return None

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        if not self._artwork_bytes:
            return None, None
        return self._artwork_bytes, self._artwork_type

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_avail(msg) -> None:
            self._online = msg.payload.strip().lower() == "online"
            self.async_write_ha_state()

        @callback
        def _on_artwork(msg) -> None:
            raw = msg.payload
            self._artwork_bytes = raw if isinstance(raw, (bytes, bytearray)) and len(raw) > 0 else None
            self.async_write_ha_state()

        @callback
        def _on_media(msg) -> None:
            try:
                data = json.loads(msg.payload)
            except Exception:
                return

            prev_state = self._media_state
            prev_track = (
                self._attr_app_name,
                self._attr_media_title,
                self._attr_media_artist,
                self._attr_media_album_name,
            )

            self._media_state = STATE_MAP.get(data.get("state", "idle"), MediaPlayerState.IDLE)
            self._attr_volume_level = max(0.0, min(1.0, float(data.get("volume", 0.0))))
            self._attr_is_volume_muted = bool(data.get("muted", False))
            self._attr_media_title = data.get("title") or None
            self._attr_media_artist = data.get("artist") or None
            self._attr_media_album_name = data.get("album") or None
            self._attr_app_name = data.get("app_name") or None

            if isinstance(data.get("audio_outputs"), list):
                self._attr_source_list = [str(s) for s in data["audio_outputs"] if s]
            if "audio_output" in data:
                self._attr_source = data.get("audio_output") or None

            self._artwork_hash = data.get("artwork_hash") or None
            if data.get("artwork_type"):
                self._artwork_type = str(data["artwork_type"])
            if not self._artwork_hash:
                self._artwork_bytes = None

            new_track = (
                self._attr_app_name,
                self._attr_media_title,
                self._attr_media_artist,
                self._attr_media_album_name,
            )
            same_active_track = (
                self._media_state in (MediaPlayerState.PLAYING, MediaPlayerState.PAUSED)
                and any(new_track)
                and new_track == prev_track
            )

            raw_dur = data.get("duration")
            raw_pos = data.get("position")
            try:
                dur = float(raw_dur) if raw_dur is not None else None
            except (TypeError, ValueError):
                dur = None
            try:
                pos = float(raw_pos) if raw_pos is not None else None
            except (TypeError, ValueError):
                pos = None

            if self._media_state == MediaPlayerState.IDLE:
                self._attr_media_duration = None
                self._attr_media_position = None
                self._attr_media_position_updated_at = None
            elif dur is not None and dur > 0:
                self._attr_media_duration = int(round(dur))
                if pos is not None:
                    self._attr_media_position = int(round(max(0.0, min(pos, dur))))
                    self._attr_media_position_updated_at = dt_util.utcnow()
                elif not same_active_track:
                    self._attr_media_position = None
                    self._attr_media_position_updated_at = None
            elif not same_active_track:
                self._attr_media_duration = None
                self._attr_media_position = None
                self._attr_media_position_updated_at = None
            elif prev_state == MediaPlayerState.PLAYING and self._media_state == MediaPlayerState.PAUSED:
                if self._attr_media_position is not None and self._attr_media_position_updated_at is not None:
                    elapsed = (dt_util.utcnow() - self._attr_media_position_updated_at).total_seconds()
                    frozen = max(0.0, self._attr_media_position + max(0.0, elapsed))
                    if self._attr_media_duration is not None:
                        frozen = min(frozen, float(self._attr_media_duration))
                    self._attr_media_position = int(round(frozen))
                    self._attr_media_position_updated_at = dt_util.utcnow()

            self.async_write_ha_state()

        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/availability", _on_avail)
        )
        self.async_on_remove(
            await mqtt.async_subscribe(self.hass, f"{self._prefix}/{self._slug}/media/state", _on_media)
        )
        self.async_on_remove(
            await mqtt.async_subscribe(
                self.hass, f"{self._prefix}/{self._slug}/media/artwork", _on_artwork, encoding=None
            )
        )

    async def _send_cmd(self, action: str, value=None) -> None:
        payload = {"action": action}
        if value is not None:
            payload["value"] = value
        await mqtt.async_publish(self.hass, self._cmd_topic, json.dumps(payload, ensure_ascii=False), qos=1)

    async def async_set_volume_level(self, volume: float) -> None:
        await self._send_cmd("volume_set", round(volume * 100))

    async def async_volume_up(self) -> None:
        await self._send_cmd("volume_up")

    async def async_volume_down(self) -> None:
        await self._send_cmd("volume_down")

    async def async_mute_volume(self, mute: bool) -> None:
        await self._send_cmd("mute" if mute else "unmute")

    async def async_select_source(self, source: str) -> None:
        self._attr_source = source
        self.async_write_ha_state()
        await self._send_cmd("select_output", source)

    async def async_media_play(self) -> None:
        await self._send_cmd("play")

    async def async_media_pause(self) -> None:
        await self._send_cmd("pause")

    async def async_media_play_pause(self) -> None:
        await self._send_cmd("play_pause")

    async def async_media_stop(self) -> None:
        await self._send_cmd("stop")

    async def async_media_next_track(self) -> None:
        await self._send_cmd("next")

    async def async_media_previous_track(self) -> None:
        await self._send_cmd("previous")

    async def async_media_seek(self, position: float) -> None:
        pos = max(0.0, float(position))
        if self._attr_media_duration is not None:
            pos = min(pos, float(self._attr_media_duration))
        self._attr_media_position = int(round(pos))
        self._attr_media_position_updated_at = dt_util.utcnow()
        self.async_write_ha_state()
        await self._send_cmd("seek", round(pos, 2))

    async def async_turn_off(self) -> None:
        await self._send_cmd("power", "suspend")