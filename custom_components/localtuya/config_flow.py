"""Config flow for LocalTuya integration integration."""

import asyncio
from collections import Counter
import errno
import logging
import time
import copy
import hashlib
from importlib import import_module
from functools import partial
from typing import Any

import aiohttp

import homeassistant.helpers.config_validation as cv
import homeassistant.helpers.device_registry as dr
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    SelectOptionDict,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol
from homeassistant import exceptions
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.climate.const import HVACMode
from homeassistant.components.cover import CoverDeviceClass
from homeassistant.components.humidifier import HumidifierDeviceClass
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.sensor.const import NON_NUMERIC_DEVICE_CLASSES
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.core import callback, HomeAssistant
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    AbortFlow,
    FlowResultType,
    section,
)
from homeassistant.helpers.translation import async_get_translations
from homeassistant.const import (
    CONF_BRIGHTNESS,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_COLOR_TEMP,
    CONF_DEVICE_ID,
    CONF_DEVICES,
    CONF_ENTITIES,
    CONF_FRIENDLY_NAME,
    CONF_ENTITY_CATEGORY,
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    CONF_PLATFORM,
    CONF_DEVICE_CLASS,
    CONF_REGION,
    CONF_SCAN_INTERVAL,
    CONF_SCENE,
    CONF_TEMPERATURE_UNIT,
    CONF_UNIT_OF_MEASUREMENT,
    CONF_USERNAME,
    DEGREE,
    EntityCategory,
)

from . import relay_support
from .coordinator import HassLocalTuyaData, known_protocol_version
from .core import pytuya
from .core.pytuya import TIMEOUT_CONNECT
from .core.cloud_api import TUYA_ENDPOINTS, TuyaCloudApi
from .core.relay_api import SPECS_UNAVAILABLE
from .core.helpers import (
    templates,
    get_gateway_by_deviceid,
    gen_localtuya_entities,
    find_discovered_by_ip,
    gateway_children,
    discovered_from_gateway,
    sleep_time_for_category,
    manual_dps_for_category,
    WRITE_ONLY_MARKER,
    SLEEPY_CATEGORIES,
    WRITE_ONLY_CATEGORIES,
)
from .relay_support import RelayError, is_relay_entry
from .const import (
    ATTR_UPDATED_AT,
    CONF_ADD_DEVICE,
    CONF_ADD_GATEWAY,
    CONF_ALARM_SUPPORTED_STATES,
    CONF_BRIGHTNESS_LOWER,
    CONF_BRIGHTNESS_UPPER,
    CONF_CLOUD_MODE,
    CONF_COLOR,
    CONF_CONFIGURE_CLOUD,
    CONF_DEFAULT_VALUE,
    CONF_DPS_STRINGS,
    CONF_ECO_DP,
    CONF_EDIT_DEVICE,
    CONF_ENABLE_ADD_ENTITIES,
    CONF_ENABLE_DEBUG,
    CONF_FAN_ORDERED_LIST,
    CONF_FAN_SPEED_CONTROL,
    CONF_FAN_SPEED_DP,
    CONF_FAN_SPEED_LIST,
    CONF_FAN_SPEED_MAX,
    CONF_FAN_SPEED_MIN,
    CONF_GATEWAYS,
    CONF_GATEWAY_ID,
    CONF_HUMIDIFIER_AVAILABLE_MODES,
    CONF_HUMIDIFIER_MODE_DP,
    CONF_HVAC_ACTION_SET,
    CONF_HVAC_MODE_DP,
    CONF_HVAC_MODE_SET,
    CONF_LEGACY_CLOUD,
    CONF_LOCAL_KEY,
    CONF_MANUAL_DPS,
    CONF_MODEL,
    CONF_MODES,
    CONF_MODE_DP,
    CONF_NODE_ID,
    CONF_NO_CLOUD,
    CONF_OPTIONS,
    CONF_PRESET_DP,
    CONF_PRESET_SET,
    CONF_PRODUCT_KEY,
    CONF_PRODUCT_NAME,
    CONF_PROTOCOL_VERSION,
    CONF_RELAY_ACCOUNT,
    CONF_RELAY_TAG,
    CONF_RELAY_URL,
    CONF_RESET_DPIDS,
    CONF_SCENE_VALUES,
    CONF_STATE_CLASS,
    CONF_SWING_HORIZONTAL_DP,
    CONF_SWING_HORIZONTAL_MODES,
    CONF_SWING_MODES,
    CONF_SWING_MODE_DP,
    CONF_TUYA_GWID,
    CONF_TUYA_IP,
    CONF_TUYA_VERSION,
    CONF_USER_ID,
    CLOUD_MODE_RELAY,
    DATA_DISCOVERY,
    DEFAULT_CATEGORIES,
    DEFAULT_RELAY_URL,
    DOMAIN,
    ENTITY_CATEGORY,
    PLATFORMS,
    PRODUCT_NAME,
    RELAY_UNIQUE_ID,
    SUPPORTED_PROTOCOL_VERSIONS,
    CONF_DEVICE_SLEEP_TIME,
)
from .discovery import discover

_LOGGER = logging.getLogger(__name__)

ENTRIES_VERSION = 4

PLATFORM_TO_ADD = "platform_to_add"
USE_TEMPLATE = "use_template"
TEMPLATES = "templates"
NO_ADDITIONAL_ENTITIES = "no_additional_entities"
SELECTED_DEVICE = "selected_device"
EXPORT_CONFIG = "export_config"

TUYA_CATEGORY = "category"
DEVICE_CLOUD_DATA = "device_cloud_data"

# Using list method so we can translate options.
CONFIGURE_MENU = [
    CONF_ADD_DEVICE,
    CONF_ADD_GATEWAY,
    CONF_EDIT_DEVICE,
    "gateway_key",
    CONF_CONFIGURE_CLOUD,
]

# A relay-mode entry has no cloud credentials to manage; its gateways are added
# through the relay step instead of the by-IP one.
RELAY_CONFIGURE_MENU = [
    CONF_ADD_DEVICE,
    "add_relay_gateway",
    CONF_EDIT_DEVICE,
    "gateway_key",
    "remove_relay_gateway",
]

# The four inputs per gateway. The LAN IP never leaves Home Assistant.
RELAY_GATEWAY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_GATEWAY_ID): cv.string,
        vol.Required(CONF_RELAY_ACCOUNT): cv.string,
        vol.Required(CONF_RELAY_TAG): cv.string,
        vol.Required(CONF_HOST): cv.string,
    }
)

ADD_GATEWAY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): cv.string,
        vol.Optional(CONF_TUYA_GWID, default=""): cv.string,
    }
)


def col_to_select(
    opt_list: dict | list,
    multi_select=False,
    is_dps=False,
    custom_value=False,
    translation_key=None,
) -> SelectSelector:
    """Convert collections to SelectSelectorConfig.

    With `translation_key` the frontend shows each option in the user's language
    (strings.json "selector"); the label given here is what it falls back to.
    """
    # The selector refuses a key that is present but empty.
    translated = {"translation_key": translation_key} if translation_key else {}
    if type(opt_list) == dict:
        return SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=str(v), label=k) for k, v in opt_list.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
                custom_value=custom_value,
                multiple=True if multi_select else False,
                **translated,
            )
        )
    elif type(opt_list) == list:
        # value used the same method as func available_dps_string, no spaces values.
        return SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=str(kv).split(" ")[0] if is_dps else str(kv),
                        label=str(kv),
                    )
                    for kv in opt_list
                ],
                mode=SelectSelectorMode.DROPDOWN,
                custom_value=custom_value,
                multiple=True if multi_select else False,
                **translated,
            )
        )


# A local key or a cloud secret: dots, with the browser's button to look at it.
# The form still gets the value, so sending it unchanged keeps it. "new-password":
# the browser should not fill in the login of this Home Assistant.
SECRET_TEXT = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="new-password")
)

CLOUD_CONFIGURE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_REGION, default="eu"): col_to_select(
            TUYA_ENDPOINTS, translation_key="region"
        ),
        vol.Optional(CONF_CLIENT_ID): cv.string,
        vol.Optional(CONF_CLIENT_SECRET): SECRET_TEXT,
        vol.Optional(CONF_USER_ID): cv.string,
        vol.Optional(CONF_USERNAME, default=DOMAIN): cv.string,
        vol.Required(CONF_NO_CLOUD, default=False): bool,
    }
)

DEVICE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_FRIENDLY_NAME): cv.string,
        vol.Required(CONF_HOST): cv.string,
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Required(CONF_LOCAL_KEY): SECRET_TEXT,
        vol.Required(CONF_PROTOCOL_VERSION, default="auto"): col_to_select(
            ["auto"] + sorted(SUPPORTED_PROTOCOL_VERSIONS),
            translation_key="protocol_version",
        ),
        vol.Required(CONF_ENABLE_DEBUG, default=False): bool,
        vol.Optional(CONF_SCAN_INTERVAL): int,
        vol.Optional(CONF_MANUAL_DPS): cv.string,
        vol.Optional(CONF_RESET_DPIDS): str,
        vol.Optional(CONF_DEVICE_SLEEP_TIME): int,
        vol.Optional(CONF_NODE_ID, default=None): vol.Any(None, cv.string),
    }
)

PICK_ENTITY_SCHEMA = vol.Schema(
    {
        vol.Required(PLATFORM_TO_ADD, default="switch"): col_to_select(
            PLATFORMS, translation_key="platform"
        )
    }
)


CONF_MASS_CONFIGURE = "mass_configure"
MASS_CONFIGURE_SCHEMA = {vol.Optional(CONF_MASS_CONFIGURE, default=False): bool}
# The value of the "Add Device Manually" choice in the device list.
CUSTOM_DEVICE = "..."


TEMPLATES_INFO_URL = "https://github.com/xZetsubou/hass-localtuya/discussions/13"

# hassfest rejects URLs inside translated strings, so every link the config flow
# shows is passed as a placeholder instead.
DOC_URLS = {
    "hvac_modes_url": "https://developers.home-assistant.io/docs/core/entity/climate/#hvac-modes",
    "hvac_actions_url": "https://developers.home-assistant.io/docs/core/entity/climate/#hvac-action",
    "alarm_states_url": "https://developers.home-assistant.io/docs/core/entity/alarm-control-panel/#states",
    "device_classes_url": "https://www.home-assistant.io/integrations/homeassistant/#device-class",
    "state_classes_url": "https://developers.home-assistant.io/docs/core/entity/sensor/#available-state-classes",
}


async def flow_texts(hass: HomeAssistant) -> dict[str, str]:
    """Translations of the words this module puts inside a form itself.

    Step titles and descriptions are translated by the frontend in the user's
    language. Text that only Python can compose (a list of failed devices, a
    fragment of a sentence, a selector label) is looked up here, in the Home
    Assistant system language. Missing entries keep the English of the caller.
    """
    prefix, suffix = f"component.{DOMAIN}.exceptions.", ".message"
    try:
        found = await async_get_translations(
            hass, hass.config.language, "exceptions", {DOMAIN}
        )
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug("No translations: %s", type(ex).__name__)
        return {}
    return {
        key[len(prefix) : -len(suffix)]: value
        for key, value in found.items()
        if key.startswith(prefix) and key.endswith(suffix)
    }


async def platform_name(hass: HomeAssistant, platform: str) -> str:
    """A platform's name in the Home Assistant language, for a form's text."""
    key = f"component.{DOMAIN}.selector.platform.options.{platform}"
    try:
        found = await async_get_translations(
            hass, hass.config.language, "selector", {DOMAIN}
        )
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug("No translations: %s", type(ex).__name__)
        return platform
    return found.get(key, platform)


# The platforms that offer a device class, and Home Assistant's list of them.
DEVICE_CLASSES = {
    "binary_sensor": BinarySensorDeviceClass,
    "cover": CoverDeviceClass,
    "humidifier": HumidifierDeviceClass,
    "number": NumberDeviceClass,
    "sensor": SensorDeviceClass,
    "switch": SwitchDeviceClass,
}


async def device_class_validator(hass: HomeAssistant, platform: str):
    """A device class picker with Home Assistant's own names for the classes."""
    try:
        found = await async_get_translations(
            hass, hass.config.language, "entity_component", {platform}
        )
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug("No translations: %s", type(ex).__name__)
        found = {}
    prefix = f"component.{platform}.entity_component."
    names = {
        item.value: found.get(f"{prefix}{item.value}.name", item.value)
        for item in DEVICE_CLASSES[platform]
    }
    repeated = Counter(names.values())
    options = {
        (name if repeated[name] == 1 else f"{name} ({value})"): value
        for value, name in names.items()
    }
    return vol.All(vol.Lower, col_to_select(options))


async def temperature_unit_labels(hass: HomeAssistant) -> dict[str, str]:
    """The climate unit choices; the two mixed ones are sentences to translate."""
    texts = await flow_texts(hass)
    climate = await hass.async_add_import_executor_job(
        import_module, ".climate", __package__
    )
    units = list(climate.SUPPORTED_TEMPERATURES.items())
    mixed = [
        texts.get(
            "unit_target_c_current_f",
            "Target Temperature: °C | Current Temperature °F",
        ),
        texts.get(
            "unit_current_c_target_f",
            "Current Temperature °C | Target Temperature: °F",
        ),
    ]
    return dict(zip([units[0][0], units[1][0], *mixed], [v for _, v in units]))


def failure_lines(fails: dict, texts: dict | None = None) -> list[str]:
    """One line per sub-device that could not be added, with its reason.

    Devices of the same name also get their node, as the added ones do, or the
    end of their ID when they have none.
    """
    texts = texts or {}
    # Spaces do not count: code_block() shows them all as one.
    names = {dev_id: " ".join(str(f["name"]).split()) for dev_id, f in fails.items()}
    count = Counter(names.values())
    lines = []
    for dev_id, f in fails.items():
        name = names[dev_id]
        if count[name] > 1:
            node = f.get(CONF_NODE_ID)
            mark = f"{texts.get('node', 'node')} {node}" if node else dev_id[-6:]
            name = f"{name} ({mark})"
        reason = texts.get("reason_" + f.get("reason_code", ""), f["reason"])
        lines.append(f"{name}: {reason}")
    return lines


def code_block(lines: list[str]) -> str:
    """A list for a form description; nothing at all for an empty one.

    Each line is inline code: shown as typed (a device name is not read as
    Markdown) and, unlike a fenced block, wrapped when it is long.
    """
    items = "".join(
        "\n- `" + " ".join(line.split()).replace("`", "'") + "`" for line in lines
    )
    # The blank line keeps the sentence that follows out of the last item.
    return f"{items}\n\n" if items else ""


# The browser starts listening for the end of a progress step only once it has
# got the answer that opened the step. Work that ends before that would leave the
# dialog on its spinner for good, so a progress step lasts at least this long.
PROGRESS_MIN_SECONDS = 2
# On a slower line that is still too early, and Home Assistant announces the end
# only once: until the browser has fetched the outcome, look this often (and at
# most this long) for one that started listening late, and announce it again.
ANNOUNCE_POLL_SECONDS = 0.25
ANNOUNCE_MAX_SECONDS = 600

# In hass.data: one lock per gateway address, for the setup flows.
DATA_SETUP_LOCKS = f"{DOMAIN}_setup_locks"


class RelayGatewayMixin:
    """Ask for one gateway's four inputs and onboard it; shared by the setup and options flows.

    The broker check, the LAN check and the sub-device onboarding can take
    minutes on a big hub, so they run as a background task behind a progress
    step (see LocalTuyaOptionsFlowHandler.async_step_add_gateway for why).
    """

    _gateway_task: asyncio.Task | None = None
    _gateway_result: dict | None = None
    _relay_record: dict | None = None
    _announce_task: asyncio.Task | None = None

    def _start_gateway_task(self, work):
        """Run `work` in the background, behind a progress step the browser can follow."""

        async def visible():
            await asyncio.gather(work, asyncio.sleep(PROGRESS_MIN_SECONDS))

        self._gateway_task = self.hass.async_create_task(visible())

    def _progress_done(self, next_step_id: str):
        """End the progress step, also for a browser that is not listening yet.

        Home Assistant announces it right after this returns, so whoever listens
        by now is told by that; `_announce_again` is for those who come later.
        """
        # A step also ends because Home Assistant stops, which cancels it: by then
        # background tasks have been cancelled already, and nobody would end this one.
        if not (self.hass.is_stopping or self._gateway_task.cancelled()):
            self._announce_task = self.hass.async_create_background_task(
                self._announce_again(self._announce_listeners()),
                f"{DOMAIN} progress end",
            )
        return self.async_show_progress_done(next_step_id=next_step_id)

    def _announce_listeners(self) -> int:
        return self.hass.bus.async_listeners().get(EVENT_DATA_ENTRY_FLOW_PROGRESSED, 0)

    async def _announce_again(self, listeners: int):
        """Repeat the announcement whenever somebody new listens, until it was fetched.

        Not on a timer: each announcement makes a browser that did hear the
        first one fetch the step once more.
        """
        for _ in range(int(ANNOUNCE_MAX_SECONDS / ANNOUNCE_POLL_SECONDS)):
            await asyncio.sleep(ANNOUNCE_POLL_SECONDS)
            step = self.cur_step
            if not step or step["type"] != FlowResultType.SHOW_PROGRESS_DONE:
                return
            before, listeners = listeners, self._announce_listeners()
            if listeners > before:
                self.hass.bus.async_fire(
                    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
                    {"handler": self.handler, "flow_id": self.flow_id, "refresh": True},
                )

    @callback
    def async_remove(self) -> None:
        """The dialog was closed, or the flow is finished."""
        if self._announce_task is not None:
            self._announce_task.cancel()
        super().async_remove()

    def _shown_form(self, step_id: str, user_input):
        """The form on screen, when a browser fetches it again; else None.

        A fetch comes without input (a submit has at least {}), and must neither
        clear the form's error nor count as its submit.
        """
        step = self.cur_step
        if (
            user_input is None
            and step
            and step["type"] == FlowResultType.FORM
            and step["step_id"] == step_id
        ):
            return step
        return None

    def _relay_base_url(self) -> str:
        raise NotImplementedError

    def _relay_live_devices(self) -> dict:
        """Connections that already exist (never to be duplicated); none while setting up."""
        return {}

    def _relay_gateway_form(
        self, step_id: str, user_input=None, errors=None, placeholders=None
    ):
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema_suggested_values(
                RELAY_GATEWAY_SCHEMA, **(user_input or {})
            ),
            errors=errors or {},
            # Every error string may use these; an unfilled one would show as a raw {name}.
            description_placeholders={
                "gw_id": "",
                "details": "",
                "ex": "",
                "available": "",
                **(placeholders or {}),
            },
        )

    async def _relay_gateway_step(
        self, step_id: str, result_step_id: str, user_input=None
    ):
        if self._gateway_task is not None:
            if not self._gateway_task.done():
                return self.async_show_progress(
                    step_id=step_id,
                    progress_action="onboard_gateway",
                    progress_task=self._gateway_task,
                )
            return self._progress_done(result_step_id)

        if user_input is None:
            return self._shown_form(step_id, None) or self._relay_gateway_form(step_id)

        record, error = relay_support.clean_gateway_input(user_input)
        if error:
            return self._relay_gateway_form(step_id, record, {"base": error})

        self._relay_record = record
        self._start_gateway_task(
            self._async_onboard_relay_gateway(record, self._relay_live_devices())
        )
        return self.async_show_progress(
            step_id=step_id,
            progress_action="onboard_gateway",
            progress_task=self._gateway_task,
        )

    async def _async_onboard_relay_gateway(self, record: dict, live_devices: dict):
        """Background half of the gateway step; always stores an outcome."""
        gw_id = record[CONF_GATEWAY_ID]
        try:
            self._gateway_result = await onboard_relay_gateway(
                self.hass, self._relay_base_url(), record, live_devices
            )
        except asyncio.CancelledError:
            self._gateway_result = {"error": "unknown", "gw_id": gw_id}
            raise
        except Exception as ex:  # pylint: disable=broad-except
            # Only the type: the message of a failed request is not ours to vouch for.
            _LOGGER.error("Gateway onboarding failed: %s", type(ex).__name__)
            self._gateway_result = {"error": "unknown", "gw_id": gw_id}

    def _relay_take_result(self) -> tuple[dict | None, dict]:
        """Return (result, record) once, clearing the task state for the next gateway."""
        result, self._gateway_result = self._gateway_result, None
        record, self._relay_record = self._relay_record or {}, None
        self._gateway_task = None
        return result, record

    def _relay_failure_form(self, step_id: str, result: dict | None, record: dict):
        err = (result or {}).get("error", "unknown")
        # Only the one message that names the gateway gets its id; a failed
        # verification repeats nothing about what was typed.
        placeholders = {"gw_id": result["gw_id"]} if err == "no_sub_devices" else {}
        if err == "monthly_quota":
            placeholders["available"] = result["available"]
        return self._relay_gateway_form(step_id, record, {"base": err}, placeholders)


class LocaltuyaConfigFlow(RelayGatewayMixin, ConfigFlow, domain=DOMAIN):
    """Handle a config flow for LocalTuya integration."""

    VERSION = ENTRIES_VERSION

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get options flow for this handler."""
        return LocalTuyaOptionsFlowHandler(config_entry)

    def __init__(self):
        """Initialize a new LocaltuyaConfigFlow."""
        self._relay_url = DEFAULT_RELAY_URL
        # What the relay-mode entry will hold: filled in one gateway at a time.
        self._relay_data: dict = {CONF_GATEWAYS: [], CONF_DEVICES: {}}
        self._relay_summary: dict = {}

    def _relay_base_url(self) -> str:
        return self._relay_url

    async def _async_onboard_relay_gateway(self, record: dict, live_devices: dict):
        """Wait for another setup that is still talking to this gateway.

        A page that was reloaded leaves its flow at work, and a gateway accepts
        only one to three local clients.
        """
        locks = self.hass.data.setdefault(DATA_SETUP_LOCKS, {})
        async with locks.setdefault(record[CONF_HOST], asyncio.Lock()):
            await super()._async_onboard_relay_gateway(record, live_devices)

    async def async_step_user(self, user_input=None):
        """Start with the gateway inputs, regardless of HA's deprecated advanced flag."""
        return await self.async_step_gateway(user_input)

    def _relay_gateway_form(
        self, step_id: str, user_input=None, errors=None, placeholders=None
    ):
        result = super()._relay_gateway_form(step_id, user_input, errors, placeholders)
        if not self._relay_data[CONF_GATEWAYS]:
            error = (errors or {}).get("base")
            # What answers at an address of the user's own may not be a key service.
            about_address = error in ("invalid_relay_url", "network_error") or (
                error == "upstream_error" and self._relay_url != DEFAULT_RELAY_URL
            )
            # Optional at schema level so a legacy user can select that path
            # without dummy gateway values. clean_gateway_input still requires
            # all four values when the broker path is submitted.
            schema = vol.Schema(
                {
                    **{
                        vol.Optional(str(k)): v
                        for k, v in RELAY_GATEWAY_SCHEMA.schema.items()
                    },
                    vol.Optional("advanced"): section(
                        vol.Schema(
                            {
                                vol.Optional(
                                    CONF_RELAY_URL, default=self._relay_url
                                ): cv.string,
                                vol.Optional(CONF_LEGACY_CLOUD, default=False): bool,
                            }
                        ),
                        {"collapsed": not about_address},
                    ),
                }
            )
            result["data_schema"] = schema_suggested_values(
                schema, **(user_input or {})
            )
        return result

    def _relay_entry_exists(self) -> bool:
        return any(
            is_relay_entry(entry.data) for entry in self._async_current_entries()
        )

    async def async_step_gateway(self, user_input=None):
        """Ask for one gateway's four inputs."""
        if (
            user_input is not None
            and self._gateway_task is None
            and not self._relay_data[CONF_GATEWAYS]
        ):
            advanced = user_input.get("advanced", {})
            if advanced.get(CONF_LEGACY_CLOUD):
                return await self.async_step_legacy_cloud()
            url = relay_support.normalize_relay_url(
                advanced.get(CONF_RELAY_URL) or self._relay_url
            )
            if not url:
                return self._relay_gateway_form(
                    "gateway", user_input, {"base": "invalid_relay_url"}
                )
            self._relay_url = url
        # One relay entry holds every gateway; more are added from its options.
        if not self._relay_data[CONF_GATEWAYS]:
            if self._relay_entry_exists():
                return self.async_abort(reason="relay_already_configured")
            # A reloaded or closed page leaves its flow behind until Home Assistant
            # restarts, so another flow in progress must not stop this one. The
            # first to finish creates the entry and Home Assistant ends the others
            # with this unique id; async_step_finish covers a step on its way.
            await self.async_set_unique_id(RELAY_UNIQUE_ID, raise_on_progress=False)
            self._abort_if_unique_id_configured()
        return await self._relay_gateway_step("gateway", "gateway_result", user_input)

    async def async_step_gateway_result(self, user_input=None):
        """Report what the background onboarding found, then offer another gateway."""
        result, record = self._relay_take_result()
        if result is None or "error" in result:
            if (
                self._relay_data[CONF_GATEWAYS]
                and (result or {}).get("error") == "monthly_quota"
            ):
                # Do not lose the gateways that were accepted before this one.
                self._relay_summary = {"available": result["available"]}
                return await self.async_step_gateway_quota()
            return self._relay_failure_form("gateway", result, record)

        texts = await flow_texts(self.hass)
        gw_id = record[CONF_GATEWAY_ID]
        known = {g[CONF_GATEWAY_ID] for g in self._relay_data[CONF_GATEWAYS]}
        if not result["devices"] and gw_id not in known:
            return self._relay_gateway_form(
                "gateway",
                record,
                {"base": nothing_added_error(result)},
                relay_summary_placeholders(result, texts),
            )

        self._relay_data = relay_support.merge_relay_gateway(
            self._relay_data, record, result
        )
        self._relay_summary = relay_summary_placeholders(result, texts)
        return await self.async_step_gateway_added()

    async def async_step_gateway_added(self, user_input=None):
        """Offer to add another gateway or finish. (Home Assistant needs a method per step id.)"""
        return self.async_show_menu(
            step_id="gateway_added",
            menu_options=["gateway", "finish"],
            description_placeholders=self._relay_summary,
        )

    async def async_step_gateway_quota(self, user_input=None):
        """The quota ran out before this gateway: finish with the earlier ones."""
        return self.async_show_menu(
            step_id="gateway_quota",
            menu_options=["finish"],
            description_placeholders=self._relay_summary,
        )

    async def async_step_finish(self, user_input=None):
        """Create the entry with every gateway entered so far."""
        # Home Assistant would replace an entry that has the same unique id.
        if self._relay_entry_exists():
            return self.async_abort(reason="relay_already_configured")
        data = {
            CONF_CLOUD_MODE: CLOUD_MODE_RELAY,
            CONF_RELAY_URL: self._relay_url,
            CONF_NO_CLOUD: False,
            **self._relay_data,
        }
        return self.async_create_entry(title=PRODUCT_NAME, data=data)

    async def async_step_legacy_cloud(self, user_input=None):
        """The pre-broker setup: the user's own cloud project credentials, or no cloud at all."""
        errors = {}
        placeholders = {}
        if user_input is not None:
            if user_input.get(CONF_NO_CLOUD):
                for i in [CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_USER_ID]:
                    user_input[i] = ""
                return await self._create_entry(user_input)

            if not (errors := cloud_field_errors(user_input)):
                cloud_api, res = await attempt_cloud_connection(user_input)

                if not res:
                    return await self._create_entry(user_input)
                errors["base"] = res["reason"]
                # 1004 = Secret, 1106 = USER ID, 2009 = Client ID
                if "1106" in res["msg"]:
                    res["msg"] = f"{res['msg']} Check UserID or country code!"
                if "1004" in res["msg"]:
                    res["msg"] = f"{res['msg']} Check Secret Key!"
                placeholders = {"msg": res["msg"]}

        defaults = {}
        defaults.update(user_input or {})

        return self.async_show_form(
            step_id="legacy_cloud",
            data_schema=schema_suggested_values(CLOUD_CONFIGURE_SCHEMA, **defaults),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _create_entry(self, user_input):
        """Register new entry."""
        # Set up in another window since this form was opened.
        if self._relay_entry_exists():
            return self.async_abort(reason="relay_already_configured")

        await self.async_set_unique_id(user_input.get(CONF_USER_ID))
        self._abort_if_unique_id_configured()

        user_input[CONF_DEVICES] = {}

        return self.async_create_entry(
            title=user_input.get(CONF_USERNAME),
            data=user_input,
        )

    async def async_step_import(self, user_input):
        """Handle import from YAML."""
        _LOGGER.error(
            "Configuration via YAML file is no longer supported by this integration."
        )


class LocalTuyaOptionsFlowHandler(RelayGatewayMixin, OptionsFlow):
    """Handle options flow for LocalTuya integration."""

    def __init__(self, config_entry: ConfigEntry):
        """Initialize localtuya options flow."""
        self._entry_id = config_entry.entry_id

        self.selected_device = None
        self.nodeID = None

        self.editing_device: bool = False
        self.device_data: dict = None
        self.dps_strings = []
        self.selected_platform = None
        self.discovered_devices = {}
        self.entities = []
        self.use_template = False
        self.template_device = None
        self._gateway_task: asyncio.Task | None = None
        self._gateway_result: dict | None = None
        self._relay_pending: tuple[dict, dict] | None = None
        self._remove_gateway_id: str | None = None
        self._typed_key: tuple[str, str] | None = None
        self._confirm_callback = None
        self._gateway_input: dict = {}

    def _relay_base_url(self) -> str:
        return relay_support.relay_url_of(self.config_entry.data)

    def _relay_live_devices(self) -> dict:
        return self.localtuya_data.devices

    @property
    def localtuya_data(self) -> HassLocalTuyaData:
        """The running entry; the flow ends with a message while it is reloading."""
        if (data := self.hass.data[DOMAIN].get(self._entry_id)) is None:
            raise AbortFlow("entry_not_loaded")
        return data

    @property
    def cloud_data(self) -> TuyaCloudApi:
        return self.localtuya_data.cloud_data

    async def async_step_init(self, user_input=None):
        """Manage basic options."""
        relay = is_relay_entry(self.config_entry.data)
        configure_menu = (RELAY_CONFIGURE_MENU if relay else CONFIGURE_MENU).copy()
        # Remove Reconfigure existing device option if there is no existed devices.
        if not self.config_entry.data[CONF_DEVICES]:
            configure_menu.pop(configure_menu.index(CONF_EDIT_DEVICE))
        if not relay_support.typed_key_targets(self.config_entry.data):
            configure_menu.remove("gateway_key")
        if relay and not self.config_entry.data.get(CONF_GATEWAYS):
            configure_menu.remove("remove_relay_gateway")

        if relay:
            # Ends the flow here while reloading. Nothing is asked: every home
            # shares one monthly quota, so the list waits until it is needed.
            _runtime = self.localtuya_data
        elif not self.config_entry.data.get(CONF_NO_CLOUD, True):
            self.hass.async_create_task(self.cloud_data.async_get_devices_list())

        return self.async_show_menu(step_id="init", menu_options=configure_menu)

    async def async_step_configure_cloud(self, user_input=None):
        """Handle the initial step."""
        errors = {}
        placeholders = {}
        if user_input is not None:
            username = user_input.get(CONF_USERNAME)
            if user_input.get(CONF_NO_CLOUD):
                new_data = self.config_entry.data.copy()
                new_data.update(user_input)
                for i in [CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_USER_ID]:
                    new_data[i] = ""

                return self._update_entry(new_data, new_title=username)

            if not (errors := cloud_field_errors(user_input)):
                cloud_api, res = await attempt_cloud_connection(user_input)

                if not res:
                    new_data = self.config_entry.data.copy()
                    new_data.update(user_input)
                    cloud_devs = cloud_api.device_list
                    for dev_id, dev in new_data[CONF_DEVICES].items():
                        if CONF_MODEL not in dev and dev_id in cloud_devs:
                            model = cloud_devs[dev_id].get(CONF_PRODUCT_NAME)
                            new_data[CONF_DEVICES][dev_id][CONF_MODEL] = model

                    return self._update_entry(new_data, new_title=username)

                errors["base"] = res["reason"]
                placeholders = {"msg": res["msg"]}

        defaults = self.config_entry.data.copy()
        # A field that was emptied is not sent: the stored value must not return.
        defaults.update(dict.fromkeys(errors, ""))
        defaults.update(user_input or {})
        defaults[CONF_NO_CLOUD] = False

        return self.async_show_form(
            step_id="configure_cloud",
            data_schema=schema_suggested_values(CLOUD_CONFIGURE_SCHEMA, **defaults),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_add_device(self, user_input=None):
        """Handle adding a new device."""
        # Use cache if available or fallback to manual discovery
        self.editing_device = False
        self.selected_device = None
        errors = {}
        placeholders = {"available": ""}
        if user_input is not None:
            if user_input[SELECTED_DEVICE] != CUSTOM_DEVICE:
                self.selected_device = user_input[SELECTED_DEVICE]

            if user_input.pop(CONF_MASS_CONFIGURE, False):
                # Handle auto configure all recognized devices.
                await self.cloud_data.async_get_devices_dps_query()
                devices, fails = await setup_localtuya_devices(
                    self.hass,
                    self.localtuya_data,
                    self.discovered_devices,
                    self.cloud_data.device_list,
                    log_fails=True,
                )
                if devices:
                    texts = await flow_texts(self.hass)
                    added = [dev[CONF_FRIENDLY_NAME] for dev in devices.values()]
                    return self._confirm(
                        "confirm_devices",
                        {
                            "added": str(len(devices)),
                            "added_list": code_block(added),
                            "failed": str(len(fails)),
                            "failed_list": code_block(failure_lines(fails, texts)),
                        },
                        lambda: self._update_entry(devices, CONF_DEVICES),
                    )
                if fails:
                    # Nothing to add: still say why, device by device.
                    texts = await flow_texts(self.hass)
                    return self._confirm(
                        "confirm_none_added",
                        {
                            "failed": str(len(fails)),
                            "failed_list": code_block(failure_lines(fails, texts)),
                        },
                        self.async_step_configure_device,  # on to the manual form
                    )

            return await self.async_step_configure_device()

        self.discovered_devices = {}
        data = self.hass.data.get(DOMAIN)

        if data and DATA_DISCOVERY in data:
            self.discovered_devices = data[DATA_DISCOVERY].devices
        else:
            self.discovered_devices, errors = await discover_devices()

        if is_relay_entry(self.config_entry.data):
            # Fetched now, for what was just paired in the app. A list that could
            # not be fetched looks like one without news, so say so.
            cloud_data = self.cloud_data
            if error := await relay_support.update_device_list(self.hass, cloud_data):
                errors = {"base": error, **errors}
                available_at = cloud_data.quota_available_at
                placeholders["available"] = relay_support.quota_date(available_at)

        allDevices = mergeDevicesList(
            self.discovered_devices, self.cloud_data.device_list
        )

        self.discovered_devices = allDevices
        texts = await flow_texts(self.hass)
        add_manually = texts.get("add_manually", "Add Device Manually")
        placeholders["add_manually"] = add_manually  # the text names this choice
        devices = {}
        # To avoid duplicated entities we will get all devices in every hub.
        entries = self.hass.config_entries.async_entries(DOMAIN)
        configured_Devices = []
        for entry in entries:
            for devID in entry.data.get(CONF_DEVICES, {}):
                configured_Devices.append(devID)

        for dev_id, dev in allDevices.items():
            if dev_id not in configured_Devices:
                if dev.get(CONF_NODE_ID, None) is not None:
                    devices[dev_id] = texts.get("sub_device", "Sub Device")
                else:
                    devices[dev_id] = dev.get(CONF_TUYA_IP, "")

        schema = devices_schema(
            devices, self.cloud_data.device_list, custom_label=add_manually
        )
        # Without a suggestion the browser picks the first of the list, often a
        # gateway. Only a sub-device is surely none, so without one: by hand.
        preselected = next(
            (
                option["value"]
                for option in schema.schema[SELECTED_DEVICE].config["options"]
                if allDevices.get(option["value"], {}).get(CONF_NODE_ID)
            ),
            CUSTOM_DEVICE,
        )

        return self.async_show_form(
            step_id="add_device",
            data_schema=schema_suggested_values(
                schema, **{SELECTED_DEVICE: preselected}
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_add_gateway(self, user_input=None):
        """Onboard every Zigbee/BLE sub-device of one gateway, given its LAN IP.

        A hub relays each query to a Zigbee child and answers in seconds, so a
        hub with dozens of children takes minutes to enumerate. That work runs
        as a background task behind a progress step: doing it inline held one
        HTTP request open for the whole time, and whoever gave up first (a
        proxy, the browser) cancelled the onboarding halfway through.
        """
        if is_relay_entry(self.config_entry.data):
            return await self.async_step_add_relay_gateway(user_input)

        if self._gateway_task is not None:
            if not self._gateway_task.done():
                return self.async_show_progress(
                    step_id="add_gateway",
                    progress_action="onboard_gateway",
                    progress_task=self._gateway_task,
                )
            return self._progress_done("gateway_result")

        if shown := self._shown_form("add_gateway", user_input):
            return shown
        errors = {}
        placeholders = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            gw_id = (user_input.get(CONF_TUYA_GWID) or "").strip()

            if self.config_entry.data.get(CONF_NO_CLOUD, True):
                errors["base"] = "cloud_required"
            else:
                data = self.hass.data.get(DOMAIN, {})
                discovered = (
                    data[DATA_DISCOVERY].devices if DATA_DISCOVERY in data else {}
                )
                found = find_discovered_by_ip(discovered, host)
                if found:
                    gw_id = gw_id or found.get(CONF_TUYA_GWID, "")
                if not gw_id:
                    errors["base"] = "gateway_not_discovered"

            if not errors:
                self._gateway_input = user_input
                self._start_gateway_task(
                    self._async_onboard_gateway(host, gw_id, found)
                )
                return self.async_show_progress(
                    step_id="add_gateway",
                    progress_action="onboard_gateway",
                    progress_task=self._gateway_task,
                )

        return self.async_show_form(
            step_id="add_gateway",
            data_schema=schema_suggested_values(
                ADD_GATEWAY_SCHEMA, **(user_input or {})
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_onboard_gateway(self, host: str, gw_id: str, found: dict | None):
        """Background half of add_gateway; always stores an outcome.

        Without this, a task that died or was cancelled left no result, and
        the flow reported an empty "unknown" error with nothing in the log.
        """
        try:
            await self._async_onboard_gateway_steps(host, gw_id, found)
        except asyncio.CancelledError:
            _LOGGER.warning("Gateway %s: onboarding was cancelled", host)
            self._gateway_result = {
                "error": "unknown",
                "gw_id": gw_id,
                "ex": "cancelled",
            }
            raise
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.exception("Gateway %s: onboarding failed", host)
            self._gateway_result = {"error": "unknown", "gw_id": gw_id, "ex": repr(ex)}

    async def _async_onboard_gateway_steps(
        self, host: str, gw_id: str, found: dict | None
    ):
        """Enumerate the gateway's children and validate each of them."""
        self._gateway_result = await onboard_gateway_children(
            self.hass, self.localtuya_data, host, gw_id, found
        )

    async def async_step_add_relay_gateway(self, user_input=None):
        """Add a gateway (or update one) by its four inputs, in a relay-mode entry."""
        return await self._relay_gateway_step(
            "add_relay_gateway", "relay_gateway_result", user_input
        )

    async def async_step_relay_gateway_result(self, user_input=None):
        """Report what the background onboarding found and ask to apply it."""
        result, record = self._relay_take_result()
        if result is None or "error" in result:
            return self._relay_failure_form("add_relay_gateway", result, record)

        texts = await flow_texts(self.hass)
        known = {
            g[CONF_GATEWAY_ID] for g in self.config_entry.data.get(CONF_GATEWAYS, [])
        }
        if not result["devices"] and record[CONF_GATEWAY_ID] not in known:
            own = self.config_entry.data.get(CONF_DEVICES)
            return self._relay_gateway_form(
                "add_relay_gateway",
                record,
                {"base": nothing_added_error(result, own)},
                relay_summary_placeholders(result, texts),
            )

        # Applied on confirm: nothing is written (and the entry is not reloaded) before.
        self._relay_pending = (record, result)
        return self.async_show_form(
            step_id="relay_gateway_confirm",
            description_placeholders=relay_summary_placeholders(result, texts),
        )

    async def async_step_relay_gateway_confirm(self, user_input=None):
        """Store the gateway and its new sub-devices in the entry."""
        if shown := self._shown_form("relay_gateway_confirm", user_input):
            return shown
        pending, self._relay_pending = self._relay_pending, None
        if pending is None:
            return await self.async_step_add_relay_gateway()
        record, result = pending
        return self._update_entry(
            relay_support.merge_relay_gateway(self.config_entry.data, record, result)
        )

    async def async_step_remove_relay_gateway(self, user_input=None):
        """Pick one gateway of a relay entry to remove."""
        data = self.config_entry.data
        gateways = {g[CONF_GATEWAY_ID]: g for g in data.get(CONF_GATEWAYS, [])}
        if user_input is not None and user_input.get(CONF_GATEWAY_ID) in gateways:
            self._remove_gateway_id = user_input[CONF_GATEWAY_ID]
            return await self.async_step_relay_gateway_remove()

        # Not the name from the app: it may still carry the name tag.
        options = {
            f"{gw.get(CONF_HOST)} ({gw_id})": gw_id for gw_id, gw in gateways.items()
        }
        return self.async_show_form(
            step_id="remove_relay_gateway",
            data_schema=vol.Schema(
                {vol.Required(CONF_GATEWAY_ID): col_to_select(options)}
            ),
        )

    async def async_step_relay_gateway_remove(self, user_input=None):
        """Show what goes with the gateway; remove it when submitted."""
        data = self.config_entry.data
        gw_id = self._remove_gateway_id
        gateway = next(
            (g for g in data.get(CONF_GATEWAYS, []) if g[CONF_GATEWAY_ID] == gw_id),
            None,
        )
        if gateway is None:
            return await self.async_step_remove_relay_gateway()
        members = relay_support.gateway_members(data, gw_id)

        if user_input is None:
            names = [
                data[CONF_DEVICES][dev_id].get(CONF_FRIENDLY_NAME, dev_id)
                for dev_id in members
            ]
            return self.async_show_form(
                step_id="relay_gateway_remove",
                description_placeholders={
                    "gateway": f"{gateway.get(CONF_HOST)} ({gw_id})",
                    "count": str(len(members)),
                    "details": code_block(names),
                },
            )

        # While the platforms are still loaded, so the entities leave with them;
        # storing the data then reloads the entry without this gateway.
        # The gateway's own device goes too.
        remove_from_registries(self.hass, self.config_entry.entry_id, [*members, gw_id])
        self._remove_gateway_id = None
        return self._update_entry(relay_support.remove_relay_gateway(data, gw_id))

    async def async_step_gateway_key(self, user_input=None):
        """Take a gateway's new key by hand, for when no cloud can hand it over.

        The key is tried on the gateway in the background (see add_gateway for
        why) and stored only if that worked.
        """
        if self._gateway_task is not None:
            if not self._gateway_task.done():
                return self.async_show_progress(
                    step_id="gateway_key",
                    progress_action="check_gateway_key",
                    progress_task=self._gateway_task,
                )
            return self._progress_done("gateway_key_result")

        if user_input is None:
            return self._shown_form("gateway_key", None) or self._gateway_key_form()

        choice, key = user_input[CONF_GATEWAY_ID], user_input[CONF_LOCAL_KEY].strip()
        data = self.config_entry.data
        target = relay_support.typed_key_targets(data).get(choice)
        if target is None:
            return self._gateway_key_form()
        if not is_local_key(key):
            return self._gateway_key_form(choice, "invalid_key")
        if all(
            data[CONF_DEVICES][dev_id].get(CONF_LOCAL_KEY) == key
            for dev_id in target["members"]
        ):
            return self._gateway_key_form(choice, "key_unchanged")

        self._typed_key = (choice, key)
        self._start_gateway_task(
            self._async_check_gateway_key(target, key, self._relay_live_devices())
        )
        return self.async_show_progress(
            step_id="gateway_key",
            progress_action="check_gateway_key",
            progress_task=self._gateway_task,
        )

    def _gateway_key_form(self, choice: str | None = None, error: str | None = None):
        """The form; after an error the key has to be typed again."""
        # Not the name from the app: it may still carry the name tag.
        options = {
            f"{t['host']} ({t['gateway_id']})" if t["gateway_id"] else t["host"]: value
            for value, t in relay_support.typed_key_targets(
                self.config_entry.data
            ).items()
        }
        schema = vol.Schema(
            {
                vol.Required(CONF_GATEWAY_ID): col_to_select(options),
                vol.Required(CONF_LOCAL_KEY): SECRET_TEXT,
            }
        )
        return self.async_show_form(
            step_id="gateway_key",
            data_schema=schema_suggested_values(
                schema, **({CONF_GATEWAY_ID: choice} if choice else {})
            ),
            errors={"base": error} if error else {},
            description_placeholders={"ex": ""},
        )

    async def _async_check_gateway_key(
        self, target: dict, key: str, live_devices: dict
    ):
        """Background half of gateway_key; always stores an outcome."""
        self._gateway_result = {"error": "unknown"}
        try:
            error = await typed_key_error(
                self.hass,
                live_devices,
                target,
                self.config_entry.data[CONF_DEVICES],
                key,
            )
            self._gateway_result = {"error": error} if error else {}
        except Exception as ex:  # pylint: disable=broad-except
            # Only the type: the message might repeat what was typed.
            _LOGGER.error("Checking a gateway key failed: %s", type(ex).__name__)

    async def async_step_gateway_key_result(self, user_input=None):
        """Store a key the gateway accepted, or say why it was not stored."""
        result, self._gateway_result = self._gateway_result, None
        typed, self._typed_key = self._typed_key, None
        self._gateway_task = None
        if typed is None:
            return self._gateway_key_form()
        choice, key = typed
        if result is None or "error" in result:
            return self._gateway_key_form(
                choice, (result or {}).get("error", "unknown")
            )

        # Anew: the entry may have changed while the gateway was asked.
        data = self.config_entry.data
        target = relay_support.typed_key_targets(data).get(choice)
        if target is None:
            return self._gateway_key_form(error="unknown")
        return self._update_entry(relay_support.store_typed_key(data, target, key))

    async def async_step_gateway_result(self, user_input=None):
        """Report what the background onboarding found."""
        result, self._gateway_result = self._gateway_result, None
        self._gateway_task = None

        if result is None or "error" in result:
            errors = {"base": (result or {}).get("error", "unknown")}
            return self.async_show_form(
                step_id="add_gateway",
                data_schema=schema_suggested_values(
                    ADD_GATEWAY_SCHEMA, **self._gateway_input
                ),
                errors=errors,
                description_placeholders={
                    "gw_id": (result or {}).get("gw_id", ""),
                    "ex": (result or {}).get("ex", ""),
                    "msg": (result or {}).get("msg", ""),
                },
            )

        devices, fails = result["devices"], result["fails"]
        texts = await flow_texts(self.hass)
        node = texts.get("node", "node")
        ok_lines = [
            f"{d[CONF_FRIENDLY_NAME]} ({node} {d.get(CONF_NODE_ID)})"
            for d in devices.values()
        ]
        placeholders = {
            "gateway": f"{result['gw_name']} ({result['host']})",
            "gw_id": result["gw_id"],
            "version": str(result["version"]),
            "added": str(len(devices)),
            "added_list": code_block(ok_lines),
            "failed": str(len(fails)),
            "failed_list": code_block(failure_lines(fails, texts)),
            "skipped": str(max(result["total"] - len(devices) - len(fails), 0)),
        }
        if not devices:
            return self._confirm(
                "confirm_nothing",
                placeholders,
                lambda: self.async_create_entry(title="", data={}),
            )
        return self._confirm(
            "confirm_gateway",
            placeholders,
            lambda: self._update_entry(devices, CONF_DEVICES),
        )

    def _confirm(self, step_id: str, placeholders: dict, callback_):
        """Show a summary; `callback_` gives the flow result when it is submitted."""
        self._confirm_callback = callback_
        return self.async_show_form(
            step_id=step_id, description_placeholders=placeholders
        )

    async def async_step_confirm_none_added(self, user_input=None):
        """Submit of the "add all" summary that has nothing to add."""
        return await self._confirm_callback()

    async def async_step_confirm_devices(self, user_input=None):
        """Submit of the "add all recognized devices" summary."""
        return self._confirm_callback()

    async def async_step_confirm_gateway(self, user_input=None):
        """Submit of the by-IP gateway summary."""
        return (
            self._shown_form("confirm_gateway", user_input) or self._confirm_callback()
        )

    async def async_step_confirm_nothing(self, user_input=None):
        """Submit of the by-IP gateway summary that has nothing to add."""
        return (
            self._shown_form("confirm_nothing", user_input) or self._confirm_callback()
        )

    async def async_step_edit_device(self, user_input=None):
        """Handle editing a device."""
        self.editing_device = True
        # Use cache if available or fallback to manual discovery
        errors = {}
        if user_input is not None:
            self.selected_device = user_input[SELECTED_DEVICE]
            dev_conf = self.config_entry.data[CONF_DEVICES].get(self.selected_device)
            if dev_conf is None:
                return self.async_abort(reason="device_removed")
            self.dps_strings = dev_conf.get(CONF_DPS_STRINGS, gen_dps_strings())
            # A copy: entities are added to it before anything is saved.
            self.entities = copy.deepcopy(dev_conf[CONF_ENTITIES])
            return await self.async_step_configure_device()

        texts = await flow_texts(self.hass)
        devices = {}
        for dev_id, configured_dev in self.config_entry.data[CONF_DEVICES].items():
            if configured_dev.get(CONF_NODE_ID, None):
                devices[dev_id] = texts.get("sub_device", "Sub Device")
            else:
                devices[dev_id] = configured_dev[CONF_HOST]

        return self.async_show_form(
            step_id="edit_device",
            data_schema=devices_schema(
                devices,
                self.cloud_data.device_list,
                False,
                self.config_entry.data[CONF_DEVICES],
            ),
            errors=errors,
        )

    async def async_step_device_setup_method(self, user_input=None):
        """Manage basic options."""
        DEVICE_SETUP_METHOD = [
            "auto_configure_device",
            "pick_entity_type",
            "choose_template",
        ]
        step_id = "device_setup_method"
        device = self.cloud_data.device_list.get(self.selected_device) or {}
        if device.get(SPECS_UNAVAILABLE):
            # Say it now: only the datapoint numbers from the LAN are known.
            step_id = "device_setup_method_no_specs"
        return self.async_show_menu(
            step_id=step_id,
            menu_options=DEVICE_SETUP_METHOD,
        )

    async def async_step_device_setup_method_no_specs(self, user_input=None):
        """The same menu with the cloud's reason. (A method per step id.)"""
        return await self.async_step_device_setup_method(user_input)

    async def async_step_configure_device(self, user_input=None):
        """Handle input of basic info."""
        errors = {}
        placeholders = {"wait_note": ""}
        texts = await flow_texts(self.hass)
        dev_id = self.selected_device
        cloud_devs = self.cloud_data.device_list
        if user_input is not None and not self.editing_device:
            # What the form says now: an ID or node that was corrected counts.
            dev_id = user_input[CONF_DEVICE_ID].strip() or dev_id
        stored = self.config_entry.data[CONF_DEVICES].get(dev_id)
        if self.editing_device and not self.use_template and stored is None:
            return self.async_abort(reason="device_removed")
        if user_input is not None:
            # A key that was stored or came from the cloud is not judged here, so
            # that anything else about the device can still be changed.
            known_keys = {
                source[CONF_LOCAL_KEY]
                for source in (stored, cloud_devs.get(dev_id))
                if source and source.get(CONF_LOCAL_KEY)
            }
            user_input, errors = tidy_device_input(user_input, known_keys)
            if not self.editing_device and any(
                dev_id in entry.data.get(CONF_DEVICES, {})
                for entry in self.hass.config_entries.async_entries(DOMAIN)
            ):
                # Saving would replace the name and entities it has now.
                errors[CONF_DEVICE_ID] = "device_already_added"
            if not self.editing_device and not user_input[CONF_DEVICE_ID]:
                errors[CONF_DEVICE_ID] = "device_id_required"
        if user_input is not None and not errors:
            try:
                self.device_data = user_input.copy()
                self.selected_device: str = dev_id
                if not self.editing_device:
                    self.nodeID: str = user_input.get(CONF_NODE_ID)
                if dev_id is not None:
                    if dev_id in cloud_devs:
                        self.device_data[CONF_MODEL] = cloud_devs[dev_id].get(
                            CONF_PRODUCT_NAME
                        )
                    # Pulls some of device data that aren't required from user in config_flow.
                    if device := self.discovered_devices.get(dev_id):
                        self.device_data[CONF_PRODUCT_KEY] = device.get("productKey")
                        if gateway_id := device.get(CONF_GATEWAY_ID):
                            self.device_data[CONF_GATEWAY_ID] = gateway_id

                # Handle Inputs on edit device mode.
                if self.editing_device:
                    dev_config: dict = self.config_entry.data[CONF_DEVICES].get(
                        dev_id, {}
                    )
                    if self.device_data.pop(EXPORT_CONFIG, False):
                        dev_config = self.config_entry.data[CONF_DEVICES][dev_id].copy()
                        await self.hass.async_add_executor_job(
                            templates.export_config,
                            dev_config,
                            self.device_data[CONF_FRIENDLY_NAME],
                        )
                        return self.async_create_entry(title="", data={})

                    # We will restore device details if it's already existed!
                    for res_conf in [CONF_GATEWAY_ID, CONF_MODEL, CONF_PRODUCT_KEY]:
                        if dev_config.get(res_conf):
                            self.device_data[res_conf] = dev_config.get(res_conf)

                    self.dps_strings = merge_dps_manual_strings(
                        self.device_data.get(CONF_MANUAL_DPS, ""), self.dps_strings
                    )
                    if self.device_data.pop(CONF_ENABLE_ADD_ENTITIES, False):
                        self.editing_device = False
                        user_input[CONF_DEVICE_ID] = dev_id
                        self.device_data.update(
                            {
                                CONF_DEVICE_ID: dev_id,
                                CONF_NODE_ID: self.nodeID,
                                CONF_DPS_STRINGS: self.dps_strings,
                            }
                        )
                        return await self.async_step_pick_entity_type()

                    self.device_data.update(
                        {
                            CONF_DEVICE_ID: dev_id,
                            CONF_NODE_ID: self.nodeID,
                            CONF_DPS_STRINGS: self.dps_strings,
                            CONF_ENTITIES: [],
                        }
                    )

                    if len(user_input[CONF_ENTITIES]) == 0:
                        # If user unchecked all entities.
                        return self.async_abort(reason="no_entities")

                    if user_input[CONF_ENTITIES]:
                        entity_ids = [
                            int(e.split(":")[0]) for e in user_input[CONF_ENTITIES]
                        ]
                        if self.use_template:
                            device_config = self.template_device
                        else:
                            device_config = self.config_entry.data[CONF_DEVICES][dev_id]
                        self.entities = [
                            entity
                            for entity in device_config[CONF_ENTITIES]
                            if int(entity[CONF_ID]) in entity_ids
                        ]
                        return await self.async_step_configure_entity()

                valid_data = await validate_input(self.localtuya_data, user_input)
                self.dps_strings = valid_data[CONF_DPS_STRINGS]
                # We will also get protocol version from valid date in case auto used.
                self.device_data[CONF_PROTOCOL_VERSION] = valid_data[
                    CONF_PROTOCOL_VERSION
                ]

                return await self.async_step_device_setup_method()
                # return await self.async_step_pick_entity_type()
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except EmptyDpsList as ex:
                withheld = (cloud_devs.get(self.selected_device) or {}).get(
                    SPECS_UNAVAILABLE
                )
                silent = "sub_device_silent" if self.nodeID else "empty_dps"
                if isinstance(ex, GatewayNotProven):
                    # Typed numbers would not be accepted either.
                    silent = "gateway_not_proven"
                errors["base"] = SPECS_UNAVAILABLE if withheld else silent
            except (OSError, ValueError, pytuya.parser.DecodeError) as ex:
                _LOGGER.debug("Unexpected exception: %r", ex)
                placeholders["ex"] = str(ex)
                errors["base"] = "unknown"
                if isinstance(ex, TimeoutError) or not str(ex):
                    # Not the address: that would have been CannotConnect.
                    errors["base"] = "device_no_answer"
            except Exception as ex:
                _LOGGER.debug("Unexpected exception: %s", ex)
                raise ex

        defaults = {}
        if self.editing_device:
            # If selected device exists as a config entry, load config from it
            defaults = (
                self.device_data
                if self.use_template
                else self.config_entry.data[CONF_DEVICES][dev_id].copy()
            )

            self.nodeID = defaults.get(CONF_NODE_ID, None)

            def for_device() -> str:
                # The space is added here: Hassfest allows none at the ends of a string.
                if self.nodeID:
                    return " " + texts.get(
                        "for_sub_device", "for sub-device `{device}` (node {node})"
                    ).format(device=dev_id, node=self.nodeID)
                return " " + texts.get("for_device", "for device `{device}`").format(
                    device=dev_id
                )

            placeholders["for_device"] = for_device()
            if dev_id in cloud_devs:
                cloud_local_key = cloud_devs[dev_id].get(CONF_LOCAL_KEY)
                if cloud_local_key and defaults[CONF_LOCAL_KEY] != cloud_local_key:
                    # Never the keys themselves: logs get shared.
                    _LOGGER.info("New local_key detected")
                    defaults[CONF_LOCAL_KEY] = cloud_devs[dev_id].get(CONF_LOCAL_KEY)
                    note = texts.get(
                        "new_key_note",
                        "NOTE: a new local_key has been retrieved using cloud API",
                    )
                    placeholders["for_device"] = f"{for_device()}.\n{note}"
            platform_names = {
                entity.get(CONF_PLATFORM): await platform_name(
                    self.hass, entity.get(CONF_PLATFORM)
                )
                for entity in self.entities
            }
            if errors:  # keep what was typed, to be corrected; also what was cleared
                cleared = {
                    CONF_MANUAL_DPS,
                    CONF_RESET_DPIDS,
                    CONF_SCAN_INTERVAL,
                    CONF_DEVICE_SLEEP_TIME,
                } - set(user_input)
                defaults = {k: v for k, v in defaults.items() if k not in cleared}
                defaults |= user_input
            if defaults.get(CONF_PROTOCOL_VERSION) == "auto":
                # Stored by earlier versions; this form has no such choice.
                defaults.pop(CONF_PROTOCOL_VERSION)
                if version := self._version_at(defaults[CONF_HOST]):
                    defaults[CONF_PROTOCOL_VERSION] = version
            schema = options_schema(self.entities, platform_names)
            if self.use_template:  # nothing is stored yet that could be saved as one
                schema = vol.Schema(
                    {k: v for k, v in schema.schema.items() if k != EXPORT_CONFIG}
                )
            schema = schema_suggested_values(schema, **defaults)
        else:
            # user_in will restore input if an error occurred instead of clears all fields.
            user_in = user_input or {}
            defaults[CONF_PROTOCOL_VERSION] = user_in.get(CONF_PROTOCOL_VERSION, "auto")
            defaults[CONF_HOST] = user_in.get(CONF_HOST, "")
            defaults[CONF_DEVICE_ID] = user_in.get(CONF_DEVICE_ID, "")
            defaults[CONF_LOCAL_KEY] = user_in.get(CONF_LOCAL_KEY, "")
            defaults[CONF_FRIENDLY_NAME] = user_in.get(CONF_FRIENDLY_NAME, "")
            defaults[CONF_NODE_ID] = user_in.get(CONF_NODE_ID, "")
            for optional in (
                CONF_MANUAL_DPS,
                CONF_RESET_DPIDS,
                CONF_SCAN_INTERVAL,
                CONF_DEVICE_SLEEP_TIME,
            ):
                if optional in user_in:
                    defaults[optional] = user_in[optional]

            if defaults[CONF_DEVICE_ID] in [cloud_devs, self.selected_device]:
                dev_id = defaults[CONF_DEVICE_ID]

            # After an error the form keeps what was typed: nobody would notice that
            # a key shown as dots was replaced.
            if not errors and dev_id in self.discovered_devices:
                # Insert default values from discovery and cloud if present
                device = self.discovered_devices.get(dev_id, {})
                defaults[CONF_HOST] = device.get(CONF_TUYA_IP)
                defaults[CONF_DEVICE_ID] = device.get(CONF_TUYA_GWID)
                defaults[CONF_PROTOCOL_VERSION] = device.get(CONF_TUYA_VERSION)
                defaults[CONF_NODE_ID] = device.get(CONF_NODE_ID, None)

            if not errors and dev_id in cloud_devs:
                defaults[CONF_LOCAL_KEY] = cloud_devs[dev_id].get(CONF_LOCAL_KEY)
                defaults[CONF_FRIENDLY_NAME] = cloud_devs[dev_id].get(CONF_NAME)

            schema = schema_suggested_values(DEVICE_SCHEMA, **defaults)

            placeholders["for_device"] = ""
            # Only here does sending the form connect to the device.
            placeholders["wait_note"] = "\n\n" + texts.get(
                "wait_note",
                "Submitting connects to the device to read its data points. If the device does not answer, this can take about a minute, sometimes longer; keep this window open.",
            )

        return self.async_show_form(
            step_id="configure_device",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    def _version_at(self, host: str) -> str | None:
        """The protocol version in use at this address, as far as it is known."""
        gateway = self.localtuya_data.devices.get(host)
        version = str(getattr(getattr(gateway, "_interface", None), "version", None))
        if version in SUPPORTED_PROTOCOL_VERSIONS:
            return version
        return known_protocol_version(self.hass, self.config_entry, host)

    async def async_step_auto_configure_device(self, user_input=None):
        """Handle asking which templates to use"""

        errors = {}
        placeholders = {}

        # Gather the information
        is_cloud = not self.config_entry.data.get(CONF_NO_CLOUD)
        dev_id = self.selected_device
        category = None
        node_id = self.nodeID
        device_data = self.cloud_data.device_list.get(dev_id)
        if device_data:
            category = self.cloud_data.device_list[dev_id].get(TUYA_CATEGORY, "")

        localtuya_data = {
            DEVICE_CLOUD_DATA: device_data,
            CONF_DPS_STRINGS: self.dps_strings,
            CONF_FRIENDLY_NAME: self.device_data.get(CONF_FRIENDLY_NAME),
        }

        reason = SPECS_UNAVAILABLE
        try:
            dev_data = gen_localtuya_entities(localtuya_data, category)
        except (ValueError, TypeError, KeyError, AttributeError) as ex:
            _LOGGER.debug("Malformed specifications of %s: %r", dev_id, ex)
            dev_data, reason = None, "invalid_metadata"

        # Process to add the device to localtuya HA Config.
        if dev_data:
            self.entities = dev_data
            return await self.async_step_pick_entity_type(
                {NO_ADDITIONAL_ENTITIES: True}
            )

        texts = await flow_texts(self.hass)
        if not is_cloud:
            err_msg = texts.get(
                "auto_no_cloud", "This feature requires cloud API setup for now"
            )
        elif not device_data:
            err_msg = texts.get(
                "auto_not_found",
                "Couldn't find your device in the cloud account you using",
            )
        elif reason != SPECS_UNAVAILABLE or device_data.get(SPECS_UNAVAILABLE):
            err_msg = texts.get(f"reason_{reason}", ONBOARDING_FAILURES[reason])
            err_msg = err_msg.rstrip(".。")  # the step's text ends the sentence
        elif not category:
            err_msg = texts.get(
                "auto_no_category", "Your device category isn't supported"
            )
        else:
            err_msg = texts.get(
                "auto_no_data",
                "Couldn't find the data for your device category: {category}.",
            ).format(category=category)

        placeholders = {"err_msg": err_msg}

        return self.async_show_menu(
            step_id="auto_configure_device",
            menu_options=["device_setup_method"],
            description_placeholders=placeholders,
        )

    async def async_step_pick_entity_type(self, user_input=None):
        """Handle asking if user wants to add another entity."""
        if user_input is not None:
            if user_input.get(NO_ADDITIONAL_ENTITIES):
                config = {
                    **self.device_data,
                    CONF_DPS_STRINGS: self.dps_strings,
                    CONF_ENTITIES: self.entities,
                }

                dev_id = self.device_data.get(CONF_DEVICE_ID)

                new_data = self.config_entry.data.copy()
                new_data[CONF_DEVICES].update({dev_id: config})
                return self._update_entry(new_data)

            if user_input.get(USE_TEMPLATE):
                return await self.async_step_choose_template()

            self.selected_platform = user_input[PLATFORM_TO_ADD]
            return await self.async_step_configure_entity()

        # Add a checkbox that allows bailing out from config flow if at least one
        # entity has been added
        schema = PICK_ENTITY_SCHEMA
        placeholders = {"finish_note": ""}
        if self.selected_platform is not None:
            # A ticked box wins over the type chosen above it, so leave it to the
            # user while a data point they typed themselves is not used yet.
            finish = not await self.typed_dps_left()
            schema = schema.extend(
                {vol.Required(NO_ADDITIONAL_ENTITIES, default=finish): bool}
            )
            texts = await flow_texts(self.hass)
            placeholders["finish_note"] = "\n\n" + texts.get(
                "finish_note",
                "With the box ticked, submitting saves the device and finishes without adding the type selected here; without the tick, you go on to add an entity of that type.",
            )

        return self.async_show_form(
            step_id="pick_entity_type",
            data_schema=schema,
            description_placeholders=placeholders,
        )

    async def async_step_choose_template(self, user_input=None):
        """Handle asking which templates to use"""
        errors = {}
        if user_input is not None:
            filename = user_input.get(TEMPLATES)
            try:
                _config = await self.hass.async_add_executor_job(
                    templates.import_config, filename
                )
            except (
                exceptions.HomeAssistantError,  # not YAML
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ) as ex:
                _LOGGER.warning("Template %s cannot be used: %r", filename, ex)
                errors[TEMPLATES] = "template_unusable"
        if user_input is not None and not errors:
            self.use_template = True
            dev_conf = self.device_data
            dev_conf[CONF_ENTITIES] = _config
            dev_conf[CONF_DPS_STRINGS] = self.dps_strings
            dev_conf[CONF_NODE_ID] = self.nodeID
            self.device_data = dev_conf

            self.entities = dev_conf[CONF_ENTITIES]
            self.template_device = self.device_data
            self.editing_device = True
            return await self.async_step_configure_device()
        templates_list = await self.hass.async_add_executor_job(
            templates.list_templates
        )
        schema = vol.Schema(
            {vol.Required(TEMPLATES): col_to_select(templates_list, custom_value=True)}
        )
        return self.async_show_form(
            step_id="choose_template",
            data_schema=schema_suggested_values(schema, **(user_input or {})),
            errors=errors,
            # hassfest rejects URLs inside translated strings, so the link is
            # passed as a placeholder -- the same pattern the other steps use.
            description_placeholders={"templates_info_url": TEMPLATES_INFO_URL},
        )

    async def async_step_entity(self, user_input=None):
        """Manage entity settings."""
        errors = {}
        if user_input is not None:
            entity = strip_dps_values(user_input, self.dps_strings)
            entity[CONF_ID] = self.current_entity[CONF_ID]
            entity[CONF_PLATFORM] = self.current_entity[CONF_PLATFORM]
            self.device_data[CONF_ENTITIES].append(entity)
            if len(self.entities) == len(self.device_data[CONF_ENTITIES]):
                return self._update_entry(self.device_data)

        schema = await platform_schema(
            self.hass, self.current_entity[CONF_PLATFORM], self.dps_strings, False
        )
        return self.async_show_form(
            step_id="entity",
            errors=errors,
            data_schema=schema_suggested_values(schema, **self.current_entity),
            description_placeholders={
                "id": int(self.current_entity[CONF_ID]),
                "platform": await platform_name(
                    self.hass, self.current_entity[CONF_PLATFORM]
                ),
            },
        )

    async def async_step_configure_entity(self, user_input=None):
        """Manage entity settings."""
        errors = {}
        texts = await flow_texts(self.hass)
        if user_input is not None:
            entity, errors = tidy_entity_input(
                (
                    self.current_entity[CONF_PLATFORM]
                    if self.editing_device
                    else self.selected_platform
                ),
                strip_dps_values(user_input, self.dps_strings),
            )
        if user_input is not None and not errors:
            if self.editing_device:
                entity[CONF_ID] = self.current_entity[CONF_ID]
                entity[CONF_PLATFORM] = self.current_entity[CONF_PLATFORM]
                entity[CONF_ICON] = self.current_entity.get(CONF_ICON, "")
                self.device_data[CONF_ENTITIES].append(entity)
                if len(self.entities) == len(self.device_data[CONF_ENTITIES]):
                    # finished editing device. Let's store the new config entry....
                    dev_id = self.device_data[CONF_DEVICE_ID]
                    new_data = self.config_entry.data.copy()
                    entry_id = self.config_entry.entry_id
                    # Removing the unwanted entities.
                    entitesNames = [
                        name.get(CONF_FRIENDLY_NAME)
                        for name in self.device_data[CONF_ENTITIES]
                    ]
                    ent_reg = er.async_get(self.hass)
                    reg_entities = {
                        ent.unique_id: ent.entity_id
                        for ent in er.async_entries_for_config_entry(ent_reg, entry_id)
                        if dev_id in ent.unique_id
                        and ent.original_name not in entitesNames
                    }
                    for entity_id in reg_entities.values():
                        ent_reg.async_remove(entity_id)

                    new_data[CONF_DEVICES][dev_id] = self.device_data
                    return self._update_entry(new_data)
            else:
                entity[CONF_PLATFORM] = self.selected_platform
                self.entities.append(entity)
                # new entity added. Let's check if there are more left...
                user_input = None
                if len(self.available_dps_strings()) == 0:
                    user_input = {NO_ADDITIONAL_ENTITIES: True}
                return await self.async_step_pick_entity_type(user_input)

        if self.editing_device:
            schema = await platform_schema(
                self.hass, self.current_entity[CONF_PLATFORM], self.dps_strings, False
            )
            schema = schema_suggested_values(
                schema, **(user_input if errors else self.current_entity)
            )
            placeholders = {
                "entity": texts.get("entity_with_dp", "entity with DP {dp}").format(
                    dp=int(self.current_entity[CONF_ID])
                ),
                "platform": await platform_name(
                    self.hass, self.current_entity[CONF_PLATFORM]
                ),
                **DOC_URLS,
            }
        else:
            available_dps = self.available_dps_strings()
            schema = await platform_schema(
                self.hass, self.selected_platform, available_dps
            )
            schema = schema_suggested_values(schema, **(user_input if errors else {}))
            placeholders = {
                "entity": texts.get("an_entity", "an entity"),
                "platform": await platform_name(self.hass, self.selected_platform),
                **DOC_URLS,
            }

        return self.async_show_form(
            step_id="configure_entity",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    @callback
    def _update_entry(self, new_data, target_obj="", new_title=""):
        """Update entry data and save etnry,"""
        _data = copy.deepcopy(dict(self.config_entry.data))
        if target_obj:
            _data[target_obj].update(new_data)
        else:
            _data.update(new_data)
        _data[ATTR_UPDATED_AT] = str(int(time.time() * 1000))

        self.hass.config_entries.async_update_entry(
            self.config_entry, data=_data, title=new_title or self.config_entry.title
        )
        return self.async_create_entry(title=new_title, data={})

    def available_dps_strings(self):
        """Return list of DPs use by the device's entities."""
        available_dps = []
        used_dps = [str(entity[CONF_ID]) for entity in self.entities]
        for dp_string in self.dps_strings:
            dp = dp_string.split(" ")[0]
            if dp not in used_dps:
                available_dps.append(dp_string)
        return available_dps

    async def typed_dps_left(self) -> set[str]:
        """The data points typed by hand that no entity uses yet."""
        typed = set((self.device_data.get(CONF_MANUAL_DPS) or "").split(","))
        left = typed - {"", WRITE_ONLY_MARKER}
        for entity in self.entities if left else []:
            left -= await self.hass.async_add_import_executor_job(
                dps_used_by, entity, self.dps_strings
            )
        return left

    @property
    def current_entity(self):
        """Existing configuration for entity currently being edited."""
        return self.entities[len(self.device_data[CONF_ENTITIES])]


class CannotConnect(exceptions.HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(exceptions.HomeAssistantError):
    """Error to indicate there is invalid auth."""


class EmptyDpsList(exceptions.HomeAssistantError):
    """Error to indicate no datapoints found."""


class GatewayNotProven(EmptyDpsList):
    """No datapoints of a sub-device, and its gateway has not proven the key."""


class InvalidManualDps(exceptions.HomeAssistantError):
    """The typed DP numbers contain something else."""


ONBOARDING_FAILURES = {
    "empty_dps": (
        "No data points received; operate the device once (a button on it, or the "
        "app), then try again."
    ),
    "empty_dps_offline": (
        "No data points received, and the cloud lists this device as offline; check "
        "its power or battery and that it works in the app, then try again."
    ),
    "timeout": "The device did not respond in time; check its connection and try again.",
    "cannot_connect": "Cannot connect to the device through this gateway.",
    "invalid_auth": "The device did not accept the local key.",
    "read_failed": "The device data could not be read.",
    "invalid_metadata": "The device specifications could not be mapped to entities.",
    "no_entity_mapping": "No supported entity definition matches this device's data points.",
    SPECS_UNAVAILABLE: (
        "The cloud did not provide the data points (quota used up, plan expired "
        "or cloud busy); try again later."
    ),
}


def onboarding_failure_code(error: Exception) -> str:
    """Classify a failed child without exposing an exception's payload."""
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, CannotConnect) and isinstance(error.__cause__, TimeoutError):
        return "timeout"
    if isinstance(error, GatewayNotProven) and isinstance(
        error.__cause__, TimeoutError
    ):
        # Operating the sub-device would not help: the gateway did not answer.
        return "timeout"
    if isinstance(error, EmptyDpsList):
        return "empty_dps"
    if isinstance(error, InvalidAuth):
        return "invalid_auth"
    if isinstance(error, (CannotConnect, OSError)):
        return "cannot_connect"
    return "read_failed"


async def setup_localtuya_devices(
    hass: HomeAssistant,
    localtuya_data: HassLocalTuyaData,
    discovered_devices: dict,
    devices_cloud_data: dict,
    log_fails=False,
):
    """Return a dict of configured devices ready to import into devices data."""
    # Store devices data
    devices_cfg = []
    devices = {}
    fails = {}

    def update_fails(dev_id: str, reason_code: str):
        cloud_device = devices_cloud_data[dev_id]
        # Without the data points the cloud withheld, neither of these two is
        # the device's fault (and waking it would not help).
        if reason_code in ("empty_dps", "no_entity_mapping") and cloud_device.get(
            SPECS_UNAVAILABLE
        ):
            reason_code = SPECS_UNAVAILABLE
        elif reason_code == "empty_dps" and cloud_device.get("online") is False:
            reason_code = "empty_dps_offline"
        fails[dev_id] = {
            "name": cloud_device.get(CONF_NAME, dev_id),
            CONF_NODE_ID: cloud_device.get(CONF_NODE_ID),
            "reason": ONBOARDING_FAILURES[reason_code],
            "reason_code": reason_code,
            "category": cloud_device.get("category"),
            # Cloud availability is only a hint; it does not prove LAN reachability.
            "cloud_online": cloud_device.get("online"),
        }
        if log_fails:
            device_hash = hashlib.sha256(dev_id.encode()).hexdigest()[:8]
            _LOGGER.warning(
                "Could not configure device %s: %s", device_hash, reason_code
            )

    # To avoid duplicated entities we will get all devices in every hub.
    entries = hass.config_entries.async_entries(DOMAIN)
    configured_Devices = []
    for entry in entries:
        for devID in entry.data.get(CONF_DEVICES, {}):
            configured_Devices.append(devID)

    for dev_id, data in discovered_devices.items():
        # Skip configured devices.
        if dev_id in configured_Devices:
            continue
        if dev_cloud_data := devices_cloud_data.get(dev_id):
            # Create localtuya devices data and store them into devices_config.
            device_data = {
                CONF_FRIENDLY_NAME: dev_cloud_data.get(CONF_NAME, dev_id),
                CONF_DEVICE_ID: dev_id,
                CONF_HOST: data[CONF_TUYA_IP],
                CONF_LOCAL_KEY: dev_cloud_data.get(CONF_LOCAL_KEY),
                CONF_PROTOCOL_VERSION: data[CONF_TUYA_VERSION],
                CONF_ENABLE_DEBUG: False,
                CONF_NODE_ID: dev_cloud_data.get(CONF_NODE_ID),
                CONF_MODEL: dev_cloud_data.get(CONF_MODEL),
                CONF_DEVICE_SLEEP_TIME: sleep_time_for_category(
                    dev_cloud_data.get(TUYA_CATEGORY, "")
                ),
                CONF_PRODUCT_KEY: data.get("productKey"),
            }
            if manual_dps := manual_dps_for_category(
                dev_cloud_data.get(TUYA_CATEGORY, "")
            ):
                device_data[CONF_MANUAL_DPS] = manual_dps
            # If device is sub and has Gateway ID store gatewayID
            if sub_gwid := data.get(CONF_GATEWAY_ID):
                device_data.update({CONF_GATEWAY_ID: sub_gwid})

            # Store device to device_data.
            devices_cfg.append(device_data)

    # Connect to the devices to ensure the are usable.
    # Parents in parallel; sub-devices one at a time, because they share the
    # gateway's single connection and a gateway serialises child queries.
    parents = [dev for dev in devices_cfg if not dev.get(CONF_NODE_ID)]
    children = [dev for dev in devices_cfg if dev.get(CONF_NODE_ID)]
    parent_results = await asyncio.gather(
        *(validate_input(localtuya_data, dev) for dev in parents),
        return_exceptions=True,
    )
    child_results = []
    for dev in children:
        try:
            child_results.append(await validate_input(localtuya_data, dev))
        except Exception as ex:  # pylint: disable=broad-except
            child_results.append(ex)
    devices_cfg = parents + children
    results = list(parent_results) + child_results

    # Merge test results with devices config
    for dev_cfg, result in zip(devices_cfg, results):
        dev_id = dev_cfg.get(CONF_DEVICE_ID)
        if not isinstance(result, dict):
            update_fails(dev_id, onboarding_failure_code(result))
            continue
        devices.update({dev_id: {**dev_cfg, **result}})

    # Configure entities.
    for dev_id, dev_data in copy.deepcopy(devices).items():
        category = devices_cloud_data[dev_id].get("category")
        dev_data[DEVICE_CLOUD_DATA] = devices_cloud_data[dev_id]
        dev_entites = None  # must not carry over from the previous device
        if category and (dps_strings := dev_data.get(CONF_DPS_STRINGS, False)):
            try:
                dev_entites = gen_localtuya_entities(dev_data, category)
            except (ValueError, TypeError, KeyError, AttributeError):
                # A malformed product spec must not discard healthy siblings.
                devices.pop(dev_id)
                update_fails(dev_id, "invalid_metadata")
                continue

        # Configure entities fails
        if not dev_entites:
            devices.pop(dev_id)
            update_fails(dev_id, "no_entity_mapping")
            continue

        # Add configured entities
        devices[dev_id].update({CONF_ENTITIES: dev_entites})

    return devices, fails


async def discover_devices() -> tuple[dict[str, dict], dict[str, str]]:
    """Start discovering Tuya devices within the network"""
    errors = {}
    discovered_devices = {}
    try:
        discovered_devices = await discover()
    except OSError as ex:
        if ex.errno == errno.EADDRINUSE:
            errors["base"] = "address_in_use"
        else:
            errors["base"] = "discovery_failed"
    except Exception as ex:
        _LOGGER.exception("discovery failed: %s", ex)
        errors["base"] = "discovery_failed"
    return discovered_devices, errors


def devices_schema(
    discovered_devices,
    cloud_devices_list,
    add_custom_device=True,
    existed_devices={},
    custom_label="Add Device Manually",
):
    """Create schema for devices step."""
    known_devices = {}
    devices = {}
    rows = []
    for dev_id, dev_host in discovered_devices.items():
        dev_name = dev_id
        # when editing devices get INFOS from stored!.
        if not add_custom_device and dev_id in existed_devices.keys():
            dev_name = existed_devices[dev_id].get(CONF_FRIENDLY_NAME, dev_id)
        elif dev_id in cloud_devices_list.keys():
            dev_name = cloud_devices_list[dev_id][CONF_NAME]

            rows.append((known_devices, f"{dev_name} ({dev_host})", dev_id))
            continue

        rows.append((devices, f"{dev_name} ({dev_host})", dev_id))

    labels = Counter(label for _, label, _ in rows)
    for group, label, dev_id in rows:
        if labels[label] > 1:
            # The same name twice: the end of the ID tells them apart, or all of it.
            short = f"{label} {dev_id[-6:]}"
            taken = short in known_devices or short in devices
            label = f"{label} {dev_id}" if taken else short
        group[label] = dev_id

    known_devices = dict(sorted(known_devices.items()))
    devices = {**known_devices, **devices}
    if add_custom_device:
        devices[custom_label] = CUSTOM_DEVICE
    else:  # Sort devices in edit mode.
        devices = dict(sorted(devices.items()))

    schema = vol.Schema(
        {
            vol.Required(SELECTED_DEVICE): col_to_select(devices),
        }
    )

    return schema.extend(MASS_CONFIGURE_SCHEMA) if known_devices else schema


def mergeDevicesList(localList: dict, cloudList: dict, addSubDevices=True) -> dict:
    """Merge CloudDevices with Discovered LocalDevices (in specific ways)!"""
    # try Get SubDevices.
    newList = localList.copy()
    for _devID, _devData in cloudList.items():
        try:
            is_online = _devData.get("online", None)
            sub_device = _devData.get(CONF_NODE_ID, False)
            # We skip offline devices and already merged devices.
            if not is_online or _devID in localList:
                continue
            # Make sure the device isn't already in localList.
            if addSubDevices and sub_device:
                # infrared are ir remote sub-devices
                if _devData.get(TUYA_CATEGORY, "").startswith("infrared"):
                    continue

                gateway = get_gateway_by_deviceid(_devID, cloudList)
                local_gw = localList.get(gateway.id)
                if local_gw:
                    # Create a data for sub_device [cloud and local gateway] to merge it with discovered devices.
                    dev_data = {
                        _devID: {
                            CONF_TUYA_IP: local_gw.get(CONF_TUYA_IP),
                            CONF_TUYA_GWID: _devID,
                            CONF_TUYA_VERSION: local_gw.get(CONF_TUYA_VERSION, "auto"),
                            CONF_NODE_ID: _devData.get(CONF_NODE_ID, None),
                            CONF_GATEWAY_ID: local_gw.get(CONF_TUYA_GWID),
                        }
                    }
                    newList.update(dev_data)
        except Exception as ex:
            _LOGGER.debug(f"An error occurred while trying to pull sub-devices {ex}")
            continue
    return newList


def options_schema(entities, platform_names: dict | None = None):
    """Create schema for options."""
    entity_names = [
        f"{entity[CONF_ID]}: {entity[CONF_FRIENDLY_NAME]}" for entity in entities
    ]
    # An entity without a name of its own is listed by its platform, not "None".
    labels = {
        value: (
            value
            if entity[CONF_FRIENDLY_NAME]
            else f"{entity[CONF_ID]}: "
            + (platform_names or {}).get(
                entity.get(CONF_PLATFORM), entity.get(CONF_PLATFORM, "")
            )
        )
        for value, entity in zip(entity_names, entities)
    }
    return vol.Schema(
        {
            vol.Required(CONF_FRIENDLY_NAME): cv.string,
            vol.Required(CONF_HOST): cv.string,
            vol.Required(CONF_LOCAL_KEY): SECRET_TEXT,
            vol.Required(CONF_PROTOCOL_VERSION, default="3.3"): col_to_select(
                sorted(SUPPORTED_PROTOCOL_VERSIONS)
            ),
            vol.Required(CONF_ENABLE_DEBUG, default=False): bool,
            vol.Optional(CONF_SCAN_INTERVAL): int,
            vol.Optional(CONF_MANUAL_DPS): cv.string,
            vol.Optional(CONF_RESET_DPIDS): cv.string,
            vol.Optional(CONF_DEVICE_SLEEP_TIME): int,
            vol.Required(
                CONF_ENTITIES, description={"suggested_value": entity_names}
            ): cv.multi_select(labels),
            # col_to_select(entity_names, multi_select=True)
            vol.Required(CONF_ENABLE_ADD_ENTITIES, default=False): bool,
            vol.Optional(EXPORT_CONFIG, default=False): bool,
        }
    )


def schema_suggested_values(schema: vol.Schema, **defaults):
    """Returns a copy of the schema with suggested values added to field descriptions."""
    new_schema = {}
    for field, field_type in schema.schema.items():
        new_field = copy.copy(field)

        # We don't want to overwrite existing suggested values.
        if field.schema in defaults and (
            not field.description or "suggested_value" not in field.description
        ):
            new_field.description = {"suggested_value": defaults[field]}

        new_schema[new_field] = field_type
    return vol.Schema(new_schema)


def dps_string_list(dps_data: dict[str, dict], cloud_dp_codes: dict[str, dict]) -> list:
    """Return list of friendly DPS values."""
    strs = []

    # Merge DPs that found through cloud with local.
    for dp, func in cloud_dp_codes.items():
        # Default Manual dp value is -1, we will replace it if it in cloud.
        if dp not in dps_data or dps_data.get(dp) == -1:
            value = func.get("value", "")
            dps_data[dp] = f"{value}, cloud pull"

    for dp, value in dps_data.items():
        if (dp_data := cloud_dp_codes.get(dp)) and (code := dp_data.get("code")):
            strs.append(f"{dp} ( code: {code} , value: {value} )")
        else:
            strs.append(f"{dp} ( value: {value} )")

    return sorted(strs, key=lambda i: int(i.split()[0]))


def gen_dps_strings():
    """Generate list of DPS values."""
    return [f"{dp} (value: ?)" for dp in range(1, 256)]


def strip_dps_values(user_input, dps_strings):
    """Remove values and keep only index for DPS config items."""
    stripped = {}
    for field, value in user_input.items():
        if value in dps_strings:
            stripped[field] = int(user_input[field].split(" ")[0])
        else:
            stripped[field] = user_input[field]
    return stripped


# The fields with one "key: value" per line, by platform.
KEY_VALUE_FIELDS = {
    "alarm_control_panel": (CONF_ALARM_SUPPORTED_STATES,),
    "climate": (
        CONF_HVAC_MODE_SET,
        CONF_HVAC_ACTION_SET,
        CONF_PRESET_SET,
        CONF_FAN_SPEED_LIST,
        CONF_SWING_MODES,
        CONF_SWING_HORIZONTAL_MODES,
    ),
    "humidifier": (CONF_HUMIDIFIER_AVAILABLE_MODES,),
    "light": (CONF_SCENE_VALUES,),
    "select": (CONF_OPTIONS,),
    "water_heater": (CONF_MODES,),
}

# The digits and separators a Chinese input method types.
_TYPED_DPS = str.maketrans("０１２３４５６７８９，、；;", "0123456789,,,,")
MAX_DP_DIGITS = 9


def parse_manual_dps(text: str | None) -> str:
    """Typed DP numbers as "1,2": no empty parts, no repeats, "" for none."""
    parts = [part.strip() for part in (text or "").translate(_TYPED_DPS).split(",")]
    parts = [part for part in parts if part]
    if not all(part.isascii() and part.isdigit() for part in parts):
        raise InvalidManualDps
    parts = [part.lstrip("0") or "0" for part in parts]
    # Digits only, but no DP number: Python refuses int() of 4301 digits or more.
    if any(len(part) > MAX_DP_DIGITS for part in parts):
        raise InvalidManualDps
    return ",".join(dict.fromkeys(parts))


def tidy_device_input(user_input: dict, known_keys: set) -> tuple[dict, dict]:
    """The connection form without stray spaces, and its errors by field.

    `known_keys` are accepted whatever their length.
    """
    user_input, errors = dict(user_input), {}
    for field in (CONF_HOST, CONF_DEVICE_ID, CONF_NODE_ID):
        if isinstance(user_input.get(field), str):
            user_input[field] = user_input[field].strip()
    typed_key = user_input[CONF_LOCAL_KEY]
    key = typed_key.strip()
    if is_local_key(key) or typed_key not in known_keys:
        user_input[CONF_LOCAL_KEY] = key
        if not is_local_key(key) and key not in known_keys:
            errors[CONF_LOCAL_KEY] = "invalid_key"
    for field in (CONF_MANUAL_DPS, CONF_RESET_DPIDS):
        try:
            numbers = parse_manual_dps(user_input.get(field))
        except InvalidManualDps:
            errors[field] = "manual_dps_invalid"
            continue
        user_input[field] = numbers
        if not numbers:
            user_input.pop(field)
    return user_input, errors


def tidy_entity_input(platform: str, entity: dict) -> tuple[dict, dict]:
    """The settings of an entity with empty values tidied, and errors by field.

    Refused is what keeps the entity from loading (the platform's constructor or
    Home Assistant raises) or from ever showing a state; the rest is accepted.
    """
    entity, errors = dict(entity), {}

    def lines(field: str, text_works: bool = False, reverse: bool = False):
        """`field` holds "key: value" lines, or "a,b" where `text_works`."""
        value = entity.get(field)
        if isinstance(value, dict):
            # Looked up by value: a list or lines within a line cannot be.
            nested = any(isinstance(v, (dict, list)) for v in value.values())
            if not (reverse and nested):
                return
        elif not value or (text_works and isinstance(value, str)):
            return
        errors[field] = "key_value_lines"

    for field in KEY_VALUE_FIELDS.get(platform, ()):
        if field in entity and not entity[field]:
            entity[field] = {}

    match platform:
        case "alarm_control_panel":
            lines(CONF_ALARM_SUPPORTED_STATES, text_works=True, reverse=True)

        case "climate":
            lines(CONF_HVAC_MODE_SET, reverse=True)
            lines(CONF_HVAC_ACTION_SET, reverse=True)
            preset_dp = entity.get(CONF_PRESET_DP)
            # Modes Home Assistant does not know are added to the presets.
            modes = entity.get(CONF_HVAC_MODE_SET)
            adds_presets = (
                (not preset_dp or preset_dp == entity.get(CONF_HVAC_MODE_DP))
                and isinstance(modes, dict)
                and any(str(mode).lower() not in HVACMode for mode in modes)
            )
            if preset_dp or entity.get(CONF_ECO_DP) or adds_presets:
                lines(CONF_PRESET_SET, text_works=not adds_presets)
            for dp, field in (
                (CONF_FAN_SPEED_DP, CONF_FAN_SPEED_LIST),
                (CONF_SWING_MODE_DP, CONF_SWING_MODES),
                (CONF_SWING_HORIZONTAL_DP, CONF_SWING_HORIZONTAL_MODES),
            ):
                if entity.get(dp):
                    lines(field, text_works=True)

        case "fan":
            speeds = entity.get(CONF_FAN_ORDERED_LIST) or ""
            if entity.get(CONF_FAN_SPEED_CONTROL) and "," not in speeds:
                # No speed at all is a division by zero.
                if entity[CONF_FAN_SPEED_MAX] == entity[CONF_FAN_SPEED_MIN] - 1:
                    errors[CONF_FAN_SPEED_MAX] = "max_not_above_min"

        case "humidifier":
            mode_dp = entity.get(CONF_HUMIDIFIER_MODE_DP)
            lines(CONF_HUMIDIFIER_AVAILABLE_MODES, text_works=not mode_dp)

        case "light":
            if entity.get(CONF_SCENE):
                lines(CONF_SCENE_VALUES, reverse=True)
            if any(map(entity.get, (CONF_BRIGHTNESS, CONF_COLOR, CONF_COLOR_TEMP))):
                if entity[CONF_BRIGHTNESS_UPPER] == entity[CONF_BRIGHTNESS_LOWER]:
                    errors[CONF_BRIGHTNESS_UPPER] = "max_not_above_min"

        case "number":
            default = entity.get(CONF_DEFAULT_VALUE)
            if isinstance(default, str) and not default.strip():
                entity.pop(CONF_DEFAULT_VALUE)
            elif default is not None:
                try:
                    int(float(default))
                except (ValueError, OverflowError):
                    errors[CONF_DEFAULT_VALUE] = "not_a_number"

        case "water_heater":
            if entity.get(CONF_MODE_DP):
                lines(CONF_MODES, text_works=True)

    if platform in ("sensor", "binary_sensor"):
        if entity.get(CONF_ENTITY_CATEGORY) == EntityCategory.CONFIG:
            errors[CONF_ENTITY_CATEGORY] = "sensor_not_configuration"
    if platform == "sensor":
        unit = entity.get(CONF_UNIT_OF_MEASUREMENT)
        device_class = entity.get(CONF_DEVICE_CLASS)
        if device_class == SensorDeviceClass.ENUM:
            if unit:
                errors[CONF_UNIT_OF_MEASUREMENT] = "unit_without_number"
        elif device_class in NON_NUMERIC_DEVICE_CLASSES:
            # They need a date object; a data point is a number or a text.
            errors[CONF_DEVICE_CLASS] = "device_class_needs_date"
        elif entity.get(CONF_STATE_CLASS) == "measurement_angle" and unit != DEGREE:
            # By its value: Home Assistant 2025.1 does not have this state class.
            errors[CONF_UNIT_OF_MEASUREMENT] = "angle_needs_degree"
    return entity, errors


def is_local_key(key: str) -> bool:
    """Whether this can be a local key: 16 characters, none of them full-width."""
    return len(key) == 16 and key.isascii() and key.isprintable()


def merge_dps_manual_strings(manual_dps: list, dps_strings: list):
    """Split manual_dps by comma and assign -1 as default value. Return merged with dps string."""
    manual_list = []
    avaliable_dps = [dp.split(" ")[0] for dp in dps_strings]

    for dp in manual_dps.split(","):
        dp = dp.strip()
        if dp.isdigit() and dp not in avaliable_dps and dp != "0":
            manual_list.append(f"{dp} ( value: -1 )")

    return sorted(dps_strings + manual_list, key=lambda i: int(i.split(" ")[0]))


async def entity_category_options(hass: HomeAssistant) -> dict:
    """ENTITY_CATEGORY with translated labels; the stored values do not change."""
    texts = await flow_texts(hass)
    return {
        texts.get(f"category_{label.lower()}", label): value
        for label, value in ENTITY_CATEGORY.items()
    }


async def platform_schema(
    hass: HomeAssistant, platform, dps_strings, allow_id=True, yaml=False
):
    """Generate input validation schema for a platform."""
    # decide default value of device by platform.
    schema = {}
    if yaml:
        # In YAML mode we force the specified platform to match flow schema
        schema[vol.Required(CONF_PLATFORM)] = col_to_select([platform])
    if allow_id:
        schema[vol.Required(CONF_ID)] = col_to_select(dps_strings, is_dps=True)
    schema[vol.Optional(CONF_FRIENDLY_NAME, default="")] = vol.Any(None, cv.string)
    schema[
        vol.Required(CONF_ENTITY_CATEGORY, default=str(default_category(platform)))
    ] = col_to_select(await entity_category_options(hass))

    plat_schema = await hass.async_add_import_executor_job(
        flow_schema, platform, dps_strings
    )

    # What only the Home Assistant language can fill in (flow_schema is sync).
    # Assigning by key keeps the field, its default and its place in the form.
    if CONF_DEVICE_CLASS in plat_schema:
        plat_schema[CONF_DEVICE_CLASS] = await device_class_validator(hass, platform)
    if platform == "climate":
        plat_schema[CONF_TEMPERATURE_UNIT] = col_to_select(
            await temperature_unit_labels(hass)
        )

    return vol.Schema(schema).extend(plat_schema)


def default_category(_platform):
    """Auto Select default category depends on the platform."""
    if any(_platform in i for i in DEFAULT_CATEGORIES["CONTROL"]):
        return None
    elif any(_platform in i for i in DEFAULT_CATEGORIES["CONFIG"]):
        return EntityCategory.CONFIG
    elif any(_platform in i for i in DEFAULT_CATEGORIES["DIAGNOSTIC"]):
        return EntityCategory.DIAGNOSTIC
    else:
        return None


def flow_schema(platform, dps_strings):
    """Return flow schema for a specific platform."""
    integration_module = ".".join(__name__.split(".")[:-1])
    return import_module("." + platform, integration_module).flow_schema(dps_strings)


def dps_used_by(entity: dict, dps_strings: list) -> set[str]:
    """The DP numbers an entity refers to: its own and those in its DP fields."""
    offered = col_to_select(dps_strings, is_dps=True).config["options"]
    fields = [CONF_ID] + [
        str(key)
        for key, field in flow_schema(entity[CONF_PLATFORM], dps_strings).items()
        if getattr(field, "config", {}).get("options") == offered
    ]
    return {str(entity[field]) for field in fields if field in entity}


GATEWAY_CONNECT_ATTEMPTS = 4
GATEWAY_CONNECT_RETRY_DELAY = 1.5
# Tuya Zigbee/BLE gateways speak 3.3 or later. Newest first: 3.5 and 3.4 are
# confirmed by a session-key handshake, which only the right version and key
# complete; 3.3 has no handshake, so it is only tried once those have failed.
GATEWAY_PROBE_VERSIONS = ("3.5", "3.4", "3.3")


async def verify_gateway_protocol(iface, version: str) -> bool:
    """Return whether an open connection really speaks `version`.

    A TCP connect succeeds whatever the version, so it proves nothing. On 3.4+
    the first exchange negotiates a session key; the reply to the query itself
    is optional (some hubs ignore it), the negotiated key is the proof. On 3.3
    a heartbeat ACK proves the gateway parsed a 3.3 frame: 3.4 and 3.5 hubs
    discard those.
    """
    try:
        if float(version) >= 3.4:
            await iface.subdevices_query()
        else:
            await iface.heartbeat()
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug("Protocol %s probe: %s", version, ex)
        if float(version) < 3.4:
            return False
    if not iface.is_connected:
        return False
    if float(version) >= 3.4:
        return iface.local_key != iface.real_local_key
    return True


class GatewaySession:
    """One LAN connection to a gateway, shared by every sub-device validation.

    Registered under the gateway IP in the entry runtime so validate_input()
    picks it up instead of opening a socket per child. Tuya gateways accept
    1 to 3 local clients: validating 50 children with 50 sockets would reset
    the gateway (and, on a Matter bridge, every device behind it).
    """

    def __init__(self, entry_runtime: HassLocalTuyaData, host: str):
        self._runtime = entry_runtime
        self.host = host
        self._interface = None
        self._registered = False

    @property
    def connected(self):
        return bool(self._interface and self._interface.is_connected)

    @property
    def is_connecting(self):
        return False

    async def open(self, gw_id: str, local_key: str, version: str, enable_debug=False):
        """Open the shared session, retrying a refused first attempt.

        A hub that has had no LAN client for a while answers the first
        connect with EHOSTUNREACH and accepts the next one (observed on a
        Zemismart M1). Giving up there is expensive: every sub-device then
        opens a socket of its own, which is slow and hammers the hub.
        """
        if self._runtime.devices.get(self.host):
            return self  # a real TuyaDevice already holds the connection
        versions = [version] if version != "auto" else list(GATEWAY_PROBE_VERSIONS)
        for attempt in range(1, GATEWAY_CONNECT_ATTEMPTS + 1):
            for ver in versions:
                try:
                    async with asyncio.timeout(TIMEOUT_CONNECT + 2):
                        iface = await pytuya.connect(
                            self.host, gw_id, local_key, float(ver), enable_debug
                        )
                except Exception as ex:  # pylint: disable=broad-except
                    _LOGGER.info(
                        "Gateway %s: connect on %s failed (attempt %s): %s",
                        self.host,
                        ver,
                        attempt,
                        ex,
                    )
                    continue
                try:
                    speaks = await verify_gateway_protocol(iface, ver)
                except asyncio.CancelledError:  # the dialog was closed
                    await iface.close()
                    raise
                if not speaks:
                    await iface.close()
                    _LOGGER.info(
                        "Gateway %s: does not speak protocol %s", self.host, ver
                    )
                    continue
                _LOGGER.info(
                    "Gateway %s: shared session on protocol %s", self.host, ver
                )
                self._interface = iface
                self._runtime.devices[self.host] = self
                self._registered = True
                return self
            await asyncio.sleep(GATEWAY_CONNECT_RETRY_DELAY * attempt)
        _LOGGER.warning(
            "Gateway %s: no shared session; each sub-device will connect on its own",
            self.host,
        )
        return self

    async def close(self):
        if self._registered and self._runtime.devices.get(self.host) is self:
            self._runtime.devices.pop(self.host, None)
        self._registered = False
        if self._interface:
            await self._interface.close()
            self._interface = None


LIVE_GATEWAY_WAIT = 90
DETECT_TIMEOUT = 5  # to connect and read the data points, per protocol version


async def wait_for_live_connection(device, timeout: float) -> bool:
    """Wait until a running gateway connection is up again; True if it is."""
    deadline = time.monotonic() + timeout
    while not device.connected and time.monotonic() < deadline:
        await asyncio.sleep(1)
    return bool(device.connected)


async def nudge_subdevice_dps(interface, cid: str, logger, wait: float = 2.0) -> dict:
    """Ask the gateway to refresh a child's DPs, then return what it reported."""
    logger.info("No DPs from sub-device %s, requesting a refresh via the gateway", cid)
    try:
        # Same ranges detect_available_dps() probes; unknown DP IDs are ignored.
        await interface.update_dps(dps=[*range(1, 31), *range(100, 111)], cid=cid)
        await asyncio.sleep(wait)
    except Exception as ex:  # pylint: disable=broad-except
        logger.debug(f"DP refresh through the gateway failed: {ex}")

    if dps := interface.dps_cache.get(cid, {}):
        return dps

    # Not every hub pushes the refreshed state, so ask for it once more.
    try:
        return await interface.status(cid=cid)
    except Exception as ex:  # pylint: disable=broad-except
        logger.debug(f"Retried status for {cid} failed: {ex}")
        return {}


async def gateway_proves_key(interface) -> bool:
    """Whether the gateway behind this open connection uses the local key.

    3.4 and later prove it in the handshake. A 3.3 gateway whose sub-device
    stays silent has sent nothing to judge by, so it is asked for a status of
    its own; "data unvalid" is an answer too, if the key can read it.
    """
    if getattr(interface, "key_proven", False) is True:
        return True
    if interface is None or getattr(interface, "version", None) not in (3.2, 3.3):
        return False
    # Others share this connection: "data unvalid" to this one query must not
    # change how they are asked, also when no sub-device was queried before.
    interface._serves_subdevices = True
    try:
        await interface.exchange(pytuya.CMDType.DP_QUERY)
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug("The gateway did not answer a status query: %s", ex)
    return getattr(interface, "key_proven", False) is True


async def validate_input(entry_runtime: HassLocalTuyaData, data):
    """Validate the user input allows us to connect."""
    logger = pytuya.ContextualLogger()
    logger.set_logger(_LOGGER, data[CONF_DEVICE_ID], True, data[CONF_FRIENDLY_NAME])

    detected_dps = {}
    error = None
    interface = None
    reset_ids = None
    close = True
    bypass_connection = False  # On users risk, only used for low-power power devices
    bypass_handshake = False  # In-case device is passive.
    proven = False  # The gateway of this sub-device took the key.
    typed_dps = False  # The user named DPs of a sub-device and its gateway is fine.
    timed_out = None  # A sub-device (or its gateway) did not answer in time.
    reached = False  # The address accepted a connection, on any version.

    cid = data.get(CONF_NODE_ID, None)
    localtuya_devices = entry_runtime.devices
    try:
        conf_protocol = data[CONF_PROTOCOL_VERSION]
        auto_protocol = conf_protocol == "auto"
        existed_interface = localtuya_devices.get(data[CONF_HOST]) if cid else None
        if existed_interface is not None and not existed_interface.connected:
            # The running integration owns this hub's connection and is
            # reconnecting. A second connection competes with it: Tuya hubs
            # accept one to three LAN clients and drop the rest, which can
            # take the live connection down with it.
            await wait_for_live_connection(existed_interface, LIVE_GATEWAY_WAIT)
        # If sub device we will search if gateway is existed if not create new connection.
        if (
            existed_interface is not None
            and existed_interface.connected
            and not existed_interface.is_connecting
        ):
            interface = existed_interface._interface
            close = False
            if auto_protocol:
                conf_protocol = str(interface.version)
        else:
            # If 'auto' will be loop through supported protocols.
            for ver in SUPPORTED_PROTOCOL_VERSIONS:
                if cid:
                    interface = None  # not the closed one of the version before
                try:
                    version = ver if auto_protocol else conf_protocol
                    logger.info(f"Connecting with protocol version: {version}")
                    async with asyncio.timeout(DETECT_TIMEOUT):
                        interface = await pytuya.connect(
                            data[CONF_HOST],
                            data[CONF_DEVICE_ID],
                            data[CONF_LOCAL_KEY],
                            float(version),
                            data[CONF_ENABLE_DEBUG],
                        )
                        reached = True
                        logger.info(f"Connected attempt to detect the device DPS")
                        detected_dps = await interface.detect_available_dps(cid=cid)

                    # Break the loop if input isn't auto.
                    if not auto_protocol:
                        break

                    # If Auto: using DPS detected we will assume this is the correct version if dps found.
                    if len(detected_dps) > 0:
                        # Set the conf_protocol to the worked version to return it and update self.device_data.
                        logger.info(f"Detected DPS: {detected_dps}")
                        conf_protocol = version
                        break

                # If connection to host is failed raise wrong address.
                except ConnectionAbortedError:
                    # Protocol mismatch (e.g. v3.4 negotiation against v3.5 device);
                    # keep trying other versions.
                    continue
                except (OSError, ValueError) as ex:
                    if not (cid and isinstance(ex, TimeoutError)):
                        logger.error(f"Connection failed! {ex}")
                        error = ex
                        if isinstance(ex, OSError) and not reached:
                            # Once reached, it may be the key or a silent device.
                            error = CannotConnect()
                            error.__cause__ = ex
                        break
                    if interface is None:
                        logger.error("The gateway did not accept a connection")
                        error = CannotConnect()
                        break
                    # The gateway may refuse the key (3.4 and later: it hangs up
                    # or falls silent), or just the sub-device does not answer.
                    # Which of the two is decided further down.
                    logger.info(f"No answer on protocol version {version}: {ex}")
                    timed_out = ex
                except asyncio.CancelledError:  # the dialog was closed
                    raise
                except:
                    continue
                finally:
                    if not auto_protocol and data.get(CONF_DEVICE_SLEEP_TIME, 0) > 0:
                        logger.info("Low-power device configured — handshake skipped")
                        bypass_connection = True
                    if not error and not interface:
                        error = InvalidAuth

                if cid:
                    # No data points on this version, but no fatal error either.
                    if not auto_protocol:
                        break
                    if await gateway_proves_key(interface):
                        conf_protocol = version
                        break
                    # A gateway accepts one to three clients.
                    await interface.close()

        if conf_reset_dpids := data.get(CONF_RESET_DPIDS):
            reset_ids_str = conf_reset_dpids.split(",")
            reset_ids = [int(reset_id.strip()) for reset_id in reset_ids_str]
            logger.info("Reset DPIDs configured: %s (%s)", conf_reset_dpids, reset_ids)
        try:
            # If reset dpids set - then assume reset is needed before status.
            if (reset_ids is not None) and (len(reset_ids) > 0):
                logger.debug("Resetting command for DP IDs: %s", reset_ids)
                # Assume we want to request status updated for the same set of DP_IDs as the reset ones.
                interface.set_updatedps_list(reset_ids)

                # Reset the interface
                await interface.reset(reset_ids, cid=cid)

            write_only = cid and WRITE_ONLY_MARKER in [
                dp.strip() for dp in data.get(CONF_MANUAL_DPS, "").split(",")
            ]
            if write_only:
                # Never answers; its DPs come from the cloud further down.
                logger.info("Write-only sub-device: skipping DP detection")

            # Relay mode: the cloud's DP ids let a sub-device be asked by DP id,
            # for hubs that answer plain status queries "data unvalid".
            cloud = entry_runtime.cloud_data
            if (
                cid
                and not write_only
                and getattr(cloud, "queries_by_dp_id", False) is True
            ):
                known = cloud.device_list.get(data[CONF_DEVICE_ID]) or {}
                if dps_data := known.get("dps_data"):
                    interface.add_dps_to_request(list(dps_data), cid)

            # Detect any other non-manual DPS strings
            if not detected_dps and not write_only:
                try:
                    detected_dps = await interface.detect_available_dps(cid=cid)
                except Exception as ex:  # pylint: disable=broad-except
                    # A busy hub drops the odd child query. That must not skip
                    # the retry below, which is what recovers the child.
                    logger.info(f"First DP query failed, will retry: {ex}")
                    detected_dps = {}

            if cid and not detected_dps and not write_only:
                # A Zigbee/BLE child that hasn't reported since the gateway
                # booted answers a DP query with nothing. Ask the gateway to
                # refresh the child's DPs and read what it pushes back.
                detected_dps = await nudge_subdevice_dps(interface, cid, logger)

        except (ValueError, pytuya.parser.DecodeError) as ex:
            error = ex
        except Exception as ex:
            logger.info(f"No DPS able to be detected {ex}")
            detected_dps = {}

        # Asked here, because a closed connection proves nothing.
        proven = bool(cid) and await gateway_proves_key(interface)
        if timed_out and not proven and not detected_dps and not error:
            error = GatewayNotProven()
            error.__cause__ = timed_out

        # if manual DPs are set, merge these.
        # detected_dps_device used to prevent user from bypass handshake manual dps.
        detected_dps_device = detected_dps.copy()
        logger.debug("Detected DPS: %s", detected_dps)
        if CONF_MANUAL_DPS in data:
            manual_dps_list = [dps.strip() for dps in data[CONF_MANUAL_DPS].split(",")]
            logger.debug(
                "Manual DPS Setting: %s (%s)", data[CONF_MANUAL_DPS], manual_dps_list
            )
            # merge the lists
            for new_dps in manual_dps_list + (reset_ids or []):
                # If the DPS not in the detected dps list, then add with a
                # default value indicating that it has been manually added
                if str(new_dps) == "0":
                    bypass_handshake = True
                    continue
                if str(new_dps) not in detected_dps:
                    detected_dps[new_dps] = -1
            # A sub-device may be silent while its gateway answers: there is
            # nothing left to check, so the DPs the user typed are enough.
            typed_dps = proven and any(
                dps.isdigit() and dps != "0" for dps in manual_dps_list
            )
            if typed_dps and conf_protocol == "auto":
                conf_protocol = str(interface.version)

    except (ConnectionRefusedError, ConnectionResetError) as ex:
        raise CannotConnect from ex
    except (OSError, ValueError, pytuya.parser.DecodeError) as ex:
        error = ex
    finally:
        if interface and close:
            await interface.close()

    # Get DP descriptions from the cloud, if the device is there.
    cloud_dp_codes = {}
    cloud_data = entry_runtime.cloud_data
    if (dev_id := data.get(CONF_DEVICE_ID)) in cloud_data.device_list:
        cloud_dp_codes = await cloud_data.async_get_device_functions(dev_id)

    # A battery child (motion, door, leak, scene switch...) reports once and
    # then sleeps, so it usually cannot answer while it is being set up. When
    # the cloud describes its DPs, build the entities from that instead of
    # refusing to add the device at all.
    if (
        not detected_dps_device
        and cloud_dp_codes
        and data.get(CONF_DEVICE_SLEEP_TIME, 0) > 0
    ):
        logger.info(
            "Sleeping device did not answer; using the %s DPs the cloud describes",
            len(cloud_dp_codes),
        )
        bypass_handshake = True

    # Indicate an error if no datapoints found as the rest of the flow
    # won't work in this case
    if not bypass_connection and error:
        raise error
    # If bypass handshake. otherwise raise failed to make handshake with device.
    # --- Cloud: We will use the DPS found on cloud if exists.
    # --- No cloud: user will have to input the DPS manually.
    if not detected_dps_device and not (
        (cloud_dp_codes or detected_dps) and (bypass_handshake or typed_dps)
    ):
        raise GatewayNotProven if cid and not proven else EmptyDpsList

    logger.info("Total DPS: %s", detected_dps)
    return {
        CONF_DPS_STRINGS: dps_string_list(detected_dps, cloud_dp_codes),
        CONF_PROTOCOL_VERSION: conf_protocol,
    }


async def onboard_gateway_children(
    hass: HomeAssistant,
    runtime: HassLocalTuyaData,
    host: str,
    gw_id: str,
    found: dict | None,
    *,
    version: str | None = None,
    refresh_cloud: bool = True,
) -> dict:
    """Enumerate a gateway's children and validate each; return the outcome.

    `version` is the LAN protocol when the caller already proved it. The relay
    path passes `refresh_cloud=False`: its onboarding has just fetched the list,
    and asking the broker again would only spend one of its rate-limited calls.
    """
    if version is None:
        version = str(found.get(CONF_TUYA_VERSION, "auto")) if found else "auto"
    product_key = found.get("productKey") if found else None

    cloud = runtime.cloud_data
    answer = "ok"
    if refresh_cloud:
        answer = await cloud.async_get_devices_list(force_update=True)
    cloud_devs = cloud.device_list
    if gw_id not in cloud_devs:
        # Only a list that was just fetched can tell that the gateway is missing.
        if answer is None:
            return {"error": "cloud_unreachable", "gw_id": gw_id}
        if answer != "ok":
            # Without a valid token it was the credentials that were refused.
            refused = (
                "device_list_failed"
                if cloud.token_validate
                else "authentication_failed"
            )
            return {"error": refused, "gw_id": gw_id, "msg": answer}
        return {"error": "gateway_not_in_cloud", "gw_id": gw_id}
    children = gateway_children(gw_id, cloud_devs)
    if not children:
        return {"error": "no_sub_devices", "gw_id": gw_id}

    # Pull DP specs only for the children, not the whole account.
    await asyncio.gather(
        *(cloud.async_get_device_functions(dev_id) for dev_id in children),
        return_exceptions=True,
    )
    discovered_children = discovered_from_gateway(
        host, gw_id, version, product_key, children
    )
    session = GatewaySession(runtime, host)
    await session.open(gw_id, cloud_devs[gw_id].get(CONF_LOCAL_KEY), version)
    if session.connected and version == "auto":
        version = str(session._interface.version)
        for child in discovered_children.values():
            child[CONF_TUYA_VERSION] = version
    try:
        devices, fails = await setup_localtuya_devices(
            hass,
            runtime,
            discovered_children,
            cloud_devs,
            log_fails=True,
        )
    finally:
        await session.close()

    return {
        "devices": devices,
        "fails": fails,
        "gw_name": cloud_devs[gw_id].get(CONF_NAME, gw_id),
        "gw_id": gw_id,
        "host": host,
        "version": version,
        "total": len(children),
        "children": list(children),
    }


GATEWAY_PROBE_ATTEMPTS = 2


class GatewayProbeError(Exception):
    """The device at the typed IP is not the gateway; `.code` is the form error key."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# Sub-devices asked, at most, to prove a key when the gateway itself cannot.
GATEWAY_CHILD_PROBES = 3


def probe_children(gateway_id: str, cloud_devs: dict) -> dict[str, list[str]]:
    """{node id: DP ids} of the sub-devices worth asking, awake ones first."""
    children = [
        child
        for child in gateway_children(gateway_id, cloud_devs).values()
        if child.get("dps_data") and child.get("category") not in WRITE_ONLY_CATEGORIES
    ]
    children.sort(key=lambda child: child.get("category") in SLEEPY_CATEGORIES)
    return {child[CONF_NODE_ID]: list(child["dps_data"]) for child in children}


async def child_proves_key(
    host: str,
    gw_id: str,
    local_key: str,
    version: str,
    children: dict[str, list[str]],
) -> bool:
    """Whether a sub-device's status comes back readable through this 3.3 gateway.

    For a gateway that answers its own status request "data unvalid". Only a
    decoded reply that carries at least one value of a DP counts.
    """
    try:
        async with asyncio.timeout(TIMEOUT_CONNECT + 2):
            iface = await pytuya.connect(host, gw_id, local_key, float(version), False)
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.debug("Gateway probe %s through a sub-device: %s", host, ex)
        return False
    try:
        for cid, dp_ids in list(children.items())[:GATEWAY_CHILD_PROBES]:
            iface.add_dps_to_request(dp_ids, cid)
            try:
                response = await iface.exchange(pytuya.CMDType.DP_QUERY, nodeID=cid)
            except Exception:  # pylint: disable=broad-except
                continue
            if (
                isinstance(response, dict)
                and "Error" not in response
                and response.get("cid", cid) == cid
                and isinstance(response.get("dps"), dict)
                and any(v is not None for v in response["dps"].values())
            ):
                return True
        return False
    finally:
        await iface.close()


async def probe_gateway(
    live_devices: dict,
    host: str,
    gw_id: str,
    local_key: str,
    discovered: dict | None,
    children: dict[str, list[str]] | None = None,
) -> str:
    """Return the LAN protocol version once `host` has proved to be `gw_id` under `local_key`.

    The IP is how Home Assistant tells gateways apart, and it is never sent to
    the broker, so this is the only check that the user typed the right one.
    Two independent proofs: a UDP announcement from that IP under another id
    rules it out at once; and the device must complete the handshake with the
    broker's key (3.4/3.5 negotiate a session key only the right key allows).

    A 3.3 gateway that answers the status request "data unvalid" must instead
    return the state of one of its `children` ({node id: DP ids}). Failing that
    it is refused under its own error: the address is then not what is wrong.
    """
    found = find_discovered_by_ip(discovered, host)
    if found and found.get(CONF_TUYA_GWID) and found[CONF_TUYA_GWID] != gw_id:
        raise GatewayProbeError("wrong_device_at_ip")

    live = live_devices.get(host)
    if live is not None and getattr(live, "local_key", None) == local_key:
        # Home Assistant already talks to it with this very key: a second
        # client could knock the live connection off a hub that allows few.
        live_ver = getattr(getattr(live, "_interface", None), "version", None)
        if getattr(live, "connected", False) and live_ver:
            return str(live_ver)

    announced = found.get(CONF_TUYA_VERSION) if found else None
    versions = [str(announced)] if announced else list(GATEWAY_PROBE_VERSIONS)
    reached = unreadable = False
    for attempt in range(1, GATEWAY_PROBE_ATTEMPTS + 1):
        for ver in versions:
            try:
                async with asyncio.timeout(TIMEOUT_CONNECT + 2):
                    iface = await pytuya.connect(
                        host, gw_id, local_key, float(ver), False
                    )
            except Exception as ex:  # pylint: disable=broad-except
                _LOGGER.debug("Gateway probe %s on %s: %s", host, ver, ex)
                continue
            reached = True
            try:
                if await verify_gateway_protocol(iface, ver):
                    if float(ver) < 3.4:
                        # A 3.3 heartbeat ACK is unencrypted. Only a decoded
                        # status response proves possession of the broker key.
                        try:
                            response = await iface.exchange(pytuya.CMDType.DP_QUERY)
                        except Exception:  # pylint: disable=broad-except
                            # A hub may ignore the repeat that follows "unvalid".
                            response = None
                            if not iface.data_unvalid_seen:
                                continue
                        if (
                            not isinstance(response, dict)
                            or not response
                            or "Error" in response
                            or "Err" in response
                        ):
                            unreadable = unreadable or iface.data_unvalid_seen
                            if not (iface.data_unvalid_seen and children):
                                continue
                            await iface.close()
                            if not await child_proves_key(
                                host, gw_id, local_key, ver, children
                            ):
                                continue
                    return ver
            finally:
                await iface.close()
        if reached:
            break  # something answered and it is not the gateway: waiting changes nothing
        if attempt < GATEWAY_PROBE_ATTEMPTS:
            # A hub with no LAN client for a while refuses the first connect.
            await asyncio.sleep(GATEWAY_CONNECT_RETRY_DELAY)
    if unreadable:
        raise GatewayProbeError("gateway_no_status")
    raise GatewayProbeError("wrong_device_at_ip" if reached else "gateway_unreachable")


def configured_probe_children(devices: list[dict]) -> dict[str, list[str]]:
    """probe_children() from stored settings, when there is no cloud list."""
    children = [
        dev
        for dev in devices
        if dev.get(CONF_NODE_ID)
        and WRITE_ONLY_MARKER
        not in [dp.strip() for dp in (dev.get(CONF_MANUAL_DPS) or "").split(",")]
    ]
    children.sort(key=lambda dev: (dev.get(CONF_DEVICE_SLEEP_TIME) or 0) > 0)
    asked = {
        dev[CONF_NODE_ID]: [dp.split(" ")[0] for dp in dev.get(CONF_DPS_STRINGS) or []]
        for dev in children
    }
    return {node: dps for node, dps in asked.items() if dps}


async def typed_key_error(
    hass: HomeAssistant,
    live_devices: dict,
    target: dict,
    devices: dict[str, dict],
    local_key: str,
) -> str | None:
    """Try a typed key on its gateway; None if it works, else a form error key.

    `target` is one of relay_support.typed_key_targets(). Nothing but the
    gateway on the LAN is asked.
    """
    host, gw_id = target["host"], target["gateway_id"]
    discovery = hass.data.get(DOMAIN, {}).get(DATA_DISCOVERY)
    discovered = discovery.devices if discovery else {}
    announced = (find_discovered_by_ip(discovered, host) or {}).get(CONF_TUYA_GWID)
    if gw_id and announced and announced != gw_id:
        return "wrong_device_at_ip"

    # An open connection says something about the key only once it proved it.
    live = live_devices.get(host)
    proven = getattr(getattr(live, "_interface", None), "key_proven", False) is True
    try:
        await probe_gateway(
            {host: live} if proven else {},
            host,
            # Without any id of the gateway: a sub-device's, as the integration does.
            gw_id or announced or target["members"][0],
            local_key,
            discovered,
            children=configured_probe_children(
                [devices[dev_id] for dev_id in target["members"]]
            ),
        )
    except GatewayProbeError as ex:
        return {
            "wrong_device_at_ip": "key_not_accepted",
            "gateway_no_status": "key_not_checked",
        }.get(ex.code, ex.code)
    return None


async def onboard_relay_gateway(
    hass: HomeAssistant, relay_url: str, record: dict, live_devices: dict
) -> dict:
    """Verify one gateway with the broker and on the LAN, then onboard its children.

    Returns the same outcome dict as onboard_gateway_children, plus the gateway's
    local key, or {"error": <form error key>, "gw_id": ...}.
    """
    gw_id = record[CONF_GATEWAY_ID]
    host = record[CONF_HOST]
    # A scratch client per attempt: the live one (if any) is not touched until
    # the user confirms, and a failed attempt leaves nothing behind in it.
    api = relay_support.create_relay_api(hass, relay_url)
    try:
        await api.async_onboard_gateway(
            gw_id, record[CONF_RELAY_ACCOUNT], record[CONF_RELAY_TAG]
        )
    except RelayError as ex:
        available_at = getattr(ex, "available_at", None)
        return {
            "error": relay_support.form_error(ex),
            "gw_id": gw_id,
            "available": relay_support.quota_date(available_at),
        }

    local_key = (api.device_list.get(gw_id) or {}).get(CONF_LOCAL_KEY)
    if not local_key:
        return {"error": "upstream_error", "gw_id": gw_id}

    discovery = hass.data.get(DOMAIN, {}).get(DATA_DISCOVERY)
    discovered = discovery.devices if discovery else {}
    askable = probe_children(gw_id, api.device_list)
    try:
        version = await probe_gateway(
            live_devices,
            host,
            gw_id,
            local_key,
            discovered,
            children=askable,
        )
    except GatewayProbeError as ex:
        code = ex.code
        # There was no sub-device to ask and the cloud withheld datapoints:
        # that is why, not the hub.
        if (
            code == "gateway_no_status"
            and not askable
            and any(
                child.get(SPECS_UNAVAILABLE)
                and child.get("category") not in WRITE_ONLY_CATEGORIES
                for child in gateway_children(gw_id, api.device_list).values()
            )
        ):
            code = "gateway_no_status_specs"
        return {"error": code, "gw_id": gw_id}

    result = await onboard_gateway_children(
        hass,
        HassLocalTuyaData(api, live_devices),
        host,
        gw_id,
        find_discovered_by_ip(discovered, host),
        version=version,
        refresh_cloud=False,
    )
    if "error" not in result:
        result["local_key"] = local_key
    return result


def nothing_added_error(result: dict, own_devices: dict | None = None) -> str:
    """The form error for a new gateway none of whose sub-devices could be added.

    Without any failure, every sub-device was skipped because it is set up
    already, and pressing buttons on them cannot help. `own_devices` are those
    of the entry being edited.
    """
    if result["fails"]:
        if any(
            fail.get("reason_code") == SPECS_UNAVAILABLE
            for fail in result["fails"].values()
        ):
            return "no_devices_added_specs"
        return "no_devices_added"
    if own_devices and set(result["children"]) <= set(own_devices):
        return "children_under_other_gateway"
    return "children_in_other_entry"


def relay_summary_placeholders(result: dict, texts: dict | None = None) -> dict:
    """Description placeholders summarising an onboarding outcome (text lives in strings.json)."""
    devices, fails = result["devices"], result["fails"]
    node = (texts or {}).get("node", "node")
    lines = [
        f"{d[CONF_FRIENDLY_NAME]} ({node} {d.get(CONF_NODE_ID)})"
        for d in devices.values()
    ] + failure_lines(fails, texts)
    return {
        "gateway": f"{result['gw_name']} ({result['host']})",
        "added": str(len(devices)),
        "failed": str(len(fails)),
        "skipped": str(max(result["total"] - len(devices) - len(fails), 0)),
        "details": code_block(lines),
    }


def remove_from_registries(
    hass: HomeAssistant, entry_id: str, dev_ids: list[str]
) -> None:
    """Remove the HA devices and entities of these Tuya ids from one entry."""
    ids = set(dev_ids)
    identifiers = {f"local_{dev_id}" for dev_id in ids}
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(ent_reg, entry_id):
        # local_<device id>_<dp>, and longer forms some platforms derive from it
        if ids.intersection(entity.unique_id.split("_")):
            ent_reg.async_remove(entity.entity_id)
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry_id):
        if any(d == DOMAIN and i in identifiers for d, i in device.identifiers):
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry_id)


def cloud_field_errors(user_input) -> dict[str, str]:
    """Form errors for the credentials that a cloud connection cannot do without."""
    errors = {}
    for field in (CONF_CLIENT_ID, CONF_CLIENT_SECRET, CONF_USER_ID):
        value = user_input.get(field) or ""
        if not value.strip():
            errors[field] = "cloud_field_required"
        elif not value.isascii():  # a request cannot be signed with it
            errors[field] = "cloud_field_half_width"
    return errors


async def attempt_cloud_connection(user_input):
    """Create device."""
    cloud_api = TuyaCloudApi(
        user_input.get(CONF_REGION),
        user_input.get(CONF_CLIENT_ID),
        user_input.get(CONF_CLIENT_SECRET),
        user_input.get(CONF_USER_ID),
    )

    try:
        msg, res = await cloud_api.async_connect()
    except (aiohttp.ClientError, ValueError) as ex:  # e.g. a web page, not JSON
        # Its text can hold the whole request: client id, token, signature, user id.
        _LOGGER.debug("No usable answer from the cloud: %s", type(ex).__name__)
        res = None

    if res is None:
        return cloud_api, {"reason": "cloud_unreachable", "msg": ""}

    if res != "ok":
        return cloud_api, {"reason": msg, "msg": res}

    return cloud_api, {}
