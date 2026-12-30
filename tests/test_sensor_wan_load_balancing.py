# Copyright 2026 UniFi Insights contributors
"""End-to-end tests for the multi-WAN mode and per-WAN balancing sensors (#607)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.const import STATE_UNKNOWN, EntityCategory
from homeassistant.helpers import entity_registry as er
from unifi_official_api import UniFiAuthenticationError
from unifi_official_api.network.models import LegacyWanConfig

from custom_components.unifi_insights.const import DOMAIN
from custom_components.unifi_insights.coordinators.config_sections import (
    SiteNetworkConfig,
    async_fetch_site_network_config,
)
from custom_components.unifi_insights.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_insights.wan_load_balancing import (
    site_wan_load_balancing,
)
from tests.fixtures.coordinator_clients import network_config_bundle
from tests.test_sensor_wan_geo import (
    _GATEWAY_ID,
    _GATEWAY_MAC,
    _network_client_with_legacy,
    _setup_network_entry,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

_DUAL_WAN_LEGACY: dict[str, Any] = {
    "mac": _GATEWAY_MAC,
    "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
    "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
    "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
    "last_wan_status": {"WAN": "online", "WAN2": "online"},
}


def _configs(*records: dict[str, Any]) -> list[LegacyWanConfig]:
    """Return library WAN config models, as the endpoint would."""
    return [LegacyWanConfig.model_validate(record) for record in records]


def _weighted(weight1: int, weight2: int) -> list[LegacyWanConfig]:
    """Return a weighted dual-WAN config."""
    return _configs(
        {
            "_id": "wan-a",
            "name": "Fiber",
            "purpose": "wan",
            "wan_networkgroup": "WAN",
            "wan_load_balance_type": "weighted",
            "wan_load_balance_weight": weight1,
            "x_wan_password": "never-published",
        },
        {
            "_id": "wan-b",
            "name": "LTE",
            "purpose": "wan2",
            "wan_networkgroup": "WAN2",
            "wan_load_balance_type": "weighted",
            "wan_load_balance_weight": weight2,
        },
    )


def _entity_id(registry: er.EntityRegistry, unique_id: str) -> str:
    """Return the entity ID registered for a unique ID."""
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return entity_id


def _state(hass: HomeAssistant, entity_id: str) -> str:
    """Return an entity's state string."""
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def test_weighted_then_failover_then_transient_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Weighted 75/25 reports weights; failover reports roles; errors keep prior."""
    network = _network_client_with_legacy({})
    network.devices.get_legacy_site_devices.return_value = [_DUAL_WAN_LEGACY]
    network.networks.get_legacy_network_config_bundle.return_value = (
        network_config_bundle(wan_configs=_weighted(75, 25))
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    mode = _entity_id(entity_registry, f"default_{_GATEWAY_ID}_multi_wan_mode")
    weight1 = _entity_id(
        entity_registry, f"default_{_GATEWAY_ID}_wan_load_balance_weight_wan"
    )
    weight2 = _entity_id(
        entity_registry, f"default_{_GATEWAY_ID}_wan_load_balance_weight_wan2"
    )
    role2 = _entity_id(entity_registry, f"default_{_GATEWAY_ID}_wan_role_wan2")
    priority = _entity_id(
        entity_registry, f"default_{_GATEWAY_ID}_wan_failover_priority_wan2"
    )
    assert _state(hass, mode) == "load_balancing"
    assert _state(hass, weight1) == "75"
    assert _state(hass, weight2) == "25"
    assert _state(hass, role2) == "load_balanced"
    reg = entity_registry.async_get(priority)
    assert reg is not None
    assert reg.entity_category is EntityCategory.DIAGNOSTIC
    assert reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # Secrets never reach the snapshot.
    config_coordinator = mock_config_entry.runtime_data.config_coordinator
    published = config_coordinator.data["wan_configs"]
    assert "never-published" not in repr(published)

    network.networks.get_legacy_network_config_bundle.return_value = (
        network_config_bundle(
            wan_configs=_configs(
                {
                    "_id": "wan-a",
                    "wan_networkgroup": "WAN",
                    "wan_load_balance_type": "failover-only",
                    "wan_load_balance_weight": 75,
                    "wan_failover_priority": 1,
                },
                {
                    "_id": "wan-b",
                    "wan_networkgroup": "WAN2",
                    "wan_load_balance_type": "failover-only",
                    "wan_load_balance_weight": 25,
                    "wan_failover_priority": 2,
                },
            )
        )
    )
    await config_coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, mode) == "failover"
    # A stored weight is not an active traffic share in failover mode.
    assert _state(hass, weight1) == STATE_UNKNOWN
    assert _state(hass, role2) == "backup"

    network.networks.get_legacy_network_config_bundle.side_effect = RuntimeError(
        "timeout"
    )
    await config_coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, mode) == "failover"
    assert _state(hass, role2) == "backup"

    # Diagnostics redact the user-authored WAN names and IDs.
    network.networks.get_legacy_network_config_bundle.side_effect = None
    network.networks.get_legacy_network_config_bundle.return_value = (
        network_config_bundle(wan_configs=_weighted(75, 25))
    )
    await config_coordinator.async_refresh()
    await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    redacted = diag["data"]["wan_configs"]["default"]
    assert "Fiber" not in str(redacted)
    for record in redacted.values():
        assert record["name"] == "**REDACTED**"
        assert record["id"] == "**REDACTED**"

    # The sensors follow the WAN config owner's availability.
    facade = mock_config_entry.runtime_data.coordinator
    facade.data = {
        **facade.data,
        "availability": {**facade.data["availability"], "config": False},
    }
    facade.async_update_listeners()
    await hass.async_block_till_done()
    assert _state(hass, mode) == "unavailable"
    assert _state(hass, role2) == "unavailable"


async def test_invalid_weights_report_unknown(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Weights that do not total 100 percent are unknown, mode still known."""
    network = _network_client_with_legacy({})
    network.devices.get_legacy_site_devices.return_value = [_DUAL_WAN_LEGACY]
    network.networks.get_legacy_network_config_bundle.return_value = (
        network_config_bundle(wan_configs=_weighted(60, 60))
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    mode = _entity_id(entity_registry, f"default_{_GATEWAY_ID}_multi_wan_mode")
    weight1 = _entity_id(
        entity_registry, f"default_{_GATEWAY_ID}_wan_load_balance_weight_wan"
    )
    assert _state(hass, mode) == "load_balancing"
    assert _state(hass, weight1) == STATE_UNKNOWN


async def test_unsupported_controller_reports_unknown_mode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """A controller that never answers leaves the mode unknown, not guessed."""
    network = _network_client_with_legacy({})
    network.devices.get_legacy_site_devices.return_value = [_DUAL_WAN_LEGACY]
    network.networks.get_legacy_network_config_bundle.side_effect = RuntimeError("404")
    await _setup_network_entry(hass, mock_config_entry, network)

    mode = _entity_id(entity_registry, f"default_{_GATEWAY_ID}_multi_wan_mode")
    role1 = _entity_id(entity_registry, f"default_{_GATEWAY_ID}_wan_role_wan")
    assert _state(hass, mode) == STATE_UNKNOWN
    assert _state(hass, role1) == STATE_UNKNOWN


async def test_single_wan_gateway_has_no_balancing_entities(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """A gateway with one WAN interface gets no multi-WAN or weight sensors."""
    network = _network_client_with_legacy({})
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.7"},
            "uplink": {"ip": "198.51.100.7", "name": "eth8", "up": True},
        }
    ]
    network.networks.get_legacy_network_config_bundle.return_value = (
        network_config_bundle(wan_configs=_weighted(100, 0))
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    for unique_id in (
        f"default_{_GATEWAY_ID}_multi_wan_mode",
        f"default_{_GATEWAY_ID}_wan_load_balance_weight_wan",
        f"default_{_GATEWAY_ID}_wan_role_wan",
    ):
        assert entity_registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None


async def test_fetch_site_network_config_paths() -> None:
    """The fetch skips unmapped sites, re-raises auth errors and keeps prior."""
    client = MagicMock()
    prior_vpns = {"tun-a": {"id": "tun-a"}}
    prior_wan = {"wan-a": {"id": "wan-a"}}

    assert await async_fetch_site_network_config(
        client,
        dict,
        "s",
        None,
        legacy_mapping_failed=False,
        prior_site_vpns=prior_vpns,
        prior_wan_configs=prior_wan,
    ) == SiteNetworkConfig(vpn_clients={}, site_vpns={}, wan_configs={})

    client.networks.get_legacy_network_config_bundle = AsyncMock(
        side_effect=UniFiAuthenticationError("denied")
    )
    with pytest.raises(UniFiAuthenticationError):
        await async_fetch_site_network_config(
            client,
            dict,
            "s",
            "default",
            legacy_mapping_failed=False,
            prior_site_vpns=prior_vpns,
            prior_wan_configs=prior_wan,
        )

    # A failed classic site mapping keeps the prior VPNs and WAN configs.
    mapped_failure = await async_fetch_site_network_config(
        client,
        dict,
        "s",
        None,
        legacy_mapping_failed=True,
        prior_site_vpns=prior_vpns,
        prior_wan_configs=prior_wan,
    )
    assert mapped_failure.vpn_clients == {}
    assert mapped_failure.site_vpns is prior_vpns
    assert mapped_failure.wan_configs is prior_wan

    # HTTP 403 on the shared networkconf endpoint raises auth error just as
    # the VPN reads did.
    client.networks.get_legacy_network_config_bundle = AsyncMock(
        side_effect=UniFiAuthenticationError("forbidden", status_code=403)
    )
    with pytest.raises(UniFiAuthenticationError):
        await async_fetch_site_network_config(
            client,
            dict,
            "s",
            "default",
            legacy_mapping_failed=False,
            prior_site_vpns=prior_vpns,
            prior_wan_configs=prior_wan,
        )

    client.networks.get_legacy_network_config_bundle = AsyncMock(
        side_effect=OSError("down")
    )
    failed = await async_fetch_site_network_config(
        client,
        dict,
        "s",
        "default",
        legacy_mapping_failed=False,
        prior_site_vpns=prior_vpns,
        prior_wan_configs=prior_wan,
    )
    assert failed.vpn_clients == {}
    assert failed.site_vpns is prior_vpns
    assert failed.wan_configs is prior_wan

    client.networks.get_legacy_network_config_bundle = AsyncMock(
        return_value=network_config_bundle(
            wan_configs=[{"id": "wan-b"}, {"id": ""}, {"name": "no id"}]
        )
    )
    assert await async_fetch_site_network_config(
        client,
        dict,
        "s",
        "default",
        legacy_mapping_failed=False,
        prior_site_vpns=prior_vpns,
        prior_wan_configs=prior_wan,
    ) == SiteNetworkConfig(
        vpn_clients={},
        site_vpns={},
        wan_configs={"wan-b": {"id": "wan-b"}},
    )


def test_site_lookup_handles_missing_section() -> None:
    """A snapshot without the section, or the site, reads as unknown."""
    assert site_wan_load_balancing({}, "default").mode is None
    assert site_wan_load_balancing({"wan_configs": {}}, "default").mode is None
