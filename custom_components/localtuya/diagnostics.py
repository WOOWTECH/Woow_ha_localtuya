"""Diagnostics support for LocalTuya."""

from __future__ import annotations

import copy
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_DEVICES
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from . import HassLocalTuyaData, relay_support
from .const import (
    CONF_GATEWAY_ID,
    CONF_GATEWAYS,
    CONF_LOCAL_KEY,
    CONF_NO_CLOUD,
    CONF_RELAY_ACCOUNT,
    CONF_RELAY_TAG,
    CONF_USER_ID,
    DATA_DISCOVERY,
    DOMAIN,
)

CLOUD_DEVICES = "cloud_devices"
DEVICE_CONFIG = "device_config"
DEVICE_CLOUD_INFO = "device_cloud_info"

_LOGGER = logging.getLogger(__name__)

DATA_OBFUSCATE = {"ip": 1, "uid": 3, CONF_LOCAL_KEY: 3, "lat": 0, "lon": 0}

# Verification inputs of a relay-mode gateway: with the gateway id they are what
# proves ownership to the key broker, so they are removed, not shortened.
REDACTED = "**REDACTED**"
RELAY_REDACT = (CONF_RELAY_ACCOUNT, CONF_RELAY_TAG)


def redact_relay_strings(data: Any, entry_data: dict) -> Any:
    """Remove verification values embedded in names or discovery data, too."""
    if not relay_support.is_relay_entry(entry_data):
        return data
    secrets = {
        gateway[field]
        for gateway in entry_data.get(CONF_GATEWAYS, [])
        for field in RELAY_REDACT
        if gateway.get(field)
    }
    secrets.update(
        device[CONF_LOCAL_KEY]
        for device in entry_data.get(CONF_DEVICES, {}).values()
        if device.get(CONF_LOCAL_KEY)
    )

    def redact(value):
        if isinstance(value, dict):
            return {redact(k): redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [redact(v) for v in value]
        if isinstance(value, str):
            for secret in sorted(secrets, key=len, reverse=True):
                value = value.replace(secret, REDACTED)
        return value

    return redact(data)


def redact_gateways(gateways: list[dict]) -> list[dict]:
    """Return a copy of the relay gateways list with the verification inputs removed."""
    redacted = copy.deepcopy(gateways)
    for gateway in redacted:
        for field in RELAY_REDACT:
            if field in gateway:
                gateway[field] = REDACTED
    return redacted


def obfuscate_device_config(devices: dict) -> dict:
    """Return a copy of the configured devices with each local key obfuscated."""
    devices = copy.deepcopy(devices)
    for dev in devices.values():
        if dev.get(CONF_LOCAL_KEY):
            dev[CONF_LOCAL_KEY] = obfuscate(dev[CONF_LOCAL_KEY])
    return devices


def obfuscate_cloud_device(dev: dict) -> dict:
    """Obfuscate the private fields of a cloud/broker device record, in place."""
    for obf, obf_len in DATA_OBFUSCATE.items():
        if ob := dev.get(obf):
            dev[obf] = obfuscate(ob, obf_len, obf_len)
    return dev


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data = {}
    data = dict(entry.data)
    hass_localtuya: HassLocalTuyaData = hass.data[DOMAIN][entry.entry_id]
    tuya_api = hass_localtuya.cloud_data
    # censoring private information on integration diagnostic data
    if relay_support.is_relay_entry(entry.data):
        # Only what is held (nothing after a restart): a download asks the key
        # service nothing. Why it may be old or missing (ids cut short).
        failures = dict.fromkeys(tuya_api.pending, "no_answer_yet") | tuya_api.errors
        data["cloud_errors"] = {gw_id[:6]: code for gw_id, code in failures.items()}
        data[CONF_GATEWAYS] = redact_gateways(entry.data.get(CONF_GATEWAYS, []))
    else:
        if data.get(CONF_NO_CLOUD, True) is not True:
            await hass.async_create_task(tuya_api.async_get_devices_dps_query())
        for field in [CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_USER_ID]:
            data[field] = obfuscate(data[field])
    data[CONF_DEVICES] = obfuscate_device_config(entry.data[CONF_DEVICES])
    data[CLOUD_DEVICES] = copy.deepcopy(tuya_api.device_list)
    for dev in data[CLOUD_DEVICES].values():
        obfuscate_cloud_device(dev)
    if discovery := hass.data[DOMAIN].get(DATA_DISCOVERY):
        data["Discovered_Devices"] = discovery.devices
    return redact_relay_strings(data, entry.data)


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a device entry."""
    data = {}
    dev_id = list(device.identifiers)[0][1].split("_")[-1]
    if dev_id not in entry.data[CONF_DEVICES]:
        # A gateway device of a relay entry: only its record exists.
        gateways = [
            g for g in entry.data.get(CONF_GATEWAYS, []) if g[CONF_GATEWAY_ID] == dev_id
        ]
        data["gateway"] = redact_gateways(gateways)
        return redact_relay_strings(data, entry.data)
    data[DEVICE_CONFIG] = obfuscate_device_config(
        {dev_id: entry.data[CONF_DEVICES][dev_id]}
    )[dev_id]

    hass_localtuya: HassLocalTuyaData = hass.data[DOMAIN][entry.entry_id]
    tuya_api = hass_localtuya.cloud_data
    if dev_id in tuya_api.device_list:
        await tuya_api.async_get_device_functions(dev_id)
        data[DEVICE_CLOUD_INFO] = obfuscate_cloud_device(
            copy.deepcopy(tuya_api.device_list[dev_id])
        )

    # data["log"] = hass.data[DOMAIN][CONF_DEVICES][dev_id].logger.retrieve_log()
    if discovery := hass.data[DOMAIN].get(DATA_DISCOVERY):
        data["Discovered_Devices"] = discovery.devices.get(dev_id)
    return redact_relay_strings(data, entry.data)


def obfuscate(key, start_characters=3, end_characters=3) -> str:
    """Return obfuscated text by removing characters between [start_characters and end_characters]"""
    if start_characters <= 0 and end_characters <= 0:
        return ""
    # Showing both ends of a short value would show all of it.
    if len(key) <= (start_characters + end_characters) * 2:
        return ""

    return f"{key[0:start_characters]}...{key[-end_characters:]}"
