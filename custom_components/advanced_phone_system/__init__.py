"""
Advanced Phone System integration for Home Assistant.

Talks to the Advanced Phone System add-on's REST API and provides:
  * services to place calls and broadcasts from automations
    (make_call, call_with_sensor, call_extension, create_broadcast,
    broadcast_with_sensor, create_group)
  * sensors: active calls, last call result, SIP trunk registered

Call outcomes are reported by the add-on itself as Home Assistant events:
phone_system_call_started / phone_system_call_retrying /
phone_system_call_ended / phone_system_broadcast_started /
phone_system_broadcast_completed. See the add-on documentation (DOCS.md).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import aiohttp
import voluptuous as vol

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import discovery
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

_LOGGER = logging.getLogger(__name__)

DOMAIN = "advanced_phone_system"
PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]
CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 30

# Events fired by the add-on. When one arrives the sensors refresh right away
# instead of waiting for the next poll.
ADDON_EVENTS = (
    "phone_system_call_started",
    "phone_system_call_retrying",
    "phone_system_call_ended",
    "phone_system_broadcast_started",
    "phone_system_broadcast_completed",
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema({
            vol.Optional(CONF_HOST, default="localhost"): cv.string,
            vol.Optional(CONF_PORT, default=8088): cv.port,
            # Only needed when web_auth is enabled in the add-on
            vol.Optional(CONF_USERNAME): cv.string,
            vol.Optional(CONF_PASSWORD): cv.string,
            vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
                vol.Coerce(int), vol.Range(min=5, max=3600)
            ),
        })
    },
    extra=vol.ALLOW_EXTRA,
)

# ---------------------------------------------------------------------------
# Service schemas
# ---------------------------------------------------------------------------
# Optional per-call settings shared by the call/broadcast services. Anything
# left out uses the add-on defaults (call_timing option, Call Settings toggles).
CALL_OPTIONS = {
    vol.Optional("max_ring_time"): vol.All(vol.Coerce(int), vol.Range(min=10, max=120)),
    vol.Optional("max_retries"): vol.All(vol.Coerce(int), vol.Range(min=0, max=10)),
    vol.Optional("retry_delay"): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
    vol.Optional("pre_message_delay"): vol.All(vol.Coerce(int), vol.Range(min=0, max=10)),
    vol.Optional("amd"): cv.boolean,
    vol.Optional("leave_voicemail"): cv.boolean,
    vol.Optional("tag"): cv.string,
}

CALL_SCHEMA = vol.Schema({
    vol.Required("phone_number"): cv.string,
    vol.Optional("message"): cv.string,
    vol.Optional("tts_text"): cv.string,
    vol.Optional("recording_file"): cv.string,
    vol.Optional("caller_id"): cv.string,
    **CALL_OPTIONS,
})

BROADCAST_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Optional("phone_numbers"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("group_name"): cv.string,
    vol.Optional("message"): cv.string,
    vol.Optional("tts_text"): cv.string,
    vol.Optional("recording_file"): cv.string,
    vol.Optional("caller_id"): cv.string,
    vol.Optional("concurrent_calls"): vol.All(vol.Coerce(int), vol.Range(min=1, max=20)),
    **CALL_OPTIONS,
})

TTS_CALL_SCHEMA = vol.Schema({
    vol.Required("phone_number"): cv.string,
    vol.Required("message"): cv.template,
    vol.Optional("caller_id"): cv.string,
    **CALL_OPTIONS,
})

TTS_BROADCAST_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Optional("phone_numbers"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("group_name"): cv.string,
    vol.Required("message"): cv.template,
    vol.Optional("caller_id"): cv.string,
    vol.Optional("concurrent_calls"): vol.All(vol.Coerce(int), vol.Range(min=1, max=20)),
    **CALL_OPTIONS,
})

CONTACT_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Required("phone_number"): cv.string,
})

GROUP_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Optional("contacts"): vol.All(cv.ensure_list, [CONTACT_SCHEMA]),
    vol.Optional("phone_numbers"): vol.All(cv.ensure_list, [cv.string]),  # Legacy support
    vol.Optional("caller_id"): cv.string,
})

EXTENSION_CALL_SCHEMA = vol.Schema({
    vol.Required("extension"): cv.string,
    vol.Optional("recording_file"): cv.string,
    vol.Optional("tts_text"): cv.string,
    vol.Optional("caller_id"): cv.string,
    vol.Optional("max_ring_time"): vol.All(vol.Coerce(int), vol.Range(min=10, max=120)),
    vol.Optional("max_retries"): vol.All(vol.Coerce(int), vol.Range(min=0, max=10)),
    vol.Optional("tag"): cv.string,
})


class PhoneSystemApi:
    """Small async client for the add-on REST API."""

    def __init__(self, hass: HomeAssistant, base_url: str, username: str | None, password: str | None):
        self._hass = hass
        self.base_url = base_url
        self._auth = aiohttp.BasicAuth(username, password or "") if username else None

    async def request(self, method: str, path: str, payload: dict | None = None, timeout: int = 30) -> dict:
        session = async_get_clientsession(self._hass)
        try:
            async with session.request(
                method,
                f"{self.base_url}{path}",
                json=payload,
                auth=self._auth,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status == 401:
                    raise HomeAssistantError(
                        "Phone system rejected the request (401). Web login is enabled in the "
                        "add-on - set username/password under advanced_phone_system: in configuration.yaml."
                    )
                data = await response.json(content_type=None)
                if response.status >= 400:
                    detail = data.get("detail") if isinstance(data, dict) else data
                    raise HomeAssistantError(f"Phone system error {response.status}: {detail}")
                return data if isinstance(data, dict) else {"result": data}
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Cannot reach the phone system at {self.base_url}: {err}") from err


def _without_none(data: dict) -> dict:
    return {key: value for key, value in data.items() if value is not None}


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Advanced Phone System integration."""
    conf = config.get(DOMAIN, {})
    host = conf.get(CONF_HOST, "localhost")
    port = conf.get(CONF_PORT, 8088)
    api = PhoneSystemApi(hass, f"http://{host}:{port}", conf.get(CONF_USERNAME), conf.get(CONF_PASSWORD))

    async def _fetch_status() -> dict:
        try:
            return await api.request("GET", "/api/status", timeout=15)
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=_fetch_status,
        update_interval=timedelta(seconds=conf.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
    )
    hass.data[DOMAIN] = {"api": api, "api_url": api.base_url, "coordinator": coordinator}

    # Refresh the sensors as soon as the add-on reports something.
    @callback
    def _on_addon_event(_event) -> None:
        hass.async_create_task(coordinator.async_request_refresh())

    for event_type in ADDON_EVENTS:
        hass.bus.async_listen(event_type, _on_addon_event)

    await coordinator.async_refresh()
    for platform in PLATFORMS:
        hass.async_create_task(discovery.async_load_platform(hass, platform, DOMAIN, {}, config))

    _LOGGER.info("Advanced Phone System initialized: %s", api.base_url)

    # -----------------------------------------------------------------------
    # Services
    # -----------------------------------------------------------------------
    def _call_options(data: dict) -> dict:
        return {key: data.get(key) for key in CALL_OPTIONS_KEYS}

    async def _place_call(payload: dict, call: ServiceCall):
        result = await api.request("POST", "/api/call", _without_none(payload), timeout=120)
        if result.get("status") != "success":
            raise HomeAssistantError(f"Call failed: {result.get('message', result)}")
        _LOGGER.info("Call initiated: %s", result.get("call_id"))
        hass.bus.async_fire(f"{DOMAIN}_call_initiated", {
            "call_id": result.get("call_id"),
            "phone_number": result.get("phone_number"),
            "direction": result.get("direction"),
            "tag": result.get("tag"),
            "queued": result.get("queued"),
            "timestamp": datetime.now().isoformat(),
        })
        await coordinator.async_request_refresh()
        return result if call.return_response else None

    async def _start_broadcast(payload: dict, call: ServiceCall, extra_event: dict | None = None):
        result = await api.request("POST", "/api/broadcast", _without_none(payload), timeout=120)
        _LOGGER.info("Broadcast created: %s", result.get("broadcast_id"))
        hass.bus.async_fire(f"{DOMAIN}_broadcast_started", {
            "broadcast_id": result.get("broadcast_id"),
            "name": payload.get("name"),
            "total_numbers": result.get("total_numbers"),
            "tag": payload.get("tag"),
            "timestamp": datetime.now().isoformat(),
            **(extra_event or {}),
        })
        return result if call.return_response else None

    async def make_call(call: ServiceCall):
        """Make a phone call."""
        data = call.data
        payload = {
            "phone_number": data["phone_number"],
            "caller_id": data.get("caller_id"),
            **_call_options(data),
        }
        if data.get("tts_text"):
            payload["tts_text"] = data["tts_text"]
        elif data.get("recording_file"):
            payload["recording_file"] = data["recording_file"]
        elif data.get("message"):
            payload["message"] = data["message"]
        return await _place_call(payload, call)

    async def call_with_sensor(call: ServiceCall):
        """Make a call with a templated TTS message."""
        data = call.data
        template = data["message"]
        template.hass = hass
        payload = {
            "phone_number": data["phone_number"],
            "tts_text": template.async_render(parse_result=False),
            "caller_id": data.get("caller_id"),
            **_call_options(data),
        }
        return await _place_call(payload, call)

    async def call_extension(call: ServiceCall):
        """Call an internal SIP extension and play a recording or TTS message."""
        data = call.data
        payload = {
            "phone_number": data["extension"],
            "caller_id": data.get("caller_id"),
            "max_ring_time": data.get("max_ring_time"),
            "max_retries": data.get("max_retries"),
            "tag": data.get("tag"),
        }
        if data.get("recording_file"):
            payload["recording_file"] = data["recording_file"]
        elif data.get("tts_text"):
            payload["tts_text"] = data["tts_text"]
        return await _place_call(payload, call)

    async def make_broadcast(call: ServiceCall):
        """Create a broadcast."""
        data = call.data
        payload = {
            "name": data["name"],
            "phone_numbers": data.get("phone_numbers"),
            "group_name": data.get("group_name"),
            "caller_id": data.get("caller_id"),
            "concurrent_calls": data.get("concurrent_calls"),
            **_call_options(data),
        }
        if data.get("tts_text"):
            payload["tts_text"] = data["tts_text"]
        elif data.get("recording_file"):
            payload["recording_file"] = data["recording_file"]
        elif data.get("message"):
            payload["message"] = data["message"]
        return await _start_broadcast(payload, call)

    async def broadcast_with_sensor(call: ServiceCall):
        """Create a broadcast with a templated TTS message."""
        data = call.data
        template = data["message"]
        template.hass = hass
        rendered = template.async_render(parse_result=False)
        payload = {
            "name": data["name"],
            "phone_numbers": data.get("phone_numbers"),
            "group_name": data.get("group_name"),
            "tts_text": rendered,
            "caller_id": data.get("caller_id"),
            "concurrent_calls": data.get("concurrent_calls"),
            **_call_options(data),
        }
        return await _start_broadcast(payload, call, {"rendered_message": rendered})

    async def create_group(call: ServiceCall) -> None:
        """Create a contact group."""
        data = call.data
        contact_list = list(data.get("contacts") or [])
        if not contact_list:
            # Legacy format: plain list of numbers
            contact_list = [
                {"name": f"Contact {i + 1}", "phone_number": phone}
                for i, phone in enumerate(data.get("phone_numbers") or [])
            ]
        result = await api.request("POST", "/api/groups", {
            "name": data["name"],
            "contacts": contact_list,
            "caller_id": data.get("caller_id"),
        })
        _LOGGER.info("Group created: %s", result.get("name", data["name"]))

    hass.services.async_register(DOMAIN, "make_call", make_call, schema=CALL_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "call_with_sensor", call_with_sensor, schema=TTS_CALL_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "call_extension", call_extension, schema=EXTENSION_CALL_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "create_broadcast", make_broadcast, schema=BROADCAST_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "broadcast_with_sensor", broadcast_with_sensor,
                                 schema=TTS_BROADCAST_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "create_group", create_group, schema=GROUP_SCHEMA)

    _LOGGER.info("Advanced Phone System services registered")
    return True


CALL_OPTIONS_KEYS = tuple(str(key) for key in CALL_OPTIONS)
