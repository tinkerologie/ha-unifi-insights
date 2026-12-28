# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive Repair issues and redacted diagnostics."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from homeassistant.components.diagnostics.const import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_VERIFY_SSL
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from unifi_official_api import UniFiConnectionError, UniFiNotFoundError
from unifi_official_api.drive import (
    DriveCacheSlot,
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
from custom_components.unifi_insights.diagnostics import (
    async_get_config_entry_diagnostics,
)

if TYPE_CHECKING:
    from unittest.mock import MagicMock, NonCallableMagicMock

    from homeassistant.core import HomeAssistant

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
    network_io: DriveNetworkIO | None = None,
    fan_control: DriveFanControl | None = None,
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
        ],
    )
    mock_drive_client.get_device_info.side_effect = None
    mock_drive_client.get_device_info.return_value = device_info or DriveDeviceInfo(
        name="Studio UNAS Pro",
        model="UNAS Pro",
        firmware_version="4.1.11",
        drive_version="1.18.2",
        cpu_usage=18.5,
        cpu_temperature=47.2,
        memory_usage=42.1,
        nic_link_speed=10000,
        uptime_seconds=864000,
    )
    mock_drive_client.get_system_info.side_effect = None
    mock_drive_client.get_system_info.return_value = system_info or DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:99",
        name="Studio UNAS Pro",
        shortname="UNASPRO",
        deviceState="ONLINE",
        cloudConnected=True,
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


def _drive_entry(
    hass: HomeAssistant,
    *,
    entry_id: str = "drive_entry_1",
    host: str = "https://192.168.1.50",
    console_id: str = "aa:bb:cc:dd:ee:99",
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        title="UniFi - Studio UNAS Pro",
        unique_id=console_id,
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_HOST: host,
            CONF_API_KEY: "super_secret_drive_api_key",
            CONF_VERIFY_SSL: False,
            CONF_CONSOLE_ID: console_id,
        },
    )
    entry.add_to_hass(hass)
    return entry


def _drive_issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    issue_reg = ir.async_get(hass)
    return [
        issue for (domain, _), issue in issue_reg.issues.items() if domain == DOMAIN
    ]


async def test_drive_repairs_lifecycle_disk_and_pool_faults(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Create, deduplicate, and auto-clear Repairs for Drive disk and pool faults."""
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
                    status="HEALTHY",
                ),
                DriveStoragePool(
                    id="pool-2",
                    number=2,
                    name="Archive Pool",
                    status="DEGRADED",
                ),
            ],
            disks=[
                DrivePhysicalDisk(
                    bay=1,
                    id="disk-1",
                    serial="SN-SAFE-111",
                    status="ONLINE",
                    smart_status="PASSED",
                ),
                DrivePhysicalDisk(
                    bay=2,
                    id="disk-2",
                    serial="SN-FAIL-222",
                    status="ONLINE",
                    smart_status="FAILED",
                ),
            ],
        ),
    )
    entry = _drive_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    issues = _drive_issues(hass)
    assert len(issues) == 2

    disk_issue = next(i for i in issues if i.translation_key == "drive_disk_failing")
    assert disk_issue.config_entry_id == entry.entry_id
    assert disk_issue.is_fixable is False
    assert disk_issue.is_persistent is False
    assert disk_issue.severity is ir.IssueSeverity.ERROR
    assert disk_issue.translation_placeholders == {"bay": "Bay 2"}

    pool_issue = next(i for i in issues if i.translation_key == "drive_pool_degraded")
    assert pool_issue.config_entry_id == entry.entry_id
    assert pool_issue.is_fixable is False
    assert pool_issue.is_persistent is False
    assert pool_issue.severity is ir.IssueSeverity.WARNING
    assert pool_issue.translation_placeholders == {"pool": "Archive Pool"}

    # Ensure no sensitive identifiers leak into any issue metadata.
    serialized_issues = json.dumps(
        [
            {
                "id": issue.issue_id,
                "key": issue.translation_key,
                "placeholders": issue.translation_placeholders,
            }
            for issue in issues
        ]
    )
    for sensitive in (
        "SN-FAIL-222",
        "SN-SAFE-111",
        "aa:bb:cc:dd:ee:99",
        "AA:BB:CC:DD:EE:99",
        "192.168.1.50",
        "super_secret_drive_api_key",
    ):
        assert sensitive not in serialized_issues

    # Repeated poll with same faults deduplicates (still 2 issues, same IDs).
    initial_time = dt_util.utcnow()
    async_fire_time_changed(hass, initial_time + 2 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert {(i.issue_id, i.severity) for i in _drive_issues(hass)} == {
        (disk_issue.issue_id, ir.IssueSeverity.ERROR),
        (pool_issue.issue_id, ir.IssueSeverity.WARNING),
    }

    # Pool transitions from DEGRADED -> FAILED: same issue_id updates to ERROR.
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[
            DriveStoragePool(
                id="pool-1", number=1, name="Main Storage", status="HEALTHY"
            ),
            DriveStoragePool(
                id="pool-2", number=2, name="Archive Pool", status="FAILED"
            ),
        ],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                serial="SN-SAFE-111",
                status="ONLINE",
                smart_status="PASSED",
            ),
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                serial="SN-FAIL-222",
                status="FAULT",
                smart_status="FAILED",
            ),
        ],
    )
    async_fire_time_changed(hass, initial_time + 4 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)

    issues_after_fail = _drive_issues(hass)
    assert len(issues_after_fail) == 2
    updated_pool_issue = next(
        i for i in issues_after_fail if i.issue_id == pool_issue.issue_id
    )
    assert updated_pool_issue.translation_key == "drive_pool_failed"
    assert updated_pool_issue.severity is ir.IssueSeverity.ERROR

    # Transient core outage preserves active Repair issues instead of clearing them.
    mock_drive_client.get_storage.side_effect = UniFiConnectionError("Timeout")
    async_fire_time_changed(hass, initial_time + 6 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_drive_issues(hass)) == 2

    # Disk recovers and pool is removed -> both Repair issues auto-deleted.
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[
            DriveStoragePool(
                id="pool-1", number=1, name="Main Storage", status="HEALTHY"
            ),
        ],
        disks=[
            DrivePhysicalDisk(
                bay=1,
                id="disk-1",
                serial="SN-SAFE-111",
                status="ONLINE",
                smart_status="PASSED",
            ),
            DrivePhysicalDisk(
                bay=2,
                id="disk-2",
                serial="SN-NEW-222",
                status="ONLINE",
                smart_status="PASSED",
            ),
        ],
    )
    async_fire_time_changed(hass, initial_time + 8 * SCAN_INTERVAL_DRIVE)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _drive_issues(hass) == []


async def test_drive_repairs_unload_multi_entry_and_safe_label_fallbacks(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Repairs scrub unsafe labels, isolate per entry, and delete on unload."""
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[
                # Unsafe hostname pool name falls back to Storage Pool 3
                DriveStoragePool(
                    id="192.168.1.50",
                    number=3,
                    name="unas.home.arpa",
                    status="DEGRADED",
                ),
                # Unsafe IP/newline pool name without number falls back safely
                DriveStoragePool(
                    id="pool-ip",
                    name="192.168.1.50\nraw",
                    status="FAILED",
                ),
                # Pool name matching disk serial falls back safely
                DriveStoragePool(
                    id="pool-sn",
                    number=4,
                    name="SN-SECRET-999",
                    status="DEGRADED",
                ),
            ],
            disks=[
                # Safe string bay "slot-b" and "bay 3" and digit "4"
                DrivePhysicalDisk(
                    bay="slot-b",
                    id="AA:BB:CC:DD:EE:99",
                    serial="SN-SECRET-999",
                    status="FAULT",
                ),
                DrivePhysicalDisk(
                    bay="Bay 3",
                    id="disk-3",
                    status="ONLINE",
                    smart_status="CRITICAL",
                ),
                DrivePhysicalDisk(
                    bay="4",
                    id="disk-4",
                    status="FAILED",
                ),
                # Unsafe bay string (IP / MAC / hostname / too long / control chars)
                DrivePhysicalDisk(
                    bay="192.168.1.50",
                    id="disk-5",
                    status="ERROR",
                ),
                # Unidentifiable failing disk with no bay or id -> Disk 5 fallback
                DrivePhysicalDisk(
                    status="FAILING",
                ),
            ],
        ),
    )
    entry_a = _drive_entry(
        hass,
        entry_id="drive_entry_a",
        host="https://unas-a.local:443",
        console_id="aa:bb:cc:dd:ee:99",
    )
    assert await hass.config_entries.async_setup(entry_a.entry_id)
    await hass.async_block_till_done()

    issues = _drive_issues(hass)
    assert len(issues) == 8

    pool_placeholders: list[str] = []
    for issue in issues:
        if issue.translation_key in ("drive_pool_degraded", "drive_pool_failed"):
            assert issue.translation_placeholders is not None
            pool_placeholders.append(issue.translation_placeholders["pool"])
    pool_placeholders.sort()
    assert pool_placeholders == [
        "Storage Pool 2",
        "Storage Pool 3",
        "Storage Pool 4",
    ]

    bay_placeholders: list[str] = []
    for issue in issues:
        if issue.translation_key == "drive_disk_failing":
            assert issue.translation_placeholders is not None
            bay_placeholders.append(issue.translation_placeholders["bay"])
    bay_placeholders.sort()
    assert bay_placeholders == [
        "Bay 3",
        "Bay 4",
        "Bay slot-b",
        "Disk 4",
        "Disk 5",
    ]

    # Ensure sensitive values never appear in issue IDs or placeholders.
    serialized = json.dumps(
        [{"id": i.issue_id, "placeholders": i.translation_placeholders} for i in issues]
    )
    for forbidden in (
        "unas.home.arpa",
        "unas-a.local",
        "192.168.1.50",
        "SN-SECRET-999",
        "AA:BB:CC:DD:EE:99",
        "aa:bb:cc:dd:ee:99",
    ):
        assert forbidden not in serialized

    # Second entry with same disk/pool IDs creates distinct issues; unloading entry_a
    # removes only entry_a's issues while entry_b keeps its own.
    entry_b = _drive_entry(
        hass,
        entry_id="drive_entry_b",
        host="https://192.168.1.51",
        console_id="11:22:33:44:55:99",
    )
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="11:22:33:44:55:99",
        name="Backup UNAS",
        shortname="UNASBAK",
        deviceState="ONLINE",
    )
    assert await hass.config_entries.async_setup(entry_b.entry_id)
    await hass.async_block_till_done()
    assert len(_drive_issues(hass)) == 16

    assert await hass.config_entries.async_unload(entry_a.entry_id)
    await hass.async_block_till_done()
    remaining = _drive_issues(hass)
    assert len(remaining) == 8
    assert all(i.issue_id.startswith("drive_drive_entry_b_") for i in remaining)

    assert await hass.config_entries.async_unload(entry_b.entry_id)
    await hass.async_block_till_done()
    assert _drive_issues(hass) == []


async def test_drive_diagnostics_redaction_and_absent_when_unconfigured(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Diagnostics exports redacted drive summary only when Drive is active."""
    # 1. Non-Drive entry omits "drive" section and reports drive_client_connected=False.
    mock_network_client.sites.get_all.return_value = [
        {"id": "default", "name": "Default", "desc": "Default"}
    ]
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    non_drive_entry = _drive_entry(
        hass,
        entry_id="non_drive_entry",
        console_id="11:22:33:44:55:66",
    )
    assert await hass.config_entries.async_setup(non_drive_entry.entry_id)
    await hass.async_block_till_done()

    non_drive_diag = await async_get_config_entry_diagnostics(hass, non_drive_entry)
    assert "drive" not in non_drive_diag
    assert non_drive_diag["connection"]["drive_client_connected"] is False

    # 2. Drive entry builds real Pydantic models with extra sensitive fields and
    # verifies three-layer redaction strips serials, MACs, IPs, hostnames, secrets.
    pool = DriveStoragePool.model_validate(
        {
            "id": "pool-sensitive-uuid",
            "number": 1,
            "name": "nas.private.internal",
            "raidLevel": "raid5",
            "type": "storage",
            "status": "DEGRADED",
            "totalBytes": 24_000_000_000_000,
            "usedBytes": 8_000_000_000_000,
            "freeBytes": 16_000_000_000_000,
            "ipAddress": "10.99.0.15",
            "extraSecret": "leaked-pool-secret",
        }
    )
    disk = DrivePhysicalDisk.model_validate(
        {
            "bay": 1,
            "id": "disk-uuid-987",
            "name": "host.secret.lan",
            "model": "WDC WD80EFZX",
            "serial": "WD-SERIAL-SECRET-1234",
            "firmwareVersion": "83.00A83",
            "type": "HDD",
            "status": "ONLINE",
            "capacityBytes": 8_000_000_000_000,
            "temperature": 36,
            "powerOnHours": 1000,
            "smartStatus": "WARNING",
            "wearLevel": 4,
            "badSectors": 2,
            "smart": {
                "serialNumber": "SMART-NESTED-SERIAL",
                "wwn": "50014ee265432100",
                "rawBlob": "sensitive-smart-dump",
            },
            "macAddress": "DE:AD:BE:EF:00:01",
            "hostname": "disk-host.local",
        }
    )
    cache_slot = DriveCacheSlot.model_validate(
        {
            "slot": 1,
            "id": "cache-uuid-1",
            "model": "Samsung 990 PRO",
            "status": "HEALTHY",
            "capacityBytes": 1_000_000_000_000,
            "temperature": 42,
            "wearLevel": 1,
            "type": "NVMe",
            "serial": "CACHE-SERIAL-999",
        }
    )
    device_info = DriveDeviceInfo.model_validate(
        {
            "name": "unas-hostname.internal",
            "model": "UNAS Pro",
            "firmwareVersion": "4.1.11",
            "driveVersion": "1.18.2",
            "cpuUsage": 19.5,
            "cpuTemperature": 46.0,
            "memoryUsage": 41.2,
            "memoryTotalBytes": 8_589_934_592,
            "memoryUsedBytes": 3_539_000_000,
            "nicLinkSpeed": 10000,
            "uptimeSeconds": 123456,
            "ip": "10.99.0.10",
            "hostname": "unas-hostname.internal",
            "serialNumber": "UNAS-BOX-SERIAL-001",
            "mac": "DE:AD:BE:EF:00:02",
        }
    )
    system_info = DriveSystemInfo.model_validate(
        {
            "mac": "AA-BB-CC-DD-EE-99",
            "name": "Studio UNAS Pro",
            "shortname": "UNAS-SECRET-SHORT",
            "hostname": "system-hostname.internal",
            "deviceState": "ONLINE",
            "cloudConnected": True,
        }
    )
    _setup_drive_mocks(
        mock_network_client,
        mock_protect_client,
        mock_drive_client,
        storage=DriveStorageInfo(
            pools=[pool],
            disks=[disk],
            cache_slots=[cache_slot],
        ),
        device_info=device_info,
        system_info=system_info,
    )
    drive_entry = _drive_entry(
        hass,
        entry_id="drive_diag_entry",
        host="https://10.99.0.10",
        console_id="aa:bb:cc:dd:ee:99",
    )
    assert await hass.config_entries.async_setup(drive_entry.entry_id)
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, drive_entry)
    assert diag["connection"]["drive_client_connected"] is True
    assert "drive" in diag
    drive_diag = diag["drive"]

    assert drive_diag["last_update_success"] is True
    assert drive_diag["network_io_available"] is True
    assert drive_diag["fan_control_available"] is True
    assert drive_diag["device_info"]["model"] == "UNAS Pro"
    assert drive_diag["device_info"]["firmware_version"] == "4.1.11"
    assert drive_diag["device_info"]["drive_version"] == "1.18.2"
    assert drive_diag["device_info"]["cpu_usage"] == 19.5

    # Pool retains safe capacity & status, redacts id
    pool_diag = drive_diag["storage"]["pools"][0]
    assert pool_diag["id"] == REDACTED
    assert pool_diag["status"] == "DEGRADED"
    assert pool_diag["raid_level"] == "raid5"
    assert pool_diag["total_bytes"] == 24_000_000_000_000
    assert pool_diag["used_bytes"] == 8_000_000_000_000
    assert pool_diag["free_bytes"] == 16_000_000_000_000

    # Disk retains safe SMART summary & capacity, redacts serial & id
    disk_diag = drive_diag["storage"]["disks"][0]
    assert disk_diag["id"] == REDACTED
    assert disk_diag["serial"] == REDACTED
    assert disk_diag["bay"] == 1
    assert disk_diag["smart_status"] == "WARNING"
    assert disk_diag["temperature"] == 36
    assert disk_diag["power_on_hours"] == 1000
    assert disk_diag["wear_level"] == 4
    assert disk_diag["bad_sectors"] == 2
    assert disk_diag["capacity_bytes"] == 8_000_000_000_000

    # Cache slot retains safe fields, redacts id
    slot_diag = drive_diag["storage"]["cache_slots"][0]
    assert slot_diag["id"] == REDACTED
    assert slot_diag["status"] == "HEALTHY"
    assert slot_diag["capacity_bytes"] == 1_000_000_000_000

    # MACs are anonymized consistently with **REDACTED-MAC-N**
    assert drive_diag["system_info"]["mac"].startswith("**REDACTED-MAC-")
    assert (
        drive_diag["system_info"]["normalized_mac"] == drive_diag["system_info"]["mac"]
    )
    assert drive_diag["system_info"]["device_state"] == "ONLINE"
    assert drive_diag["network_io"]["rx_bytes_per_sec"] == 1_250_000.0
    assert drive_diag["fan_control"]["active_profile"] == "balanced"

    # Nothing sensitive leaks anywhere in the serialized diagnostics report,
    # and the drive section itself strips console/pool/disk names & hostnames too.
    drive_text = json.dumps(drive_diag, default=str)
    assert "Studio UNAS Pro" not in drive_text
    text = json.dumps(diag, default=str)
    for sensitive in (
        "super_secret_drive_api_key",
        "10.99.0.10",
        "10.99.0.15",
        "unas-hostname.internal",
        "system-hostname.internal",
        "UNAS-SECRET-SHORT",
        "nas.private.internal",
        "host.secret.lan",
        "disk-host.local",
        "WD-SERIAL-SECRET-1234",
        "SMART-NESTED-SERIAL",
        "50014ee265432100",
        "sensitive-smart-dump",
        "CACHE-SERIAL-999",
        "UNAS-BOX-SERIAL-001",
        "leaked-pool-secret",
        "pool-sensitive-uuid",
        "disk-uuid-987",
        "cache-uuid-1",
        "AA-BB-CC-DD-EE-99",
        "aa:bb:cc:dd:ee:99",
        "DE:AD:BE:EF:00:01",
        "DE:AD:BE:EF:00:02",
    ):
        assert sensitive not in text


async def test_drive_repairs_and_diagnostics_defensive_edge_cases(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Repair label sanitization and diagnostics tolerate sparse/non-mapping data."""
    _setup_drive_mocks(mock_network_client, mock_protect_client, mock_drive_client)
    entry = _drive_entry(hass, entry_id="drive_edge_entry", host="invalid-host")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None

    # Exercise repair label edge cases: empty, too long, control char, URL, IPv6,
    # non-list / non-mapping items.
    coordinator._sync_repair_issues(
        {
            "disks": [
                "not-a-dict",
                {"bay": "", "status": "FAILED"},
                {"bay": "x" * 60, "status": "FAILED"},
                {"bay": "bay\t1", "status": "FAILED"},
                {"bay": "https://unas.local", "status": "FAILED"},
                {"bay": "fe80::1", "status": "FAILED"},
            ],
            "pools": [
                "not-a-dict",
                {"name": "pool/slash", "status": "DEGRADED"},
            ],
        },
        {},
    )
    issues = _drive_issues(hass)
    assert len(issues) == 6
    coordinator._sync_repair_issues({"disks": "bad", "pools": "bad"}, {})
    assert _drive_issues(hass) == []

    # Exercise diagnostics when Drive snapshot has unexpected shapes.
    coordinator.data = {
        "system_info": None,
        "device_info": None,
        "storage": {
            "pools": ["bad", {"id": "p1", "status": "HEALTHY"}],
            "disks": ["bad", {"id": "d1", "bay": 1}],
            "cache_slots": ["bad", {"id": "c1", "slot": 1}],
        },
        "network_io": None,
        "fan_control": {"available_profiles": ["quiet", 123]},
        "network_io_available": False,
        "fan_control_available": True,
        "last_update": None,
    }
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["drive"]["fan_control"]["available_profiles"] == ["quiet"]
    assert len(diag["drive"]["storage"]["pools"]) == 1
    assert len(diag["drive"]["storage"]["disks"]) == 1
    assert len(diag["drive"]["storage"]["cache_slots"]) == 1

    coordinator.data = None  # type: ignore[assignment]
    diag_empty = await async_get_config_entry_diagnostics(hass, entry)
    assert diag_empty["drive"]["storage"] == {
        "pools": [],
        "disks": [],
        "cache_slots": [],
    }
