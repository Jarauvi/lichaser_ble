"""Light platform for Lichaser BLE."""
from __future__ import annotations
import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_HS_COLOR,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.util.color import color_hs_to_RGB, color_RGB_to_hs

from .const import DOMAIN, CONF_NAME

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Lichaser light entity from a config entry."""
    client = config_entry.runtime_data
    async_add_entities([LichaserLight(client)])

class LichaserLight(LightEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_color_mode = ColorMode.HS
    _attr_supported_color_modes = {ColorMode.HS, ColorMode.RGB}
    _attr_supported_features = LightEntityFeature.EFFECT

    def __init__(self, bt):
        self._bt = bt
        self._attr_unique_id = f"{bt.mac}_light"
        self._store: Store | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._bt.mac)},
            name=self._bt.entry.data.get(CONF_NAME, "Lichaser Light"),
        )

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        # Check both the internal attribute and the bluetooth state
        return self._bt.is_on
    
    @property
    def brightness(self) -> int: return self._bt.strip.br

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the current color as Home Assistant HS values."""
        return color_RGB_to_hs(*self.rgb_color)

    @property
    def rgb_color(self) -> tuple[int, int, int]:
        return (self._bt.strip.r, self._bt.strip.g, self._bt.strip.b)

    @property
    def effect_list(self) -> list[str]:
        """Expose the disable option plus JSON-defined custom effects to Home Assistant."""
        effect_names = ["None"]
        effect_names.extend(sorted(self._bt.strip.custom_effects))
        return effect_names

    def _get_restore_values(self, last_state, persisted_state) -> tuple[int, tuple[int, int, int], str, bool]:
        """Resolve the best available color/brightness state from restored and persisted values."""
        br = self._bt.strip.br
        rgb = (self._bt.strip.r, self._bt.strip.g, self._bt.strip.b)
        eff = self._bt.strip.eff
        is_on = self._bt.is_on

        if persisted_state:
            persisted_br = persisted_state.get("brightness")
            if isinstance(persisted_br, (int, float)):
                br = int(persisted_br)

            persisted_rgb = persisted_state.get("rgb")
            if isinstance(persisted_rgb, (list, tuple)) and len(persisted_rgb) == 3:
                rgb = tuple(int(value) for value in persisted_rgb)

            persisted_eff = persisted_state.get("effect")
            if isinstance(persisted_eff, str) and persisted_eff:
                eff = persisted_eff

            persisted_is_on = persisted_state.get("is_on")
            if isinstance(persisted_is_on, bool):
                is_on = persisted_is_on
        elif last_state:
            _LOGGER.debug("Restoring state for %s", self.unique_id)

            restored_br = last_state.attributes.get(ATTR_BRIGHTNESS)
            if isinstance(restored_br, (int, float)):
                br = int(restored_br)

            restored_eff = last_state.attributes.get(ATTR_EFFECT)
            if isinstance(restored_eff, str) and restored_eff:
                eff = restored_eff

            is_on = last_state.state == "on"

            restored_hs = last_state.attributes.get(ATTR_HS_COLOR)
            if isinstance(restored_hs, (list, tuple)) and len(restored_hs) == 2:
                rgb = color_hs_to_RGB(*restored_hs)
            else:
                restored_rgb = last_state.attributes.get(ATTR_RGB_COLOR)
                if isinstance(restored_rgb, (list, tuple)) and len(restored_rgb) == 3:
                    rgb = tuple(int(value) for value in restored_rgb)

        return br, rgb, eff, is_on

    async def _async_save_state(self) -> None:
        """Persist the current light state so it can be restored after a restart."""
        if self.hass is None:
            return

        if self._store is None:
            self._store = Store(self.hass, 1, f"{DOMAIN}/light_state")

        payload = {
            "brightness": self._attr_brightness if self._attr_brightness is not None else self._bt.strip.br,
            "rgb": list(self._attr_rgb_color or self.rgb_color),
            "effect": self._attr_effect if self._attr_effect is not None else self._bt.strip.eff,
            "is_on": self._attr_is_on if self._attr_is_on is not None else self._bt.is_on,
        }
        await self._store.async_save(payload)

    async def async_added_to_hass(self) -> None:
        """Handle entity restoration with safety defaults."""
        await super().async_added_to_hass()

        self._store = Store(self.hass, 1, f"{DOMAIN}/light_state")
        persisted_state = await self._store.async_load()
        last_state = await self.async_get_last_state()
        br, rgb, eff, is_on = self._get_restore_values(last_state, persisted_state)

        # 2. Seed the Bluetooth coordinator
        self._bt.is_on = is_on
        self._bt.strip.br = br
        self._bt.strip.r, self._bt.strip.g, self._bt.strip.b = rgb
        self._bt.strip.eff = eff

        # 3. Set the local entity attributes for the UI
        self._attr_is_on = is_on
        self._attr_brightness = br
        self._attr_rgb_color = rgb
        self._attr_hs_color = color_RGB_to_hs(*rgb)
        self._attr_effect = eff

        await self._async_save_state()

        # Update HA internal state so the UI reflects restored values immediately
        self.async_write_ha_state()

        # 4. If the light was ON, trigger a background sync to the hardware
        if is_on:
            self.hass.async_create_task(self._async_sync_restored_state(rgb, br, eff))

    async def _async_sync_restored_state(
        self, rgb: tuple[int, int, int], br: int, eff: str
    ) -> None:
        """Sync restored state to the device in the background."""
        try:
            await self._bt.update_state(
                r=rgb[0],
                g=rgb[1],
                b=rgb[2],
                br=br,
                eff=eff,
                turn_on=True,
            )
        except Exception as err:
            _LOGGER.warning("Could not sync restored state to %s: %s", self._bt.mac, err)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on."""
        rgb = kwargs.get(ATTR_RGB_COLOR)
        hs_color = kwargs.get(ATTR_HS_COLOR)
        br = kwargs.get(ATTR_BRIGHTNESS)
        eff = kwargs.get(ATTR_EFFECT)

        if hs_color is not None:
            rgb = color_hs_to_RGB(*hs_color)

        # If color wasn't picked, None is passed to update_state
        # so it keeps the current memory values.
        r, g, b = rgb if rgb is not None else (None, None, None)

        try:
            await self._bt.update_state(r=r, g=g, b=b, br=br, eff=eff, turn_on=True)
        except Exception as err:
            raise HomeAssistantError(
                f"Could not communicate with Lichaser device {self._bt.mac}"
            ) from err

        # Sync attributes
        self._attr_is_on = True
        if br is not None:
            self._attr_brightness = br
        if rgb is not None:
            self._attr_rgb_color = rgb
            self._attr_hs_color = color_RGB_to_hs(*rgb)
        if eff is not None:
            self._attr_effect = eff

        await self._async_save_state()

        _LOGGER.debug("Sending values: %s, %s, %s", r, g, b)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        try:
            await self._bt.update_state(turn_on=False)
        except Exception as err:
            raise HomeAssistantError(
                f"Could not communicate with Lichaser device {self._bt.mac}"
            ) from err

        # Update local state
        self._attr_is_on = False

        await self._async_save_state()

        self.async_write_ha_state()