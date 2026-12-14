# Copyright 2026 UniFi Insights contributors
"""Tests for gateway WAN reachability, physical link, IP, and Active WAN naming."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN, EntityCategory
from homeassistant.helpers import entity_registry as er
from unifi_official_api.network import UniFiNetworkClient
from unifi_official_api.protect import UniFiProtectClient

from custom_components.unifi_insights.const import DOMAIN
from custom_components.unifi_insights.data_transforms import (
    active_wan_attributes,
    active_wan_name_value,
    normalize_legacy_active_wan,
    normalize_legacy_wan_ip,
    normalize_legacy_wans,
    wan_ip_value,
    wan_status_value,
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
    *,
    v1_gateway_overrides: dict[str, Any] | None = None,
) -> NonCallableMagicMock:
    """Return a Network client seeded with one UDM Pro gateway and legacy payload."""
    client = autospec_client(UniFiNetworkClient)
    seed_network_client(client)
    gateway = copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API)
    if v1_gateway_overrides:
        gateway.update(v1_gateway_overrides)
    client.devices.get_all.return_value = [gateway]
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
    protect = _protect_client()
    mock_config_entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=protect),
        ),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED


def test_normalize_legacy_wans_cross_checks_physical_link_state() -> None:
    """An unplugged WAN cable (up=False) overrides stale online/alive reachability."""
    wans = normalize_legacy_wans(
        {
            "wan1": {"type": "ethernet", "name": "eth8", "up": False},
            "wan2": {"type": "ethernet", "name": "eth9", "up": True},
            "wan3": {"type": "ethernet", "name": "eth10", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "offline"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
                "WAN3": {"ip": "203.0.113.3", "alive": True},
                "WAN4": {"ip": "203.0.113.4", "alive": True},
            },
        }
    )

    by_key = {wan["key"]: wan for wan in wans}
    assert by_key["wan"]["up"] is False
    assert by_key["wan"]["connected"] is False
    assert by_key["wan2"]["up"] is True
    assert by_key["wan2"]["connected"] is False
    assert by_key["wan3"]["up"] is True
    assert by_key["wan3"]["connected"] is True
    assert by_key["wan4"]["up"] is None
    assert by_key["wan4"]["connected"] is True


async def test_wan_link_reports_disconnected_when_physical_link_is_down(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: wan_link reports off when wan1.up is False despite stale alive."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "name": "eth8", "up": False},
            "wan2": {"ifname": "eth9", "name": "eth9", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    wan1_entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_link_wan"
    )
    wan2_entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_link_wan2"
    )
    assert wan1_entity_id is not None
    assert wan2_entity_id is not None
    assert hass.states.get(wan1_entity_id) is not None
    assert hass.states.get(wan1_entity_id).state == STATE_OFF  # type: ignore[union-attr]
    assert hass.states.get(wan2_entity_id) is not None
    assert hass.states.get(wan2_entity_id).state == STATE_ON  # type: ignore[union-attr]


def test_wan_status_value_uses_wan_reachability_and_falls_back_to_online_state() -> (
    None
):
    """wan_status uses WAN reachability when present, else gateway online state."""
    # All WANs unplugged (even with stale connected=True) -> False
    assert (
        wan_status_value(
            {
                "state": "ONLINE",
                "wans": [
                    {"key": "wan", "connected": True, "up": False},
                ],
            }
        )
        is False
    )
    # Failover WAN still reachable -> True
    assert (
        wan_status_value(
            {
                "state": "ONLINE",
                "wans": [
                    {"key": "wan", "connected": False, "up": False},
                    {"key": "wan2", "connected": True, "up": True},
                ],
            }
        )
        is True
    )
    # Non-boolean connected falls back to status/alive
    assert (
        wan_status_value(
            {
                "state": "ONLINE",
                "wans": [
                    "not-a-dict",
                    {"key": "wan", "status": "online"},
                ],
            }
        )
        is True
    )
    assert (
        wan_status_value(
            {
                "state": "ONLINE",
                "wans": [
                    {"key": "wan", "alive": False},
                ],
            }
        )
        is False
    )
    # Absent or empty WAN list falls back to gateway online state
    assert wan_status_value({"state": "ONLINE"}) is True
    assert wan_status_value({"state": "ONLINE", "wans": []}) is True
    assert wan_status_value({"state": "OFFLINE"}) is False
    assert wan_status_value({"state": "GETTING_READY"}) is None


async def test_wan_status_detects_wan_outage_while_gateway_is_online(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: wan_status is off on WAN outage while gateway stays online."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": False},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    wan_status_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_status"
    )
    assert wan_status_id is not None
    state = hass.states.get(wan_status_id)
    assert state is not None
    assert state.state == STATE_OFF


async def test_wan_status_stays_on_when_failover_wan_is_reachable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: wan_status stays on when any WAN has internet reachability."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": False},
            "wan2": {"ifname": "eth9", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    wan_status_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_status"
    )
    assert wan_status_id is not None
    state = hass.states.get(wan_status_id)
    assert state is not None
    assert state.state == STATE_ON


async def test_multi_wan_exposes_diagnostic_physical_link_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Multi-WAN gateways expose diagnostic physical link sensors, off by default."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": False},
            "wan2": {"ifname": "eth9", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "offline"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": False},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    phys_wan1_uid = f"default_{_GATEWAY_ID}_wan_physical_link_wan"
    phys_wan2_uid = f"default_{_GATEWAY_ID}_wan_physical_link_wan2"
    phys_wan1_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, phys_wan1_uid
    )
    phys_wan2_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, phys_wan2_uid
    )
    assert phys_wan1_id is not None
    assert phys_wan2_id is not None

    entry1 = entity_registry.async_get(phys_wan1_id)
    entry2 = entity_registry.async_get(phys_wan2_id)
    assert entry1 is not None
    assert entry2 is not None
    assert entry1.entity_category is EntityCategory.DIAGNOSTIC
    assert entry2.entity_category is EntityCategory.DIAGNOSTIC
    assert entry1.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entry2.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # Enable both diagnostic sensors and reload to verify live physical link states
    # (even when WAN2 has physical link up=True while internet status is offline).
    entity_registry.async_update_entity(phys_wan1_id, disabled_by=None)
    entity_registry.async_update_entity(phys_wan2_id, disabled_by=None)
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

    state1 = hass.states.get(phys_wan1_id)
    state2 = hass.states.get(phys_wan2_id)
    assert state1 is not None
    assert state1.state == STATE_OFF
    assert state1.name.endswith("WAN1 physical link")
    assert state2 is not None
    assert state2.state == STATE_ON
    assert state2.name.endswith("WAN2 physical link")

    # When physical up is omitted for a WAN, the sensor reports unknown.
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
        }
    ]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()
    state1_missing = hass.states.get(phys_wan1_id)
    assert state1_missing is not None
    assert state1_missing.state == STATE_UNKNOWN

    # When the WAN disappears entirely from the gateway, physical link reports unknown.
    network.devices.get_legacy_site_devices.return_value = [
        {"mac": _GATEWAY_MAC, "last_wan_status": {"WAN2": "online"}}
    ]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()
    state1_gone = hass.states.get(phys_wan1_id)
    assert state1_gone is not None
    assert state1_gone.state == STATE_UNKNOWN


async def test_single_wan_omits_physical_link_sensor_and_keeps_wan_link(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Single-WAN gateways omit wan_physical_link while keeping existing wan_link."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": True},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    assert (
        entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_link_wan"
        )
        is not None
    )
    assert (
        entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_physical_link_wan"
        )
        is None
    )


def test_wan_ip_prefers_active_wan_uplink_ipv4_and_falls_back_to_gateway_ip() -> None:
    """wan_ip prefers active WAN uplink IPv4, ignoring 0.0.0.0/IPv6, then falls back."""
    # Direct uplink IPv4 wins
    assert (
        normalize_legacy_wan_ip(
            {
                "uplink": {"ip": "203.0.113.55", "name": "eth8"},
                "wan1": {"ifname": "eth8", "ip": "198.51.100.7", "up": True},
            }
        )
        == "203.0.113.55"
    )
    # Unspecified or IPv6 uplink.ip falls back to active WAN candidate IPv4
    assert (
        normalize_legacy_wan_ip(
            {
                "uplink": {"ip": "0.0.0.0", "name": "eth8"},  # noqa: S104
                "wan1": {"ifname": "eth8", "ip": "198.51.100.7", "up": True},
            },
            active_wan={
                "id": "WAN1",
                "display_name": "WAN1",
                "match_source": "uplink_interface",
            },
        )
        == "198.51.100.7"
    )
    assert (
        normalize_legacy_wan_ip(
            {
                "uplink": {"ip": "2001:db8::1"},
                "wan1": {"ifname": "eth8", "up": True},
            }
        )
        is None
    )
    assert normalize_legacy_wan_ip({"uplink": {"ip": "not-an-ip"}}) is None

    # Sensor helper preference order: wan_ip -> uplink.ip -> active WAN -> gateway IP
    assert (
        wan_ip_value({"wan_ip": "203.0.113.55", "ipAddress": "192.168.1.1"})
        == "203.0.113.55"
    )
    assert (
        wan_ip_value({"uplink": {"ip": "203.0.113.56"}, "ipAddress": "192.168.1.1"})
        == "203.0.113.56"
    )
    assert (
        wan_ip_value(
            {
                "ipAddress": "192.168.1.1",
                "active_wan": {"id": "WAN2", "display_name": "WAN2"},
                "wans": [
                    {"key": "wan", "name": "WAN", "ip": "198.51.100.1"},
                    {"key": "wan2", "name": "WAN2", "ip": "203.0.113.77"},
                ],
            }
        )
        == "203.0.113.77"
    )
    assert (
        wan_ip_value({"uplink": {"ip": "0.0.0.0"}, "ipAddress": "192.168.1.1"})  # noqa: S104
        == "192.168.1.1"
    )
    assert wan_ip_value({"ip_address": "10.0.0.1"}) == "10.0.0.1"


async def test_wan_ip_sensor_uses_uplink_ipv4_and_falls_back_when_absent(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: wan_ip reports uplink IPv4 when present, gateway IP when absent."""
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "203.0.113.55", "name": "eth8"},
            "wan1": {"ifname": "eth8", "ip": "203.0.113.55", "up": True},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "203.0.113.55", "alive": True}},
        },
        v1_gateway_overrides={"ipAddress": "192.168.1.1"},
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    wan_ip_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_ip"
    )
    assert wan_ip_id is not None
    reg_entry = entity_registry.async_get(wan_ip_id)
    assert reg_entry is not None
    assert reg_entry.entity_category is EntityCategory.DIAGNOSTIC
    assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    entity_registry.async_update_entity(wan_ip_id, disabled_by=None)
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

    state = hass.states.get(wan_ip_id)
    assert state is not None
    assert state.state == "203.0.113.55"

    # Transient legacy fetch failure reuses wan_ip within the bounded retry window.
    network.devices.get_legacy_site_devices.side_effect = RuntimeError("transient")
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()
    reused_state = hass.states.get(wan_ip_id)
    assert reused_state is not None
    assert reused_state.state == "203.0.113.55"

    # When uplink IP is unavailable, wan_ip falls back to the gateway's own IP.
    network.devices.get_legacy_site_devices.side_effect = None
    network.devices.get_legacy_site_devices.return_value = [
        {"mac": _GATEWAY_MAC, "uplink": {"ip": "0.0.0.0"}}  # noqa: S104
    ]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()

    fallback_state = hass.states.get(wan_ip_id)
    assert fallback_state is not None
    assert fallback_state.state == "192.168.1.1"


def test_active_wan_only_wan_up_and_only_wan_alive_fallbacks_and_ties() -> None:
    """Active WAN falls back to sole up then sole reachable WAN, else None on ties."""
    # Sole physically up WAN (no uplink block) -> only_wan_up
    assert normalize_legacy_active_wan(
        {
            "wan1": {"ifname": "eth8", "up": False},
            "wan2": {"ifname": "eth9", "up": True},
            "last_wan_status": {"WAN": "offline", "WAN2": "offline"},
        }
    ) == {"id": "WAN2", "display_name": "WAN2", "match_source": "only_wan_up"}

    # Both physically up, only WAN2 reachable -> only_wan_alive
    assert normalize_legacy_active_wan(
        {
            "wan1": {"ifname": "eth8", "up": True},
            "wan2": {"ifname": "eth9", "up": True},
            "last_wan_status": {"WAN": "offline", "WAN2": "online"},
        }
    ) == {"id": "WAN2", "display_name": "WAN2", "match_source": "only_wan_alive"}

    # No up booleans, only WAN1 alive -> only_wan_alive
    assert normalize_legacy_active_wan(
        {
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "", "alive": False},
            }
        }
    ) == {"id": "WAN1", "display_name": "WAN", "match_source": "only_wan_alive"}

    # Unplugged WAN with stale alive=True is NOT considered reachable
    assert (
        normalize_legacy_active_wan(
            {
                "wan1": {"ifname": "eth8", "up": False},
                "wan2": {"ifname": "eth9", "up": False},
                "last_wan_status": {"WAN": "online"},
                "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
            }
        )
        is None
    )

    # Genuine multi-WAN tie (both up and both reachable, no uplink match) -> None
    assert (
        normalize_legacy_active_wan(
            {
                "wan1": {"ifname": "eth8", "up": True},
                "wan2": {"ifname": "eth9", "up": True},
                "last_wan_status": {"WAN": "online", "WAN2": "online"},
            }
        )
        is None
    )

    # Uplink IP tie does not fall through to only_wan_up
    assert (
        normalize_legacy_active_wan(
            {
                "uplink": {"ip": "100.64.0.1"},
                "wan1": {"ifname": "eth8", "ip": "100.64.0.1", "up": True},
                "wan2": {"ifname": "eth9", "ip": "100.64.0.1", "up": False},
            }
        )
        is None
    )


def test_active_wan_chassis_port_and_friendly_name_resolution() -> None:
    """Chassis port labels come only from controller port metadata, never ethN math."""
    # physical_ports + friendly comment skips raw kernel name eth8
    res = normalize_legacy_active_wan(
        {
            "uplink": {"ip": "198.51.100.7", "name": "ppp0"},
            "wan1": {
                "comment": "Primary Fiber",
                "name": "eth8",
                "ifname": "eth8",
                "uplink_ifname": "ppp0",
                "ip": "198.51.100.7",
                "physical_ports": [9],
                "up": True,
            },
            "last_wan_status": {"WAN": "online"},
        }
    )
    assert res == {
        "id": "WAN1",
        "display_name": "Primary Fiber (Port 9)",
        "match_source": "uplink_ip",
    }
    assert active_wan_name_value({"active_wan": res}) == "Primary Fiber (Port 9)"
    assert active_wan_attributes({"active_wan": res}) == {
        "display_name": "Primary Fiber (Port 9)",
        "match_source": "uplink_ip",
    }
    assert active_wan_name_value({}) is None

    # port_table supplies both chassis port and custom friendly name
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "eth8"},
            "wan1": {"ifname": "eth8", "name": "eth8", "up": True},
            "port_table": [
                {"port_idx": 9, "ifname": "eth8", "name": "AT&T Fiber"},
            ],
            "last_wan_status": {"WAN": "online"},
        }
    ) == {
        "id": "WAN1",
        "display_name": "AT&T Fiber (Port 9)",
        "match_source": "uplink_interface",
    }

    # Generic "Port 9" in port_table does not become "Port 9 (Port 9)"
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "eth8"},
            "wan1": {"ifname": "eth8", "name": "eth8", "up": True},
            "port_table": [
                {"port_idx": 9, "ifname": "eth8", "name": "Port 9"},
            ],
            "last_wan_status": {"WAN": "online"},
        }
    ) == {
        "id": "WAN1",
        "display_name": "WAN (Port 9)",
        "match_source": "uplink_interface",
    }

    # Never derive Port 9 by arithmetic from eth8 when controller metadata is absent
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "eth8"},
            "wan1": {"ifname": "eth8", "name": "eth8", "up": True},
            "last_wan_status": {"WAN": "online"},
        }
    ) == {
        "id": "WAN1",
        "display_name": "WAN",
        "match_source": "uplink_interface",
    }

    # Already-qualified friendly name is not duplicated with "(Port 9)"
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "eth8"},
            "wan1": {
                "ifname": "eth8",
                "name": "Fiber (Port 9)",
                "physical_ports": [9],
                "up": True,
            },
        }
    ) == {
        "id": "WAN1",
        "display_name": "Fiber (Port 9)",
        "match_source": "uplink_interface",
    }

    # Dict-style physical_ports with multiple ports and direct port_idx
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "eth8"},
            "wan1": {
                "ifname": "eth8",
                "comment": "Bonded",
                "physical_ports": [{"port_idx": 9}, {"idx": 10}, {"port_idx": 9}],
                "up": True,
            },
        }
    ) == {
        "id": "WAN1",
        "display_name": "Bonded (Ports 9, 10)",
        "match_source": "uplink_interface",
    }
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "eth9"},
            "wan2": {
                "ifname": "eth9",
                "name": "Starlink",
                "port_idx": 10,
                "physical_ports": [True, 0, -1, "bad"],
                "up": True,
            },
        }
    ) == {
        "id": "WAN2",
        "display_name": "Starlink (Port 10)",
        "match_source": "uplink_interface",
    }


async def test_active_wan_name_sensor_enabled_and_synced_with_active_wan(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: active_wan_name is enabled by default and matches active_wan."""
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.7", "name": "ppp0"},
            "wan1": {
                "comment": "Primary Fiber",
                "ifname": "eth8",
                "name": "eth8",
                "uplink_ifname": "ppp0",
                "ip": "198.51.100.7",
                "physical_ports": [9],
                "up": True,
            },
            "wan2": {
                "ifname": "eth9",
                "name": "eth9",
                "ip": "203.0.113.2",
                "up": True,
            },
            "port_table": [
                {"port_idx": 9, "ifname": "eth8", "name": "Port 9"},
                {"port_idx": 10, "ifname": "eth9", "name": "Backup LTE"},
            ],
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    active_wan_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_active_wan"
    )
    active_wan_name_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_active_wan_name"
    )
    assert active_wan_id is not None
    assert active_wan_name_id is not None

    name_entry = entity_registry.async_get(active_wan_name_id)
    assert name_entry is not None
    assert name_entry.disabled_by is None

    active_state = hass.states.get(active_wan_id)
    name_state = hass.states.get(active_wan_name_id)
    assert active_state is not None
    assert name_state is not None
    assert active_state.state == "WAN1"
    assert name_state.state == "Primary Fiber (Port 9)"
    assert active_state.attributes["display_name"] == name_state.state

    # Failover to WAN2 updates both sensors in lockstep
    network.devices.get_legacy_site_devices.return_value[0]["uplink"] = {
        "ip": "203.0.113.2",
        "name": "eth9",
    }
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()

    active_state = hass.states.get(active_wan_id)
    name_state = hass.states.get(active_wan_name_id)
    assert active_state is not None
    assert name_state is not None
    assert active_state.state == "WAN2"
    assert name_state.state == "Backup LTE (Port 10)"
    assert active_state.attributes["display_name"] == name_state.state


def test_wan_edge_cases_scalar_ports_port_table_and_wan_ip_fallbacks() -> None:
    """Cover scalar physical_ports, malformed port_table, bare wan, and IP fallbacks."""
    # Scalar physical_ports, bare "wan" overridden by "wan1", explicit friendly match
    assert normalize_legacy_active_wan(
        {
            "active_wan": "Primary Fiber",
            "wan": {"ifname": "eth7", "up": False},
            "wan1": {
                "ifname": "eth8",
                "comment": "Secondary Label",
                "physical_ports": 11,
                "up": True,
            },
            "last_wan_interfaces": {
                "WAN": {
                    "comment": "Primary Fiber",
                    "physical_ports": 9,
                    "alive": "yes",
                }
            },
        }
    ) == {
        "id": "WAN1",
        "display_name": "Primary Fiber (Port 9)",
        "match_source": "explicit",
    }

    # Bare "wan" appearing after "wan1" does not overwrite "wan1"
    assert normalize_legacy_active_wan(
        {
            "wan1": {"ifname": "eth8", "up": True},
            "wan": {"ifname": "eth7", "up": False},
        }
    ) == {
        "id": "WAN1",
        "display_name": "WAN1",
        "match_source": "only_wan_up",
    }

    # port_table handles non-mappings, missing/duplicate port_idx, uplink fallback,
    # and unmatched port_table entries cleanly
    assert normalize_legacy_active_wan(
        {
            "uplink": {"name": "ppp0"},
            "wan1": {"ifname": "eth8", "uplink_ifname": "ppp0", "up": True},
            "port_table": [
                "not-a-dict",
                {"port_idx": 1, "ifname": "eth0", "name": "LAN"},
                {"port_idx": 0, "ifname": "ppp0"},
                {"port_idx": 9, "ifname": "ppp0", "name": "Fiber"},
                {"port_idx": 9, "ifname": "ppp0", "name": "Duplicate"},
            ],
        }
    ) == {
        "id": "WAN1",
        "display_name": "Fiber (Port 9)",
        "match_source": "uplink_interface",
    }
    assert normalize_legacy_active_wan(
        {
            "uplink": {"ip": "198.51.100.7"},
            "wan1": {"ip": "198.51.100.7", "up": True},
            "port_table": [{"port_idx": 9, "ifname": "eth8"}],
        }
    ) == {
        "id": "WAN1",
        "display_name": "WAN1",
        "match_source": "uplink_ip",
    }

    # normalize_legacy_wan_ip falls back to last_wan_interfaces, else None if absent
    assert (
        normalize_legacy_wan_ip(
            {
                "last_wan_interfaces": {
                    "WAN": {"ip": "0.0.0.0"},  # noqa: S104
                    "WAN2": {"ip": "203.0.113.88"},
                }
            },
            active_wan={"id": "WAN2"},
        )
        == "203.0.113.88"
    )
    assert (
        normalize_legacy_wan_ip(
            {"last_wan_interfaces": {"WAN": {"ip": "0.0.0.0"}}},  # noqa: S104
            active_wan={"id": "WAN2"},
        )
        is None
    )

    # wan_ip_value ignores non-mapping wans and missing active IP, falling back to GW IP
    assert (
        wan_ip_value(
            {
                "ipAddress": "192.168.1.1",
                "active_wan": {"id": "WAN2"},
                "wans": [
                    "not-a-dict",
                    {"key": "wan2", "name": "WAN2", "ip": None},
                ],
            }
        )
        == "192.168.1.1"
    )
