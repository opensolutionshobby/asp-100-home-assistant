"""DataUpdateCoordinator that polls the breezer state."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .device import Asp100Device, AuthError, DeviceBusy, DeviceUnavailable
from .util import tz_offset_minutes

DEFAULT_LISTEN = 3.0  # seconds to listen for state frames on each poll

_LOGGER = logging.getLogger(__name__)


class Asp100Coordinator(DataUpdateCoordinator[dict]):
    """Polls device state and caches it for all entities."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device: Asp100Device) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {device.mac}",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.entry = entry
        self.device = device

    async def _async_update_data(self) -> dict:
        try:
            return await self.hass.async_add_executor_job(
                self.device.read_state, DEFAULT_LISTEN, tz_offset_minutes(self.hass)
            )
        except DeviceBusy as err:
            # A write is mid-session. The device is fine, so don't mark the
            # entities unavailable — keep the last state and try again next tick.
            if self.data is not None:
                _LOGGER.debug("skipping poll: %s", err)
                return self.data
            raise UpdateFailed(str(err)) from err
        except AuthError as err:
            # Device rejected the token (factory reset mints a new one). HA has no
            # reauth flow here: re-pair with tools/pair.py, then re-add the entry.
            raise UpdateFailed(f"authentication failed: {err}") from err
        except (DeviceUnavailable, OSError) as err:
            raise UpdateFailed(str(err)) from err

    async def async_send(self, func, *args) -> None:
        """Run a blocking write, then refresh state."""
        try:
            await self.hass.async_add_executor_job(func, *args)
        except (DeviceBusy, DeviceUnavailable, AuthError, OSError) as err:
            # Surface as a clean service-call failure, not a raw traceback.
            raise HomeAssistantError(f"ASP-100 {self.device.mac}: {err}") from err
        await self.async_request_refresh()
