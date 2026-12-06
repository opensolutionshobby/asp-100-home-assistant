"""Binary sensors: device fault/error, heater installed."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import Asp100Entity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = [Asp100HeaterInstalledSensor(coordinator)]
    if "error" in (coordinator.data or {}):
        entities.append(Asp100ErrorSensor(coordinator))
    async_add_entities(entities)


class Asp100HeaterInstalledSensor(Asp100Entity, BinarySensorEntity):
    """Program 0's `heater_installed` flag (CmdProgramData 0x42).

    The Hommyn app only shows the target-temperature slider when this is 1;
    otherwise the target is meaningless and the inlet air is not heated.
    Created unconditionally: it reads unknown until a 0x42 frame arrives.
    """

    _attr_translation_key = "heater_installed"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.device.mac}_heater_installed"

    @property
    def is_on(self) -> bool | None:
        val = self._state.get("heater_installed")
        return None if val is None else bool(val)


class Asp100ErrorSensor(Asp100Entity, BinarySensorEntity):
    _attr_translation_key = "error"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def unique_id(self) -> str:
        return f"{self.coordinator.device.mac}_error"

    @property
    def is_on(self) -> bool | None:
        err = self._state.get("error")
        return None if err is None else err != 0

    @property
    def extra_state_attributes(self) -> dict:
        return {"error_code": self._state.get("error")}
