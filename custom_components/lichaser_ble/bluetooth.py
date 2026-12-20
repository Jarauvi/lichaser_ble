import asyncio
import logging
from pathlib import Path

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .const import CONF_EFFECTS_FILE, CONF_KEEP_CONNECTED, DEFAULT_EFFECTS_FILE, DEFAULT_KEEP_CONNECTED
from .led_strip import LedStrip

_LOGGER = logging.getLogger(__name__)

DISCONNECT_DELAY = 10


class LichaserBluetooth:
    def __init__(self, hass: HomeAssistant, mac: str, entry):
        self.hass = hass
        self.mac = mac
        self.entry = entry
        self._lock = asyncio.Lock()
        self._client: BleakClient | None = None
        self._write_char: str | None = None
        self._disconnect_timer: asyncio.TimerHandle | None = None

        self.strip = LedStrip()
        self.is_on = False

    @property
    def keep_connected(self) -> bool:
        return self.entry.options.get(CONF_KEEP_CONNECTED, DEFAULT_KEEP_CONNECTED)

    def load_effects(self) -> None:
        """Load custom effect patterns from a JSON file in the Home Assistant config dir."""
        effect_file = self.entry.options.get(CONF_EFFECTS_FILE, DEFAULT_EFFECTS_FILE)
        if not effect_file:
            return

        effect_path = Path(effect_file)
        if not effect_path.is_absolute():
            effect_path = Path(self.hass.config.path(effect_file))

        self.strip.load_effects_from_file(effect_path)

    async def _ensure_characteristics(self, client: BleakClient) -> None:
        if self._write_char is not None:
            return

        for service in client.services:
            for char in service.characteristics:
                uuid = char.uuid.lower()
                if "write" in char.properties or "write-without-response" in char.properties:
                    if any(x in uuid for x in ["ff01", "5a02", "ae01"]):
                        self._write_char = char.uuid
                        _LOGGER.info("Found Lichaser write char: %s", self._write_char)
                        return

        raise BleakError("No writable characteristic found")

    async def _get_client(self) -> BleakClient:
        """Return the current connection, establishing a new one if needed."""
        if self._client and self._client.is_connected:
            return self._client

        device = bluetooth.async_ble_device_from_address(self.hass, self.mac, connectable=True)
        if not device:
            raise BleakError(f"Device {self.mac} not found in range")

        self._client = await establish_connection(
            BleakClient, device, self.mac, disconnected_callback=self._on_disconnect
        )

        await self._ensure_characteristics(self._client)
        return self._client

    def _on_disconnect(self, client: BleakClient) -> None:
        _LOGGER.debug("Lichaser %s disconnected", self.mac)
        # A late callback from an old client must not clear a new connection
        if self._client is client:
            self._client = None
            self._write_char = None

    async def _reset_client(self) -> None:
        """Drop the current client so the next command reconnects from a clean state.

        Caller must hold self._lock.
        """
        client, self._client = self._client, None
        self._write_char = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception as err:
                _LOGGER.debug("Error disconnecting Lichaser %s: %s", self.mac, err)

    def _cancel_disconnect_timer(self) -> None:
        if self._disconnect_timer is not None:
            self._disconnect_timer.cancel()
            self._disconnect_timer = None

    def _schedule_disconnect(self) -> None:
        if not self.keep_connected:
            self._disconnect_timer = self.hass.loop.call_later(
                DISCONNECT_DELAY, self._create_disconnect_task
            )

    def _create_disconnect_task(self) -> None:
        self.hass.async_create_task(self.disconnect())

    async def _send_locked(self, packet: bytes) -> None:
        """Write a packet to the device. Caller must hold self._lock."""
        self._cancel_disconnect_timer()
        try:
            client = await self._get_client()
            await client.write_gatt_char(self._write_char, packet, response=False)
        except Exception as err:
            _LOGGER.error("Error sending to Lichaser %s: %s", self.mac, err)
            await self._reset_client()
            raise
        finally:
            self._schedule_disconnect()

    async def send_command(self, packet: bytes) -> None:
        """Send a raw packet to the hardware."""
        async with self._lock:
            await self._send_locked(packet)

    async def async_update(self) -> None:
        """Test the connection to the device at setup or restart."""
        async with self._lock:
            try:
                await self._get_client()
            except Exception:
                await self._reset_client()
                raise
            if not self.keep_connected:
                await self._reset_client()

    async def update_state(
        self,
        r: int | None = None,
        g: int | None = None,
        b: int | None = None,
        br: int | None = None,
        eff: str | None = None,
        turn_on: bool | None = None,
    ) -> None:
        """Update the strip state and send it to the device as one atomic operation."""
        async with self._lock:
            if r is not None:
                self.strip.r = r
            if g is not None:
                self.strip.g = g
            if b is not None:
                self.strip.b = b
            if br is not None:
                self.strip.br = br
            if eff is not None:
                self.strip.eff = eff
            if turn_on is not None:
                self.is_on = turn_on

            display_br = self.strip.br

            # The packet must be generated with the on/off brightness, while
            # memory keeps the user-selected brightness for the next turn-on
            self.strip.br = display_br if self.is_on else 0
            try:
                packet = self.strip.generate_packet(0x0C)
                await self._send_locked(packet)
            finally:
                self.strip.br = display_br

    async def disconnect(self) -> None:
        """Disconnect from the device and release the connection."""
        async with self._lock:
            self._cancel_disconnect_timer()
            await self._reset_client()
