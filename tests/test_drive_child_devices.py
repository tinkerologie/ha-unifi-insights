# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive storage pool and disk child devices and entities."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_API_KEY,
    CONF_HOST,
    CONF_VERIFY_SSL,
    PERCENTAGE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfInformation,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from unifi_official_api import UniFiConnectionError, UniFiNotFoundError
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DrivePhysicalDisk,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
)

from custom_components.unifi_insights import async_remove_config_entry_device
from custom_components.unifi_insights.binary_sensor import (
    DRIVE_DISK_BINARY_SENSORS,
    DRIVE_POOL_BINARY_SENSORS,
    UnifiDriveDiskBinarySensor,
    UnifiDrivePoolBinarySensor,
)
from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONNECTION_TYPE_LOCAL,
    DOMAIN,
    MAX_CONSECUTIVE_MISSING_POLLS,
    SCAN_INTERVAL_DRIVE,
)
from custom_components.unifi_insights.coordinators.drive import (
    drive_disk_key,
    drive_pool_key,
)
from custom_components.unifi_insights.data_transforms import (
    drive_non_empty_str,
    drive_numeric_value,
    drive_pool_free_bytes,
    drive_pool_usage_percent,
    drive_pool_used_bytes,
)
from custom_components.unifi_insights.sensor import (
    DRIVE_DISK_SENSOR_TYPES,
    DRIVE_POOL_SENSOR_TYPES,
    UnifiDriveDiskSensor,
    UnifiDrivePoolSensor,
)

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant, State

pytestmark = pytest.mark.usefixtures(
    "enable_custom_integrations",
    "mock_local_auth",
)


def _setup_drive_mocks(
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
    *,
    storage: DriveStorageInfo | None = None,
    device_info: DriveDeviceInfo | None = None,
    system_info: DriveSystemInfo | None = None,
) -> None:
    """Configure a Drive-only local console with real Pydantic models."""
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = storage or DriveStorageInfo(
        pools=[
            DriveStoragePool(
                id="pool-1",
                number=1,
                name="Main Storage",
                raid_level="raid5",
                type="storage",
                status="HEALTHY",
                total_bytes=24_000_000_000_000,
                used_bytes=8_000_000_000_000,
                free_bytes=16_000_000_000_000,
            ),
            DriveStoragePool(
                id="pool-2",
                number=2,
                name="Archive Pool",
                raid_level="raid1",
                type="storage",
                status="DEGRADED",
                total_bytes=8_000_000_000_000,
                used_bytes=4_000_000_000_000,
                free_bytes=4_000_000_000_000,
            ),
        ],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                name="Drive 1",
                model="WDC WD80EFZX",
                serial="SERIAL001",
                firmware="83.00A83",
                type="HDD",
                status="ONLINE",
                capacity_bytes=8_000_000_000_000,
                temperature=34,
                power_on_hours=12450,
                smart_status="PASSED",
                wear_level=0,
                bad_sectors=0,
            ),
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                name="Drive 2",
                model="ST8000VN004",
                serial="SERIAL002",
                firmware="SC60",
                type="HDD",
                status="ONLINE",
                capacity_bytes=8_000_000_000_000,
                temperature=41.5,
                power_on_hours=24000,
                smart_status="FAILED",
                wear_level=12,
                bad_sectors=8,
            ),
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


async def test_drive_child_devices_and_problem_binary_sensors(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Pools and disks register child devices via_device_id with problem sensors."""
    _setup_drive_mocks(mock_network_client, mock_protect_client, mock_drive_client)
    entry = _drive_entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier

    dev_reg = dr.async_get(hass)
    hub_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, hub_id), entry.entry_id
    )
    assert hub_device is not None

    pool_1_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_pool_pool-1"), entry.entry_id
    )
    pool_2_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_pool_pool-2"), entry.entry_id
    )
    disk_1_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_disk_disk-1"), entry.entry_id
    )
    disk_2_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_disk_disk-2"), entry.entry_id
    )
    for child_device in (pool_1_device, pool_2_device, disk_1_device, disk_2_device):
        assert child_device is not None
        assert child_device.config_entry_id == entry.entry_id
        assert child_device.via_device_id == hub_device.id

    assert pool_1_device is not None
    assert pool_1_device.name == "Main Storage"
    assert pool_1_device.model == "Storage Pool"

    assert disk_1_device is not None
    assert disk_1_device.name == "Drive 1"
    assert disk_1_device.model == "WDC WD80EFZX"
    assert disk_1_device.sw_version == "83.00A83"
    assert disk_1_device.serial_number == "SERIAL001"

    ent_reg = er.async_get(hass)
    pool_1_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_problem"
    )
    pool_2_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_pool_pool-2_drive_pool_problem"
    )
    disk_1_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_disk_disk-1_drive_disk_problem"
    )
    disk_2_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_disk_disk-2_drive_disk_problem"
    )
    assert pool_1_prob is not None
    assert pool_2_prob is not None
    assert disk_1_prob is not None
    assert disk_2_prob is not None

    assert _state(hass, pool_1_prob).state == STATE_OFF
    assert _state(hass, pool_2_prob).state == STATE_ON
    assert _state(hass, disk_1_prob).state == STATE_OFF
    assert _state(hass, disk_2_prob).state == STATE_ON

    # Core fetch failure makes child problem binary sensors unavailable.
    initial_time = dt_util.utcnow()
    mock_drive_client.get_storage.side_effect = UniFiConnectionError("Timeout")
    async_fire_time_changed(hass, initial_time + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _state(hass, pool_1_prob).state == STATE_UNAVAILABLE
    assert _state(hass, disk_1_prob).state == STATE_UNAVAILABLE


async def test_drive_pool_and_disk_enabled_and_diagnostic_sensors(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Pool and disk sensors expose enabled metrics, diagnostic entities, and zeros."""
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[
                DriveStoragePool(
                    id="pool-1",
                    number=1,
                    name="Main Storage",
                    raid_level="raid5",
                    type="storage",
                    status="HEALTHY",
                    total_bytes=24_000_000_000_000,
                    used_bytes=8_000_000_000_000,
                    free_bytes=16_000_000_000_000,
                ),
                DriveStoragePool(
                    id="pool-zero",
                    number=2,
                    name="Empty Pool",
                    raid_level="raid1",
                    status="HEALTHY",
                    total_bytes=4_000_000_000_000,
                    used_bytes=0,
                    free_bytes=4_000_000_000_000,
                ),
            ],
            disks=[
                DrivePhysicalDisk(
                    bay=1,
                    id="disk-1",
                    name="Drive 1",
                    model="WDC WD80EFZX",
                    status="ONLINE",
                    capacity_bytes=8_000_000_000_000,
                    temperature=0,
                    power_on_hours=0,
                    smart_status="PASSED",
                    wear_level=0,
                    bad_sectors=0,
                ),
                DrivePhysicalDisk(
                    bay=2,
                    id="disk-2",
                    name="Drive 2",
                    model="Samsung SSD",
                    status="ONLINE",
                    capacity_bytes=1_000_000_000_000,
                    temperature=41.5,
                    power_on_hours=500,
                    smart_status="WARNING",
                    wear_level=15.5,
                    bad_sectors=3,
                ),
            ],
        ),
    )
    entry = _drive_entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    ent_reg = er.async_get(hass)

    # Enabled-by-default pool sensors
    p1_usage = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_usage"
    )
    p1_used = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_used"
    )
    p1_free = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_free"
    )
    p1_total = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_total"
    )
    p1_status = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_status"
    )
    assert all(
        eid is not None for eid in (p1_usage, p1_used, p1_free, p1_total, p1_status)
    )

    assert float(_state(hass, p1_usage).state) == pytest.approx(33.3)
    assert _state(hass, p1_usage).attributes[ATTR_UNIT_OF_MEASUREMENT] == PERCENTAGE
    assert float(_state(hass, p1_used).state) == pytest.approx(
        8_000_000_000_000 / (1024**3), rel=1e-2
    )
    assert (
        _state(hass, p1_used).attributes[ATTR_UNIT_OF_MEASUREMENT]
        == UnitOfInformation.GIBIBYTES
    )
    assert float(_state(hass, p1_free).state) == pytest.approx(
        16_000_000_000_000 / (1024**3), rel=1e-2
    )
    assert float(_state(hass, p1_total).state) == pytest.approx(
        24_000_000_000_000 / (1024**3), rel=1e-2
    )
    assert _state(hass, p1_status).state == "HEALTHY"

    # Zero used_bytes must stay 0, not unknown
    pz_usage = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-zero_drive_pool_usage"
    )
    pz_used = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-zero_drive_pool_used"
    )
    assert float(_state(hass, pz_usage).state) == pytest.approx(0.0)
    assert float(_state(hass, pz_used).state) == pytest.approx(0.0)

    # Enabled-by-default disk sensors (including 0 °C)
    d1_temp = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_disk_disk-1_drive_disk_temperature"
    )
    d1_smart = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_disk_disk-1_drive_disk_smart_status"
    )
    d2_temp = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_disk_disk-2_drive_disk_temperature"
    )
    d2_smart = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_disk_disk-2_drive_disk_smart_status"
    )
    assert float(_state(hass, d1_temp).state) == pytest.approx(0.0)
    assert (
        _state(hass, d1_temp).attributes[ATTR_UNIT_OF_MEASUREMENT]
        == UnitOfTemperature.CELSIUS
    )
    assert _state(hass, d1_smart).state == "PASSED"
    assert float(_state(hass, d2_temp).state) == pytest.approx(41.5)
    assert _state(hass, d2_smart).state == "WARNING"

    # Disabled-by-default diagnostic entities
    diagnostic_uids = [
        f"{hub_id}_pool_pool-1_drive_pool_raid_level",
        f"{hub_id}_disk_disk-1_drive_disk_power_on_hours",
        f"{hub_id}_disk_disk-1_drive_disk_capacity",
        f"{hub_id}_disk_disk-1_drive_disk_bad_sectors",
        f"{hub_id}_disk_disk-1_drive_disk_wear_level",
        f"{hub_id}_disk_disk-2_drive_disk_power_on_hours",
        f"{hub_id}_disk_disk-2_drive_disk_capacity",
        f"{hub_id}_disk_disk-2_drive_disk_bad_sectors",
        f"{hub_id}_disk_disk-2_drive_disk_wear_level",
    ]
    diagnostic_eids: list[str] = []
    for uid in diagnostic_uids:
        eid = ent_reg.async_get_entity_id("sensor", DOMAIN, uid)
        assert eid is not None, uid
        reg_entry = ent_reg.async_get(eid)
        assert reg_entry is not None
        assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert reg_entry.entity_category is EntityCategory.DIAGNOSTIC
        assert hass.states.get(eid) is None
        ent_reg.async_update_entity(eid, disabled_by=None)
        diagnostic_eids.append(eid)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _state(hass, diagnostic_eids[0]).state == "raid5"
    # Disk 1 diagnostic zeros preserved
    assert float(_state(hass, diagnostic_eids[1]).state) == pytest.approx(0.0)
    assert (
        _state(hass, diagnostic_eids[1]).attributes[ATTR_UNIT_OF_MEASUREMENT]
        == UnitOfTime.HOURS
    )
    assert float(_state(hass, diagnostic_eids[2]).state) == pytest.approx(
        8_000_000_000_000 / (1024**3), rel=1e-2
    )
    assert int(float(_state(hass, diagnostic_eids[3]).state)) == 0
    assert float(_state(hass, diagnostic_eids[4]).state) == pytest.approx(0.0)
    assert (
        _state(hass, diagnostic_eids[4]).attributes[ATTR_UNIT_OF_MEASUREMENT]
        == PERCENTAGE
    )
    # Disk 2 diagnostic non-zeros
    assert float(_state(hass, diagnostic_eids[5]).state) == pytest.approx(500.0)
    assert float(_state(hass, diagnostic_eids[6]).state) == pytest.approx(
        1_000_000_000_000 / (1024**3), rel=1e-2
    )
    assert int(float(_state(hass, diagnostic_eids[7]).state)) == 3
    assert float(_state(hass, diagnostic_eids[8]).state) == pytest.approx(15.5)

    # Sparse/zero-total pool derives usage or returns unknown when total is 0
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[
            DriveStoragePool(
                id="pool-1",
                status="HEALTHY",
                total_bytes=0,
                used_bytes=0,
                free_bytes=0,
            ),
            DriveStoragePool(
                id="pool-zero",
                status="HEALTHY",
                total_bytes=1_000,
                used_bytes=None,
                free_bytes=250,
            ),
        ],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                status="ONLINE",
            ),
        ],
    )
    async_fire_time_changed(hass, dt_util.utcnow() + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _state(hass, p1_usage).state == STATE_UNKNOWN
    assert float(_state(hass, pz_usage).state) == pytest.approx(75.0)
    assert _state(hass, d1_temp).state == STATE_UNKNOWN
    assert _state(hass, d1_smart).state == STATE_UNKNOWN


async def test_drive_dynamic_discovery_and_stale_device_cleanup(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """New pools/disks are added dynamically and removed ones are cleaned up safely."""
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")],
            disks=[
                DrivePhysicalDisk(
                    bay=1,
                    id="disk-1",
                    name="Drive 1",
                    status="ONLINE",
                    smart_status="PASSED",
                    temperature=35,
                )
            ],
        ),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    hub_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, hub_id), entry.entry_id
    )
    assert hub_device is not None

    # Register an unrelated non-Drive device on the same config entry to verify
    # stale Drive cleanup never removes non-Drive devices.
    non_drive_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "default_sw-1")},
        name="Office Switch",
        manufacturer="Ubiquiti Inc.",
        model="USW-24",
    )

    initial_time = dt_util.utcnow()

    # Poll 2: Discover pool-2 and disk-2 dynamically.
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[
            DriveStoragePool(id="pool-1", name="Main", status="HEALTHY"),
            DriveStoragePool(
                id="pool-2",
                name="Backup",
                status="HEALTHY",
                total_bytes=2_000,
                used_bytes=500,
                free_bytes=1_500,
            ),
        ],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                name="Drive 1",
                status="ONLINE",
                smart_status="PASSED",
                temperature=35,
            ),
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                name="Drive 2",
                status="ONLINE",
                smart_status="PASSED",
                temperature=38,
            ),
        ],
    )
    async_fire_time_changed(hass, initial_time + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    pool_2_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_pool_pool-2"), entry.entry_id
    )
    disk_2_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_disk_disk-2"), entry.entry_id
    )
    assert pool_2_dev is not None
    assert disk_2_dev is not None
    assert pool_2_dev.via_device_id == hub_device.id
    assert disk_2_dev.via_device_id == hub_device.id
    pool_2_usage_eid = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_pool_pool-2_drive_pool_usage"
    )
    disk_2_prob_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_disk_disk-2_drive_disk_problem"
    )
    assert float(_state(hass, pool_2_usage_eid).state) == pytest.approx(25.0)
    assert _state(hass, disk_2_prob_eid).state == STATE_OFF

    # Poll 3: Core Drive error must NOT remove any child devices.
    mock_drive_client.get_storage.side_effect = UniFiConnectionError("Offline")
    async_fire_time_changed(hass, initial_time + 4 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_pool_pool-2"), entry.entry_id
        )
        is not None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-1"), entry.entry_id
        )
        is not None
    )

    # Poll 4: pool-2 and disk-1 removed from console -> stale child devices cleaned up.
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")],
        disks=[
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                name="Drive 2",
                status="ONLINE",
                smart_status="PASSED",
                temperature=38,
            )
        ],
    )
    async_fire_time_changed(hass, initial_time + 6 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_pool_pool-2"), entry.entry_id
        )
        is None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-1"), entry.entry_id
        )
        is None
    )
    assert (
        ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{hub_id}_pool_pool-2_drive_pool_usage"
        )
        is None
    )
    assert (
        ent_reg.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{hub_id}_disk_disk-1_drive_disk_problem"
        )
        is None
    )
    # Hub, active children, and non-Drive devices remain intact.
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, hub_id), entry.entry_id)
        is not None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_pool_pool-1"), entry.entry_id
        )
        is not None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-2"), entry.entry_id
        )
        is not None
    )
    assert dev_reg.async_get(non_drive_device.id) is not None

    # Poll 5: Re-inserting disk-1 recreates its device and entities.
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                name="Drive 1",
                status="ONLINE",
                smart_status="PASSED",
                temperature=33,
            ),
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                name="Drive 2",
                status="ONLINE",
                smart_status="PASSED",
                temperature=38,
            ),
        ],
    )
    async_fire_time_changed(hass, initial_time + 8 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-1"), entry.entry_id
        )
        is not None
    )
    d1_temp = ent_reg.async_get_entity_id(
        "sensor", DOMAIN, f"{hub_id}_disk_disk-1_drive_disk_temperature"
    )
    assert float(_state(hass, d1_temp).state) == pytest.approx(33.0)


async def test_drive_fallback_identifiers_and_manual_device_removal(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Fallback keys (number/bay/name) and async_remove_config_entry_device work."""
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[
                DriveStoragePool(number=1, status="HEALTHY"),
                DriveStoragePool(name="Named Pool", status=None),
                DriveStoragePool(),  # unidentifiable, safely skipped
            ],
            disks=[
                DrivePhysicalDisk(bay=0, status="ONLINE"),
                DrivePhysicalDisk(bay="slot-b", status=None, smart_status=None),
                DrivePhysicalDisk(name="External Bay", status="ONLINE"),
                DrivePhysicalDisk(),  # unidentifiable, safely skipped
            ],
        ),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    pool_num_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_pool_number_1"), entry.entry_id
    )
    pool_name_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_pool_name_Named Pool"), entry.entry_id
    )
    disk_bay0_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_disk_bay_0"), entry.entry_id
    )
    disk_slot_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_disk_bay_slot-b"), entry.entry_id
    )
    disk_name_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{hub_id}_disk_name_External Bay"), entry.entry_id
    )
    assert pool_num_dev is not None
    assert pool_num_dev.name == "Storage Pool 1"
    assert pool_name_dev is not None
    assert pool_name_dev.name == "Named Pool"
    assert disk_bay0_dev is not None
    assert disk_bay0_dev.name == "Drive Bay 0"
    assert disk_slot_dev is not None
    assert disk_slot_dev.name == "Drive Bay slot-b"
    assert disk_name_dev is not None
    assert disk_name_dev.name == "External Bay"

    # Missing status on pool/disk produces unknown state rather than false healthy
    pool_name_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_pool_name_Named Pool_drive_pool_problem"
    )
    disk_slot_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_disk_bay_slot-b_drive_disk_problem"
    )
    assert _state(hass, pool_name_prob).state == STATE_UNKNOWN
    assert _state(hass, disk_slot_prob).state == STATE_UNKNOWN

    # Hub and live child devices refuse manual deletion
    hub_dev = dev_reg.async_get_device_by_identifier((DOMAIN, hub_id), entry.entry_id)
    assert hub_dev is not None
    assert not await async_remove_config_entry_device(hass, entry, hub_dev)
    assert not await async_remove_config_entry_device(hass, entry, pool_num_dev)
    assert not await async_remove_config_entry_device(hass, entry, disk_bay0_dev)

    # Stale child device allows manual deletion when no longer reported
    stale_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{hub_id}_disk_removed-disk")},
        name="Removed Disk",
        via_device_id=hub_dev.id,
    )
    assert await async_remove_config_entry_device(hass, entry, stale_dev)

    # Failed coordinator update blocks manual deletion of child devices
    coordinator.last_update_success = False
    assert not await async_remove_config_entry_device(hass, entry, stale_dev)

    # Non-dict storage blocks deletion; missing drive_coordinator allows child cleanup
    coordinator.last_update_success = True
    coordinator.data = {"storage": "invalid"}
    assert not await async_remove_config_entry_device(hass, entry, stale_dev)

    entry.runtime_data.drive_coordinator = None
    assert await async_remove_config_entry_device(hass, entry, stale_dev)


async def test_drive_child_entity_helpers_and_edge_cases(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Edge cases on pool/disk keys, numeric/string coercion, and missing records."""
    assert drive_pool_key({"id": "  "}) is None
    assert drive_pool_key({"number": True}) is None
    assert drive_disk_key({"bay": True}) is None

    bool_val: object = True
    assert drive_numeric_value(bool_val) is None
    assert drive_numeric_value(math.nan) is None
    assert drive_numeric_value(0) == 0
    assert drive_numeric_value(12.5) == 12.5
    assert drive_numeric_value("42") is None

    assert drive_non_empty_str("  ") is None
    assert drive_non_empty_str(123) is None
    assert drive_non_empty_str(" HEALTHY ") == "HEALTHY"

    assert drive_pool_used_bytes({"total_bytes": 1000, "free_bytes": 400}) == 600
    assert drive_pool_used_bytes({"total_bytes": 1000}) is None
    assert drive_pool_free_bytes({"total_bytes": 1000, "used_bytes": 250}) == 750
    assert drive_pool_free_bytes({"total_bytes": 1000}) is None
    assert drive_pool_usage_percent({"total_bytes": 1000}) is None

    _setup_drive_mocks(mock_network_client, mock_protect_client, mock_drive_client)
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    dev_reg = dr.async_get(hass)
    hub_dev = dev_reg.async_get_device_by_identifier(
        (DOMAIN, coordinator.hub_identifier), entry.entry_id
    )
    assert hub_dev is not None

    # Direct entity reads when record or coordinator data is missing
    coordinator.data = {"storage": "bad"}
    pool_bin = UnifiDrivePoolBinarySensor(
        coordinator, DRIVE_POOL_BINARY_SENSORS[0], "missing", hub_dev.id
    )
    disk_bin = UnifiDriveDiskBinarySensor(
        coordinator, DRIVE_DISK_BINARY_SENSORS[0], "missing", hub_dev.id
    )
    pool_sen = UnifiDrivePoolSensor(
        coordinator, DRIVE_POOL_SENSOR_TYPES[0], "missing", hub_dev.id
    )
    disk_sen = UnifiDriveDiskSensor(
        coordinator, DRIVE_DISK_SENSOR_TYPES[0], "missing", hub_dev.id
    )
    assert pool_bin.is_on is None
    assert pool_bin.extra_state_attributes is None
    assert disk_bin.is_on is None
    assert disk_bin.extra_state_attributes is None
    assert pool_sen.native_value is None
    assert disk_sen.native_value is None
    assert pool_bin.device_info is not None
    assert disk_bin.device_info is not None

    # Non-mapping list items and non-mapping coordinator data
    coordinator.data = {"storage": {"pools": ["not-a-dict"], "disks": ["not-a-dict"]}}
    assert pool_bin.pool_data is None
    assert disk_bin.disk_data is None
    coordinator.data = None  # type: ignore[assignment]
    assert pool_bin.pool_data is None
    assert disk_bin.disk_data is None


def test_drive_child_translations_and_icons_defined() -> None:
    """All Drive child translation keys are defined in strings, en, and icons."""
    base = Path(__file__).resolve().parents[1] / "custom_components" / "unifi_insights"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))["entity"]
    en = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))[
        "entity"
    ]
    icons = json.loads((base / "icons.json").read_text(encoding="utf-8"))["entity"]

    for desc in (*DRIVE_POOL_BINARY_SENSORS, *DRIVE_DISK_BINARY_SENSORS):
        key = desc.translation_key
        assert key is not None
        assert strings["binary_sensor"][key]["name"]
        assert en["binary_sensor"][key] == strings["binary_sensor"][key]
        assert icons["binary_sensor"][key]["default"].startswith("mdi:")

    for desc in (*DRIVE_POOL_SENSOR_TYPES, *DRIVE_DISK_SENSOR_TYPES):
        key = desc.translation_key
        assert key is not None
        assert strings["sensor"][key]["name"]
        assert en["sensor"][key] == strings["sensor"][key]
        assert icons["sensor"][key]["default"].startswith("mdi:")


async def test_drive_partial_storage_reply_preserves_saved_child_devices(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Partial DriveStorageInfo replies keep omitted pools/disks; [] cleans up."""
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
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
        ),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    initial_time = dt_util.utcnow()

    # Partial reply omitting pools preserves pool-1 child device & entities
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                name="Drive 1",
                status="ONLINE",
                smart_status="PASSED",
            ),
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                name="Drive 2",
                status="ONLINE",
                smart_status="PASSED",
            ),
        ]
    )
    async_fire_time_changed(hass, initial_time + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_pool_pool-1"), entry.entry_id
        )
        is not None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-2"), entry.entry_id
        )
        is not None
    )
    pool_1_prob = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_problem"
    )
    assert _state(hass, pool_1_prob).state == STATE_OFF

    # Partial reply omitting disks preserves disk-1 and disk-2 child devices
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")]
    )
    async_fire_time_changed(hass, initial_time + 4 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-1"), entry.entry_id
        )
        is not None
    )
    assert (
        dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_disk_disk-2"), entry.entry_id
        )
        is not None
    )

    # Explicit empty lists never remove child devices. Once confirmed by
    # consecutive replies the empty inventory is published, so the devices'
    # entities become unavailable and the user may delete the devices.
    mock_drive_client.get_storage.return_value = DriveStorageInfo(pools=[], disks=[])
    for poll in range(MAX_CONSECUTIVE_MISSING_POLLS):
        async_fire_time_changed(
            hass, initial_time + (6 + 2 * poll) * SCAN_INTERVAL_DRIVE
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        if poll < MAX_CONSECUTIVE_MISSING_POLLS - 1:
            assert _state(hass, pool_1_prob).state == STATE_OFF

    assert _state(hass, pool_1_prob).state == STATE_UNAVAILABLE
    for identifier in ("pool_pool-1", "disk_disk-1", "disk_disk-2"):
        device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{hub_id}_{identifier}"), entry.entry_id
        )
        assert device is not None
        assert await async_remove_config_entry_device(hass, entry, device)


async def test_drive_null_storage_collections_never_remove_child_devices(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """A null or empty pools/disks reply never removes child devices."""
    disk = DrivePhysicalDisk(
        bay=1, id="disk-1", name="Drive 1", status="ONLINE", smart_status="PASSED"
    )
    pool = DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(pools=[pool], disks=[disk]),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    pool_id = (DOMAIN, f"{hub_id}_pool_pool-1")
    disk_id = (DOMAIN, f"{hub_id}_disk_disk-1")
    now = dt_util.utcnow()

    async def poll(storage: DriveStorageInfo) -> None:
        nonlocal now
        mock_drive_client.get_storage.return_value = storage
        now += 2 * SCAN_INTERVAL_DRIVE
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done(wait_background_tasks=True)

    # The library turns "pools": null into an empty list. Two null replies in a
    # row are not enough to drop the saved pool; its entity keeps its state.
    null_pools = DriveStorageInfo.model_validate({"pools": None, "disks": [disk]})
    await poll(null_pools)
    await poll(null_pools)
    assert dev_reg.async_get_device_by_identifier(pool_id, entry.entry_id)
    pool_problem = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_problem"
    )
    assert _state(hass, pool_problem).state == STATE_OFF

    # A non-empty reply resets the confirmation count.
    await poll(DriveStorageInfo(pools=[pool], disks=[disk]))
    await poll(null_pools)
    await poll(null_pools)
    assert dev_reg.async_get_device_by_identifier(pool_id, entry.entry_id)

    # The third consecutive empty reply publishes the empty inventory, but an
    # empty reply never deletes devices: the pool stays, unavailable.
    await poll(null_pools)
    pool_device = dev_reg.async_get_device_by_identifier(pool_id, entry.entry_id)
    assert pool_device is not None
    assert _state(hass, pool_problem).state == STATE_UNAVAILABLE

    # Disks follow the same rule independently of pools.
    empty_disks = DriveStorageInfo(pools=[pool], disks=[])
    for _ in range(MAX_CONSECUTIVE_MISSING_POLLS):
        await poll(empty_disks)
    assert dev_reg.async_get_device_by_identifier(disk_id, entry.entry_id)

    # A full inventory that lists other items does remove the missing ones.
    other = DrivePhysicalDisk(bay=2, id="disk-2", status="ONLINE")
    await poll(DriveStorageInfo(pools=[pool], disks=[other]))
    assert dev_reg.async_get_device_by_identifier(disk_id, entry.entry_id) is None


async def test_drive_null_reply_after_restart_keeps_saved_child_devices(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """The first replies after a reload are checked against saved devices."""
    pool = DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")
    disk = DrivePhysicalDisk(bay=1, id="disk-1", status="ONLINE")
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(pools=[pool], disks=[disk]),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    pool_id = (DOMAIN, f"{coordinator.hub_identifier}_pool_pool-1")
    dev_reg = dr.async_get(hass)

    # Reload: the new coordinator starts with no inventory in memory, and its
    # first refresh gets a null pools collection.
    mock_drive_client.get_storage.return_value = DriveStorageInfo.model_validate(
        {"pools": None, "disks": [disk]}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dev_reg.async_get_device_by_identifier(pool_id, entry.entry_id)

    now = dt_util.utcnow()
    for poll in range(1, MAX_CONSECUTIVE_MISSING_POLLS + 2):
        async_fire_time_changed(hass, now + 2 * poll * SCAN_INTERVAL_DRIVE)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert dev_reg.async_get_device_by_identifier(pool_id, entry.entry_id)


async def test_drive_omitted_collection_restarts_empty_confirmation(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Empty replies only count when they come in a row."""
    pool = DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")
    disk = DrivePhysicalDisk(bay=1, id="disk-1", status="ONLINE")
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(pools=[pool], disks=[disk]),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    pool_id = (DOMAIN, f"{coordinator.hub_identifier}_pool_pool-1")
    dev_reg = dr.async_get(hass)

    null_pools = DriveStorageInfo.model_validate({"pools": None, "disks": [disk]})
    omitted_pools = DriveStorageInfo.model_validate({"disks": [disk]})
    now = dt_util.utcnow()
    for step, reply in enumerate(
        (null_pools, omitted_pools, null_pools, omitted_pools, null_pools), 1
    ):
        mock_drive_client.get_storage.return_value = reply
        async_fire_time_changed(hass, now + 2 * step * SCAN_INTERVAL_DRIVE)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert dev_reg.async_get_device_by_identifier(pool_id, entry.entry_id)
    assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-1"]


def test_drive_child_binary_sensor_without_attributes_fn(
    hass: HomeAssistant,
) -> None:
    """A pool or disk binary sensor whose description has no attributes has none."""
    coordinator = MagicMock()
    coordinator.data = {
        "storage": {
            "pools": [{"id": "pool-1", "status": "HEALTHY"}],
            "disks": [{"bay": 1, "id": "disk-1", "status": "ONLINE"}],
        }
    }
    coordinator.hub_identifier = "drive_hub"
    pool_sensor = UnifiDrivePoolBinarySensor(
        coordinator,
        replace(DRIVE_POOL_BINARY_SENSORS[0], attributes_fn=None),
        "pool-1",
        "hub-device",
    )
    disk_sensor = UnifiDriveDiskBinarySensor(
        coordinator,
        replace(DRIVE_DISK_BINARY_SENSORS[0], attributes_fn=None),
        "disk-1",
        "hub-device",
    )
    assert pool_sensor.extra_state_attributes is None
    assert disk_sensor.extra_state_attributes is None


@pytest.mark.parametrize("disk_order", ["normal", "reversed"])
async def test_unas_pro_4_firmware_618_disks_capacity_and_health(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
    disk_order: str,
) -> None:
    """UNAS Pro 4 fw 6.1.8 keys populate Drive disks, capacity, and health."""
    raw_disks = [
        {
            "slotId": str(slot),
            "type": "HDD",
            "state": "optimal",
            "model": f"MODEL-{slot}",
            "size": 4_000_000_000_000,
            "firmware": "FW1",
            "serial": f"REDACT0{slot}",
            "temperature": 43 + slot,
            "powerOnHours": 3900 + slot,
            "badSectorCount": 0,
            "healthScore": 5,
        }
        for slot in range(1, 5)
    ]
    if disk_order == "reversed":
        raw_disks.reverse()

    raw_storage = {
        "pools": [
            {
                "number": 1,
                "id": "00000000-0000-4000-8000-000000000001",
                "preferLevel": "raid6",
                "type": "lvm",
                "status": "fullyOperational",
                "capacity": 7_680_000_000_000,
                "usage": 1_920_000_000_000,
                "raidGroups": [
                    {
                        "number": 1,
                        "isSSDCache": False,
                        "currentLevel": "raid6",
                    }
                ],
            }
        ],
        "disks": raw_disks,
        "cacheSlots": [
            {"slotId": "1", "type": "NVMe"},
            {"slotId": "2", "type": "NVMe"},
        ],
    }
    storage = DriveStorageInfo.model_validate(raw_storage)
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=storage,
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    # All 4 physical disk child devices exist with stable bay_1..bay_4 identifiers
    for slot in range(1, 5):
        disk_device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{coordinator.hub_identifier}_disk_bay_{slot}"),
            entry.entry_id,
        )
        assert disk_device is not None
        disk_entities = {
            e.translation_key: e
            for e in er.async_entries_for_device(
                ent_reg, disk_device.id, include_disabled_entities=True
            )
        }
        temp_entry = disk_entities["drive_disk_temperature"]
        temp_state = hass.states.get(temp_entry.entity_id)
        assert temp_state is not None
        assert float(temp_state.state) == pytest.approx(43 + slot)

        bad_sectors_entry = disk_entities["drive_disk_bad_sectors"]
        assert bad_sectors_entry is not None
        ent_reg.async_update_entity(bad_sectors_entry.entity_id, disabled_by=None)

    pool_device_initial = dev_reg.async_get_device_by_identifier(
        (
            DOMAIN,
            f"{coordinator.hub_identifier}_pool_00000000-0000-4000-8000-000000000001",
        ),
        entry.entry_id,
    )
    assert pool_device_initial is not None
    pool_raid_entry = next(
        e
        for e in er.async_entries_for_device(
            ent_reg, pool_device_initial.id, include_disabled_entities=True
        )
        if e.translation_key == "drive_pool_raid_level"
    )
    ent_reg.async_update_entity(pool_raid_entry.entity_id, disabled_by=None)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    for slot in range(1, 5):
        disk_device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{coordinator.hub_identifier}_disk_bay_{slot}"),
            entry.entry_id,
        )
        assert disk_device is not None
        bad_entry = next(
            e
            for e in er.async_entries_for_device(ent_reg, disk_device.id)
            if e.translation_key == "drive_disk_bad_sectors"
        )
        bad_state = hass.states.get(bad_entry.entity_id)
        assert bad_state is not None
        assert bad_state.state == "0"

    # Pool capacity and RAID level sensors populated (#580)
    pool_device = dev_reg.async_get_device_by_identifier(
        (
            DOMAIN,
            f"{coordinator.hub_identifier}_pool_00000000-0000-4000-8000-000000000001",
        ),
        entry.entry_id,
    )
    assert pool_device is not None
    pool_entities = {
        e.translation_key: e
        for e in er.async_entries_for_device(
            ent_reg, pool_device.id, include_disabled_entities=True
        )
    }

    def _state_value(entity_id: str) -> str:
        state = hass.states.get(entity_id)
        assert state is not None, f"Missing state for {entity_id}"
        return state.state

    gib = 1024**3
    assert float(
        _state_value(pool_entities["drive_pool_total"].entity_id)
    ) == pytest.approx(7_680_000_000_000 / gib, rel=1e-3)
    assert float(
        _state_value(pool_entities["drive_pool_used"].entity_id)
    ) == pytest.approx(1_920_000_000_000 / gib, rel=1e-3)
    assert float(
        _state_value(pool_entities["drive_pool_free"].entity_id)
    ) == pytest.approx(5_760_000_000_000 / gib, rel=1e-3)
    assert float(
        _state_value(pool_entities["drive_pool_usage"].entity_id)
    ) == pytest.approx(25.0)
    assert _state_value(pool_entities["drive_pool_raid_level"].entity_id) == "raid6"

    # Hub capacity and disk health sensors (#579, #580, #581)
    hub_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, coordinator.hub_identifier),
        entry.entry_id,
    )
    assert hub_device is not None
    hub_entities = {
        e.translation_key: e
        for e in er.async_entries_for_device(
            ent_reg, hub_device.id, include_disabled_entities=True
        )
    }
    assert float(
        _state_value(hub_entities["drive_storage_total"].entity_id)
    ) == pytest.approx(7.68)
    assert float(
        _state_value(hub_entities["drive_storage_used"].entity_id)
    ) == pytest.approx(1.92)
    assert float(
        _state_value(hub_entities["drive_storage_free"].entity_id)
    ) == pytest.approx(5.76)
    assert float(
        _state_value(hub_entities["drive_storage_usage"].entity_id)
    ) == pytest.approx(25.0)

    disks_at_risk = hass.states.get(hub_entities["drive_disks_at_risk"].entity_id)
    assert disks_at_risk is not None
    assert disks_at_risk.state == "0"
    assert disks_at_risk.attributes["unknown_health_disks"] == 0

    storage_problem = hass.states.get(hub_entities["drive_storage_problem"].entity_id)
    assert storage_problem is not None
    assert storage_problem.state == STATE_OFF
    assert storage_problem.attributes["unknown_health_disks"] == 0

    # Degraded disk state increments Disks at risk and sets Storage problem ON
    degraded_disks = [dict(d) for d in raw_disks]
    degraded_disks[0]["state"] = "degraded"
    mock_drive_client.get_storage.return_value = DriveStorageInfo.model_validate(
        {**raw_storage, "disks": degraded_disks}
    )
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    disks_at_risk = hass.states.get(hub_entities["drive_disks_at_risk"].entity_id)
    assert disks_at_risk is not None
    assert disks_at_risk.state == "1"
    storage_problem = hass.states.get(hub_entities["drive_storage_problem"].entity_id)
    assert storage_problem is not None
    assert storage_problem.state == STATE_ON
