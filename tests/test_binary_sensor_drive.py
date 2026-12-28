# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive hub device registration and binary sensors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_VERIFY_SSL,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiNotFoundError,
)
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DrivePhysicalDisk,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
)

from custom_components.unifi_insights.binary_sensor import (
    DRIVE_HUB_BINARY_SENSORS,
    UnifiDriveHubBinarySensor,
)
from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONNECTION_TYPE_LOCAL,
    DOMAIN,
    SCAN_INTERVAL_DRIVE,
)
from custom_components.unifi_insights.data_transforms import (
    drive_disks_at_risk,
    drive_disks_at_risk_attributes,
    drive_hub_online,
    drive_storage_problem,
    drive_storage_problem_attributes,
)

if TYPE_CHECKING:
    from unittest.mock import MagicMock, NonCallableMagicMock

    from homeassistant.core import HomeAssistant, State

pytestmark = pytest.mark.usefixtures(
    "enable_custom_integrations",
    "mock_local_auth",
)


def _setup_drive_only_mocks(
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
    *,
    storage: DriveStorageInfo | None = None,
    device_info: DriveDeviceInfo | None = None,
    system_info: DriveSystemInfo | None = None,
) -> None:
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = storage or DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                name="Drive 1",
                status="ONLINE",
                smart_status="PASSED",
            )
        ],
    )
    mock_drive_client.get_device_info.side_effect = None
    mock_drive_client.get_device_info.return_value = device_info or DriveDeviceInfo(
        name="Studio UNAS Pro",
        model="UNAS Pro",
        firmware_version="4.1.11",
    )
    mock_drive_client.get_system_info.side_effect = None
    mock_drive_client.get_system_info.return_value = system_info or DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:99",
        name="Studio UNAS Pro",
        shortname="UNASPRO",
        deviceState="ONLINE",
    )


def _state(hass: HomeAssistant, entity_id: str | None) -> State:
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state


def _drive_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi - Studio UNAS Pro",
        unique_id="aa:bb:cc:dd:ee:99",
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_HOST: "https://192.168.1.50",
            CONF_API_KEY: "test_api_key",
            CONF_VERIFY_SSL: False,
            CONF_CONSOLE_ID: "aa:bb:cc:dd:ee:99",
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_drive_hub_device_and_binary_sensors_healthy(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """UNAS hub device registers with Online and Storage Problem binary sensors."""
    _setup_drive_only_mocks(mock_network_client, mock_protect_client, mock_drive_client)
    entry = _drive_entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    dev_reg = dr.async_get(hass)
    hub_id = entry.runtime_data.drive_coordinator.hub_identifier
    device = dev_reg.async_get_device_by_identifier((DOMAIN, hub_id), entry.entry_id)
    assert device is not None
    assert device.name == "Studio UNAS Pro"
    assert device.manufacturer == "Ubiquiti Inc."
    assert device.model == "UNAS Pro"
    assert device.sw_version == "4.1.11"

    ent_reg = er.async_get(hass)
    online_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_online"
    )
    problem_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_storage_problem"
    )
    assert online_eid is not None
    assert problem_eid is not None

    online_state = hass.states.get(online_eid)
    problem_state = hass.states.get(problem_eid)
    assert online_state is not None
    assert online_state.state == STATE_ON
    assert problem_state is not None
    assert problem_state.state == STATE_OFF
    assert problem_state.attributes["pool_count"] == 1
    assert problem_state.attributes["disk_count"] == 1
    assert problem_state.attributes["degraded_pools"] == 0
    assert problem_state.attributes["unhealthy_disks"] == 0


async def test_drive_storage_problem_and_unavailability_transitions(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Storage problem turns ON on degraded pool/disk and unavailable on error."""
    _setup_drive_only_mocks(mock_network_client, mock_protect_client, mock_drive_client)
    entry = _drive_entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hub_id = entry.runtime_data.drive_coordinator.hub_identifier
    ent_reg = er.async_get(hass)
    online_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_online"
    )
    problem_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_storage_problem"
    )
    assert online_eid is not None
    assert problem_eid is not None

    initial_time = dt_util.utcnow()

    # Degraded pool + failing SMART disk triggers Storage Problem = ON.
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", status="DEGRADED")],
        disks=[DrivePhysicalDisk(bay=1, status="ONLINE", smart_status="FAILED")],
    )
    async_fire_time_changed(hass, initial_time + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    problem_state = hass.states.get(problem_eid)
    assert problem_state is not None
    assert problem_state.state == STATE_ON
    assert problem_state.attributes["degraded_pools"] == 1
    assert problem_state.attributes["unhealthy_disks"] == 1

    # Core read failure marks both Drive entities unavailable.
    mock_drive_client.get_device_info.side_effect = UniFiConnectionError("Rebooting")
    async_fire_time_changed(hass, initial_time + 4 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _state(hass, online_eid).state == STATE_UNAVAILABLE
    assert _state(hass, problem_eid).state == STATE_UNAVAILABLE

    # Recovery restores availability.
    mock_drive_client.get_device_info.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", status="HEALTHY")],
        disks=[DrivePhysicalDisk(bay=1, status="ONLINE", smart_status="PASSED")],
    )
    async_fire_time_changed(hass, initial_time + 6 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _state(hass, online_eid).state == STATE_ON
    assert _state(hass, problem_eid).state == STATE_OFF

    # 401/403 triggers reauth flow.
    mock_drive_client.get_storage.side_effect = UniFiAuthenticationError(
        "Revoked", status_code=401
    )
    async_fire_time_changed(hass, initial_time + 8 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _state(hass, online_eid).state == STATE_UNAVAILABLE
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_drive_binary_sensor_offline_and_sparse_data_edge_cases(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Offline device_state turns Online OFF; missing storage yields unknown."""
    _setup_drive_only_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        system_info=DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:99",
            name="Studio UNAS Pro",
            deviceState="OFFLINE",
        ),
        device_info=DriveDeviceInfo(name=None, model=None, firmware_version=None),
    )
    mock_drive_client.base_url = None
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    ent_reg = er.async_get(hass)
    online_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_online"
    )
    assert _state(hass, online_eid).state == STATE_OFF
    # No firmware version or console URL: the hub device leaves both unset.
    hub_device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, hub_id), entry.entry_id
    )
    assert hub_device is not None
    assert hub_device.sw_version is None
    assert hub_device.configuration_url is None

    # Non-mapping data / missing storage returns None safely.
    coordinator.data = {}
    online_sensor = UnifiDriveHubBinarySensor(coordinator, DRIVE_HUB_BINARY_SENSORS[0])
    problem_sensor = UnifiDriveHubBinarySensor(coordinator, DRIVE_HUB_BINARY_SENSORS[1])
    assert online_sensor.extra_state_attributes is None
    assert problem_sensor.is_on is None
    assert problem_sensor.extra_state_attributes is None
    coordinator.data = None  # type: ignore[assignment]
    assert online_sensor.is_on is None
    assert problem_sensor.extra_state_attributes is None


def test_drive_binary_sensor_icons_defined() -> None:
    """Drive binary sensor translation keys define icons in icons.json."""
    icons_path = (
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "unifi_insights"
        / "icons.json"
    )
    icons = json.loads(icons_path.read_text(encoding="utf-8"))["entity"][
        "binary_sensor"
    ]
    assert icons["drive_online"]["default"].startswith("mdi:")
    assert icons["drive_storage_problem"]["default"].startswith("mdi:")


async def test_drive_online_recovers_from_offline_startup_state(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """drive_online recovers from OFFLINE at startup to ON on subsequent poll."""
    _setup_drive_only_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        system_info=DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:99",
            name="Studio UNAS Pro",
            deviceState="OFFLINE",
        ),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hub_id = entry.runtime_data.drive_coordinator.hub_identifier
    ent_reg = er.async_get(hass)
    online_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_online"
    )
    assert _state(hass, online_eid).state == STATE_OFF

    # Next poll reports deviceState="ONLINE" -> entity recovers to ON
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:99",
        name="Studio UNAS Pro",
        deviceState="ONLINE",
    )
    async_fire_time_changed(hass, dt_util.utcnow() + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, online_eid).state == STATE_ON

    # Transient system-info outage keeps cached ONLINE state
    mock_drive_client.get_system_info.side_effect = UniFiConnectionError("Timeout")
    async_fire_time_changed(hass, dt_util.utcnow() + 4 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, online_eid).state == STATE_ON


def test_drive_hub_transforms_without_reported_state() -> None:
    """No reported state counts as online; no storage gives no problem verdict."""
    assert drive_hub_online({}) is True
    assert drive_hub_online({"system_info": {"device_state": "  "}}) is True
    assert drive_hub_online({"system_info": {"device_state": "OFFLINE"}}) is False
    assert drive_storage_problem({"storage": None}) is None
    assert drive_storage_problem_attributes({"storage": None}) is None


def test_drive_storage_health_unknown_and_mixed_disk_coverage() -> None:
    """Missing disk health is distinct from a zero count; known faults still alert."""
    unknown_disks = [{"status": None, "smart_status": None} for _ in range(4)]

    # 1. Operational pool + 4 disks lacking health telemetry -> disks at risk unknown,
    #    storage problem False, unknown_health_disks == 4 on both.
    op_pool_unknown_disks = {
        "storage": {
            "pools": [{"status": "fullyOperational"}],
            "disks": unknown_disks,
        }
    }
    assert drive_disks_at_risk(op_pool_unknown_disks) is None
    assert drive_disks_at_risk_attributes(op_pool_unknown_disks) == {
        "unknown_health_disks": 4
    }
    assert drive_storage_problem(op_pool_unknown_disks) is False
    assert drive_storage_problem_attributes(op_pool_unknown_disks) == {
        "pool_count": 1,
        "disk_count": 4,
        "degraded_pools": 0,
        "unhealthy_disks": 0,
        "unknown_health_disks": 4,
    }

    # 2. Mixed: 1 failing disk + 3 unknown -> disks at risk == 1, problem True.
    mixed_failing = {
        "storage": {
            "pools": [{"status": "fullyOperational"}],
            "disks": [
                {"status": None, "smart_status": "failing"},
                *unknown_disks[:3],
            ],
        }
    }
    assert drive_disks_at_risk(mixed_failing) == 1
    assert drive_disks_at_risk_attributes(mixed_failing) == {"unknown_health_disks": 3}
    assert drive_storage_problem(mixed_failing) is True

    # 3. Mixed: 1 healthy disk + 3 unknown -> disks at risk == 0, problem False.
    mixed_healthy = {
        "storage": {
            "pools": [{"status": "fullyOperational"}],
            "disks": [
                {"status": "normal", "smart_status": None},
                *unknown_disks[:3],
            ],
        }
    }
    assert drive_disks_at_risk(mixed_healthy) == 0
    assert drive_disks_at_risk_attributes(mixed_healthy) == {"unknown_health_disks": 3}
    assert drive_storage_problem(mixed_healthy) is False

    # 4. Degraded pool + 4 unknown disks -> storage problem True, disks at risk unknown.
    degraded_pool_unknown_disks = {
        "storage": {
            "pools": [{"status": "degraded"}],
            "disks": unknown_disks,
        }
    }
    assert drive_storage_problem(degraded_pool_unknown_disks) is True
    assert drive_disks_at_risk(degraded_pool_unknown_disks) is None

    # 5. No pools (or pool without status) + 4 unknown disks -> both unknown.
    no_health_signal = {
        "storage": {
            "pools": [{"status": None}],
            "disks": unknown_disks,
        }
    }
    assert drive_storage_problem(no_health_signal) is None
    assert drive_disks_at_risk(no_health_signal) is None

    # 6. Zero disks + operational pool -> disks at risk == 0, unknown_health_disks == 0.
    zero_disks = {
        "storage": {
            "pools": [{"status": "fullyOperational"}],
            "disks": [],
        }
    }
    assert drive_disks_at_risk(zero_disks) == 0
    assert drive_disks_at_risk_attributes(zero_disks) == {"unknown_health_disks": 0}
    assert drive_storage_problem(zero_disks) is False

    # 7. Missing storage -> both None.
    assert drive_disks_at_risk({"storage": None}) is None
    assert drive_disks_at_risk_attributes({"storage": None}) is None

    # 8. Non-mapping entries in pools/disks are safely ignored.
    malformed = {
        "storage": {
            "pools": ["bad-pool", {"status": "fullyOperational"}],
            "disks": ["bad-disk", {"status": "normal"}],
        }
    }
    assert drive_disks_at_risk(malformed) == 0
    assert drive_storage_problem(malformed) is False
