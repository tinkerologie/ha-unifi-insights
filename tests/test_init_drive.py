# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive setup, 3rd-fallback identity, and unload lifecycle."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_VERIFY_SSL
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from unifi_official_api import (
    UniFiConnectionError,
    UniFiNotFoundError,
    UniFiTimeoutError,
)
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
)

from custom_components.unifi_insights import (
    DRIVE_REDISCOVERY_DELAYS,
    async_remove_config_entry_device,
)
from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONF_CONSOLE_NAME,
    CONNECTION_TYPE_LOCAL,
    DOMAIN,
)

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant

pytestmark = pytest.mark.usefixtures(
    "enable_custom_integrations",
    "mock_local_auth",
)


def _entry(hass: HomeAssistant, *, unique_id: str = "legacy_key") -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi Insights (Local)",
        unique_id=unique_id,
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_HOST: "https://192.168.1.50",
            CONF_API_KEY: "test_api_key",
            CONF_VERIFY_SSL: False,
        },
    )
    entry.add_to_hass(hass)
    return entry


def _seed_drive(mock_drive_client: NonCallableMagicMock) -> None:
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", status="HEALTHY")]
    )
    mock_drive_client.get_device_info.return_value = DriveDeviceInfo(
        name="Studio UNAS Pro",
        model="UNAS Pro",
        firmware_version="4.1.11",
    )
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="AA-BB-CC-DD-EE-77",
        name="Studio UNAS Pro",
        shortname="UNASPRO",
        deviceState="ONLINE",
    )


async def test_setup_and_unload_drive_only_unas_console(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Drive-only UNAS console loads cleanly, promotes 3rd-fallback MAC, and unloads."""
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    _seed_drive(mock_drive_client)
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.drive_client is mock_drive_client
    assert entry.runtime_data.drive_coordinator is not None
    assert entry.runtime_data.protect_coordinator is None
    assert entry.runtime_data.innerspace_coordinator is None
    assert entry.unique_id == "aa:bb:cc:dd:ee:77"
    assert entry.data[CONF_CONSOLE_ID] == "aa:bb:cc:dd:ee:77"
    assert entry.data[CONF_CONSOLE_NAME] == "Studio UNAS Pro"
    assert entry.title == "UniFi - Studio UNAS Pro"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    mock_drive_client.close.assert_awaited_once()


async def test_setup_multi_app_preserves_network_mac_over_drive_mac(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Network gateway MAC (1st) takes priority over Drive MAC (3rd fallback)."""
    mock_network_client.sites.get_all.return_value = [
        {"id": "default", "name": "Default", "desc": "Default"}
    ]
    mock_network_client.devices.get_all.return_value = [
        {
            "id": "gw1",
            "name": "UDM Pro",
            "model": "UDM Pro",
            "type": "udm",
            "mac": "11:22:33:44:55:66",
            "macAddress": "11:22:33:44:55:66",
            "state": "ONLINE",
            "is_gateway": True,
        }
    ]
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    _seed_drive(mock_drive_client)
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.drive_coordinator is not None
    assert entry.unique_id == "11:22:33:44:55:66"
    assert entry.data[CONF_CONSOLE_ID] == "11:22:33:44:55:66"

    # Live Drive hub device cannot be removed as a deleted site device.
    hub_id = entry.runtime_data.drive_coordinator.hub_identifier
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_identifier((DOMAIN, hub_id), entry.entry_id)
    assert device is not None
    assert await async_remove_config_entry_device(hass, entry, device) is False


async def test_setup_multi_app_preserves_protect_nvr_mac_over_drive_mac(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Protect NVR MAC (2nd) takes priority over Drive MAC (3rd fallback)."""
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.nvr.get.return_value = {
        "id": "nvr1",
        "name": "UNVR Pro",
        "type": "UNVR-Pro",
        "mac": "22:33:44:55:66:77",
    }
    _seed_drive(mock_drive_client)
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.drive_coordinator is not None
    assert entry.unique_id == "22:33:44:55:66:77"
    assert entry.data[CONF_CONSOLE_ID] == "22:33:44:55:66:77"


async def test_setup_entry_unused_drive_close_error_is_ignored(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Closing an unused Drive client handles errors gracefully during setup/unload."""
    mock_drive_client.close = AsyncMock(side_effect=RuntimeError("close failed"))
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.drive_client is None
    assert entry.runtime_data.drive_coordinator is None
    mock_drive_client.close.assert_awaited_once()


async def test_unload_entry_drive_close_error_is_ignored(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Unload tolerates a Drive client close() failure."""
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    _seed_drive(mock_drive_client)
    mock_drive_client.close = AsyncMock(side_effect=RuntimeError("close failed"))
    entry = _entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    mock_drive_client.close.assert_awaited_once()


async def test_setup_closes_drive_client_when_first_refresh_fails(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """If Drive first refresh fails after probe succeeded, the Drive client closes."""

    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    _seed_drive(mock_drive_client)
    mock_drive_client.get_device_info.side_effect = UniFiConnectionError("Booting")
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    mock_drive_client.close.assert_awaited_once()


async def test_setup_active_console_treats_drive_html_as_unsupported_without_warning(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Non-Drive UniFi OS consoles returning 200 HTML load cleanly without warnings."""
    mock_network_client.sites.get_all.return_value = [
        {"id": "default", "name": "Default", "desc": "Default"}
    ]
    mock_network_client.devices.get_all.return_value = [
        {
            "id": "gw1",
            "name": "UDM Pro",
            "model": "UDM Pro",
            "type": "udm",
            "mac": "11:22:33:44:55:66",
            "macAddress": "11:22:33:44:55:66",
            "state": "ONLINE",
            "is_gateway": True,
        }
    ]
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    mock_drive_client.get_storage.side_effect = UniFiConnectionError(
        "UniFi Drive proxy returned HTML response (status 200); "
        "console may be booting or updating"
    )
    entry = _entry(hass)

    with caplog.at_level(logging.WARNING, logger="custom_components.unifi_insights"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.drive_client is None
    assert entry.runtime_data.drive_coordinator is None
    assert not [
        record
        for record in caplog.records
        if record.name == "custom_components.unifi_insights"
        and record.levelno >= logging.WARNING
    ]


async def test_setup_drive_only_console_html_response_still_retries(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """When no other app is available, Drive HTML response triggers setup retry."""
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    mock_drive_client.get_storage.side_effect = UniFiConnectionError(
        "UniFi Drive proxy returned HTML response (status 200); "
        "console may be booting or updating"
    )
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.state is not ConfigEntryState.SETUP_ERROR


async def test_setup_active_console_drive_timeout_still_retries_partial(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Real transient Drive errors (e.g. timeout) still trigger partial retry."""
    mock_network_client.sites.get_all.return_value = [
        {"id": "default", "name": "Default", "desc": "Default"}
    ]
    mock_network_client.devices.get_all.return_value = [
        {
            "id": "gw1",
            "name": "UDM Pro",
            "model": "UDM Pro",
            "type": "udm",
            "mac": "11:22:33:44:55:66",
            "macAddress": "11:22:33:44:55:66",
            "state": "ONLINE",
            "is_gateway": True,
        }
    ]
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    mock_drive_client.get_storage.side_effect = UniFiTimeoutError(
        "Timed out reaching Drive"
    )
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


_DRIVE_HTML = (
    "UniFi Drive proxy returned HTML response (status 200); "
    "console may be booting or updating"
)


def _seed_network_console(mock_network_client: MagicMock) -> None:
    mock_network_client.sites.get_all.return_value = [
        {"id": "default", "name": "Default", "desc": "Default"}
    ]
    mock_network_client.devices.get_all.return_value = [
        {
            "id": "gw1",
            "name": "UDM Pro",
            "model": "UDM Pro",
            "type": "udm",
            "mac": "11:22:33:44:55:66",
            "macAddress": "11:22:33:44:55:66",
            "state": "ONLINE",
            "is_gateway": True,
        }
    ]


def _network_console_with_drive_html(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> MockConfigEntry:
    """Return an entry for a Network console whose Drive proxy serves the web UI."""
    _seed_network_console(mock_network_client)
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    mock_drive_client.get_storage.side_effect = UniFiConnectionError(_DRIVE_HTML)
    return _entry(hass)


async def test_drive_rediscovered_after_startup_is_added_without_reload(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Drive still starting at setup is picked up later without a manual reload."""
    entry = _network_console_with_drive_html(
        hass, mock_network_client, mock_protect_client, mock_drive_client
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.drive_coordinator is None

    # First re-check: Drive still answering with the web UI page.
    now = dt_util.utcnow()
    async_fire_time_changed(hass, now + DRIVE_REDISCOVERY_DELAYS[0])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.drive_coordinator is None

    # Drive finishes starting: the next re-check adds Drive in place, without
    # reloading the entry and interrupting the applications already working.
    runtime_data = entry.runtime_data
    _seed_drive(mock_drive_client)
    async_fire_time_changed(
        hass, now + DRIVE_REDISCOVERY_DELAYS[0] + DRIVE_REDISCOVERY_DELAYS[1]
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is runtime_data
    coordinator = entry.runtime_data.drive_coordinator
    assert coordinator is not None
    assert entry.runtime_data.drive_client is not None
    ent_reg = er.async_get(hass)
    hub_id = coordinator.hub_identifier
    assert ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_pool_pool-1_drive_pool_problem"
    )
    online = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{hub_id}_drive_online"
    )
    assert online is not None
    assert hass.states.get(online) is not None

    # Unloading shuts the added Drive coordinator and client down.
    mock_drive_client.close.reset_mock()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    mock_drive_client.close.assert_awaited()


async def test_drive_rediscovery_is_bounded_and_silent_without_drive(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """A console without Drive gets a few quiet re-checks, then none."""
    entry = _network_console_with_drive_html(
        hass, mock_network_client, mock_protect_client, mock_drive_client
    )
    with caplog.at_level(logging.DEBUG, logger="custom_components.unifi_insights"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        setup_calls = mock_drive_client.get_storage.await_count

        when = dt_util.utcnow()
        for delay in (*DRIVE_REDISCOVERY_DELAYS, *DRIVE_REDISCOVERY_DELAYS):
            when += delay
            async_fire_time_changed(hass, when)
            await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_drive_client.get_storage.await_count == setup_calls + len(
        DRIVE_REDISCOVERY_DELAYS
    )
    assert entry.runtime_data.drive_coordinator is None
    assert entry.state is ConfigEntryState.LOADED
    assert not [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.unifi_insights")
        and record.levelno >= logging.WARNING
    ]


async def test_drive_rediscovery_stops_when_entry_unloads(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Unloading the entry cancels any pending Drive re-check."""
    entry = _network_console_with_drive_html(
        hass, mock_network_client, mock_protect_client, mock_drive_client
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    calls = mock_drive_client.get_storage.await_count

    async_fire_time_changed(
        hass, dt_util.utcnow() + sum(DRIVE_REDISCOVERY_DELAYS, timedelta())
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_drive_client.get_storage.await_count == calls


async def test_drive_rediscovery_ignores_result_after_unload_mid_check(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """A re-check that finishes after unload neither reloads nor reschedules."""
    entry = _network_console_with_drive_html(
        hass, mock_network_client, mock_protect_client, mock_drive_client
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def unload_then_answer() -> DriveStorageInfo:
        assert await hass.config_entries.async_unload(entry.entry_id)
        return DriveStorageInfo(pools=[DriveStoragePool(id="pool-1")])

    mock_drive_client.get_storage.side_effect = unload_then_answer
    mock_drive_client.close.side_effect = UniFiConnectionError("socket gone")
    async_fire_time_changed(hass, dt_util.utcnow() + DRIVE_REDISCOVERY_DELAYS[0])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.NOT_LOADED
    calls = mock_drive_client.get_storage.await_count
    async_fire_time_changed(
        hass, dt_util.utcnow() + sum(DRIVE_REDISCOVERY_DELAYS, timedelta())
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_drive_client.get_storage.await_count == calls


async def test_drive_rediscovery_keeps_checking_when_drive_refresh_fails(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """A Drive that answers the probe but fails its first refresh is not added."""
    entry = _network_console_with_drive_html(
        hass, mock_network_client, mock_protect_client, mock_drive_client
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    _seed_drive(mock_drive_client)
    mock_drive_client.get_device_info.side_effect = UniFiConnectionError("boom")
    now = dt_util.utcnow() + DRIVE_REDISCOVERY_DELAYS[0]
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.drive_coordinator is None
    assert entry.runtime_data.drive_client is None

    mock_drive_client.get_device_info.side_effect = None
    async_fire_time_changed(hass, now + DRIVE_REDISCOVERY_DELAYS[1])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.drive_coordinator is not None
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_retry_closes_validated_drive_client(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Drive works but Protect is still starting: retry setup, close Drive."""
    _seed_drive(mock_drive_client)
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiTimeoutError(
        "starting"
    )
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    mock_drive_client.close.assert_awaited()


async def test_setup_failure_after_drive_coordinator_closes_drive_client(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """A failure while forwarding platforms still closes the Drive client."""
    _seed_drive(mock_drive_client)
    mock_network_client.sites.get_all.side_effect = UniFiNotFoundError(
        "No Network", status_code=404
    )
    mock_protect_client.cameras.get_all_result.side_effect = UniFiNotFoundError(
        "No Protect", status_code=404
    )
    entry = _entry(hass)

    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        side_effect=RuntimeError("platform setup failed"),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    mock_drive_client.close.assert_awaited()
