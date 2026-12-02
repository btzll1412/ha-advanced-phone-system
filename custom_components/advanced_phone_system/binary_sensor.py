"""Binary sensor for the Advanced Phone System add-on.

binary_sensor.phone_system_sip_registered - on while the SIP trunk is registered
with the provider. Use it to get alerted when outbound calling stops working.
"""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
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
    """Set up the binary sensor (loaded via discovery from async_setup)."""
    if discovery_info is None or DOMAIN not in hass.data:
        return
    async_add_entities([PhoneSystemSipRegisteredSensor(hass.data[DOMAIN]["coordinator"])])


class PhoneSystemSipRegisteredSensor(CoordinatorEntity[DataUpdateCoordinator], BinarySensorEntity):
    """SIP trunk registration status."""

    _attr_name = "Phone System SIP Registered"
    _attr_unique_id = f"{DOMAIN}_sip_registered"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_icon = "mdi:phone-check"

    @property
    def _sip(self) -> dict:
        return (self.coordinator.data or {}).get("sip") or {}

    @property
    def is_on(self):
        registered = self._sip.get("registered")
        return None if registered is None else bool(registered)

    @property
    def extra_state_attributes(self) -> dict:
        sip = self._sip
        return {
            "trunk_enabled": sip.get("configured"),
            "reachable": sip.get("reachable"),
            "peer_status": sip.get("peer_status"),
        }
