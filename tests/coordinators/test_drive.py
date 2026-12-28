# Copyright 2026 UniFi Insights contributors
"""Tests for the standalone UniFi Drive coordinator."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, create_autospec

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_VERIFY_SSL
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api import (
    ApiKeyAuth,
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiError,
    UniFiRateLimitError,
    UniFiResponseError,
    UniFiTimeoutError,
)
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DriveFanControl,
    DriveNetworkIO,
    DrivePhysicalDisk,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
    UniFiDriveClient,
)

from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONNECTION_TYPE_LOCAL,
    DOMAIN,
    MAX_CONSECUTIVE_MISSING_POLLS,
    SCAN_INTERVAL_DRIVE,
)
from custom_components.unifi_insights.coordinators import (
    UnifiInsightsDriveCoordinator,
)
from custom_components.unifi_insights.coordinators.base import UNREACHABLE_UPDATE_ERROR
from custom_components.unifi_insights.data_transforms import drive_storage_counts
from tests.fixtures.http_fakes import FakeResponse, fake_session

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant


def _make_drive_client(
    *,
    storage: DriveStorageInfo | None = None,
    device_info: DriveDeviceInfo | None = None,
    system_info: DriveSystemInfo | None = None,
    network_io: DriveNetworkIO | None = None,
    fan_control: DriveFanControl | None = None,
) -> NonCallableMagicMock:
    """Create a single autospecced UniFiDriveClient returning real Pydantic models."""
    client = create_autospec(UniFiDriveClient, instance=True, spec_set=True)
    client.base_url = "https://192.168.1.50"
    client.get_storage = AsyncMock(
        return_value=storage
        or DriveStorageInfo(
            pools=[
                DriveStoragePool(
                    id="pool-1",
                    number=1,
                    name="Main Storage",
                    raid_level="raid5",
                    status="HEALTHY",
                    total_bytes=24_000_000_000_000,
                    used_bytes=8_000_000_000_000,
                    free_bytes=16_000_000_000_000,
                )
            ],
            disks=[
                DrivePhysicalDisk(
                    bay=1,
                    id="disk-1",
                    name="Drive 1",
                    model="WDC WD80EFZX",
                    status="ONLINE",
                    smart_status="PASSED",
                    temperature=34,
                )
            ],
        )
    )
    client.get_device_info = AsyncMock(
        return_value=device_info
        or DriveDeviceInfo(
            name="Studio UNAS Pro",
            model="UNAS Pro",
            firmware_version="4.1.11",
            drive_version="1.18.2",
            cpu_usage=18.5,
            cpu_temperature=47.2,
            memory_usage=42.1,
            uptime_seconds=864000,
        )
    )
    client.get_system_info = AsyncMock(
        return_value=system_info
        or DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:FF",
            name="Studio UNAS Pro",
            shortname="UNASPRO",
            deviceState="ONLINE",
        )
    )
    client.get_network_io = AsyncMock(
        return_value=network_io
        or DriveNetworkIO(rx_bytes_per_sec=1_250_000.0, tx_bytes_per_sec=625_000.0)
    )
    client.get_fan_control = AsyncMock(
        return_value=fan_control
        or DriveFanControl(
            active_profile="balanced",
            available_profiles=["quiet", "balanced", "cooling"],
        )
    )
    client.close = AsyncMock()
    return client


def _make_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi - Studio UNAS Pro",
        unique_id="aa:bb:cc:dd:ee:ff",
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_HOST: "https://192.168.1.50",
            CONF_API_KEY: "test_drive_key",
            CONF_VERIFY_SSL: False,
            CONF_CONSOLE_ID: "aa:bb:cc:dd:ee:ff",
        },
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    return entry


async def test_drive_coordinator_polls_core_endpoints(hass: HomeAssistant) -> None:
    """Drive coordinator polls storage & device-info every 30s and stores snapshot."""
    assert timedelta(seconds=30) == SCAN_INTERVAL_DRIVE
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)

    assert coordinator.update_interval == SCAN_INTERVAL_DRIVE
    await coordinator.async_config_entry_first_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.data["device_info"]["model"] == "UNAS Pro"
    assert coordinator.data["device_info"]["firmware_version"] == "4.1.11"
    assert len(coordinator.data["storage"]["pools"]) == 1
    assert coordinator.data["storage"]["pools"][0]["status"] == "HEALTHY"
    assert len(coordinator.data["storage"]["disks"]) == 1
    assert coordinator.data["system_info"]["normalized_mac"] == "aa:bb:cc:dd:ee:ff"
    assert coordinator.data["network_io"]["rx_bytes_per_sec"] == 1_250_000.0
    assert coordinator.data["network_io"]["tx_bytes_per_sec"] == 625_000.0
    assert coordinator.data["fan_control"]["active_profile"] == "balanced"
    assert coordinator.network_io_available is True
    assert coordinator.fan_control_available is True
    assert coordinator.data["last_update"] is not None
    client.get_storage.assert_awaited_once_with()
    client.get_device_info.assert_awaited_once_with()
    client.get_network_io.assert_awaited_once_with()
    client.get_fan_control.assert_awaited_once_with()


@pytest.mark.parametrize(
    "status_code",
    [401, 403],
    ids=["401", "403"],
)
async def test_drive_coordinator_auth_error_triggers_reauth(
    hass: HomeAssistant, status_code: int
) -> None:
    """401 and 403 JSON responses raise ConfigEntryAuthFailed."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )
    await coordinator.async_config_entry_first_refresh()

    client.get_storage = AsyncMock(
        side_effect=UniFiAuthenticationError("Rejected", status_code=status_code)
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize(
    "error",
    [
        UniFiConnectionError("Redirect 302"),
        UniFiConnectionError("HTML web UI response"),
        UniFiTimeoutError("Timed out"),
        UniFiRateLimitError("Rate limited", status_code=429),
        UniFiResponseError("Bad gateway", status_code=502),
    ],
    ids=["3xx-redirect", "html-response", "timeout", "rate-limit", "502"],
)
async def test_drive_coordinator_transient_failures_raise_update_failed(
    hass: HomeAssistant, error: Exception
) -> None:
    """Connection (incl. 3xx/HTML), timeout, 429, and 5xx raise UpdateFailed."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )
    await coordinator.async_config_entry_first_refresh()

    client.get_device_info = AsyncMock(side_effect=error)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize(
    ("error", "expect_unreachable"),
    [
        (UniFiConnectionError("Host unreachable"), True),
        (UniFiTimeoutError("Timed out"), True),
        (UniFiRateLimitError("Rate limited", status_code=429), False),
        (UniFiResponseError("Bad gateway", status_code=502), False),
    ],
    ids=["connection", "timeout", "rate-limit", "502"],
)
async def test_drive_coordinator_raises_unreachable_update_error(
    hass: HomeAssistant,
    error: Exception,
    *,
    expect_unreachable: bool,
) -> None:
    """Raise UNREACHABLE_UPDATE_ERROR on connection/timeout, UpdateFailed otherwise."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )
    await coordinator.async_config_entry_first_refresh()

    client.get_storage = AsyncMock(side_effect=error)
    expected_exc = UNREACHABLE_UPDATE_ERROR if expect_unreachable else UpdateFailed
    with pytest.raises(expected_exc) as exc_info:
        await coordinator._async_update_data()
    if not expect_unreachable and UNREACHABLE_UPDATE_ERROR is not UpdateFailed:
        assert not isinstance(exc_info.value, UNREACHABLE_UPDATE_ERROR)


@pytest.mark.parametrize(
    "error",
    [
        UniFiConnectionError("Endpoint unreachable"),
        UniFiResponseError("Not found", status_code=404),
        UniFiAuthenticationError("Forbidden for endpoint", status_code=403),
    ],
    ids=["connection-error", "404-unsupported", "403-forbidden"],
)
async def test_drive_coordinator_isolates_network_io_failures(
    hass: HomeAssistant, error: Exception
) -> None:
    """Failure in network-io marks only network_io unavailable and preserves core."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.network_io_available is True
    assert coordinator.fan_control_available is True

    client.get_network_io = AsyncMock(side_effect=error)
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.network_io_available is False
    assert coordinator.data["network_io"] == {}
    assert coordinator.fan_control_available is True
    assert coordinator.data["fan_control"]["active_profile"] == "balanced"
    assert coordinator.data["device_info"]["model"] == "UNAS Pro"
    assert len(coordinator.data["storage"]["pools"]) == 1

    # Recovery restores network_io availability.
    client.get_network_io = AsyncMock(
        return_value=DriveNetworkIO(rx_bytes_per_sec=0.0, tx_bytes_per_sec=100.0)
    )
    await coordinator.async_refresh()
    assert coordinator.network_io_available is True
    assert coordinator.data["network_io"]["rx_bytes_per_sec"] == 0.0


@pytest.mark.parametrize(
    "error",
    [
        UniFiTimeoutError("Timed out"),
        UniFiResponseError("Not found", status_code=404),
        UniFiAuthenticationError("Forbidden for endpoint", status_code=403),
    ],
    ids=["timeout", "404-unsupported", "403-forbidden"],
)
async def test_drive_coordinator_isolates_fan_control_failures(
    hass: HomeAssistant, error: Exception
) -> None:
    """Failure in fan-control marks only fan_control unavailable and preserves core."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    client.get_fan_control = AsyncMock(side_effect=error)
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.fan_control_available is False
    assert coordinator.data["fan_control"] == {}
    assert coordinator.network_io_available is True
    assert coordinator.data["network_io"]["rx_bytes_per_sec"] == 1_250_000.0
    assert coordinator.data["device_info"]["model"] == "UNAS Pro"

    # Recovery restores fan_control availability.
    client.get_fan_control = AsyncMock(
        return_value=DriveFanControl(active_profile="quiet")
    )
    await coordinator.async_refresh()
    assert coordinator.fan_control_available is True
    assert coordinator.data["fan_control"]["active_profile"] == "quiet"


async def test_drive_coordinator_edge_cases_cancellation_and_non_model(
    hass: HomeAssistant,
) -> None:
    """CancelledError propagates; unexpected non-model optional result marks False."""
    assert drive_storage_counts({"storage": None}) is None
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )

    client.get_network_io = AsyncMock(return_value=None)
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.network_io_available is False

    client.get_fan_control = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await coordinator._async_update_data()


async def test_drive_coordinator_optional_system_info_failure_and_hub_id_fallback(
    hass: HomeAssistant,
) -> None:
    """Optional get_system_info failure is ignored; hub_id falls back safely."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi Drive",
        unique_id="test_drive_key",
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_HOST: "https://192.168.1.50",
            CONF_API_KEY: "test_drive_key",
            CONF_VERIFY_SSL: False,
        },
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    client = _make_drive_client()
    client.get_system_info = AsyncMock(side_effect=UniFiError("system unavailable"))

    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.data["system_info"] == {}
    assert coordinator.hub_id == entry.entry_id
    assert coordinator.hub_identifier == f"drive_{entry.entry_id}"


async def test_drive_coordinator_logs_once_unavailable_and_once_recovered(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Log-when-unavailable emits INFO once per outage and once on recovery."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )
    await coordinator.async_config_entry_first_refresh()

    caplog.set_level(logging.INFO)
    caplog.clear()

    client.get_storage = AsyncMock(side_effect=UniFiConnectionError("Booting"))
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False

    unavail_logs = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO and "unavailable" in r.getMessage().lower()
    ]
    assert len(unavail_logs) == 1

    caplog.clear()
    client.get_storage = AsyncMock(return_value=DriveStorageInfo())
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True

    recovered_logs = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and (
            "back online" in r.getMessage().lower()
            or "recovered" in r.getMessage().lower()
        )
    ]
    assert len(recovered_logs) >= 1


async def test_drive_coordinator_skips_duplicate_info_log_on_ha_2026_12_unreachable(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On HA 2026.12+, Drive delegates unreachable INFO logs to HA."""

    class _FakeUpdateFailedUnreachable(UpdateFailed):
        """Simulated HA 2026.12+ UpdateFailedUnreachable."""

    monkeypatch.setattr(
        "custom_components.unifi_insights.coordinators.drive.UNREACHABLE_UPDATE_ERROR",
        _FakeUpdateFailedUnreachable,
    )

    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )
    await coordinator.async_config_entry_first_refresh()

    caplog.set_level(logging.INFO)
    caplog.clear()

    # Unreachable connection error: coordinator raises UpdateFailedUnreachable
    # without emitting its own duplicate "UniFi Drive is unavailable" INFO log.
    client.get_storage = AsyncMock(side_effect=UniFiConnectionError("Booting"))
    with pytest.raises(_FakeUpdateFailedUnreachable):
        await coordinator._async_update_data()
    drive_unavail_logs = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and "unifi drive is unavailable" in r.getMessage().lower()
    ]
    assert drive_unavail_logs == []

    # Recovery clears the latched flag cleanly.
    client.get_storage = AsyncMock(return_value=DriveStorageInfo())
    await coordinator._async_update_data()

    # Non-unreachable error (502 -> plain UpdateFailed): Drive still logs INFO once.
    caplog.clear()
    client.get_storage = AsyncMock(
        side_effect=UniFiResponseError("Bad gateway", status_code=502)
    )
    with pytest.raises(UpdateFailed) as exc_info:
        await coordinator._async_update_data()
    assert not isinstance(exc_info.value, _FakeUpdateFailedUnreachable)
    drive_unavail_logs = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and "unifi drive is unavailable" in r.getMessage().lower()
    ]
    assert len(drive_unavail_logs) == 1


async def test_drive_coordinator_html_redirect_through_real_client_does_not_reauth(
    hass: HomeAssistant,
) -> None:
    """Real UniFiDriveClient 3xx/HTML triggers UpdateFailed, never AuthFailed."""
    entry = _make_entry(hass)
    real_client = UniFiDriveClient(
        auth=ApiKeyAuth(api_key="test_drive_key"),
        base_url="https://192.168.1.50",
        session=fake_session(
            FakeResponse(
                200,
                "<!doctype html><html>Login</html>",
                headers={"Content-Type": "text/html"},
            ),
            FakeResponse(200, '{"model": "UNAS Pro"}'),
            FakeResponse(200, '{"deviceState": "ONLINE"}'),
            FakeResponse(200, '{"rxBytesPerSec": 0}'),
            FakeResponse(200, '{"activeProfile": "balanced"}'),
        ),
    )
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        real_client,
        initial_system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF"),
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_drive_coordinator_partial_storage_preserves_omitted_collections(
    hass: HomeAssistant,
) -> None:
    """Partial DriveStorageInfo preserves omitted collections; confirmed [] clears."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    assert len(coordinator.data["storage"]["pools"]) == 1
    assert len(coordinator.data["storage"]["disks"]) == 1

    # Partial reply with only disks (pools omitted in JSON / model_fields_set)
    client.get_storage = AsyncMock(
        return_value=DriveStorageInfo.model_validate(
            {
                "disks": [
                    {
                        "bay": 2,
                        "id": "disk-2",
                        "name": "Drive 2",
                        "status": "ONLINE",
                    }
                ]
            }
        )
    )
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-1"]
    assert [d["id"] for d in coordinator.data["storage"]["disks"]] == ["disk-2"]

    # Partial reply with only pools (disks omitted)
    client.get_storage = AsyncMock(
        return_value=DriveStorageInfo(
            pools=[DriveStoragePool(id="pool-2", name="Backup", status="HEALTHY")]
        )
    )
    await coordinator.async_refresh()

    assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-2"]
    assert [d["id"] for d in coordinator.data["storage"]["disks"]] == ["disk-2"]

    # Explicit empty lists clear existing collections only once confirmed by
    # consecutive replies; until then the previous inventory is kept.
    client.get_storage = AsyncMock(return_value=DriveStorageInfo(pools=[], disks=[]))
    for _ in range(MAX_CONSECUTIVE_MISSING_POLLS - 1):
        await coordinator.async_refresh()
        assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-2"]
        assert [d["id"] for d in coordinator.data["storage"]["disks"]] == ["disk-2"]
    await coordinator.async_refresh()

    assert coordinator.data["storage"]["pools"] == []
    assert coordinator.data["storage"]["disks"] == []


async def test_drive_coordinator_refreshes_system_info_and_caches_on_error(
    hass: HomeAssistant,
) -> None:
    """System info is refreshed on every poll and cached when optional read fails."""
    entry = _make_entry(hass)
    client = _make_drive_client(
        system_info=DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:FF",
            name="Studio UNAS Pro",
            deviceState="OFFLINE",
        )
    )
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:FF",
            name="Studio UNAS Pro",
            deviceState="OFFLINE",
        ),
    )
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.data["system_info"]["device_state"] == "OFFLINE"
    client.get_system_info.assert_not_awaited()

    # Subsequent poll reports ONLINE -> snapshot updates
    client.get_system_info = AsyncMock(
        return_value=DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:FF",
            name="Studio UNAS Pro",
            deviceState="ONLINE",
        )
    )
    await coordinator.async_refresh()
    assert coordinator.data["system_info"]["device_state"] == "ONLINE"
    client.get_system_info.assert_awaited_once_with()

    # Subsequent optional system info failure preserves last cached system_info
    client.get_system_info = AsyncMock(
        side_effect=UniFiConnectionError("Transient error")
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    assert coordinator.data["system_info"]["device_state"] == "ONLINE"


async def test_drive_coordinator_trusts_empty_inventory_with_nothing_saved(
    hass: HomeAssistant,
) -> None:
    """A new console with no pools yet is empty at once, with no confirmation wait."""
    entry = _make_entry(hass)
    client = _make_drive_client(storage=DriveStorageInfo(pools=[], disks=[]))
    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    client.get_storage = AsyncMock(
        return_value=DriveStorageInfo(
            pools=[DriveStoragePool(id="pool-1", name="Main", status="HEALTHY")],
            disks=[],
        )
    )
    await coordinator.async_refresh()

    assert coordinator.data["storage"]["disks"] == []
    assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-1"]


async def test_drive_repair_labels_without_host_keep_short_names(
    hass: HomeAssistant,
) -> None:
    """An entry without a host still raises Repairs; short names stay readable."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi - UNAS",
        unique_id="aa:bb:cc:dd:ee:ff",
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_API_KEY: "test_drive_key",
            CONF_VERIFY_SSL: False,
        },
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    client = _make_drive_client(
        storage=DriveStorageInfo(
            pools=[DriveStoragePool(id="pool-1", number=1, name="ab", status="FAILED")],
            disks=[DrivePhysicalDisk(bay=1, id="disk-1", status="ONLINE")],
        ),
        system_info=DriveSystemInfo(mac="AA:BB:CC:DD:EE:FF", name="ab"),
    )
    coordinator = UnifiInsightsDriveCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    issues = [
        issue
        for (domain, _), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN
    ]
    assert [i.translation_key for i in issues] == ["drive_pool_failed"]
    # "ab" matches the console name but is too short to count as sensitive.
    assert issues[0].translation_placeholders == {"pool": "ab"}


async def test_drive_coordinator_initial_seeds_consumed_once_and_refetched(
    hass: HomeAssistant,
) -> None:
    """Both storage and system_info seeds skip fetch on poll 1 and refetch on poll 2."""
    entry = _make_entry(hass)
    seeded_storage = DriveStorageInfo.model_validate(
        {
            "pools": [{"id": "pool-seed", "name": "Seeded Pool", "status": "HEALTHY"}],
            "disks": [],
        }
    )
    seeded_system_info = DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:FF",
        name="Seeded UNAS",
        deviceState="ONLINE",
    )
    client = _make_drive_client(
        storage=DriveStorageInfo(
            pools=[DriveStoragePool(id="pool-live", name="Live", status="HEALTHY")],
            disks=[],
        ),
        system_info=DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:FF",
            name="Live UNAS",
            deviceState="ONLINE",
        ),
    )
    coordinator = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_system_info=seeded_system_info,
        initial_storage=seeded_storage,
    )

    await coordinator.async_config_entry_first_refresh()
    assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-seed"]
    assert coordinator.data["system_info"]["name"] == "Seeded UNAS"
    client.get_storage.assert_not_awaited()
    client.get_system_info.assert_not_awaited()
    client.get_device_info.assert_awaited_once_with()
    client.get_network_io.assert_awaited_once_with()
    client.get_fan_control.assert_awaited_once_with()

    await coordinator.async_refresh()
    assert [p["id"] for p in coordinator.data["storage"]["pools"]] == ["pool-live"]
    assert coordinator.data["system_info"]["name"] == "Live UNAS"
    client.get_storage.assert_awaited_once_with()
    client.get_system_info.assert_awaited_once_with()
    assert client.get_device_info.await_count == 2
    assert client.get_network_io.await_count == 2
    assert client.get_fan_control.await_count == 2


async def test_drive_coordinator_seeded_storage_enforces_device_info_auth_and_type(
    hass: HomeAssistant,
) -> None:
    """Invalid initial_storage is ignored; auth failure on device_info still fails."""
    entry = _make_entry(hass)
    client = _make_drive_client()
    coordinator_bad = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client,
        initial_storage="not-a-model",  # type: ignore[arg-type]
    )
    await coordinator_bad.async_config_entry_first_refresh()
    client.get_storage.assert_awaited_once_with()

    client_auth = _make_drive_client()
    client_auth.get_device_info = AsyncMock(
        side_effect=UniFiAuthenticationError("Expired", status_code=401)
    )
    coordinator_seeded = UnifiInsightsDriveCoordinator(
        hass,
        entry,
        client_auth,
        initial_storage=DriveStorageInfo(pools=[], disks=[]),
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator_seeded._async_update_data()
    client_auth.get_storage.assert_not_awaited()
