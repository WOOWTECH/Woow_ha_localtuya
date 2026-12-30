"""The words Python puts inside a form follow the Home Assistant language."""

import ast
import json
import re
from pathlib import Path
from string import Formatter

from homeassistant.helpers.translation import async_get_translations

from .real_ha import (
    C1,
    C2,
    C3,
    GW1,
    HOST1,
    KEY1,
    Discovery,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)
from custom_components.localtuya import config_flow

LOCALTUYA = Path(config_flow.__file__).parent
CHINESE = re.compile("[一-鿿]")
NEW = "bf05new0000000005"


def one_gateway():
    data = two_gateways()
    data["gateways"] = data["gateways"][:1]
    data["devices"] = {C1: data["devices"][C1]}
    return data


def broker_answer(path, gateway):
    """The gateway's sub-devices: C1 (configured), a new one and a silent one."""
    spec = {"1": {"id": 1, "code": "switch_1", "type": "Boolean", "values": "{}"}}
    children = [
        {
            "id": dev_id,
            "node_id": node,
            "name": name,
            "category": "kg",
            "online": True,
            "dps_data": spec,
        }
        for dev_id, node, name in (
            (C1, "a4c101", "Hall"),
            (NEW, "a4c105", "Kitchen"),
            (C2, "a4c102", "Attic"),
        )
    ]
    hub = {"id": GW1, "name": "Hub", "local_key": KEY1, "online": True}
    return {"ok": True, "gateway": hub, "children": children}


async def description(hass, form):
    """What the user reads: the step's translation with the form's placeholders."""
    texts = await async_get_translations(
        hass, hass.config.language, "options", {"localtuya"}
    )
    prefix = f"component.localtuya.options.step.{form['step_id']}."
    template = texts[prefix + "description"]
    placeholders = form["description_placeholders"]
    fields = {f for _, f, _, _ in Formatter().parse(template) if f}
    assert fields <= set(placeholders), fields - set(placeholders)
    return template.format(**placeholders)


def labels(form, field):
    for key, selector in form["data_schema"].schema.items():
        if str(key) == field:
            return [o["label"] for o in selector.config["options"]]
    raise AssertionError(field)


async def test_bulk_add_summary_in_traditional_chinese(tmp_path, monkeypatch):
    monkeypatch.setattr(
        Discovery, "seed", {GW1: {"ip": HOST1, "gwId": GW1, "version": "3.5"}}
    )
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language="zh-Hant",
        answer=broker_answer,
    ) as (hass, entry, lan):
        lan.state["a4c105"] = {"1": True}
        lan.state["a4c102"] = {}  # answers nothing: cannot be added
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        await settle(hass)  # opening the options fetched the list
        form = await submit(hass, menu, {"next_step_id": "add_device"})
        assert any("子設備" in label for label in labels(form, "selected_device"))
        assert "手動新增設備" in labels(form, "selected_device")
        text = await description(hass, form)
        assert "「手動新增設備」" in text and "Manually" not in text, text

        summary = await submit(
            hass, form, {"selected_device": NEW, "mass_configure": True}
        )
        assert summary["step_id"] == "confirm_devices"
        text = await description(hass, summary)
        assert "Kitchen" in text and "Attic: 沒有收到任何資料點" in text
        assert not re.search("Succeeded|Failed|Click|No data", text), text

        done = await submit(hass, summary, {})
        assert done["type"] == "create_entry"
        await settle(hass)
        assert set(entry.data["devices"]) == {C1, NEW}


def test_every_language_names_the_manual_choice_as_the_list_shows_it():
    """The list follows the system language, the text the user's: one source."""
    for path in (LOCALTUYA / "translations").glob("*.json"):
        texts = json.loads(path.read_text(encoding="utf-8"))
        text = texts["options"]["step"]["add_device"]["description"]
        assert text.count("{add_manually}") == 1, path.name


def test_the_gateway_added_menu_says_what_saves():
    for name in ("strings.json", "translations/en.json", "translations/zh-Hant.json"):
        texts = json.loads((LOCALTUYA / name).read_text(encoding="utf-8"))
        step = texts["config"]["step"]["gateway_added"]
        saves = "選「{}」才會儲存" if "zh" in name else "choose {} to save"
        assert saves.format(step["menu_options"]["finish"]) in step["description"]


async def test_by_ip_gateway_summaries_are_translated(tmp_path, monkeypatch):
    """The cloud-key (legacy) path: something to add, then nothing to add."""
    cloud = {
        GW1: {"id": GW1, "name": "Hub", "local_key": KEY1},
        NEW: {
            "id": NEW,
            "name": "Kitchen",
            "local_key": KEY1,
            "node_id": "a4c105",
        },
    }
    found = {"added": True}

    async def devices_list(self, force_update=False):
        self.device_list.clear()
        self.device_list.update(cloud)
        return "ok"

    async def nothing(self, *args, **kwargs):
        return {}

    async def setup_devices(hass, runtime, discovered, cloud_devs, log_fails=False):
        fails = {"x": {"name": "Attic", "reason": "English", "reason_code": "timeout"}}
        if not found["added"]:
            return {}, fails
        added = {
            NEW: {
                "friendly_name": "Kitchen",
                "node_id": "a4c105",
                "device_id": NEW,
                "host": HOST1,
                "local_key": KEY1,
                "protocol_version": "3.5",
                "entities": [],
            }
        }
        return added, fails

    api = config_flow.TuyaCloudApi
    monkeypatch.setattr(api, "async_connect", nothing)
    monkeypatch.setattr(api, "async_get_devices_list", devices_list)
    monkeypatch.setattr(api, "async_get_device_functions", nothing)
    monkeypatch.setattr(config_flow, "setup_localtuya_devices", setup_devices)
    legacy = {
        "region": "eu",
        "client_id": "c",
        "client_secret": "s",
        "user_id": "u",
        "no_cloud": False,
        "devices": {},
    }
    async with running(tmp_path, monkeypatch, legacy, language="zh-Hant") as (
        hass,
        entry,
        lan,
    ):
        for added, step in ((False, "confirm_nothing"), (True, "confirm_gateway")):
            found["added"] = added
            form = await options_flow(hass, entry, "add_gateway")
            await submit(hass, form, {"host": HOST1, "gwId": GW1})
            await settle(hass)
            summary = await hass.config_entries.options.async_configure(form["flow_id"])
            assert summary["step_id"] == step, summary
            text = await description(hass, summary)
            assert "Attic: 設備沒有及時回應" in text and CHINESE.search(text)
            assert not re.search("Gateway|Succeeded|Failed|Nothing|English", text), text
            if added:
                assert "Kitchen (節點 a4c105)" in text
            done = await submit(hass, summary, {})
            assert done["type"] == "create_entry"
            await settle(hass)
        assert set(entry.data["devices"]) == {NEW}


async def test_relay_gateway_failure_reasons_are_translated(tmp_path, monkeypatch):
    fails = {"x": {"name": "Attic", "reason": "English", "reason_code": "empty_dps"}}
    result = {
        "devices": {},
        "fails": fails,
        "total": 1,
        "gw_name": "Hub",
        "host": HOST1,
    }
    async with running(tmp_path, monkeypatch, one_gateway(), language="zh-Hant") as (
        hass,
        entry,
        lan,
    ):
        texts = await config_flow.flow_texts(hass)
        details = config_flow.relay_summary_placeholders(result, texts)["details"]
        assert "Attic: 沒有收到任何資料點" in details and "English" not in details


async def test_entity_settings_screens_are_translated(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, one_gateway(), language="zh-Hant") as (
        hass,
        entry,
        lan,
    ):
        form = await options_flow(hass, entry, "edit_device")
        assert any("子設備" in label for label in labels(form, "selected_device"))

        form = await submit(hass, form, {"selected_device": C1})
        assert form["step_id"] == "configure_device"
        assert form["description_placeholders"]["for_device"] == (
            f" （子設備 `{C1}`，節點 a4c101）"
        )
        text = await description(hass, form)
        assert "Sub-Device" not in text

        form = await submit(
            hass,
            form,
            {
                "friendly_name": "Hall",
                "host": HOST1,
                "local_key": KEY1,
                "protocol_version": "3.5",
                "enable_debug": False,
                "entities": ["1: None"],
                "add_entities": False,
            },
        )
        assert form["step_id"] == "configure_entity", form
        assert form["description_placeholders"]["entity"] == "DP 1 的實體"
        assert labels(form, "entity_category") == ["無", "設定", "診斷"]


async def test_english_reads_as_before(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, one_gateway()) as (hass, entry, lan):
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        assert form["description_placeholders"]["for_device"] == (
            f" for sub-device `{C1}` (node a4c101)"
        )


def test_a_list_in_a_form_can_wrap_and_is_read_as_typed():
    """A fenced block does not wrap; long lines were cut off at its edge."""
    text = config_flow.code_block(["*Lamp* `2`: too\nlong", "Fan"])
    assert "```" not in text
    assert text == "\n- `*Lamp* '2': too long`\n- `Fan`\n\n"
    assert config_flow.code_block([]) == ""


def test_no_text_starts_or_ends_with_a_space():
    """Hassfest rejects it."""

    def texts(node, path=""):
        if isinstance(node, dict):
            for key, value in node.items():
                yield from texts(value, f"{path}.{key}")
        else:
            yield path, node

    files = [LOCALTUYA / "strings.json", *(LOCALTUYA / "translations").glob("*.json")]
    for file in files:
        for path, text in texts(json.loads(file.read_text(encoding="utf-8"))):
            assert text == text.strip(), (file.name, path)


def test_checkbox_labels_carry_no_markdown():
    """A field's label is plain text: backticks would show as they are."""
    files = sorted((LOCALTUYA / "translations").glob("*.json"))
    assert files
    for path in files:
        steps = json.loads(path.read_text("utf-8"))["options"]["step"]
        label = steps.get("configure_device", {}).get("data", {}).get("enable_debug")
        assert label is None or "`" not in label, (path.name, label)


def _english():
    en = json.loads((LOCALTUYA / "translations/en.json").read_text("utf-8"))
    return {key: value["message"] for key, value in en["exceptions"].items()}


def test_the_english_in_the_code_matches_the_translation_file():
    """flow_texts falls back to the English written at each call."""
    en = _english()
    reasons = {f"reason_{k}": v for k, v in config_flow.ONBOARDING_FAILURES.items()}
    assert reasons == {k: v for k, v in en.items() if k.startswith("reason_")}
    tree = ast.parse(Path(config_flow.__file__).read_text("utf-8"))
    used = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "texts"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
        ):
            used[node.args[0].value] = node.args[1].value
    assert len(used) >= 12
    assert used == {key: en[key] for key in used}
    categories = {f"category_{k.lower()}": k for k in config_flow.ENTITY_CATEGORY}
    assert categories == {k: v for k, v in en.items() if k.startswith("category_")}
