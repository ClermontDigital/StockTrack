"""The pause as a switch: on while the usage rates are paused, so a pause shows on a dashboard and isn't forgotten."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ResourceEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([PausedSwitch(hass, entry)])


class PausedSwitch(ResourceEntity, SwitchEntity):
    """On starts a pause today, as stock_track.pause does for this resource; off ends it, as stock_track.resume does."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, "paused")

    @property
    def is_on(self) -> bool:
        return self.store.pausing

    @property
    def icon(self) -> str:
        return "mdi:pause-circle" if self.is_on else "mdi:pause-circle-outline"

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        return {"since": self.store.paused_since}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.store.async_pause(self.today)
        self.notify_changed()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.store.async_resume(self.today)
        self.notify_changed()
