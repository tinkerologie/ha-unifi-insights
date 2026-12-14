# Copyright 2026 UniFi Insights contributors
"""Tests for gateway and multi-WAN routable IPv4/IPv6 diagnostic sensors."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN, EntityCategory
from homeassistant.helpers import entity_registry as er
from unifi_official_api.exceptions import UniFiConnectionError
from unifi_official_api.network import UniFiNetworkClient
from unifi_official_api.protect import UniFiProtectClient

from custom_components.unifi_insights.const import DOMAIN
from custom_components.unifi_insights.data_transforms import (
    extract_routable_ipv6,
    normalize_legacy_wan_ipv6,
    normalize_legacy_wans,
    wan_entry_ipv4_value,
    wan_entry_ipv6_value,
    wan_ipv6_value,
)
from custom_components.unifi_insights.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.fixtures.command_owners import (
    autospec_client,
    seed_network_client,
    seed_protect_client,
)
from tests.fixtures.library_responses import (
    SAMPLE_UDM_PRO_OVERVIEW_API,
    SAMPLE_UDM_PRO_STATS,
)

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

_GATEWAY_ID = SAMPLE_UDM_PRO_OVERVIEW_API["id"]
_GATEWAY_MAC = SAMPLE_UDM_PRO_OVERVIEW_API["macAddress"]


def _network_client_with_legacy(
    legacy_gateway: dict[str, Any],
) -> NonCallableMagicMock:
    """Return a Network client seeded with one UDM Pro gateway and legacy payload."""
    client = autospec_client(UniFiNetworkClient)
    seed_network_client(client)
    client.devices.get_all.return_value = [copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API)]
    client.devices.get_statistics.return_value = copy.deepcopy(SAMPLE_UDM_PRO_STATS)
    client.devices.get_legacy_site_devices.return_value = [
        {"mac": _GATEWAY_MAC, **legacy_gateway}
    ]
    return client


def _protect_client() -> NonCallableMagicMock:
    """Return a seeded Protect client mock."""
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
    return protect


async def _setup_network_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    network: NonCallableMagicMock,
) -> None:
    """Set up a config entry backed by the given mocked Network client."""
    mock_config_entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=_protect_client()),
        ),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED


async def _reload_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    network: NonCallableMagicMock,
) -> None:
    """Reload a config entry with mocked clients."""
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=_protect_client()),
        ),
    ):
        await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        # Valid routable global unicast & documentation & ULA addresses
        ("2606:4700:4700::1111", "2606:4700:4700::1111"),
        ("2001:0db8:0000:0000::0001", "2001:db8::1"),
        ("  2001:db8::42  ", "2001:db8::42"),
        ("2001:db8:abcd::1/64", "2001:db8:abcd::1"),
        ("2001:db8:abcd::1/128", "2001:db8:abcd::1"),
        ("fd12:3456:789a::1", "fd12:3456:789a::1"),
        # Link-local fe80::/10 (entire fe80..febf range) rejected
        ("fe80::1", None),
        ("FE80::1234:5678", None),
        ("fe80::1/64", None),
        ("fe80::1%eth8", None),
        ("fe90::1", None),
        ("fea0::1", None),
        ("febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff", None),
        # Unspecified (::) and loopback (::1) rejected
        ("::", None),
        ("0:0:0:0:0:0:0:0", None),
        ("::/0", None),
        ("::1", None),
        ("::1/128", None),
        # Multicast, IPv4, IPv4-mapped, zone-scoped, malformed, huge inputs rejected
        ("ff02::1", None),
        ("::ffff:192.0.2.1", None),
        ("2001:db8::1%eth8", None),
        ("198.51.100.7", None),
        ("198.51.100.7/24", None),
        ("not-an-ip", None),
        ("2001:db8::1/999", None),
        ("2001:db8::1/64/64", None),
        ("", None),
        ("   ", None),
        ("2001:db8::" + "1" * 200, None),
        (None, None),
        (12345, None),
        (True, None),
    ],
)
def test_extract_routable_ipv6_filtering(
    raw_value: object, expected: str | None
) -> None:
    """Routable IPv6 extraction filters non-routable and malformed values."""
    assert extract_routable_ipv6({"ip6": raw_value}) == expected


def test_extract_routable_ipv6_field_variants() -> None:
    """Extraction handles scalar, camelCase, list, dict, and bounded collections."""
    assert extract_routable_ipv6({"ip6_address": "2001:db8::10"}) == "2001:db8::10"
    assert extract_routable_ipv6({"ipv6_address": "2001:db8::11"}) == "2001:db8::11"
    assert extract_routable_ipv6({"ip6Address": "2001:db8::12"}) == "2001:db8::12"
    assert extract_routable_ipv6({"ipv6Address": "2001:db8::13"}) == "2001:db8::13"
    # Scalar link-local falls through to collection keys
    assert (
        extract_routable_ipv6(
            {
                "ip6": "fe80::1",
                "ipv6": ["fe80::2", "::1", "2001:db8::14/64"],
            }
        )
        == "2001:db8::14"
    )
    # Single string or dict in collection keys
    assert extract_routable_ipv6({"ipv6": "2001:db8::15"}) == "2001:db8::15"
    assert (
        extract_routable_ipv6({"ipv6": "fe80::1", "ip6_addresses": ["2001:db8::20"]})
        == "2001:db8::20"
    )
    assert (
        extract_routable_ipv6({"ipv6": {"address": "2001:db8::16"}}) == "2001:db8::16"
    )
    assert (
        extract_routable_ipv6(
            {"ipv6": {"address": "fe80::1"}, "ip6_addresses": ["2001:db8::21"]}
        )
        == "2001:db8::21"
    )
    assert (
        extract_routable_ipv6(
            {
                "ipv6_addresses": [
                    123,
                    {"address": "fe80::1"},
                    {"ip6": "2001:db8::17"},
                ]
            }
        )
        == "2001:db8::17"
    )
    assert (
        extract_routable_ipv6({"ip6_addresses": [{"ip": "2001:db8::18"}]})
        == "2001:db8::18"
    )
    assert extract_routable_ipv6({"ipv6Addresses": ["2001:db8::19"]}) == "2001:db8::19"
    # Bounded candidate scanning protects against huge lists
    huge_list = ["fe80::1"] * 100 + ["2001:db8::99"]
    assert extract_routable_ipv6({"ipv6": huge_list}) is None
    assert extract_routable_ipv6({"ipv6": 42}) is None


def test_normalize_legacy_wan_ipv6_fallback_precedence() -> None:
    """Gateway WAN IPv6 falls back: active uplink -> matching WAN -> gateway root."""
    # 1. Active uplink routable IPv6 wins over WAN section and root
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "198.51.100.7", "ip6": "2001:db8:1::1"},
                "wan1": {"ip": "198.51.100.7", "ip6": "2001:db8:2::2"},
                "ip6": "2001:db8:3::3",
            },
            active_wan={"id": "WAN1"},
        )
        == "2001:db8:1::1"
    )

    # 2. Link-local uplink falls back to matching active WAN section
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "203.0.113.2", "ip6": "fe80::1"},
                "wan1": {"ip": "198.51.100.7", "ip6": "2001:db8:1::1"},
                "wan2": {
                    "ip": "203.0.113.2",
                    "ipv6": ["fe80::2", "2001:db8:2::2/64"],
                },
                "ip6": "2001:db8:3::3",
            },
            active_wan={"id": "WAN2"},
        )
        == "2001:db8:2::2"
    )

    # 3. Active WAN's last_wan_interfaces IPv6 is preferred over wanN block
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "198.51.100.7"},
                "last_wan_interfaces": {
                    "WAN": {"ip": "198.51.100.7", "ip6": "2001:db8:a::1"},
                },
                "wan1": {"ip": "198.51.100.7", "ip6": "2001:db8:b::1"},
            },
            active_wan={"id": "WAN1"},
        )
        == "2001:db8:a::1"
    )

    # 4. Never leaks another WAN's IPv6 when active WAN has no IPv6
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "198.51.100.7"},
                "wan1": {"ip": "198.51.100.7", "ip6": "fe80::1"},
                "wan2": {"ip": "203.0.113.2", "ip6": "2001:db8:2::2"},
            },
            active_wan={"id": "WAN1"},
        )
        is None
    )

    # 5. Without explicit active_wan, matches unique WAN by uplink.ip
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "203.0.113.2"},
                "wan1": {"ip": "198.51.100.7", "ip6": "2001:db8:1::1"},
                "wan2": {"ip": "203.0.113.2", "ip6": "2001:db8:2::2"},
            }
        )
        == "2001:db8:2::2"
    )

    # 5b. Matching uplink.ip via last_wan_interfaces (ignoring non-matching entries)
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "203.0.113.8"},
                "last_wan_interfaces": {
                    "WAN": {"ip": "198.51.100.7", "ip6": "2001:db8:1::1"},
                    "WAN2": {"ip": "203.0.113.8", "ip6": "2001:db8:2::8"},
                    "OTHER": {"ip": "203.0.113.8", "ip6": "2001:db8:9::9"},
                },
            }
        )
        == "2001:db8:2::8"
    )

    # 6. Ambiguous uplink.ip match across multiple WANs skips WAN fallback to root
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip": "198.51.100.7"},
                "wan1": {"ip": "198.51.100.7", "ip6": "2001:db8:1::1"},
                "wan2": {"ip": "198.51.100.7", "ip6": "2001:db8:2::2"},
                "ipv6_address": "2001:db8:f00d::1",
            }
        )
        == "2001:db8:f00d::1"
    )

    # 7. Falls back to gateway root when uplink and active WAN have no routable IPv6
    assert (
        normalize_legacy_wan_ipv6(
            {
                "uplink": {"ip6": "::"},
                "wan1": {"ip6": "::1"},
                "ipv6": ["fe80::1", "2001:db8:f00d::2"],
            },
            active_wan={"id": "WAN1"},
        )
        == "2001:db8:f00d::2"
    )


def test_wan_ipv6_value_reads_merged_and_fallbacks() -> None:
    """wan_ipv6_value checks merged wan_ipv6, uplink, active WAN entry, then root."""
    assert wan_ipv6_value({"wan_ipv6": "2001:db8::1"}) == "2001:db8::1"
    assert (
        wan_ipv6_value(
            {
                "wan_ipv6": "fe80::1",
                "uplink": {"ip6": "2001:db8::2"},
            }
        )
        == "2001:db8::2"
    )
    assert (
        wan_ipv6_value(
            {
                "active_wan": {"id": "WAN2"},
                "wans": [
                    "invalid",
                    {"key": "wan", "name": "WAN", "ip6": "2001:db8::1"},
                    {"key": "wan2", "name": "WAN2", "ip6": "2001:db8::2"},
                ],
            }
        )
        == "2001:db8::2"
    )
    # Falls back to extract_routable_ipv6(wan) when direct ip6 is absent
    assert (
        wan_ipv6_value(
            {
                "active_wan": {"id": "WAN1"},
                "wans": [
                    {
                        "key": "wan",
                        "name": "WAN",
                        "ipv6": ["fe80::1", "2001:db8::99/64"],
                    }
                ],
            }
        )
        == "2001:db8::99"
    )
    assert wan_ipv6_value({"ipv6_address": "2001:db8::3"}) == "2001:db8::3"
    assert wan_ipv6_value({"ip6": "fe80::1"}) is None


def test_normalize_legacy_wans_extracts_per_wan_ipv4_and_routable_ipv6() -> None:
    """Per-WAN normalization falls back to wanN IPv4 and extracts routable IPv6."""
    wans = normalize_legacy_wans(
        {
            "wan1": {
                "ifname": "eth8",
                "up": True,
                "ip": "198.51.100.7",
                "ipv6": ["fe80::1", "2001:db8:1::10/64"],
            },
            "wan2": {
                "ifname": "eth9",
                "up": True,
                "ip": "203.0.113.2",
                "ip6": "fe80::2",
            },
            "wan3": {
                "ifname": "eth10",
                "up": True,
                "ip": "192.0.2.3",
                "ip6": "2001:db8:3::30",
            },
            "last_wan_status": {
                "WAN": "online",
                "WAN2": "online",
                "WAN3": "online",
            },
            "last_wan_interfaces": {
                # Missing IP in last_wan_interfaces falls back to wan1.ip
                "WAN": {"alive": True},
                # Valid IPv4 + routable IPv6 in last_wan_interfaces wins over wan2
                "WAN2": {
                    "ip": "203.0.113.99",
                    "ip6": "2001:db8:2::20",
                    "alive": True,
                },
                # Unspecified IPv4 falls back to wan3.ip; link-local falls back to wan3
                "WAN3": {
                    "ip": "0.0.0.0",  # noqa: S104
                    "ip6": "fe80::3",
                    "alive": True,
                },
            },
        }
    )

    by_key = {wan["key"]: wan for wan in wans}
    assert by_key["wan"]["ip"] == "198.51.100.7"
    assert by_key["wan"]["ip6"] == "2001:db8:1::10"
    assert by_key["wan2"]["ip"] == "203.0.113.99"
    assert by_key["wan2"]["ip6"] == "2001:db8:2::20"
    assert by_key["wan3"]["ip"] == "192.0.2.3"
    assert by_key["wan3"]["ip6"] == "2001:db8:3::30"

    # WAN without any routable IPv6 omits ip6 cleanly
    (no_v6,) = normalize_legacy_wans(
        {
            "wan1": {"ifname": "eth8", "up": True, "ip6": "fe80::1"},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
        }
    )
    assert "ip6" not in no_v6


def test_wan_entry_ip_value_helpers_validate_strictly() -> None:
    """Per-WAN IPv4 and IPv6 value helpers reject invalid/non-routable values."""
    assert wan_entry_ipv4_value({"ip": "198.51.100.7"}) == "198.51.100.7"
    assert wan_entry_ipv4_value({"ip": "0.0.0.0"}) is None  # noqa: S104
    assert wan_entry_ipv4_value({"ip": "not-an-ip"}) is None
    assert wan_entry_ipv4_value({"ip": "2001:db8::1"}) is None
    assert wan_entry_ipv4_value({}) is None

    assert wan_entry_ipv6_value({"ip6": "2001:db8::1"}) == "2001:db8::1"
    assert wan_entry_ipv6_value({"ip6": "fe80::1"}) is None
    assert wan_entry_ipv6_value({"ip6": "::"}) is None
    assert wan_entry_ipv6_value({"ip6": "::1"}) is None
    assert wan_entry_ipv6_value({"ipv6": ["2001:db8::2/64"]}) == "2001:db8::2"
    assert wan_entry_ipv6_value({}) is None


async def test_gateway_wan_ipv6_sensor_defaults_filtering_and_reuse(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Gateway exposes diagnostic wan_ipv6, disabled by default, filtered."""
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.7", "ip6": "fe80::1"},
            "wan1": {
                "ifname": "eth8",
                "up": True,
                "ip": "198.51.100.7",
                "ipv6": ["fe80::1", "2606:4700:4700::1111/64"],
            },
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    wan_ipv6_uid = f"default_{_GATEWAY_ID}_wan_ipv6"
    wan_ipv6_entity_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, wan_ipv6_uid
    )
    assert wan_ipv6_entity_id is not None

    reg_entry = entity_registry.async_get(wan_ipv6_entity_id)
    assert reg_entry is not None
    assert reg_entry.entity_category is EntityCategory.DIAGNOSTIC
    assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # Enable and reload to observe live state
    entity_registry.async_update_entity(wan_ipv6_entity_id, disabled_by=None)
    await _reload_entry(hass, mock_config_entry, network)

    state = hass.states.get(wan_ipv6_entity_id)
    assert state is not None
    assert state.state == "2606:4700:4700::1111"

    # Transient legacy fetch failure reuses previous wan_ipv6
    network.devices.get_legacy_site_devices.side_effect = UniFiConnectionError(
        "transient"
    )
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()
    reused = hass.states.get(wan_ipv6_entity_id)
    assert reused is not None
    assert reused.state == "2606:4700:4700::1111"

    # When gateway only reports link-local/unspecified/loopback, sensor reports unknown
    network.devices.get_legacy_site_devices.side_effect = None
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "uplink": {"ip": "198.51.100.7", "ip6": "fe80::1"},
            "wan1": {
                "ifname": "eth8",
                "up": True,
                "ipv6": ["fe80::1", "::", "::1"],
            },
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
        }
    ]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()
    filtered = hass.states.get(wan_ipv6_entity_id)
    assert filtered is not None
    assert filtered.state == STATE_UNKNOWN


async def test_diagnostics_redacts_gateway_and_per_wan_ipv6(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Download diagnostics redacts wan_ipv6 and per-WAN ip6 addresses."""
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.7", "ip6": "2606:4700:4700::1111"},
            "wan1": {
                "ifname": "eth8",
                "up": True,
                "ip": "198.51.100.7",
                "ip6": "2606:4700:4700::1111",
            },
            "wan2": {
                "ifname": "eth9",
                "up": True,
                "ip": "203.0.113.2",
                "ip6": "2606:4700:4700::2222",
            },
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    diag = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    serialized = str(diag)
    assert "2606:4700:4700::1111" not in serialized
    assert "2606:4700:4700::2222" not in serialized
    assert "198.51.100.7" not in serialized
    assert "203.0.113.2" not in serialized


async def test_multi_wan_exposes_per_wan_ipv4_and_ipv6_diagnostic_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Multi-WAN gateways expose per-WAN IPv4/IPv6 sensors, off by default."""
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.7", "ip6": "2606:4700:4700::1111"},
            "wan1": {
                "ifname": "eth8",
                "up": True,
                "ip": "198.51.100.7",
                "ipv6": ["fe80::1", "2606:4700:4700::1111/64"],
            },
            "wan2": {
                "ifname": "eth9",
                "up": True,
                "ip": "203.0.113.2",
                "ip6": "fe80::2",
            },
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    expected_uids = (
        f"default_{_GATEWAY_ID}_wan_ipv4_wan",
        f"default_{_GATEWAY_ID}_wan_ipv6_wan",
        f"default_{_GATEWAY_ID}_wan_ipv4_wan2",
        f"default_{_GATEWAY_ID}_wan_ipv6_wan2",
    )
    entity_ids: dict[str, str] = {}
    for uid in expected_uids:
        entity_id = entity_registry.async_get_entity_id("sensor", DOMAIN, uid)
        assert entity_id is not None, f"Missing expected entity {uid}"
        entry = entity_registry.async_get(entity_id)
        assert entry is not None
        assert entry.entity_category is EntityCategory.DIAGNOSTIC
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        entity_ids[uid] = entity_id

    # Gateway wan_ipv6 and per-WAN WAN1 IPv6 must not collide on entity_id
    gateway_ipv6_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_ipv6"
    )
    assert gateway_ipv6_id is not None
    assert gateway_ipv6_id != entity_ids[f"default_{_GATEWAY_ID}_wan_ipv6_wan"]
    assert not entity_ids[f"default_{_GATEWAY_ID}_wan_ipv6_wan"].endswith("_2")

    # Enable all four per-WAN IP sensors and reload
    for entity_id in entity_ids.values():
        entity_registry.async_update_entity(entity_id, disabled_by=None)
    await _reload_entry(hass, mock_config_entry, network)

    wan1_v4 = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv4_wan"])
    wan1_v6 = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv6_wan"])
    wan2_v4 = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv4_wan2"])
    wan2_v6 = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv6_wan2"])
    assert wan1_v4 is not None
    assert wan1_v4.state == "198.51.100.7"
    assert wan1_v4.name.endswith("WAN1 IPv4")
    assert wan1_v6 is not None
    assert wan1_v6.state == "2606:4700:4700::1111"
    assert wan1_v6.name.endswith("WAN1 IPv6")
    assert wan2_v4 is not None
    assert wan2_v4.state == "203.0.113.2"
    assert wan2_v4.name.endswith("WAN2 IPv4")
    # WAN2 only had fe80::2 -> filtered out -> unknown
    assert wan2_v6 is not None
    assert wan2_v6.state == STATE_UNKNOWN

    # Refresh: WAN2 gains routable IPv6 and WAN1 disappears -> WAN1 reports unknown
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "wan2": {
                "ifname": "eth9",
                "up": True,
                "ip": "203.0.113.5",
                "ip6": "2606:4700:4700::2222",
            },
            "last_wan_status": {"WAN2": "online"},
            "last_wan_interfaces": {"WAN2": {"alive": True}},
        }
    ]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()

    wan1_v4_gone = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv4_wan"])
    wan1_v6_gone = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv6_wan"])
    wan2_v4_new = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv4_wan2"])
    wan2_v6_new = hass.states.get(entity_ids[f"default_{_GATEWAY_ID}_wan_ipv6_wan2"])
    assert wan1_v4_gone is not None
    assert wan1_v4_gone.state == STATE_UNKNOWN
    assert wan1_v6_gone is not None
    assert wan1_v6_gone.state == STATE_UNKNOWN
    assert wan2_v4_new is not None
    assert wan2_v4_new.state == "203.0.113.5"
    assert wan2_v6_new is not None
    assert wan2_v6_new.state == "2606:4700:4700::2222"

    # Refresh: gateway loses all WAN sections -> per-WAN IP sensors report unknown
    network.devices.get_legacy_site_devices.return_value = [{"mac": _GATEWAY_MAC}]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()
    wan2_v4_no_wans = hass.states.get(
        entity_ids[f"default_{_GATEWAY_ID}_wan_ipv4_wan2"]
    )
    assert wan2_v4_no_wans is not None
    assert wan2_v4_no_wans.state == STATE_UNKNOWN


async def test_single_wan_omits_per_wan_ip_sensors_and_discovers_on_second_wan(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Single-WAN omits per-WAN IP sensors; adding a second WAN discovers them."""
    network = _network_client_with_legacy(
        {
            "wan1": {
                "ifname": "eth8",
                "up": True,
                "ip": "198.51.100.7",
                "ip6": "2606:4700:4700::1111",
            },
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    # Gateway-level wan_ip and wan_ipv6 exist
    assert (
        entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_ip"
        )
        is not None
    )
    assert (
        entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_ipv6"
        )
        is not None
    )
    # Per-WAN IPv4/IPv6 sensors are NOT created on single-WAN
    assert (
        entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_ipv4_wan"
        )
        is None
    )
    assert (
        entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_ipv6_wan"
        )
        is None
    )

    # Second WAN appears on a subsequent poll -> per-WAN IP sensors are discovered
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
            "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    ]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()

    for suffix in ("wan_ipv4_wan", "wan_ipv6_wan", "wan_ipv4_wan2", "wan_ipv6_wan2"):
        assert (
            entity_registry.async_get_entity_id(
                "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{suffix}"
            )
            is not None
        )
