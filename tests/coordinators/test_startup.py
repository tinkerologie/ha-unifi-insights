# Copyright 2026 UniFi Insights contributors
"""Tests for the overlapped initial refreshes of one config entry (#642)."""

from __future__ import annotations

import asyncio
import gc
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from unifi_official_api import UniFiAuthenticationError, UniFiConnectionError

from custom_components.unifi_insights.coordinators.config import (
    UnifiInsightsConfigCoordinator,
)
from custom_components.unifi_insights.coordinators.device import (
    UnifiInsightsDeviceCoordinator,
)
from custom_components.unifi_insights.coordinators.startup import (
    AccessStartup,
    async_refresh_initial_data,
)
from tests.fixtures.coordinator_clients import (
    _create_mock_model,
    _create_mock_network_client,
)
from tests.fixtures.library_responses import SAMPLE_UDM_PRO_OVERVIEW

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

SITE = "site-uuid"
GATEWAY_ID = SAMPLE_UDM_PRO_OVERVIEW["id"]


class Gate:
    """Stand in for one read: say when it starts and hold it until released."""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        """Prepare a held read that then returns ``result`` or raises ``error``."""
        self.result = result
        self.error = error
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def read(self, *_args: Any, **_kwargs: Any) -> Any:
        """Run the held read."""
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        return self.result


class Startup:
    """Real Config and Device coordinators with two controllable siblings."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        """Build one site with one gateway behind a mocked Network client."""
        client = _create_mock_network_client()
        client.sites.get_all.return_value = [
            _create_mock_model(
                {"id": SITE, "name": "Main", "internalReference": "default"}
            )
        ]
        client.devices.get_all.return_value = [
            _create_mock_model(dict(SAMPLE_UDM_PRO_OVERVIEW))
        ]
        self.client = client
        self.config = UnifiInsightsConfigCoordinator(hass, client, None, entry)
        self.device = UnifiInsightsDeviceCoordinator(
            hass, client, None, entry, self.config
        )
        self.siblings: list[DataUpdateCoordinator[Any]] = []
        self.gates: list[Gate] = []
        for name in ("first sibling", "second sibling"):
            gate = Gate(result={})
            self.gates.append(gate)
            self.siblings.append(
                DataUpdateCoordinator(
                    hass,
                    logging.getLogger(__name__),
                    config_entry=entry,
                    name=name,
                    update_method=gate.read,
                )
            )
        self.access = AccessStartup()
        self.access_gate = Gate()
        self.empty_data = self.device.data
        self.remove_device = MagicMock()
        self.device._remove_stale_device = self.remove_device  # type: ignore[method-assign]

    def start(self) -> asyncio.Task[None]:
        """Run the startup owner as config entry setup does."""
        return asyncio.create_task(
            async_refresh_initial_data(
                self.config,
                self.device,
                self.siblings,
                access=self.access,
                prepare_access=self.access_gate.read,
            )
        )

    def release_siblings(self) -> None:
        """Let everything except the Network reads finish."""
        for gate in (*self.gates, self.access_gate):
            gate.release.set()

    @property
    def all(self) -> list[DataUpdateCoordinator[Any]]:
        """Return every coordinator the owner refreshes."""
        return [self.config, self.device, *self.siblings]

    def assert_device_published_nothing(self) -> None:
        """Check no part of a held Device refresh became visible."""
        assert self.device.data is self.empty_data
        assert self.device.data["last_update"] is None
        assert not self.device._inventory_state.sources
        assert not self.device._gateway_wan_poller.is_running
        self.remove_device.assert_not_called()

    def assert_stopped(self) -> None:
        """Check nothing the failed startup created can still run."""
        self.assert_device_published_nothing()
        assert all(coordinator._shutdown_requested for coordinator in self.all)
        assert self.device._startup_overlap is None
        assert self.device._startup_view is None


@pytest.fixture
async def startup(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> AsyncGenerator[Startup]:
    """
    Return coordinators ready for their overlapped first refresh.

    Afterwards, fail if a task or future was dropped with an error nobody read.
    """
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    startup = Startup(hass, mock_config_entry)

    yield startup

    for coordinator in startup.all:
        await coordinator.async_shutdown()
    await hass.async_block_till_done(wait_background_tasks=True)
    gc.collect()
    loop.set_exception_handler(previous_handler)
    assert unhandled == []


async def _reached(*events: asyncio.Event) -> None:
    """Wait for every event, or fail instead of hanging."""
    async with asyncio.timeout(3):
        for event in events:
            await event.wait()


async def _settle() -> None:
    """Let every task run until it waits for a gate."""
    for _ in range(50):
        await asyncio.sleep(0)


async def _finish(task: asyncio.Task[None]) -> None:
    """Await the owner, or fail instead of hanging."""
    async with asyncio.timeout(3):
        await task


async def test_everything_overlaps_the_config_refresh(startup: Startup) -> None:
    """Siblings start with Config, and Device as soon as Config knows its sites."""
    names = Gate(result=[{"name": "default", "desc": "Main"}])
    section, devices = Gate(result=[]), Gate(result=[])
    startup.client.sites.get_legacy_all.side_effect = names.read
    startup.client.wifi.get_all.side_effect = section.read
    startup.client.devices.get_all.side_effect = devices.read

    task = startup.start()
    await _reached(
        names.started,
        startup.access_gate.started,
        *(gate.started for gate in startup.gates),
    )
    await _settle()
    assert not devices.started.is_set()

    names.release.set()
    await _reached(devices.started, section.started)
    assert startup.config.data["sites"] == {}

    section.release.set()
    devices.release.set()
    startup.release_siblings()
    await _finish(task)
    assert all(coordinator.last_update_success for coordinator in startup.all)


async def test_device_holds_its_snapshot_until_config_succeeds(
    startup: Startup,
) -> None:
    """A finished Device fetch stays private until Config has succeeded."""
    section = Gate(result=[])
    startup.client.wifi.get_all.side_effect = section.read
    startup.release_siblings()

    task = startup.start()
    await _reached(section.started)
    await _settle()
    startup.client.devices.get_statistics.assert_awaited()
    startup.assert_device_published_nothing()
    assert not task.done()

    section.release.set()
    await _finish(task)
    assert GATEWAY_ID in startup.device.data["devices"][SITE]
    assert startup.device._inventory_state.sources
    # The view gave the gateway its classic site name, so the timer has a target.
    poller = startup.device._gateway_wan_poller
    assert poller.is_running
    assert [target.legacy_site_name for target in poller._targets] == ["default"]
    assert startup.device._startup_view is None


async def test_device_uses_the_mapped_site_name_without_a_verified_one(
    startup: Startup,
) -> None:
    """The view follows the same site-name order as the config coordinator."""
    startup.client.sites.get_all.return_value = [
        _create_mock_model({"id": SITE, "name": "Main"})
    ]
    startup.client.sites.get_legacy_all.return_value = [
        {"name": "classic", "desc": "Main"}
    ]
    startup.release_siblings()

    await _finish(startup.start())

    targets = startup.device._gateway_wan_poller._targets
    assert [target.legacy_site_name for target in targets] == ["classic"]
    assert startup.config.resolve_legacy_site_name(SITE, verified_only=False) == (
        "classic"
    )


async def test_gateway_without_any_site_name_is_not_fast_polled(
    startup: Startup,
) -> None:
    """The view never guesses a classic site name."""
    startup.client.sites.get_all.return_value = [
        _create_mock_model({"id": SITE, "name": "Main"})
    ]
    startup.client.sites.get_legacy_all.return_value = []
    startup.release_siblings()

    await _finish(startup.start())

    assert GATEWAY_ID in startup.device.data["devices"][SITE]
    assert not startup.device._gateway_wan_poller.is_running


async def test_device_holds_an_empty_console_too(startup: Startup) -> None:
    """Without sites, Device still publishes only after Config has succeeded."""
    startup.client.sites.get_all.return_value = []
    startup.release_siblings()
    committed: list[bool] = []

    async def _config_refresh() -> None:
        await type(startup.config).async_config_entry_first_refresh(startup.config)
        await _settle()
        startup.assert_device_published_nothing()
        committed.append(True)

    startup.config.async_config_entry_first_refresh = _config_refresh  # type: ignore[method-assign]
    await _finish(startup.start())

    assert committed == [True]
    assert startup.device.data["last_update"] is not None
    assert startup.device.data["devices"] == {}
    startup.client.devices.get_all.assert_not_awaited()


async def test_config_without_a_view_falls_back_to_its_published_sites(
    startup: Startup,
) -> None:
    """A Config refresh that offered no view must not leave Device waiting."""

    async def _config_refresh() -> None:
        startup.config.data = {
            **startup.config.data,
            "sites": {SITE: {"id": SITE, "name": "Main"}},
        }

    startup.config.async_config_entry_first_refresh = _config_refresh  # type: ignore[method-assign]
    startup.release_siblings()

    await _finish(startup.start())

    assert GATEWAY_ID in startup.device.data["devices"][SITE]


async def test_config_failure_before_the_view_wins(startup: Startup) -> None:
    """Config failing early stops everything, even after a sibling's own error."""
    sites = Gate(error=UniFiConnectionError("sites down"))
    startup.client.sites.get_all.side_effect = sites.read
    startup.gates[0].error = ConfigEntryAuthFailed("sibling rejected")
    startup.gates[0].release.set()

    task = startup.start()
    await _reached(sites.started, startup.gates[1].started, startup.access_gate.started)
    await _settle()
    assert not task.done(), "a sibling failure must wait for Config's outcome"

    sites.release.set()
    with pytest.raises(ConfigEntryNotReady) as raised:
        await _finish(task)

    assert "sites down" in str(raised.value.__cause__)
    assert startup.gates[1].cancelled
    assert startup.access_gate.cancelled
    startup.client.devices.get_all.assert_not_awaited()
    startup.assert_stopped()


@pytest.mark.parametrize("device_finished", [False, True])
async def test_config_failure_after_the_view_wins(
    startup: Startup, *, device_finished: bool
) -> None:
    """Config failing late discards a Device refresh in flight or already done."""
    section = Gate(error=UniFiAuthenticationError("revoked", status_code=401))
    devices = Gate(result=startup.client.devices.get_all.return_value)
    startup.client.firewall.list_rules.side_effect = section.read
    startup.client.devices.get_all.side_effect = devices.read
    startup.gates[0].error = UpdateFailed("sibling down")
    startup.gates[0].release.set()

    task = startup.start()
    await _reached(section.started, devices.started)
    if device_finished:
        devices.release.set()
        await _settle()
        startup.client.devices.get_statistics.assert_awaited()
    assert not task.done()

    section.release.set()
    with pytest.raises(ConfigEntryAuthFailed) as raised:
        await _finish(task)

    assert "revoked" in str(raised.value)
    assert devices.cancelled is not device_finished
    assert startup.gates[1].cancelled
    startup.assert_stopped()


async def test_required_sibling_failure_stops_the_others(startup: Startup) -> None:
    """Once Config is good, the first required failure ends the setup."""
    startup.gates[0].error = UpdateFailed("sibling down")
    startup.gates[0].release.set()

    with pytest.raises(ConfigEntryNotReady) as raised:
        await _finish(startup.start())

    assert "sibling down" in str(raised.value.__cause__)
    assert startup.gates[1].cancelled
    assert startup.access_gate.cancelled
    assert all(coordinator._shutdown_requested for coordinator in startup.all)
    assert not startup.device._gateway_wan_poller.is_running


async def test_rejected_credentials_win_over_other_sibling_failures(
    startup: Startup,
) -> None:
    """Reauthentication starts even if another sibling failed before it."""
    startup.gates[0].error = UpdateFailed("sibling down")
    startup.gates[1].error = ConfigEntryAuthFailed("sibling rejected")
    startup.release_siblings()

    with pytest.raises(ConfigEntryAuthFailed, match="sibling rejected"):
        await _finish(startup.start())


async def test_cancelled_setup_drains_everything(startup: Startup) -> None:
    """Cancelling setup ends every task and closes Access, then propagates."""
    section = Gate()
    startup.client.wifi.get_all.side_effect = section.read
    client, coordinator = AsyncMock(), AsyncMock()
    startup.access.client, startup.access.coordinator = client, coordinator

    task = startup.start()
    await _reached(section.started, startup.access_gate.started)
    await _settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _finish(task)

    assert section.cancelled
    assert startup.access_gate.cancelled
    assert all(gate.cancelled for gate in startup.gates)
    coordinator.async_shutdown.assert_awaited_once()
    client.close.assert_awaited_once()
    startup.assert_stopped()


async def test_unexpected_access_error_fails_the_setup(startup: Startup) -> None:
    """An Access error its setup did not handle is raised as it is."""
    startup.access_gate.error = RuntimeError("bug")
    startup.release_siblings()

    with pytest.raises(RuntimeError, match="bug"):
        await _finish(startup.start())

    assert all(coordinator._shutdown_requested for coordinator in startup.all)


async def test_cleanup_errors_do_not_replace_the_original_error(
    startup: Startup, caplog: pytest.LogCaptureFixture
) -> None:
    """A coordinator that cannot shut down neither hides the error nor stops cleanup."""
    caplog.set_level(logging.DEBUG)
    startup.gates[0].error = UpdateFailed("sibling down")
    startup.release_siblings()
    shutdown = AsyncMock(side_effect=[RuntimeError("stuck"), None])
    startup.siblings[0].async_shutdown = shutdown  # type: ignore[method-assign]
    client = AsyncMock()
    client.close.side_effect = RuntimeError("secret-token")
    startup.access.client = client

    with pytest.raises(ConfigEntryNotReady) as raised:
        await _finish(startup.start())

    assert "sibling down" in str(raised.value.__cause__)
    assert startup.siblings[1]._shutdown_requested
    client.close.assert_awaited_once()
    assert "Error shutting down first sibling" in caplog.text
    assert "Error closing Access client (RuntimeError)" in caplog.text
    assert "secret-token" not in caplog.text


async def test_access_closes_once_after_its_coordinator() -> None:
    """Repeated cleanup shuts the coordinator down first and closes only once."""
    calls = MagicMock()
    calls.coordinator.async_shutdown = AsyncMock()
    calls.client.close = AsyncMock()
    access = AccessStartup(calls.client, calls.coordinator)

    await asyncio.gather(access.async_close(), access.async_close())
    await access.async_close()

    assert [call[0] for call in calls.mock_calls] == [
        "coordinator.async_shutdown",
        "client.close",
    ]


async def test_device_shares_the_entry_network_read_budget(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, startup: Startup
) -> None:
    """Device shares Config's semaphore and completes startup on a budget of 1."""
    assert (
        startup.device.network_read_semaphore is startup.config.network_read_semaphore
    )

    budget = asyncio.Semaphore(1)
    tight_config = UnifiInsightsConfigCoordinator(
        hass=hass,
        network_client=startup.client,
        protect_client=None,
        entry=mock_config_entry,
        network_semaphore=budget,
    )
    tight_device = UnifiInsightsDeviceCoordinator(
        hass=hass,
        network_client=startup.client,
        protect_client=None,
        entry=mock_config_entry,
        config_coordinator=tight_config,
    )
    assert tight_device.network_read_semaphore is budget

    await _finish(
        asyncio.create_task(
            async_refresh_initial_data(
                tight_config,
                tight_device,
                [],
                access=AccessStartup(),
            )
        )
    )
    await tight_device.async_refresh()

    assert tight_config.last_update_success
    assert tight_device.last_update_success
    assert GATEWAY_ID in tight_device.data["devices"][SITE]
    await tight_device.async_shutdown()
    await tight_config.async_shutdown()


async def test_later_refreshes_read_the_published_config(startup: Startup) -> None:
    """Only the first refresh overlaps; the next one follows Config's data."""
    startup.release_siblings()
    await _finish(startup.start())

    startup.config.data = {**startup.config.data, "sites": {}}
    await startup.device.async_refresh()

    assert startup.device.last_update_success
    assert startup.device.data["devices"] == {}


async def test_shutdown_drops_an_unused_overlap(startup: Startup) -> None:
    """A Device that never refreshed does not keep the startup futures."""
    loop = asyncio.get_running_loop()
    startup.device.arm_startup_overlap(loop.create_future(), loop.create_future())

    await startup.device.async_shutdown()

    assert startup.device._startup_overlap is None
