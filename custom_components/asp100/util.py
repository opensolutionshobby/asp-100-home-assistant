"""Shared helpers."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util


def tz_offset_minutes(hass: HomeAssistant) -> int:  # noqa: ARG001
    """HA's configured UTC offset, for the device's TimeSync command.

    The *process* timezone is often UTC inside a container even when HA itself is
    set to something else, so ask HA rather than reading time.timezone.
    """
    offset = dt_util.now().utcoffset()
    return int(offset.total_seconds() // 60) if offset else 0
