# Copyright 2026 UniFi Insights contributors
"""
Optional devices picker of the options flow (issue #610).

The picker lists the non-gateway devices of every polled site whose device
data is current. Selections are stored as {site_id: [device_id, ...]}.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_OPTIONAL_DEVICES,
    CONNECTION_TYPE_CARRIER_FABRIC,
    DOMAIN,
)
from tests.fixtures.assertions import require_not_none

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigFlowResult
    from homeassistant.core import HomeAssistant

MAC_ID = "aa:bb:cc:00:00:01"
BASE_INPUT = {
    "track_wifi_clients": False,
    "track_wired_clients": False,
    "client_control": True,
}
GATEWAY = {"name": "Gateway", "model": "UDM Pro", "type": "gateway"}
SWITCH = {"name": "Garage", "model": "USW Flex", "type": "switch"}
ACCESS_POINT = {"name": "attic", "model": "U7 Pro", "type": "access_point"}


def _attach(
    entry: MockConfigEntry,
    devices: dict[str, Any],
    *,
    device_available: bool = True,
    sites: dict[str, str] | None = None,
    retained: dict[str, set[str]] | None = None,
) -> None:
    """Give a config entry the runtime data of a loaded entry."""
    names = sites or {"s1": "Home", "s2": "Cabin"}
    coordinator = SimpleNamespace(
        data={"devices": devices}, device_available=device_available
    )
    if retained is not None:
        coordinator.device_coordinator = SimpleNamespace(
            retained_device_ids=lambda site: frozenset(retained.get(site, ()))
        )
    entry.runtime_data = SimpleNamespace(
        config_coordinator=SimpleNamespace(
            available_sites=names,
            get_site_ids=lambda: [site for site in names if site != "unpolled"],
        ),
        coordinator=coordinator,
    )


def _picker(result: ConfigFlowResult) -> Any:
    """Return the picker of a form, or None when it is not shown."""
    return require_not_none(result["data_schema"]).schema.get(CONF_OPTIONAL_DEVICES)


def _choices(result: ConfigFlowResult) -> dict[str, str]:
    """Return the shown choices, label by value."""
    return {
        option["value"]: option["label"] for option in _picker(result).config["options"]
    }


def _suggested(result: ConfigFlowResult) -> Any:
    for key in require_not_none(result["data_schema"]).schema:
        if key == CONF_OPTIONAL_DEVICES:
            description: dict[str, Any] = getattr(key, "description", None) or {}
            return description["suggested_value"]
    raise AssertionError


async def _open(
    hass: HomeAssistant, entry: MockConfigEntry, stored: Any = None
) -> ConfigFlowResult:
    if stored is not None:
        hass.config_entries.async_update_entry(
            entry, options={CONF_OPTIONAL_DEVICES: stored}
        )
    return await hass.config_entries.options.async_init(entry.entry_id)


async def _save(
    hass: HomeAssistant, result: ConfigFlowResult, *labels: str
) -> dict[str, Any]:
    """Submit the form with the choices of these labels selected."""
    values = {label: value for value, label in _choices(result).items()}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            **BASE_INPUT,
            CONF_OPTIONAL_DEVICES: [values[label] for label in labels],
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return dict(result["data"])


@pytest.fixture
def entry(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> MockConfigEntry:
    """Return an entry that is known to Home Assistant but not set up."""
    mock_config_entry.add_to_hass(hass)
    return mock_config_entry


async def test_picker_hidden_when_entry_not_loaded_and_value_kept(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Without runtime data nothing can be listed, so nothing is changed."""
    result = await _open(hass, entry, {"s1": ["ap"]})
    assert _picker(result) is None

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=BASE_INPUT
    )

    assert result["data"][CONF_OPTIONAL_DEVICES] == {"s1": ["ap"]}


@pytest.mark.parametrize(
    ("devices", "available"),
    [
        ({}, True),
        ({"s1": {}}, True),
        ({"s1": {"gw": GATEWAY, "ap": ACCESS_POINT}}, False),
    ],
    ids=["no_section", "no_devices", "stale_data"],
)
async def test_picker_hidden_without_eligible_devices(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    devices: dict[str, Any],
    *,
    available: bool,
) -> None:
    """Nothing to offer hides the picker and keeps the stored policy."""
    _attach(entry, devices, device_available=available)

    result = await _open(hass, entry, {"s1": ["ap"]})
    assert _picker(result) is None

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=BASE_INPUT
    )
    assert result["data"][CONF_OPTIONAL_DEVICES] == {"s1": ["ap"]}


async def test_gateway_only_site_prunes_removed_device(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Fresh data without the saved device prunes it, though nothing is offered."""
    _attach(entry, {"s1": {"gw": GATEWAY}, "s2": {"gw": GATEWAY}})

    result = await _open(hass, entry, {"s1": ["ap"], "s3": ["sw"]})
    assert _picker(result) is None

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=BASE_INPUT
    )
    # s3 is not polled, so its saved choice is kept.
    assert result["data"][CONF_OPTIONAL_DEVICES] == {"s3": ["sw"]}


async def test_device_retained_by_inventory_survives_unrelated_save(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A device one poll left out keeps its choice until it is retired."""
    _attach(
        entry,
        {"s1": {"gw": GATEWAY, "sw": SWITCH}},
        retained={"s1": {"gw", "sw", "ap"}},
    )

    result = await _open(hass, entry, {"s1": ["ap", "gone"]})
    assert list(_choices(result).values()) == ["Garage (USW Flex)"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=BASE_INPUT
    )
    assert result["data"][CONF_OPTIONAL_DEVICES] == {"s1": ["ap"]}


async def test_gateway_only_site_clears_option_when_nothing_left(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Pruning the last saved device removes the option entirely."""
    _attach(entry, {"s1": {"gw": GATEWAY}})

    result = await _open(hass, entry, {"s1": ["ap"]})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=BASE_INPUT
    )
    assert CONF_OPTIONAL_DEVICES not in result["data"]


async def test_labels_strip_addresses(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Addresses inside a name or model never reach a picker label."""
    _attach(
        entry,
        {
            "s1": {
                "a": {"name": "Lab 192.168.1.20", "model": "USW", "type": "switch"},
                "b": {"name": "Rack fe80::1", "type": "switch"},
                "c": {"name": "Shed (aa:bb:cc:00:00:09)", "type": "switch"},
                "d": {"name": "10.0.0.9", "model": "U7 10.0.0.8", "type": "switch"},
            }
        },
    )

    assert list(_choices(await _open(hass, entry)).values()) == [
        "Lab (USW)",
        "Rack",
        "Shed",
        "U7",
    ]


async def test_single_site_labels_have_no_site_prefix(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Labels are sorted names with the model; a MAC is never shown."""
    _attach(
        entry,
        {
            "s1": {
                "sw": SWITCH,
                "ap": ACCESS_POINT,
                "no-model": {"name": "Shed", "type": "switch"},
                "no-name": {"model": "USP", "type": "switch"},
                MAC_ID: {"name": MAC_ID.upper(), "type": "switch"},
            },
            "s2": {"gw": GATEWAY},
        },
    )

    result = await _open(hass, entry)

    assert list(_choices(result).values()) == [
        "attic (U7 Pro)",
        "Garage (USW Flex)",
        "Shed",
        "Unknown device",
        "USP",
    ]
    assert _picker(result).config["multiple"] is True


async def test_multi_site_labels_prefix_site_name(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Two sites with choices are told apart, sorted by site first."""
    _attach(entry, {"s1": {"ap": ACCESS_POINT}, "s2": {"ap": ACCESS_POINT}})

    result = await _open(hass, entry)

    assert list(_choices(result).values()) == [
        "Cabin · attic (U7 Pro)",
        "Home · attic (U7 Pro)",
    ]
    assert (await _save(hass, result, "Cabin · attic (U7 Pro)"))[
        CONF_OPTIONAL_DEVICES
    ] == {"s2": ["ap"]}


async def test_gateway_not_offered(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """No gateway of a site can be optional, not only the site gateway."""
    _attach(
        entry,
        {"s1": {"gw": GATEWAY, "gw2": {**GATEWAY, "name": "Shadow"}, "sw": SWITCH}},
    )

    assert list(_choices(await _open(hass, entry)).values()) == ["Garage (USW Flex)"]


async def test_save_stores_site_keyed_dict(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """MAC-shaped ids survive, ids are sorted, and the value round-trips."""
    _attach(entry, {"s1": {"sw": SWITCH, MAC_ID: {"name": "Old", "type": "switch"}}})

    saved = await _save(hass, await _open(hass, entry), "Old", "Garage (USW Flex)")
    assert saved[CONF_OPTIONAL_DEVICES] == {"s1": [MAC_ID, "sw"]}

    result = await _open(hass, entry)
    labels = _choices(result)
    assert [labels[value] for value in _suggested(result)] == [
        "Garage (USW Flex)",
        "Old",
    ]
    # Suggested, not a default, so the field can be cleared.
    assert CONF_OPTIONAL_DEVICES not in require_not_none(result["data_schema"])({})


@pytest.mark.parametrize(
    "submitted", [{CONF_OPTIONAL_DEVICES: []}, {}], ids=["empty", "omitted"]
)
async def test_empty_selection_removes_key(
    hass: HomeAssistant, entry: MockConfigEntry, submitted: dict[str, Any]
) -> None:
    """Every device is essential again, so nothing is stored."""
    _attach(entry, {"s1": {"sw": SWITCH}})

    result = await _open(hass, entry, {"s1": ["sw"]})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**BASE_INPUT, **submitted}
    )

    assert CONF_OPTIONAL_DEVICES not in result["data"]


async def test_save_prunes_stale_ids(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A save that changes nothing else drops removed devices and gateways."""
    _attach(entry, {"s1": {"gw": GATEWAY, "sw": SWITCH}, "s2": {"gw": GATEWAY}})

    result = await _open(hass, entry, {"s1": ["gone", "gw", "sw"], "s2": ["gone"]})
    assert len(_suggested(result)) == 1

    assert (await _save(hass, result, "Garage (USW Flex)"))[CONF_OPTIONAL_DEVICES] == {
        "s1": ["sw"]
    }


async def test_save_keeps_entries_for_sites_without_fresh_data(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A site that is not polled, or reports no device, keeps its policy."""
    _attach(
        entry,
        {"s1": {"sw": SWITCH}, "empty": {}, "unpolled": {"ap": ACCESS_POINT}},
        sites={"s1": "Home", "s2": "Cabin", "empty": "Empty", "unpolled": "Old"},
    )

    result = await _open(
        hass, entry, {"s2": ["b", "a"], "empty": ["c"], "unpolled": ["ap"]}
    )

    assert list(_choices(result).values()) == ["Garage (USW Flex)"]
    assert (await _save(hass, result, "Garage (USW Flex)"))[CONF_OPTIONAL_DEVICES] == {
        "empty": ["c"],
        "s1": ["sw"],
        "s2": ["a", "b"],
        "unpolled": ["ap"],
    }


async def test_form_as_shown_decides_what_a_save_means(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Device data lost while the form is open changes neither side of it."""
    _attach(entry, {"s1": {"sw": SWITCH, "ap": ACCESS_POINT}})
    result = await _open(hass, entry, {"s1": ["ap"]})
    _attach(entry, {}, device_available=False)

    assert (await _save(hass, result, "Garage (USW Flex)"))[CONF_OPTIONAL_DEVICES] == {
        "s1": ["sw"]
    }


async def test_carrier_fabric_has_no_picker(hass: HomeAssistant) -> None:
    """A Carrier Fabric entry has no Network devices."""
    entry = MockConfigEntry(
        version=1,
        minor_version=2,
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_CARRIER_FABRIC},
    )
    entry.add_to_hass(hass)
    _attach(entry, {"s1": {"sw": SWITCH}})

    assert _picker(await _open(hass, entry)) is None
