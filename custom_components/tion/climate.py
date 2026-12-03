"""Climate platform for TION breezers."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    FAN_OFF,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.climate.const import (
    PRESET_ACTIVITY,
    PRESET_AWAY,
    PRESET_BOOST,
    PRESET_COMFORT,
    PRESET_ECO,
    PRESET_HOME,
    PRESET_NONE,
    PRESET_SLEEP,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Device, Location
from .const import (
    MODEL_BREEZER_3S,
    DOMAIN,
    DP_FAN_SPEED_LEVEL,
    DP_FAN_SPEED_MAX_AVAILABLE,
    DP_FLAP_MODE,
    DP_HEATER_ON_OFF,
    DP_ON_OFF,
    DP_TARGET_TEMPERATURE,
    DP_TEMP_INDOOR,
    DP_TEMP_OUTDOOR,
    FLAP_MODE_INSIDE,
    FLAP_MODE_MIXED,
    FLAP_MODE_OUTSIDE,
    MANUFACTURER,
)
from .coordinator import TionCoordinator

_LOGGER = logging.getLogger(__name__)

SWING_TO_FLAP = {
    "vertical": FLAP_MODE_INSIDE,
    "horizontal": FLAP_MODE_OUTSIDE,
    "both": FLAP_MODE_MIXED,
}
FLAP_TO_SWING = {value: key for key, value in SWING_TO_FLAP.items()}

PRESETS: dict[str, dict[str, Any]] = {
    PRESET_SLEEP: {"flap": FLAP_MODE_OUTSIDE, "speed": 1, "heater": False},
    PRESET_ACTIVITY: {"flap": FLAP_MODE_OUTSIDE, "speed": 2, "heater": False},
    PRESET_BOOST: {"flap": FLAP_MODE_OUTSIDE, "speed": 6, "heater": False},
    PRESET_HOME: {"flap": FLAP_MODE_INSIDE, "speed": 2, "heater": False},
    PRESET_COMFORT: {"flap": FLAP_MODE_MIXED, "speed": 3, "heater": False},
    PRESET_AWAY: {"flap": FLAP_MODE_OUTSIDE, "speed": 1, "heater": False},
    PRESET_ECO: {"flap": FLAP_MODE_OUTSIDE, "speed": 2, "heater": False},
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up climate entities for every breezer."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities = [
        TionClimate(coordinator, vid)
        for vid, device in coordinator.data.devices.items()
        if device.is_breezer
    ]
    async_add_entities(entities)


class TionClimate(CoordinatorEntity[TionCoordinator], ClimateEntity):
    """A TION breezer."""

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 1
    _attr_has_entity_name = True
    _attr_name = None
    _attr_icon = "mdi:air-filter"

    def __init__(self, coordinator: TionCoordinator, vid: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = vid

    @property
    def _device(self) -> Device:
        return self.coordinator.data.devices[self._vid]

    @property
    def _location(self) -> Location:
        return self.coordinator.location_of(self._vid)

    @property
    def device_info(self) -> DeviceInfo:
        device = self._device
        return DeviceInfo(
            identifiers={(DOMAIN, self._vid)},
            manufacturer=MANUFACTURER,
            name=device.name,
            model="Breezer 3S" if device.model == MODEL_BREEZER_3S else f"Breezer ({device.model})",
        )

    @property
    def available(self) -> bool:
        return super().available and self._device.connected

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = (
            ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.SWING_MODE
            | ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        return features

    @property
    def hvac_modes(self) -> list[HVACMode]:
        return [HVACMode.OFF, HVACMode.FAN_ONLY, HVACMode.HEAT]

    @property
    def hvac_mode(self) -> HVACMode:
        device = self._device
        if not device.is_on:
            return HVACMode.OFF
        if device.value(DP_HEATER_ON_OFF):
            return HVACMode.HEAT
        return HVACMode.FAN_ONLY

    @property
    def current_temperature(self) -> float | None:
        value = self._device.value(DP_TEMP_INDOOR)
        if not value:
            value = self._device.value(DP_TEMP_OUTDOOR)
        if value is None:
            return None
        return round(value / 10, 1)

    @property
    def target_temperature(self) -> float | None:
        value = self._device.value(DP_TARGET_TEMPERATURE)
        return None if value is None else round(value / 10, 1)

    @property
    def min_temp(self) -> float:
        return 10

    @property
    def max_temp(self) -> float:
        return 28

    @property
    def fan_modes(self) -> list[str]:
        maximum = self._device.value(DP_FAN_SPEED_MAX_AVAILABLE, 6) or 6
        return [str(speed) for speed in range(1, int(maximum) + 1)]

    @property
    def fan_mode(self) -> str | None:
        if not self._device.is_on:
            return FAN_OFF
        return str(self._device.value(DP_FAN_SPEED_LEVEL, 1))

    @property
    def swing_modes(self) -> list[str]:
        return list(SWING_TO_FLAP)

    @property
    def swing_mode(self) -> str | None:
        return FLAP_TO_SWING.get(self._device.value(DP_FLAP_MODE, FLAP_MODE_OUTSIDE))

    @property
    def preset_modes(self) -> list[str]:
        return [PRESET_NONE, *PRESETS]

    @property
    def preset_mode(self) -> str:
        return PRESET_NONE

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._set(DP_ON_OFF, False)
            return
        await self._set(DP_HEATER_ON_OFF, hvac_mode == HVACMode.HEAT)
        await self._set(DP_ON_OFF, True)

    async def async_turn_on(self) -> None:
        await self._set(DP_ON_OFF, True)

    async def async_turn_off(self) -> None:
        await self._set(DP_ON_OFF, False)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is not None:
            await self._set(DP_TARGET_TEMPERATURE, int(round(temperature * 10)))
        if (hvac_mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(hvac_mode)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        if fan_mode == FAN_OFF:
            await self._set(DP_ON_OFF, False)
            return
        try:
            speed = int(fan_mode)
        except (TypeError, ValueError):
            return
        if not self._device.is_on:
            await self._set(DP_ON_OFF, True)
        await self._set(DP_FAN_SPEED_LEVEL, speed)

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        flap = SWING_TO_FLAP.get(swing_mode)
        if flap is not None:
            await self._set(DP_FLAP_MODE, flap)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        preset = PRESETS.get(preset_mode)
        if preset is None:
            return
        await self._set(DP_FLAP_MODE, preset["flap"])
        await self._set(DP_HEATER_ON_OFF, preset["heater"])
        await self._set(DP_FAN_SPEED_LEVEL, preset["speed"])
        await self._set(DP_ON_OFF, True)

    async def _set(self, dp_id: int, value: Any) -> None:
        location = self._location
        if location is None:
            return
        device = self._device
        device.dp[dp_id] = value
        self.async_write_ha_state()
        await self.coordinator.api.set_dp(location, device, dp_id, value)
        await self.coordinator.async_request_refresh()
