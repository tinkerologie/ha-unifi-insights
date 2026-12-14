# Copyright 2026 UniFi Insights contributors
"""Tests for local Gateway ISP geolocation parsing and sensor entities (#589)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, STATE_UNKNOWN, EntityCategory
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api.network import UniFiNetworkClient
from unifi_official_api.network.models import Site
from unifi_official_api.protect import UniFiProtectClient
from unifi_official_api.site_manager import UniFiSiteManagerClient

from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONNECTION_TYPE_REMOTE,
    DOMAIN,
)
from custom_components.unifi_insights.data_transforms import (
    normalize_legacy_wan_geo,
    wan_asn_value,
    wan_city_value,
    wan_country_value,
    wan_display_label,
    wan_geo_field_for_wan,
    wan_isp_organization_value,
    wan_isp_value,
)
from custom_components.unifi_insights.sensor import (
    PER_WAN_GEO_SENSOR_TYPES,
    UnifiInsightsWanGeoSensor,
)
from tests.fixtures.command_owners import (
    autospec_client,
    seed_network_client,
    seed_protect_client,
)
from tests.fixtures.library_responses import (
    SAMPLE_PDU_DEVICE,
    SAMPLE_UDM_PRO_OVERVIEW_API,
    SAMPLE_UDM_PRO_STATS,
)

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant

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


async def _setup_network_entry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    network: NonCallableMagicMock,
) -> None:
    """Set up a config entry backed by the given mocked Network client."""
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
    config_entry.add_to_hass(hass)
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
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED


def test_normalize_legacy_wan_geo_merges_blocks_in_precedence_order() -> None:
    """geo_info takes precedence over active_geo_info and last_geo_info per field."""
    legacy_device = {
        "geo_info": {
            "WAN": {
                "isp_name": "  FiberCo  ",
                "isp_organization": "FiberCo Holdings Ltd",
                "asn": 64512,
                "city": "Melbourne",
                "country_name": "Australia",
                # Sensitive/non-allowlisted fields must never be retained.
                "address": "198.51.100.7",
                "latitude": -37.8136,
                "longitude": 144.9631,
            },
            "WAN2": {
                "isp": "BackupNet",
                "isp_org": "BackupNet Pty Ltd",
                "isp_asn": "AS64513",
                "city": "Sydney",
                "country": "Australia",
            },
            "LAN": {"isp_name": "IgnoredLan"},
        },
        "active_geo_info": {
            "WAN": {
                "isp_name": "DoNotOverwrite",
                "city": "DoNotOverwriteCity",
            },
            "WAN3": {
                "isp_name": "Starlink",
                "organization": "SpaceX Services",
                "asn": "14593",
            },
        },
        "last_geo_info": {
            "WAN3": {
                "isp_name": "OldProvider",
                "city": "Perth",
                "country_name": "Australia",
            },
        },
    }

    result = normalize_legacy_wan_geo(legacy_device)

    assert result == {
        "WAN1": {
            "isp_name": "FiberCo",
            "isp_organization": "FiberCo Holdings Ltd",
            "asn": "64512",
            "city": "Melbourne",
            "country_name": "Australia",
        },
        "WAN2": {
            "isp_name": "BackupNet",
            "isp_organization": "BackupNet Pty Ltd",
            "asn": "AS64513",
            "city": "Sydney",
            "country_name": "Australia",
        },
        "WAN3": {
            "isp_name": "Starlink",
            "isp_organization": "SpaceX Services",
            "asn": "14593",
            "city": "Perth",
            "country_name": "Australia",
        },
    }


def test_normalize_legacy_wan_geo_handles_malformed_and_invalid_values() -> None:
    """Malformed blocks, bad ASN values, and oversized strings are dropped safely."""
    legacy_device = {
        "geo_info": {
            "WAN": {
                "isp_name": "   ",
                "isp": "ValidISP",
                "isp_organization": "X" * 256,
                "asn": True,
                "isp_asn": 0,
                "city": 12345,
                "country_name": ["Australia"],
            },
            "WAN2": {
                "asn": -5,
                "isp_asn": 4_294_967_296,
                "city": "",
            },
            "WAN3": "not-a-dict",
            123: {"isp_name": "NonStringKey"},
        },
        "active_geo_info": ["not", "a", "mapping"],
        "last_geo_info": {
            "WAN": {
                "asn": 3.14,
                "isp_asn": "0",
                "country": "Australia",
            },
            "WAN2": {
                "asn": 4_294_967_295,
            },
        },
    }

    assert normalize_legacy_wan_geo(legacy_device) == {
        "WAN1": {
            "isp_name": "ValidISP",
            "country_name": "Australia",
        },
        "WAN2": {
            "asn": "4294967295",
        },
    }


def test_wan_geo_accessors_respect_active_wan_and_per_wan_isolation() -> None:
    """Gateway accessors track active WAN; per-WAN accessors never cross-pollinate."""
    multi_wan_device = {
        "active_wan": {"id": "WAN2", "display_name": "WAN2"},
        "wans": [
            {"key": "wan", "name": "WAN"},
            {"key": "wan2", "name": "WAN2"},
        ],
        "wan_geo": {
            "WAN1": {
                "isp_name": "PrimaryISP",
                "isp_organization": "Primary Corp",
                "asn": "64512",
                "city": "Melbourne",
                "country_name": "Australia",
            },
            "WAN2": {
                "isp_name": "BackupISP",
                "isp_organization": "Backup Corp",
                "asn": "64513",
                "city": "Sydney",
                "country_name": "Australia",
            },
        },
    }

    assert wan_isp_value(multi_wan_device) == "BackupISP"
    assert wan_isp_organization_value(multi_wan_device) == "Backup Corp"
    assert wan_asn_value(multi_wan_device) == "64513"
    assert wan_city_value(multi_wan_device) == "Sydney"
    assert wan_country_value(multi_wan_device) == "Australia"

    # Per-WAN lookups stay strictly isolated to each WAN's own block.
    assert wan_geo_field_for_wan(multi_wan_device, "wan", "isp_name") == "PrimaryISP"
    assert wan_geo_field_for_wan(multi_wan_device, "WAN", "asn") == "64512"
    assert wan_geo_field_for_wan(multi_wan_device, "wan2", "isp_name") == "BackupISP"
    assert wan_geo_field_for_wan(multi_wan_device, "wan3", "isp_name") is None

    # Active WAN without geo_info must NOT fall back to another WAN's geo_info.
    active_missing_geo = {
        "active_wan": {"id": "WAN2", "display_name": "WAN2"},
        "wans": [
            {"key": "wan", "name": "WAN"},
            {"key": "wan2", "name": "WAN2"},
        ],
        "wan_geo": {
            "WAN1": {"isp_name": "PrimaryISP"},
        },
    }
    assert wan_isp_value(active_missing_geo) is None

    # Multi-WAN tie (no active_wan) must NOT guess a WAN.
    multi_wan_tie = {
        "wans": [
            {"key": "wan", "name": "WAN"},
            {"key": "wan2", "name": "WAN2"},
        ],
        "wan_geo": {
            "WAN1": {"isp_name": "PrimaryISP"},
        },
    }
    assert wan_isp_value(multi_wan_tie) is None

    # Single-WAN gateway without resolved active_wan uses the sole geo entry.
    single_wan_no_active = {
        "wans": [{"key": "wan", "name": "WAN"}],
        "wan_geo": {"WAN1": {"isp_name": "SoleISP"}},
    }
    assert wan_isp_value(single_wan_no_active) == "SoleISP"

    # Single-WAN gateway with mismatched WAN key must not borrow wrong WAN.
    single_wan_mismatched = {
        "wans": [{"key": "wan2", "name": "WAN2"}],
        "wan_geo": {"WAN1": {"isp_name": "WrongWanISP"}},
    }
    assert wan_isp_value(single_wan_mismatched) is None

    # Gateway without wans list and one geo entry still resolves unambiguously.
    no_wans_sole_geo = {"wan_geo": {"WAN1": {"isp_name": "FallbackISP"}}}
    assert wan_isp_value(no_wans_sole_geo) == "FallbackISP"


async def test_single_wan_local_gateway_exposes_gateway_geo_and_omits_per_wan(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Single-WAN local gateway exposes gateway ISP geo sensors and omits per-WAN."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
            "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {"WAN": {"ip": "198.51.100.7", "alive": True}},
            "geo_info": {
                "WAN": {
                    "isp_name": "FiberCo",
                    "isp_organization": "FiberCo Holdings Ltd",
                    "asn": 64512,
                },
            },
            "last_geo_info": {
                "WAN": {
                    "isp_name": "OldISP",
                    "city": "Melbourne",
                    "country_name": "Australia",
                },
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    # Gateway-wide wan_isp is enabled by default and operational (no diagnostic cat).
    isp_uid = f"default_{_GATEWAY_ID}_wan_isp"
    isp_entry = entity_registry.async_get_entity_id("sensor", DOMAIN, isp_uid)
    assert isp_entry is not None
    isp_reg = entity_registry.async_get(isp_entry)
    assert isp_reg is not None
    assert isp_reg.disabled_by is None
    assert isp_reg.entity_category is None
    isp_state = hass.states.get(isp_entry)
    assert isp_state is not None
    assert isp_state.state == "FiberCo"

    # Secondary metadata sensors are DIAGNOSTIC and disabled by default.
    expected_diag = {
        "wan_isp_organization": "FiberCo Holdings Ltd",
        "wan_asn": "64512",
        "wan_city": "Melbourne",
        "wan_country": "Australia",
    }
    diag_entity_ids: dict[str, str] = {}
    for key in expected_diag:
        uid = f"default_{_GATEWAY_ID}_{key}"
        eid = entity_registry.async_get_entity_id("sensor", DOMAIN, uid)
        assert eid is not None, f"Missing gateway diagnostic sensor {key}"
        reg = entity_registry.async_get(eid)
        assert reg is not None
        assert reg.entity_category == EntityCategory.DIAGNOSTIC
        assert reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        diag_entity_ids[key] = eid

    # Single-WAN gateway omits ALL per-WAN geolocation sensors.
    for key in (
        "wan_isp",
        "wan_isp_organization",
        "wan_asn",
        "wan_city",
        "wan_country",
    ):
        assert (
            entity_registry.async_get_entity_id(
                "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}_wan"
            )
            is None
        )

    # Enable diagnostic sensors and reload to verify their live states.
    for eid in diag_entity_ids.values():
        entity_registry.async_update_entity(eid, disabled_by=None)
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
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
        assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    for key, expected_value in expected_diag.items():
        state = hass.states.get(diag_entity_ids[key])
        assert state is not None
        assert state.state == expected_value


async def test_multi_wan_local_gateway_exposes_isolated_per_wan_geo_and_tracks_failover(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Multi-WAN gateway exposes per-WAN ISP geo sensors and tracks failover."""
    legacy_payload: dict[str, Any] = {
        "mac": _GATEWAY_MAC,
        "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
        "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
        "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.7", "alive": True},
            "WAN2": {"ip": "203.0.113.2", "alive": True},
        },
        "geo_info": {
            "WAN": {
                "isp_name": "PrimaryFiber",
                "isp_organization": "Primary Fiber Pty Ltd",
                "asn": 64512,
                "city": "Melbourne",
                "country_name": "Australia",
            },
            "WAN2": {
                "isp_name": "BackupLTE",
                "asn": 64513,
                "country_name": "New Zealand",
            },
        },
    }
    network = _network_client_with_legacy({})
    network.devices.get_legacy_site_devices.return_value = [legacy_payload]
    await _setup_network_entry(hass, mock_config_entry, network)

    # Gateway-wide wan_isp starts on WAN1.
    gw_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp"
    )
    assert gw_isp_eid is not None
    assert hass.states.get(gw_isp_eid).state == "PrimaryFiber"  # type: ignore[union-attr]

    # Per-WAN ISP sensors are enabled by default and show each WAN's own ISP.
    wan1_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp_wan"
    )
    wan2_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp_wan2"
    )
    assert wan1_isp_eid is not None
    assert wan2_isp_eid is not None
    for eid in (wan1_isp_eid, wan2_isp_eid):
        reg = entity_registry.async_get(eid)
        assert reg is not None
        assert reg.disabled_by is None
        assert reg.entity_category is None
    assert hass.states.get(wan1_isp_eid).state == "PrimaryFiber"  # type: ignore[union-attr]
    assert hass.states.get(wan2_isp_eid).state == "BackupLTE"  # type: ignore[union-attr]

    # Per-WAN secondary geo sensors are DIAGNOSTIC and disabled by default.
    per_wan_diag_eids: dict[tuple[str, str], str] = {}
    for wan_key in ("wan", "wan2"):
        for field_key in (
            "wan_isp_organization",
            "wan_asn",
            "wan_city",
            "wan_country",
        ):
            uid = f"default_{_GATEWAY_ID}_{field_key}_{wan_key}"
            eid = entity_registry.async_get_entity_id("sensor", DOMAIN, uid)
            assert eid is not None, f"Missing per-WAN sensor {uid}"
            reg = entity_registry.async_get(eid)
            assert reg is not None
            assert reg.entity_category == EntityCategory.DIAGNOSTIC
            assert reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            per_wan_diag_eids[(wan_key, field_key)] = eid
            entity_registry.async_update_entity(eid, disabled_by=None)

    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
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
        assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    # WAN1 has full metadata; WAN2 keeps missing org/city as unknown (isolated).
    assert (
        hass.states.get(per_wan_diag_eids[("wan", "wan_isp_organization")]).state  # type: ignore[union-attr]
        == "Primary Fiber Pty Ltd"
    )
    assert hass.states.get(per_wan_diag_eids[("wan", "wan_asn")]).state == "64512"  # type: ignore[union-attr]
    assert hass.states.get(per_wan_diag_eids[("wan", "wan_city")]).state == "Melbourne"  # type: ignore[union-attr]
    assert (
        hass.states.get(per_wan_diag_eids[("wan", "wan_country")]).state == "Australia"  # type: ignore[union-attr]
    )
    assert (
        hass.states.get(per_wan_diag_eids[("wan2", "wan_isp_organization")]).state  # type: ignore[union-attr]
        == STATE_UNKNOWN
    )
    assert hass.states.get(per_wan_diag_eids[("wan2", "wan_asn")]).state == "64513"  # type: ignore[union-attr]
    assert (
        hass.states.get(per_wan_diag_eids[("wan2", "wan_city")]).state == STATE_UNKNOWN  # type: ignore[union-attr]
    )
    assert (
        hass.states.get(per_wan_diag_eids[("wan2", "wan_country")]).state  # type: ignore[union-attr]
        == "New Zealand"
    )

    # Simulate Active WAN failover from WAN1 to WAN2: gateway wan_isp switches to WAN2,
    # while per-WAN ISP sensors keep showing their respective WANs.
    failover_payload = copy.deepcopy(legacy_payload)
    failover_payload["uplink"] = {"ip": "203.0.113.2", "name": "eth9", "up": True}
    network.devices.get_legacy_site_devices.return_value = [failover_payload]
    await mock_config_entry.runtime_data.coordinator.device_coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(gw_isp_eid).state == "BackupLTE"  # type: ignore[union-attr]
    assert hass.states.get(wan1_isp_eid).state == "PrimaryFiber"  # type: ignore[union-attr]
    assert hass.states.get(wan2_isp_eid).state == "BackupLTE"  # type: ignore[union-attr]

    # Verify friendly names do not collide (WAN ISP vs WAN1 ISP / WAN2 ISP).
    assert hass.states.get(gw_isp_eid).name != hass.states.get(wan1_isp_eid).name  # type: ignore[union-attr]
    assert hass.states.get(wan1_isp_eid).name.endswith("WAN1 ISP")  # type: ignore[union-attr]
    assert hass.states.get(wan2_isp_eid).name.endswith("WAN2 ISP")  # type: ignore[union-attr]


async def test_remote_gateway_exposes_local_geo_and_preserves_site_manager_isp(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Remote entries expose gateway geo_info while keeping Site Manager ISP intact."""
    console_id = "remote-console-1"
    cloud_site_id = "cloud-site-1"
    remote_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=console_id,
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_REMOTE,
            CONF_CONSOLE_ID: console_id,
            CONF_API_KEY: "remote-cloud-api-key",
        },
    )
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
            "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
            "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
            "geo_info": {
                "WAN": {
                    "isp_name": "RemoteFiber",
                    "isp_organization": "Remote Fiber Corp",
                    "asn": 64520,
                    "city": "Brisbane",
                    "country_name": "Australia",
                },
                "WAN2": {
                    "isp_name": "RemoteBackup",
                    "asn": 64521,
                },
            },
        }
    )
    network.sites.get_all.return_value = [
        Site.model_validate(
            {"id": "default", "name": "Default", "internalReference": "default"}
        )
    ]
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)

    site_manager = autospec_client(UniFiSiteManagerClient)
    sample_time = datetime.now(UTC).isoformat()
    site_manager.list_hosts = AsyncMock(return_value=[{"id": console_id}])
    site_manager.list_sites = AsyncMock(
        return_value=[
            {"siteId": cloud_site_id, "hostId": console_id, "meta": {"name": "HQ"}}
        ]
    )
    site_manager.list_devices = AsyncMock(return_value=[])
    site_manager.list_sd_wan_configs = AsyncMock(return_value=[])
    site_manager.get_isp_metrics = AsyncMock(
        return_value=[
            {
                "hostId": console_id,
                "siteId": cloud_site_id,
                "metricType": "5m",
                "periods": [
                    {
                        "metricTime": sample_time,
                        "data": {
                            "wan": {
                                "avgLatency": 14,
                                "download_kbps": 500000,
                                "ispName": "CloudSiteISP",
                                "ispAsn": "64599",
                            }
                        },
                    }
                ],
            }
        ]
    )
    site_manager.close = AsyncMock()

    remote_entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=protect),
        ),
        patch(
            "custom_components.unifi_insights.coordinators.site_manager.UniFiSiteManagerClient",
            MagicMock(return_value=site_manager),
        ),
    ):
        assert await hass.config_entries.async_setup(remote_entry.entry_id)
        await hass.async_block_till_done()
    assert remote_entry.state is ConfigEntryState.LOADED

    # Gateway local geo_info sensors exist on the gateway device in remote mode.
    gw_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp"
    )
    wan1_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp_wan"
    )
    wan2_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp_wan2"
    )
    assert gw_isp_eid is not None
    assert wan1_isp_eid is not None
    assert wan2_isp_eid is not None
    assert hass.states.get(gw_isp_eid).state == "RemoteFiber"  # type: ignore[union-attr]
    assert hass.states.get(wan1_isp_eid).state == "RemoteFiber"  # type: ignore[union-attr]
    assert hass.states.get(wan2_isp_eid).state == "RemoteBackup"  # type: ignore[union-attr]

    # Existing Site Manager site-level ISP sensors remain untouched on their own device.
    sm_provider_uid = (
        f"unifi_insights_site_manager:{console_id}:{cloud_site_id}:isp_provider"
    )
    sm_latency_uid = (
        f"unifi_insights_site_manager:{console_id}:{cloud_site_id}:isp_average_latency"
    )
    sm_provider_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, sm_provider_uid
    )
    sm_latency_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, sm_latency_uid
    )
    assert sm_provider_eid is not None
    assert sm_latency_eid is not None
    sm_provider_reg = entity_registry.async_get(sm_provider_eid)
    gw_isp_reg = entity_registry.async_get(gw_isp_eid)
    assert sm_provider_reg is not None
    assert gw_isp_reg is not None
    assert sm_provider_reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert sm_provider_reg.device_id != gw_isp_reg.device_id
    assert hass.states.get(sm_latency_eid).state == "14"  # type: ignore[union-attr]


async def test_missing_geo_info_reports_unknown_and_reuses_on_transient_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Missing geo_info yields unknown; transient legacy failure preserves last geo."""
    pdu = copy.deepcopy(SAMPLE_PDU_DEVICE)
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
            "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
            "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
        }
    )
    network.devices.get_all.return_value = [
        copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API),
        pdu,
    ]
    await _setup_network_entry(hass, mock_config_entry, network)

    # Gateway without geo_info reports unknown on gateway and per-WAN ISP sensors.
    gw_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp"
    )
    wan1_isp_eid = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_isp_wan"
    )
    assert gw_isp_eid is not None
    assert wan1_isp_eid is not None
    assert hass.states.get(gw_isp_eid).state == STATE_UNKNOWN  # type: ignore[union-attr]
    assert hass.states.get(wan1_isp_eid).state == STATE_UNKNOWN  # type: ignore[union-attr]

    # Non-gateway device (PDU) never receives gateway WAN geo sensors.
    assert (
        entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{pdu['id']}_wan_isp"
        )
        is None
    )

    # Populate geo_info on the next poll, then simulate a transient legacy fetch error.
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
            "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
            "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.7", "alive": True},
                "WAN2": {"ip": "203.0.113.2", "alive": True},
            },
            "geo_info": {"WAN": {"isp_name": "SteadyISP"}},
        }
    ]
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(gw_isp_eid).state == "SteadyISP"  # type: ignore[union-attr]

    network.devices.get_legacy_site_devices.side_effect = RuntimeError("timeout")
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(gw_isp_eid).state == "SteadyISP"  # type: ignore[union-attr]
    assert hass.states.get(wan1_isp_eid).state == "SteadyISP"  # type: ignore[union-attr]


def test_wan_geo_edge_cases_and_translations_parity() -> None:
    """Cover remaining helper edge cases plus strings/en/icons translation parity."""
    assert wan_display_label({"name": "WAN", "key": "wan"}) == "WAN1"
    assert wan_display_label({"name": "WAN2", "key": "wan2"}) == "WAN2"
    assert wan_display_label({"name": "Starlink", "key": "starlink"}) == "Starlink"
    assert wan_display_label({"key": "backup"}) == "BACKUP"
    assert wan_display_label({}) == "WAN"

    # Defensive lookups against malformed snapshots.
    assert wan_isp_value({}) is None
    assert wan_isp_value({"wan_geo": "bad"}) is None
    assert (
        wan_isp_value({"active_wan": {"id": "WAN1"}, "wan_geo": {"WAN1": "bad"}})
        is None
    )
    assert (
        wan_isp_value(
            {
                "wans": [{"key": "custom", "name": "Custom"}],
                "wan_geo": {"WAN1": {"isp_name": "X"}},
            }
        )
        is None
    )
    assert (
        wan_isp_value(
            {
                "wans": [{"key": "wan", "name": "WAN"}],
                "wan_geo": {"WAN1": "bad"},
            }
        )
        is None
    )
    assert (
        wan_isp_value(
            {
                "wan_geo": {
                    "WAN1": {"isp_name": "One"},
                    "WAN2": {"isp_name": "Two"},
                }
            }
        )
        is None
    )
    assert wan_isp_value({"wan_geo": {"WAN1": "not-a-dict"}}) is None
    assert wan_geo_field_for_wan({}, "wan", "isp_name") is None
    assert wan_geo_field_for_wan({"wan_geo": {}}, "invalid", "isp_name") is None
    assert (
        wan_geo_field_for_wan({"wan_geo": {"WAN1": "bad"}}, "wan", "isp_name") is None
    )

    # UnifiInsightsWanGeoSensor handles read-only MappingProxyType and missing device.
    coordinator = MagicMock()
    coordinator.data = MappingProxyType(
        {
            "devices": MappingProxyType(
                {
                    "default": MappingProxyType(
                        {
                            "gw1": MappingProxyType(
                                {
                                    "id": "gw1",
                                    "name": "GW",
                                    "wan_geo": MappingProxyType(
                                        {
                                            "WAN1": MappingProxyType(
                                                {"isp_name": "ROISP"}
                                            )
                                        }
                                    ),
                                }
                            )
                        }
                    )
                }
            )
        }
    )
    coordinator.network_client.base_url = "https://192.168.1.1"
    sensor = UnifiInsightsWanGeoSensor(
        coordinator=coordinator,
        description=PER_WAN_GEO_SENSOR_TYPES[0],
        site_id="default",
        device_id="gw1",
        wan_key="wan",
        wan_label="WAN1",
    )
    assert sensor.native_value == "ROISP"
    coordinator.data = {"devices": {"default": {}}}
    assert sensor.native_value is None

    # Verify strings.json, translations/en.json, and icons.json define all 10 keys.
    base_dir = Path("custom_components/unifi_insights")
    strings_sensor = json.loads(
        (base_dir / "strings.json").read_text(encoding="utf-8")
    )["entity"]["sensor"]
    en_sensor = json.loads(
        (base_dir / "translations/en.json").read_text(encoding="utf-8")
    )["entity"]["sensor"]
    icons_sensor = json.loads((base_dir / "icons.json").read_text(encoding="utf-8"))[
        "entity"
    ]["sensor"]

    for key in (
        "wan_isp",
        "wan_isp_organization",
        "wan_asn",
        "wan_city",
        "wan_country",
        "per_wan_isp",
        "per_wan_isp_organization",
        "per_wan_asn",
        "per_wan_city",
        "per_wan_country",
    ):
        assert key in strings_sensor
        assert strings_sensor[key] == en_sensor[key]
        assert key in icons_sensor
        assert icons_sensor[key]["default"].startswith("mdi:")
