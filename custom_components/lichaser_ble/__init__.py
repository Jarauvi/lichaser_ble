"""Initial setup and integration management for Lichaser BLE."""
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .bluetooth import LichaserBluetooth
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.LIGHT]

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Lichaser BLE from a config entry."""
    mac = entry.data["mac"]

    client = LichaserBluetooth(hass, mac, entry)

    # File I/O must not block the event loop
    await hass.async_add_executor_job(client.load_effects)

    try:
        await client.async_update()
    except Exception as err:
        raise ConfigEntryNotReady(
            f"Could not connect to Lichaser device at {mac}: {err}"
        ) from err

    entry.runtime_data = client

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and release the Bluetooth connection."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    client = getattr(entry, "runtime_data", None)
    if unloaded and client is not None:
        await client.disconnect()
    return unloaded


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Handle configuration migrations if the data schema changes in the future."""
    return True