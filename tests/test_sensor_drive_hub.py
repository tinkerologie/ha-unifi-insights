# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive hub telemetry, storage capacity, network, and fan sensors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_VERIFY_SSL,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiNotFoundError,
    UniFiResponseError,
)
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DriveFanControl,
    DriveNetworkIO,
    DrivePhysicalDisk,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
)

from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONNECTION_TYPE_LOCAL,
    DOMAIN,
    SCAN_INTERVAL_DRIVE,
)
from custom_components.unifi_insights.sensor import (
    DRIVE_HUB_SENSORS,
    UnifiDriveHubSensor,
)

if TYPE_CHECKING:
    from unittest.mock import MagicMock, NonCallableMagicMock

    from homeassistant.core import HomeAssistant, State

pytestmark = pytest.mark.usefixtures(
    "enable_custom_integrations",
    "mock_local_auth",
)

_ENABLED_KEYS = {
    "drive_storage_usage",
    "drive_storage_used",
    "drive_storage_free",
    "drive_storage_total",
    "drive_disks_at_risk",
    "drive_cpu_usage",
    "drive_cpu_temperature",
    "drive_memory_usage",
    "drive_network_rx_rate",
    "drive_network_tx_rate",
    "drive_fan_profile",
}

_DIAGNOSTIC_DISABLED_KEYS = {
    "drive_pool_count",
    "drive_nic_link_speed",
    "drive_uptime",
    "drive_firmware_version",
    "drive_app_version",
}


def _setup_drive_only_mocks(
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
    *,
    storage: DriveStorageInfo | None = None,
    device_info: DriveDeviceInfo | None = None,
    system_info: DriveSystemInfo | None = None,
    network_io: DriveNetworkIO | None = None,
    fan_control: DriveFanControl | None = None,
) -> None:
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
                status="HEALTHY",
                total_bytes=24_000_000_000_000,
                used_bytes=6_000_000_000_000,
                free_bytes=18_000_000_000_000,
            )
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
                temperature=36,
            ),
        ],
    )
    mock_drive_client.get_device_info.side_effect = None
    mock_drive_client.get_device_info.return_value = device_info or DriveDeviceInfo(
        name="Studio UNAS Pro",
        model="UNAS Pro",
        firmware_version="4.1.11",
        drive_version="1.18.2",
        cpu_usage=22.4,
        cpu_temperature=48.5,
        memory_usage=37.6,
        nic_link_speed=10000,
        uptime_seconds=864000,
    )
    mock_drive_client.get_system_info.side_effect = None
    mock_drive_client.get_system_info.return_value = system_info or DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:99",
        name="Studio UNAS Pro",
        shortname="UNASPRO",
        deviceState="ONLINE",
    )
    mock_drive_client.get_network_io.side_effect = None
    mock_drive_client.get_network_io.return_value = network_io or DriveNetworkIO(
        rx_bytes_per_sec=1_250_000.0,
        tx_bytes_per_sec=625_000.0,
    )
    mock_drive_client.get_fan_control.side_effect = None
    mock_drive_client.get_fan_control.return_value = fan_control or DriveFanControl(
        active_profile="balanced",
        available_profiles=["quiet", "balanced", "cooling"],
    )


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


def _sensor_eid(hass: HomeAssistant, hub_id: str, key: str) -> str:
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{hub_id}_{key}")
    assert eid is not None, f"Missing sensor entity for key {key}"
    return eid


def _sensor_state(hass: HomeAssistant, hub_id: str, key: str) -> State:
    state = hass.states.get(_sensor_eid(hass, hub_id, key))
    assert state is not None, f"Missing state for sensor key {key}"
    return state


async def test_drive_hub_sensors_enabled_and_diagnostic_tiers(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Enabled and disabled-by-default diagnostic sensors expose expected metadata."""
    _setup_drive_only_mocks(mock_network_client, mock_protect_client, mock_drive_client)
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

    ent_reg = er.async_get(hass)
    for key in _ENABLED_KEYS | _DIAGNOSTIC_DISABLED_KEYS:
        eid = _sensor_eid(hass, hub_id, key)
        reg_entry = ent_reg.async_get(eid)
        assert reg_entry is not None
        assert reg_entry.device_id == hub_device.id
        if key in _DIAGNOSTIC_DISABLED_KEYS:
            assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert reg_entry.entity_category is EntityCategory.DIAGNOSTIC
            assert hass.states.get(eid) is None
        else:
            assert reg_entry.disabled_by is None

    # Check enabled-by-default sensor states and units.
    assert float(_sensor_state(hass, hub_id, "drive_storage_usage").state) == 25.0
    used = _sensor_state(hass, hub_id, "drive_storage_used")
    assert float(used.state) == pytest.approx(6.0)
    assert used.attributes["unit_of_measurement"] == UnitOfInformation.TERABYTES
    assert used.attributes["device_class"] == SensorDeviceClass.DATA_SIZE
    assert used.attributes["state_class"] == SensorStateClass.MEASUREMENT

    free = _sensor_state(hass, hub_id, "drive_storage_free")
    assert float(free.state) == pytest.approx(18.0)
    assert free.attributes["unit_of_measurement"] == UnitOfInformation.TERABYTES

    total = _sensor_state(hass, hub_id, "drive_storage_total")
    assert float(total.state) == pytest.approx(24.0)
    assert total.attributes["unit_of_measurement"] == UnitOfInformation.TERABYTES

    risk = _sensor_state(hass, hub_id, "drive_disks_at_risk")
    assert risk.state == "0"
    assert risk.attributes["state_class"] == SensorStateClass.MEASUREMENT
    assert risk.attributes["unknown_health_disks"] == 0

    cpu = _sensor_state(hass, hub_id, "drive_cpu_usage")
    assert float(cpu.state) == pytest.approx(22.4)
    assert cpu.attributes["unit_of_measurement"] == PERCENTAGE

    temp = _sensor_state(hass, hub_id, "drive_cpu_temperature")
    assert float(temp.state) == pytest.approx(48.5)
    assert temp.attributes["device_class"] == SensorDeviceClass.TEMPERATURE
    assert temp.attributes["unit_of_measurement"] == UnitOfTemperature.CELSIUS

    mem = _sensor_state(hass, hub_id, "drive_memory_usage")
    assert float(mem.state) == pytest.approx(37.6)
    assert mem.attributes["unit_of_measurement"] == PERCENTAGE

    rx = _sensor_state(hass, hub_id, "drive_network_rx_rate")
    assert float(rx.state) == pytest.approx(10.0)
    assert rx.attributes["device_class"] == SensorDeviceClass.DATA_RATE
    assert rx.attributes["unit_of_measurement"] == UnitOfDataRate.MEGABITS_PER_SECOND

    tx = _sensor_state(hass, hub_id, "drive_network_tx_rate")
    assert float(tx.state) == pytest.approx(5.0)
    assert tx.attributes["device_class"] == SensorDeviceClass.DATA_RATE
    assert tx.attributes["unit_of_measurement"] == UnitOfDataRate.MEGABITS_PER_SECOND

    fan = _sensor_state(hass, hub_id, "drive_fan_profile")
    assert fan.state == "balanced"
    assert fan.attributes["available_profiles"] == ["quiet", "balanced", "cooling"]

    # Enable diagnostic sensors and reload to verify their values and metadata.
    for key in _DIAGNOSTIC_DISABLED_KEYS:
        ent_reg.async_update_entity(_sensor_eid(hass, hub_id, key), disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _sensor_state(hass, hub_id, "drive_pool_count").state == "1"
    nic = _sensor_state(hass, hub_id, "drive_nic_link_speed")
    assert float(nic.state) == pytest.approx(10000.0)
    assert nic.attributes["device_class"] == SensorDeviceClass.DATA_RATE
    assert nic.attributes["unit_of_measurement"] == UnitOfDataRate.MEGABITS_PER_SECOND

    uptime = _sensor_state(hass, hub_id, "drive_uptime")
    assert float(uptime.state) == pytest.approx(10.0)
    assert uptime.attributes["device_class"] == SensorDeviceClass.DURATION
    assert uptime.attributes["unit_of_measurement"] == UnitOfTime.DAYS

    assert _sensor_state(hass, hub_id, "drive_firmware_version").state == "4.1.11"
    assert _sensor_state(hass, hub_id, "drive_app_version").state == "1.18.2"


async def test_drive_hub_memory_fallback_zero_values_and_multi_pool_risk(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Zero readings are preserved, memory falls back to byte ratio, and pools sum."""
    _setup_drive_only_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[
                DriveStoragePool(
                    id="pool-1",
                    status="HEALTHY",
                    total_bytes=10_000_000_000_000,
                    used_bytes=0,
                    free_bytes=10_000_000_000_000,
                ),
                DriveStoragePool(
                    id="pool-2",
                    status="DEGRADED",
                    total_bytes=10_000_000_000_000,
                    used_bytes=0,
                    # omit free_bytes to verify total - used fallback
                ),
            ],
            disks=[
                DrivePhysicalDisk(bay=1, status="ONLINE", smart_status="PASSED"),
                DrivePhysicalDisk(bay=2, status="ONLINE", smart_status="FAILED"),
                DrivePhysicalDisk(bay=3, status="FAULT", smart_status="PASSED"),
            ],
        ),
        device_info=DriveDeviceInfo(
            name="Studio UNAS Pro",
            model="UNAS Pro",
            cpu_usage=0.0,
            cpu_temperature=0.0,
            memory_usage=None,
            memory_used_bytes=2_000_000_000,
            memory_total_bytes=8_000_000_000,
            nic_link_speed=0,
            uptime_seconds=0,
        ),
        network_io=DriveNetworkIO(rx_bytes_per_sec=0.0, tx_bytes_per_sec=0.0),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    ent_reg = er.async_get(hass)
    for key in _DIAGNOSTIC_DISABLED_KEYS:
        ent_reg.async_update_entity(_sensor_eid(hass, hub_id, key), disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert float(_sensor_state(hass, hub_id, "drive_storage_usage").state) == 0.0
    assert float(_sensor_state(hass, hub_id, "drive_storage_used").state) == 0.0
    assert float(
        _sensor_state(hass, hub_id, "drive_storage_free").state
    ) == pytest.approx(20.0)
    assert float(
        _sensor_state(hass, hub_id, "drive_storage_total").state
    ) == pytest.approx(20.0)
    assert _sensor_state(hass, hub_id, "drive_disks_at_risk").state == "2"
    assert float(_sensor_state(hass, hub_id, "drive_cpu_usage").state) == 0.0
    assert float(_sensor_state(hass, hub_id, "drive_cpu_temperature").state) == 0.0
    assert float(
        _sensor_state(hass, hub_id, "drive_memory_usage").state
    ) == pytest.approx(25.0)
    assert float(_sensor_state(hass, hub_id, "drive_network_rx_rate").state) == 0.0
    assert float(_sensor_state(hass, hub_id, "drive_network_tx_rate").state) == 0.0
    assert _sensor_state(hass, hub_id, "drive_pool_count").state == "2"
    assert float(_sensor_state(hass, hub_id, "drive_nic_link_speed").state) == 0.0
    assert float(_sensor_state(hass, hub_id, "drive_uptime").state) == 0.0


async def test_drive_hub_optional_read_isolation_and_recovery(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Failures in network-io or fan-control isolate only their own entities."""
    _setup_drive_only_mocks(mock_network_client, mock_protect_client, mock_drive_client)
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    initial_time = dt_util.utcnow()

    # 1. Fail network-io only -> rx/tx become unavailable; fan and core stay available.
    mock_drive_client.get_network_io.side_effect = UniFiResponseError(
        "Unsupported", status_code=404
    )
    async_fire_time_changed(hass, initial_time + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (
        _sensor_state(hass, hub_id, "drive_network_rx_rate").state == STATE_UNAVAILABLE
    )
    assert (
        _sensor_state(hass, hub_id, "drive_network_tx_rate").state == STATE_UNAVAILABLE
    )
    assert _sensor_state(hass, hub_id, "drive_fan_profile").state == "balanced"
    assert float(_sensor_state(hass, hub_id, "drive_cpu_usage").state) == pytest.approx(
        22.4
    )
    assert float(_sensor_state(hass, hub_id, "drive_storage_usage").state) == 25.0

    # 2. Recover network-io and fail fan-control with 403; rx/tx/core stay available.
    mock_drive_client.get_network_io.side_effect = None
    mock_drive_client.get_fan_control.side_effect = UniFiAuthenticationError(
        "Session only", status_code=403
    )
    async_fire_time_changed(hass, initial_time + 4 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert float(
        _sensor_state(hass, hub_id, "drive_network_rx_rate").state
    ) == pytest.approx(10.0)
    assert float(
        _sensor_state(hass, hub_id, "drive_network_tx_rate").state
    ) == pytest.approx(5.0)
    assert _sensor_state(hass, hub_id, "drive_fan_profile").state == STATE_UNAVAILABLE
    assert float(
        _sensor_state(hass, hub_id, "drive_storage_total").state
    ) == pytest.approx(24.0)

    # 3. Core failure marks ALL Drive sensors unavailable; recovery restores all.
    mock_drive_client.get_fan_control.side_effect = None
    mock_drive_client.get_storage.side_effect = UniFiConnectionError("Rebooting")
    async_fire_time_changed(hass, initial_time + 6 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    for key in _ENABLED_KEYS:
        assert _sensor_state(hass, hub_id, key).state == STATE_UNAVAILABLE

    mock_drive_client.get_storage.side_effect = None
    async_fire_time_changed(hass, initial_time + 8 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_state(hass, hub_id, "drive_fan_profile").state == "balanced"
    assert float(
        _sensor_state(hass, hub_id, "drive_network_rx_rate").state
    ) == pytest.approx(10.0)
    assert float(_sensor_state(hass, hub_id, "drive_storage_usage").state) == 25.0


@pytest.mark.parametrize(
    "speed_case",
    [
        ("10000", 10000.0),
        ("10 Gbps", 10000.0),
        ("2.5GbE", 2500.0),
        ("1000 Mbps", 1000.0),
        ("100Mb/s", 100.0),
        ("100 bps", None),
        ("invalid", None),
        (True, None),
    ],
)
async def test_drive_hub_nic_speed_formats_and_sparse_edge_cases(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
    speed_case: tuple[object, float | None],
) -> None:
    """NIC link speed parses string variants safely; sparse fields yield unknown."""
    raw_speed, expected_mbps = speed_case
    _setup_drive_only_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(),
        device_info=DriveDeviceInfo(
            nic_link_speed=raw_speed
            if isinstance(raw_speed, (int, float, str))
            and not isinstance(raw_speed, bool)
            else None,
            memory_usage=None,
            memory_total_bytes=0,
            memory_used_bytes=0,
        ),
        fan_control=DriveFanControl(active_profile="", available_profiles=[]),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier
    ent_reg = er.async_get(hass)
    for key in _DIAGNOSTIC_DISABLED_KEYS:
        ent_reg.async_update_entity(_sensor_eid(hass, hub_id, key), disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    # Verify empty pools yield 0 pool count and unknown storage capacities/usage.
    assert _sensor_state(hass, hub_id, "drive_pool_count").state == "0"
    assert _sensor_state(hass, hub_id, "drive_storage_usage").state == STATE_UNKNOWN
    assert _sensor_state(hass, hub_id, "drive_memory_usage").state == STATE_UNKNOWN
    assert _sensor_state(hass, hub_id, "drive_fan_profile").state == STATE_UNKNOWN

    nic_desc = next(d for d in DRIVE_HUB_SENSORS if d.key == "drive_nic_link_speed")
    coordinator.data = {
        "device_info": {"nic_link_speed": raw_speed},
        "storage": {"pools": [], "disks": []},
        "network_io": {},
        "fan_control": {},
        "network_io_available": False,
        "fan_control_available": False,
    }
    sensor_entity = UnifiDriveHubSensor(coordinator, nic_desc)
    assert sensor_entity.native_value == expected_mbps

    # Non-mapping / empty coordinator data returns None safely without raising.
    coordinator.data = {}
    for desc in DRIVE_HUB_SENSORS:
        ent = UnifiDriveHubSensor(coordinator, desc)
        assert ent.native_value is None
        assert ent.extra_state_attributes is None

    # Partial pool metrics, non-mapping pools, negative/NaN numbers, and
    # non-list fan profiles behave safely.
    coordinator.data = {
        "device_info": {
            "cpu_usage": -1.0,
            "cpu_temperature": float("nan"),
        },
        "storage": {
            "pools": [
                "bad-entry",
                {"total_bytes": 1000, "free_bytes": 250},
                {"used_bytes": 500, "free_bytes": 500},
            ],
            "disks": [],
        },
        "network_io": {},
        "fan_control": {"available_profiles": "balanced"},
        "network_io_available": False,
        "fan_control_available": True,
    }
    by_key = {
        desc.key: UnifiDriveHubSensor(coordinator, desc) for desc in DRIVE_HUB_SENSORS
    }
    assert by_key["drive_cpu_usage"].native_value is None
    assert by_key["drive_cpu_temperature"].native_value is None
    assert by_key["drive_storage_used"].native_value == 1250
    assert by_key["drive_storage_free"].native_value == 750
    assert by_key["drive_storage_total"].native_value == 2000
    assert by_key["drive_storage_usage"].native_value == pytest.approx(62.5)
    assert by_key["drive_fan_profile"].extra_state_attributes is None


async def test_drive_disks_at_risk_unknown_when_all_disks_lack_health(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Disks without status/smart_status render Disks at risk as unknown (#581)."""
    _setup_drive_only_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[DriveStoragePool(id="pool-1", status="fullyOperational")],
            disks=[
                DrivePhysicalDisk(type="HDD", temperature=44),
                DrivePhysicalDisk(type="HDD", temperature=45),
                DrivePhysicalDisk(type="HDD", temperature=45),
                DrivePhysicalDisk(type="HDD", temperature=45),
            ],
        ),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    hub_id = coordinator.hub_identifier

    risk = _sensor_state(hass, hub_id, "drive_disks_at_risk")
    assert risk.state == STATE_UNKNOWN
    assert risk.attributes["unknown_health_disks"] == 4

    ent_reg = er.async_get(hass)
    problem_eid = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_storage_problem"
    )
    assert problem_eid is not None
    problem = hass.states.get(problem_eid)
    assert problem is not None
    assert problem.state == "off"
    assert problem.attributes["unknown_health_disks"] == 4
    assert problem.attributes["disk_count"] == 4


def test_drive_hub_sensor_translations_and_icons_defined() -> None:
    """All Drive hub sensors define matching translations and MDI icons."""
    base_dir = (
        Path(__file__).resolve().parents[1] / "custom_components" / "unifi_insights"
    )
    strings = json.loads((base_dir / "strings.json").read_text(encoding="utf-8"))[
        "entity"
    ]["sensor"]
    en = json.loads(
        (base_dir / "translations" / "en.json").read_text(encoding="utf-8")
    )["entity"]["sensor"]
    icons = json.loads((base_dir / "icons.json").read_text(encoding="utf-8"))["entity"][
        "sensor"
    ]

    for desc in DRIVE_HUB_SENSORS:
        tkey = desc.translation_key
        assert tkey is not None
        assert tkey in strings, f"{tkey} missing from strings.json"
        assert tkey in en, f"{tkey} missing from translations/en.json"
        assert strings[tkey] == en[tkey]
        assert strings[tkey]["name"]
        assert tkey in icons, f"{tkey} missing from icons.json"
        assert icons[tkey]["default"].startswith("mdi:")
