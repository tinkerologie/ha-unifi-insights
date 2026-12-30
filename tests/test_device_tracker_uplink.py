# Copyright 2026 UniFi Insights contributors
"""Regression tests for #638: >25 device pagination and missing-uplink guard."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import unifi_official_api
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from packaging.version import Version
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api.network.endpoints.devices import DevicesEndpoint

from custom_components.unifi_insights.button import UnifiClientReconnectButton
from custom_components.unifi_insights.const import DOMAIN, MANUFACTURER
from custom_components.unifi_insights.coordinators.device import (
    UnifiInsightsDeviceCoordinator,
)
from custom_components.unifi_insights.device_tracker import (
    UnifiClientTracker,
    _previous_uplink_identifier,
)
from custom_components.unifi_insights.entity import (
    client_uplink_id,
    known_client_uplink_id,
)
from custom_components.unifi_insights.switch import UnifiClientBlockSwitch
from tests.fixtures.facade_data import facade_data, with_client, with_network_device

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _coordinator_with_site(
    *,
    site_id: str = "site-1",
    devices: dict[str, dict[str, object]] | None = None,
    clients: dict[str, dict[str, object]] | None = None,
) -> MagicMock:
    coordinator = MagicMock()
    snap = facade_data(
        site_ids=(site_id,),
        sites={site_id: {"id": site_id, "name": "Default"}},
    )
    for dev_id, record in (devices or {}).items():
        snap = with_network_device(snap, site_id, dev_id, record)
    for cli_id, record in (clients or {}).items():
        snap = with_client(snap, site_id, cli_id, record)
    coordinator.data = snap
    return coordinator


class TestPaginatedDevicesIntegration:
    """Verify DeviceCoordinator loads >25 adopted Network devices via 3.10.2+."""

    async def test_refresh_loads_40_paginated_devices(
        self, hass: HomeAssistant
    ) -> None:
        """All 40 adopted devices load via public refresh when pages default to 25."""
        assert Version(unifi_official_api.__version__) >= Version("3.10.2")

        raw_devices = [
            {
                "id": f"dev-{i}",
                "name": f"AP {i}",
                "macAddress": f"aa:bb:cc:dd:ee:{i:02x}",
                "model": "U7-Lite",
                "state": "ONLINE",
            }
            for i in range(40)
        ]

        api_client = MagicMock()
        api_client.build_api_path.side_effect = lambda path: (
            f"/proxy/network/integration/v1{path}"
        )
        api_client.build_legacy_api_path.side_effect = lambda site, path: (
            f"/proxy/network/api/s/{site}{path}"
        )

        offsets_requested: list[int] = []

        async def _fake_get(path: str, params: dict[str, int] | None = None) -> dict:
            if not path.endswith("/devices"):
                return {}
            offset = (params or {}).get("offset", 0)
            # Cap at 25 per page (matching controllers that enforce 25/page)
            # so DevicesEndpoint.get_all() must issue a second paginated call.
            limit = min((params or {}).get("limit", 25), 25)
            offsets_requested.append(offset)
            page = raw_devices[offset : offset + limit]
            return {
                "offset": offset,
                "limit": limit,
                "count": len(page),
                "totalCount": len(raw_devices),
                "data": page,
            }

        api_client._get = AsyncMock(side_effect=_fake_get)
        api_client.devices = DevicesEndpoint(api_client)
        api_client.devices.get_legacy_site_devices = AsyncMock(return_value=[])
        api_client.devices.get_statistics = AsyncMock(return_value=None)
        api_client.clients = MagicMock()
        api_client.clients.get_all = AsyncMock(return_value=[])
        api_client.vpn = MagicMock()
        api_client.vpn.list_site_to_site_tunnels = AsyncMock(return_value=[])
        api_client.vpn.list_servers = AsyncMock(return_value=[])

        config_coordinator = MagicMock()
        config_coordinator.network_read_semaphore = asyncio.Semaphore(16)
        config_coordinator.data = {
            "sites": {"site-1": {"id": "site-1", "name": "Default"}},
            "legacy_site_names": {"site-1": "default"},
        }
        config_coordinator.get_site_ids.return_value = ["site-1"]
        config_coordinator.get_site.return_value = {
            "id": "site-1",
            "name": "Default",
            "internalReference": "default",
        }
        config_coordinator.legacy_site_name.return_value = "default"
        entry = MockConfigEntry(domain=DOMAIN, data={})
        entry.add_to_hass(hass)

        coordinator = UnifiInsightsDeviceCoordinator(
            hass=hass,
            network_client=api_client,
            protect_client=None,
            config_coordinator=config_coordinator,
            entry=entry,
        )

        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert offsets_requested == [0, 25]
        devices = coordinator.data["devices"]["site-1"]
        assert len(devices) == 40
        assert "dev-0" in devices
        assert "dev-39" in devices


class TestMissingUplinkDeviceGuard:
    """Verify client entities never create nameless devices for unknown uplinks."""

    def test_uplink_helper_edge_cases(self) -> None:
        """Uplink helpers handle missing mappings, empty strings, and non-strings."""
        assert client_uplink_id(None) is None
        assert client_uplink_id({"uplinkDeviceId": ""}) is None
        assert client_uplink_id({"uplinkDeviceId": 123}) is None
        assert client_uplink_id({"uplink_device_id": "ap-1"}) == "ap-1"
        assert (
            known_client_uplink_id(None, "site-1", {"uplinkDeviceId": "ap-1"}) is None
        )
        assert known_client_uplink_id({}, "", {"uplinkDeviceId": "ap-1"}) is None
        assert known_client_uplink_id({}, "site-1", {"uplinkDeviceId": ""}) is None

    def test_reconnect_button_groups_under_known_uplink(self) -> None:
        """Reconnect button attaches to uplink device when present in coordinator."""
        coord = _coordinator_with_site(
            devices={"ap-1": {"id": "ap-1", "name": "Office AP"}},
            clients={
                "cli-1": {
                    "id": "cli-1",
                    "name": "Laptop",
                    "mac": "aa:bb:cc:dd:ee:01",
                    "uplinkDeviceId": "ap-1",
                }
            },
        )
        button = UnifiClientReconnectButton(coord, "site-1", "cli-1")
        assert button.device_info is not None
        assert button.device_info.identifiers == {(DOMAIN, "site-1_ap-1")}

    def test_reconnect_button_falls_back_to_standalone_for_unknown_uplink(
        self,
    ) -> None:
        """Unknown uplinkDeviceId falls back to standalone client device."""
        coord = _coordinator_with_site(
            devices={},
            clients={
                "cli-1": {
                    "id": "cli-1",
                    "name": "Laptop",
                    "mac": "aa:bb:cc:dd:ee:01",
                    "uplinkDeviceId": "missing-ap",
                }
            },
        )
        button = UnifiClientReconnectButton(coord, "site-1", "cli-1")
        assert isinstance(button.device_info, dr.DeviceInfo)
        assert button.device_info.identifiers == {(DOMAIN, "client_cli-1")}
        assert button.device_info.name == "Laptop"
        assert button.device_info.manufacturer == MANUFACTURER
        assert button.device_info.model == "Network Client"

    def test_allow_switch_groups_under_known_uplink(self) -> None:
        """Allow switch attaches to uplink device when present in coordinator."""
        coord = _coordinator_with_site(
            devices={"sw-1": {"id": "sw-1", "name": "Core Switch"}},
            clients={
                "cli-2": {
                    "id": "cli-2",
                    "name": "NAS",
                    "mac": "aa:bb:cc:dd:ee:02",
                    "uplink_device_id": "sw-1",
                }
            },
        )
        switch = UnifiClientBlockSwitch(coord, "site-1", "cli-2")
        assert switch.device_info is not None
        assert switch.device_info.identifiers == {(DOMAIN, "site-1_sw-1")}

    def test_allow_switch_falls_back_to_standalone_for_unknown_uplink(self) -> None:
        """Unknown uplinkDeviceId falls back to standalone client device."""
        coord = _coordinator_with_site(
            devices={},
            clients={
                "cli-2": {
                    "id": "cli-2",
                    "name": "NAS",
                    "mac": "aa:bb:cc:dd:ee:02",
                    "uplinkDeviceId": "missing-sw",
                }
            },
        )
        switch = UnifiClientBlockSwitch(coord, "site-1", "cli-2")
        assert isinstance(switch.device_info, dr.DeviceInfo)
        assert switch.device_info.identifiers == {(DOMAIN, "client_cli-2")}
        assert switch.device_info.name == "NAS"
        assert switch.device_info.manufacturer == MANUFACTURER
        assert switch.device_info.model == "Network Client"

    def test_tracker_groups_under_known_uplink(self) -> None:
        """Tracker attaches to known uplink Network device."""
        coord = _coordinator_with_site(
            devices={"ap-1": {"id": "ap-1", "name": "Hall AP"}},
            clients={
                "cli-3": {
                    "id": "cli-3",
                    "name": "Phone",
                    "macAddress": "aa:bb:cc:dd:ee:03",
                    "uplinkDeviceId": "ap-1",
                }
            },
        )
        tracker = UnifiClientTracker(coord, "aa:bb:cc:dd:ee:03", site_id="site-1")
        assert tracker.device_info is not None
        assert tracker.device_info.identifiers == {(DOMAIN, "site-1_ap-1")}
        assert tracker._standalone is False
        assert tracker._attr_name == "Phone"

    def test_tracker_unknown_live_uplink_ignores_previous_device_identifier(
        self,
    ) -> None:
        """Unknown live uplink falls straight back to standalone client device."""
        coord = _coordinator_with_site(
            devices={"ap-old": {"id": "ap-old", "name": "Old AP"}},
            clients={
                "cli-3": {
                    "id": "cli-3",
                    "name": "Phone",
                    "macAddress": "aa:bb:cc:dd:ee:03",
                    "uplinkDeviceId": "missing-ap",
                }
            },
        )
        tracker = UnifiClientTracker(
            coord,
            "aa:bb:cc:dd:ee:03",
            site_id="site-1",
            previous_device_identifier="site-1_ap-old",
        )
        assert tracker.device_info is not None
        assert tracker.device_info.identifiers == {(DOMAIN, "client_aa:bb:cc:dd:ee:03")}
        assert tracker.device_info.name == "Phone"
        assert tracker.device_info.manufacturer == MANUFACTURER
        assert tracker._standalone is True
        assert tracker._attr_name is None

    def test_previous_uplink_identifier_keeps_populated_and_rejects_stubs(
        self, hass: HomeAssistant
    ) -> None:
        """Offline restore keeps populated uplinks and drops bare or titled stubs."""
        entry = MockConfigEntry(domain=DOMAIN, title="UniFi Insights (Local)", data={})
        entry.add_to_hass(hass)
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)

        populated = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "site-1_ap-real")},
            name="Living Room AP",
            manufacturer=MANUFACTURER,
            model="U7 Lite",
        )
        nameless_stub = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "site-1_ap-stub-none")},
        )
        titled_stub = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "site-1_ap-stub-titled")},
            name=entry.title,
        )

        populated_entry = ent_reg.async_get_or_create(
            "device_tracker",
            DOMAIN,
            f"{DOMAIN}_aa:bb:cc:dd:ee:10",
            config_entry=entry,
            device_id=populated.id,
        )
        nameless_stub_entry = ent_reg.async_get_or_create(
            "device_tracker",
            DOMAIN,
            f"{DOMAIN}_aa:bb:cc:dd:ee:11",
            config_entry=entry,
            device_id=nameless_stub.id,
        )
        titled_stub_entry = ent_reg.async_get_or_create(
            "device_tracker",
            DOMAIN,
            f"{DOMAIN}_aa:bb:cc:dd:ee:12",
            config_entry=entry,
            device_id=titled_stub.id,
        )

        assert _previous_uplink_identifier(hass, populated_entry) == "site-1_ap-real"
        assert _previous_uplink_identifier(hass, nameless_stub_entry) is None
        assert _previous_uplink_identifier(hass, titled_stub_entry) is None
