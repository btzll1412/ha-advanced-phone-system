"""Sensors for the Advanced Phone System add-on.

sensor.phone_system_active_calls  - number of calls in progress (attrs: queued, max_concurrent)
sensor.phone_system_last_call     - result of the most recent finished call
                                    (answered / voicemail / no_answer / busy / failed / cancelled)
"""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from . import DOMAIN


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up sensors (loaded via discovery from the integration's async_setup)."""
    if discovery_info is None or DOMAIN not in hass.data:
        return
    coordinator = hass.data[DOMAIN]["coordinator"]
    async_add_entities([
        PhoneSystemActiveCallsSensor(coordinator),
        PhoneSystemLastCallSensor(coordinator),
    ])


class _PhoneSystemEntity(CoordinatorEntity[DataUpdateCoordinator]):
    _attr_has_entity_name = False

    @property
    def _data(self) -> dict:
        return self.coordinator.data or {}


class PhoneSystemActiveCallsSensor(_PhoneSystemEntity, SensorEntity):
    """How many outbound calls are dialling, ringing, connected or waiting to retry."""

    _attr_name = "Phone System Active Calls"
    _attr_unique_id = f"{DOMAIN}_active_calls"
    _attr_icon = "mdi:phone-in-talk"
    _attr_native_unit_of_measurement = "calls"
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        return (self._data.get("calls") or {}).get("active")

    @property
    def extra_state_attributes(self) -> dict:
        calls = self._data.get("calls") or {}
        return {
            "queued": calls.get("queued"),
            "max_concurrent": calls.get("max_concurrent"),
        }


class PhoneSystemLastCallSensor(_PhoneSystemEntity, SensorEntity):
    """Outcome of the most recently finished call."""

    _attr_name = "Phone System Last Call"
    _attr_unique_id = f"{DOMAIN}_last_call"
    _attr_icon = "mdi:phone-log"

    @property
    def _last(self) -> dict:
        return self._data.get("last_call") or {}

    @property
    def native_value(self):
        return self._last.get("result")

    @property
    def extra_state_attributes(self) -> dict:
        last = self._last
        keys = ("call_id", "tag", "phone_number", "direction", "caller_id", "amd_status",
                "attempts", "duration", "broadcast_id", "group_name", "started_at", "ended_at")
        return {key: last.get(key) for key in keys}
