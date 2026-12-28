# Copyright 2026 UniFi Insights contributors
"""Tests for config entry setup with overlapped initial refreshes (#642)."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from unifi_official_api import UniFiAuthenticationError, UniFiConnectionError
from unifi_official_api.drive import DriveStorageInfo, DriveSystemInfo
from unifi_official_api.innerspace import InnerSpaceProject, InnerSpaceProjectIdentity
from unifi_official_api.protect.models import NVR

from custom_components.unifi_insights import async_setup_entry
from custom_components.unifi_insights.const import CONF_ACCESS_TOKEN, CONF_CONSOLE_ID
from custom_components.unifi_insights.coordinators import (
    UnifiInsightsDriveCoordinator,
    UnifiInsightsInnerSpaceCoordinator,
    UnifiInsightsProtectCoordinator,
)
from custom_components.unifi_insights.coordinators.access import (
    UnifiInsightsAccessCoordinator,
)
from tests.fixtures.access import DEVICES, DOORS, NAMESPACE, _client
from tests.fixtures.coordinator_clients import _create_mock_model

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

pytestmark = pytest.mark.usefixtures(
    "enable_custom_integrations", "mock_local_auth", "mock_protect_client"
)

REQUIRED_SIBLINGS = {
    "protect": UnifiInsightsProtectCoordinator,
    "innerspace": UnifiInsightsInnerSpaceCoordinator,
    "drive": UnifiInsightsDriveCoordinator,
}


class Hold:
    """Hold a coordinator method or client call, then run it or raise."""

    def __init__(self, error: Exception | None = None) -> None:
        """Prepare the hold."""
        self.error = error
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = False

    def around(self, original: Callable[..., Any]) -> Callable[..., Any]:
        """Return ``original`` with the hold in front of it."""

        async def _held(*args: Any, **kwargs: Any) -> Any:
            self.started.set()
            await self.release.wait()
            if self.error is not None:
                raise self.error
            result = await original(*args, **kwargs)
            self.finished = True
            return result

        return _held


class Console:
    """A local console with every application, its reads held on demand."""

    def __init__(
        self, network: MagicMock, drive: MagicMock, entry: MockConfigEntry
    ) -> None:
        """Hold Config's first section and every required sibling's refresh."""
        self.entry = entry
        self.network = network
        self.drive = drive
        self.access = _client(doors=DOORS, devices=DEVICES)
        self.config = Hold()
        self.siblings = {name: Hold() for name in REQUIRED_SIBLINGS}
        self.forward = AsyncMock()
        self.access_coordinators: list[tuple[str | None, bool]] = []

    def add_entry(self, hass: HomeAssistant, *, console_id: str | None) -> None:
        """Add the entry with an Access token, with or without a namespace."""
        self.entry.add_to_hass(hass)
        data = {**self.entry.data, CONF_ACCESS_TOKEN: "test-access-token"}
        if console_id is not None:
            data[CONF_CONSOLE_ID] = console_id
        hass.config_entries.async_update_entry(self.entry, data=data)

    def release(self) -> None:
        """Let every held read continue."""
        for hold in (self.config, *self.siblings.values()):
            hold.release.set()

    async def reached(self, *events: asyncio.Event) -> None:
        """Wait for the events, then let everything run up to its hold."""
        async with asyncio.timeout(3):
            for event in events:
                await event.wait()
        for _ in range(50):
            await asyncio.sleep(0)

    @property
    def all_started(self) -> list[asyncio.Event]:
        """Return the start of Config and of every required sibling."""
        return [
            self.config.started,
            *(hold.started for hold in self.siblings.values()),
        ]

    def assert_clients_closed_once(self) -> None:
        """Check a failed setup released the clients it owns."""
        self.forward.assert_not_awaited()
        self.drive.close.assert_awaited_once()
        self.access.close.assert_awaited_once()


@pytest.fixture
def console(
    hass: HomeAssistant,
    mock_network_client: MagicMock,
    mock_drive_client: MagicMock,
    mock_innerspace_client: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> Generator[Console]:
    """Return a console whose reads and platform forwarding are controlled."""
    mock_drive_client.get_storage = AsyncMock(return_value=DriveStorageInfo())
    mock_innerspace_client.get_project.return_value = InnerSpaceProject(
        project=InnerSpaceProjectIdentity(id="project")
    )
    console = Console(mock_network_client, mock_drive_client, mock_config_entry)
    # The shared double's site does not survive the model conversion.
    mock_network_client.sites.get_all.return_value = [
        _create_mock_model({"id": "default", "name": "Default"})
    ]
    mock_network_client.devices.get_all.return_value = [
        _create_mock_model({"id": "device1", "name": "Switch", "model": "USW-24"})
    ]
    wifi = mock_network_client.wifi.get_all
    mock_network_client.wifi.get_all = AsyncMock(
        side_effect=console.config.around(wifi)
    )

    class _RecordedAccess(UnifiInsightsAccessCoordinator):
        """Record the namespace at creation and whether Config was still held."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            console.access_coordinators.append(
                (self.namespace, not console.config.release.is_set())
            )

    base = "custom_components.unifi_insights"
    with ExitStack() as patches:
        for name, owner in REQUIRED_SIBLINGS.items():
            patches.enter_context(
                patch.object(
                    owner,
                    "_async_update_data",
                    console.siblings[name].around(owner._async_update_data),
                )
            )
        patches.enter_context(
            patch(f"{base}.UniFiAccessClient", return_value=console.access)
        )
        patches.enter_context(
            patch(f"{base}.UnifiInsightsAccessCoordinator", _RecordedAccess)
        )
        patches.enter_context(
            patch.object(
                UnifiInsightsAccessCoordinator, "async_start_websocket", AsyncMock()
            )
        )
        patches.enter_context(
            patch.object(
                hass.config_entries, "async_forward_entry_setups", console.forward
            )
        )
        yield console


async def _finish(task: Awaitable[Any]) -> Any:
    """Return the setup result, or fail instead of hanging."""
    async with asyncio.timeout(5):
        return await task


async def test_setup_with_a_namespace_overlaps_access_fully(
    hass: HomeAssistant, console: Console
) -> None:
    """Every application, Access included, reads while Config is still busy."""
    console.add_entry(hass, console_id=NAMESPACE)

    task = asyncio.create_task(hass.config_entries.async_setup(console.entry.entry_id))
    await console.reached(*console.all_started)

    console.network.devices.get_all.assert_awaited()
    assert console.access_coordinators == [(NAMESPACE, True)]
    console.access.devices.get_all.assert_awaited()
    console.forward.assert_not_awaited()

    console.config.release.set()
    console.siblings["protect"].release.set()
    console.siblings["innerspace"].release.set()
    await console.reached()
    console.forward.assert_not_awaited()

    console.siblings["drive"].release.set()
    assert await _finish(task)
    assert console.entry.state is ConfigEntryState.LOADED
    console.forward.assert_awaited_once()
    data = console.entry.runtime_data
    assert data.access_client is console.access
    assert data.access_coordinator.last_update_success
    assert len(console.access_coordinators) == 1
    console.access.close.assert_not_awaited()


async def test_first_setup_creates_access_after_the_console_identity(
    hass: HomeAssistant, console: Console
) -> None:
    """Without a namespace only the Access probe overlaps the refreshes."""
    console.add_entry(hass, console_id=None)

    task = asyncio.create_task(hass.config_entries.async_setup(console.entry.entry_id))
    await console.reached(*console.all_started)
    console.access.doors.get_all.assert_awaited_once()
    console.access.devices.get_all.assert_not_awaited()

    console.release()
    assert await _finish(task)

    namespace = console.entry.data[CONF_CONSOLE_ID]
    assert namespace
    assert console.access_coordinators == [(namespace, False)]
    assert console.entry.runtime_data.access_coordinator.namespace == namespace
    assert console.entry.runtime_data.access_client is console.access
    console.access.close.assert_not_awaited()


async def test_rejected_access_probe_is_not_retried_after_the_identity(
    hass: HomeAssistant, console: Console
) -> None:
    """A probe that closed the client leaves nothing for the second phase."""
    console.add_entry(hass, console_id=None)
    console.access.doors.get_all.side_effect = UniFiAuthenticationError(
        "Rejected", status_code=401
    )
    console.release()

    assert await _finish(hass.config_entries.async_setup(console.entry.entry_id))

    assert console.access_coordinators == []
    assert console.entry.runtime_data.access_client is None
    console.access.close.assert_awaited_once()


@pytest.mark.parametrize("console_id", [NAMESPACE, None])
@pytest.mark.parametrize("failed", list(REQUIRED_SIBLINGS))
async def test_required_failure_closes_clients_without_platforms(
    hass: HomeAssistant, console: Console, failed: str, console_id: str | None
) -> None:
    """One failed application stops the rest and leaves no client open."""
    console.add_entry(hass, console_id=console_id)
    console.siblings[failed].error = UpdateFailed("application down")
    console.siblings[failed].release.set()
    console.config.release.set()

    assert not await _finish(hass.config_entries.async_setup(console.entry.entry_id))

    assert console.entry.state is ConfigEntryState.SETUP_RETRY
    assert not any(hold.finished for hold in console.siblings.values())
    console.assert_clients_closed_once()


async def test_config_failure_wins_and_closes_clients(
    hass: HomeAssistant, console: Console
) -> None:
    """Config's rejected key starts reauth although Protect failed before it."""
    console.add_entry(hass, console_id=NAMESPACE)
    rejected = Hold(UniFiAuthenticationError("revoked", status_code=401))
    console.network.firewall.list_rules = AsyncMock(
        side_effect=rejected.around(AsyncMock())
    )
    console.siblings["protect"].error = UpdateFailed("application down")
    console.siblings["protect"].release.set()

    task = asyncio.create_task(hass.config_entries.async_setup(console.entry.entry_id))
    await console.reached(rejected.started, *console.all_started)
    assert not task.done()

    # Config reports the rejected section once its other reads have ended.
    rejected.release.set()
    console.config.release.set()
    assert not await _finish(task)

    assert console.entry.state is ConfigEntryState.SETUP_ERROR
    assert any(console.entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    console.assert_clients_closed_once()


@pytest.mark.parametrize("console_id", [NAMESPACE, None])
async def test_cancelled_setup_closes_clients(
    hass: HomeAssistant, console: Console, console_id: str | None
) -> None:
    """Cancelling setup drains every refresh and closes the owned clients."""
    console.add_entry(hass, console_id=console_id)
    console.entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    # Nothing but the direct call below runs setup, so no Home Assistant code
    # can hide a client that setup itself left open.
    task = asyncio.create_task(async_setup_entry(hass, console.entry))
    await console.reached(*console.all_started)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _finish(task)

    assert not any(hold.finished for hold in console.siblings.values())
    console.assert_clients_closed_once()


async def test_failure_is_never_an_exception_group(
    hass: HomeAssistant, console: Console
) -> None:
    """Several failed applications still raise one ordinary setup error."""
    console.add_entry(hass, console_id=NAMESPACE)
    console.entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    for hold in console.siblings.values():
        hold.error = UniFiConnectionError("application down")
    console.release()

    with pytest.raises(ConfigEntryNotReady):
        await _finish(async_setup_entry(hass, console.entry))

    console.assert_clients_closed_once()


async def test_setup_reuses_probed_seeds_and_cached_nvr_host_id(
    hass: HomeAssistant,
    console: Console,
    mock_protect_client: MagicMock,
    mock_innerspace_client: MagicMock,
    mock_drive_client: MagicMock,
) -> None:
    """Probed Protect, InnerSpace, Drive, Access payloads and NVR ID are reused."""
    console.add_entry(hass, console_id=NAMESPACE)
    mock_protect_client.nvr.get = AsyncMock(
        return_value=NVR.model_validate({"id": "nvr-cached-1", "name": "UNVR"})
    )
    mock_drive_client.get_system_info = AsyncMock(
        return_value=DriveSystemInfo(name="unas")
    )
    console.release()

    assert await _finish(hass.config_entries.async_setup(console.entry.entry_id))

    mock_protect_client.cameras.get_all_result.assert_awaited_once()
    mock_protect_client.get_host_id.assert_not_awaited()
    mock_innerspace_client.get_project.assert_awaited_once()
    mock_drive_client.get_storage.assert_awaited_once()
    mock_drive_client.get_system_info.assert_awaited_once()
    console.access.doors.get_all.assert_awaited_once()
    assert await hass.config_entries.async_unload(console.entry.entry_id)
