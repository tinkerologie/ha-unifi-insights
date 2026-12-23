# Copyright 2026 UniFi Insights contributors
"""Tests for gateway/per-WAN speedtest triggers, buttons, and action (#593)."""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import ButtonService
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from unifi_official_api.exceptions import (
    UniFiAPIError,
    UniFiConnectionError,
    UniFiResponseError,
    UniFiUnsupportedError,
)
from unifi_official_api.network import (
    SpeedtestResult,
    SpeedtestTriggerResult,
    UniFiNetworkClient,
)
from unifi_official_api.protect import UniFiProtectClient

from custom_components.unifi_insights.const import DOMAIN
from custom_components.unifi_insights.coordinators.device import _async_sleep
from custom_components.unifi_insights.data_transforms import (
    normalize_legacy_wan_interfaces,
    speedtest_in_progress_value,
    speedtest_timestamp_advanced,
    speedtest_timestamp_snapshot,
)
from custom_components.unifi_insights.diagnostics import (
    async_get_config_entry_diagnostics,
    build_wan_derived_diagnostics,
)
from tests.fixtures.command_owners import (
    autospec_client,
    seed_network_client,
    seed_protect_client,
)
from tests.fixtures.library_responses import (
    SAMPLE_PDU_DEVICE,
    SAMPLE_PDU_LEGACY_DEVICE,
    SAMPLE_UDM_PRO_OVERVIEW_API,
    SAMPLE_UDM_PRO_STATS,
)

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

_GATEWAY_ID = SAMPLE_UDM_PRO_OVERVIEW_API["id"]
_GATEWAY_MAC = SAMPLE_UDM_PRO_OVERVIEW_API["macAddress"]
_PDU_ID = SAMPLE_PDU_DEVICE["id"]


def _legacy_dual_wan_gateway(
    *,
    rundate: int = 1700000000,
    wan2_ifname: str | None = "eth9",
) -> dict[str, Any]:
    """Return a Classic stat/device payload for a dual-WAN gateway."""
    wan2: dict[str, Any] = {"up": True, "ip": "203.0.113.20"}
    if wan2_ifname is not None:
        wan2["ifname"] = wan2_ifname
    return {
        "mac": _GATEWAY_MAC,
        "type": "udm",
        "name": "UDM Pro",
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"up": True, "ifname": "eth8", "ip": "198.51.100.10"},
        "wan2": wan2,
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
        "speedtest-status": {
            "xput_download": 500.0,
            "xput_upload": 100.0,
            "latency": 12.0,
            "rundate": rundate,
            "source_interface": "if!eth8",
        },
    }


def _network_client(
    legacy_gateway: dict[str, Any],
    *,
    include_non_gateway: bool = False,
    v2_history: list[Any] | None = None,
) -> NonCallableMagicMock:
    """Return an autospecced Network client seeded with a gateway."""
    client = autospec_client(UniFiNetworkClient)
    seed_network_client(client)
    devices: list[dict[str, Any]] = [copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API)]
    legacy_devices: list[dict[str, Any]] = [copy.deepcopy(legacy_gateway)]
    if include_non_gateway:
        devices.append(copy.deepcopy(SAMPLE_PDU_DEVICE))
        legacy_devices.append(copy.deepcopy(SAMPLE_PDU_LEGACY_DEVICE))
    client.devices.get_all.return_value = devices
    client.devices.get_legacy_site_devices.return_value = legacy_devices
    client.devices.get_statistics.return_value = copy.deepcopy(SAMPLE_UDM_PRO_STATS)
    client.speedtest.get_history.return_value = list(v2_history or [])
    client.speedtest.trigger.return_value = SpeedtestTriggerResult(
        route="devmgr",
        targeted=False,
        interface_name=None,
    )
    return client


async def _setup_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    network: NonCallableMagicMock,
) -> None:
    """Set up a UniFi Insights config entry with a mocked Network client."""
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
    mock_config_entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=protect),
        ),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_config_entry.state is ConfigEntryState.LOADED


def test_normalize_legacy_wan_interfaces_extracts_bounded_interfaces() -> None:
    """Extract canonical WAN -> interface_name mappings cleanly and safely."""
    interfaces = normalize_legacy_wan_interfaces(
        {
            "wan1": {"ifname": "if!eth8", "name": "Primary"},
            "wan2": {"name": "eth9"},
            "last_wan_interfaces": {
                "WAN3": {"uplink_ifname": "ppp0"},
                "WAN4": {"ifname": "bad iface with spaces"},
            },
        }
    )
    assert interfaces == {"WAN1": "eth8", "WAN2": "eth9", "WAN3": "ppp0"}
    assert normalize_legacy_wan_interfaces({}) == {}


def test_speedtest_in_progress_value_reads_snapshot_defensively() -> None:
    """Snapshot helper returns True only when site/device is marked True."""
    assert speedtest_in_progress_value({}, "default", "gw1") is False
    assert (
        speedtest_in_progress_value(
            {"speedtest_in_progress": {"default": {"gw1": True}}},
            "default",
            "gw1",
        )
        is True
    )
    assert (
        speedtest_in_progress_value(
            {"speedtest_in_progress": {"default": {"gw1": False}}},
            "default",
            "gw1",
        )
        is False
    )
    assert (
        speedtest_in_progress_value(
            {"speedtest_in_progress": "malformed"},
            "default",
            "gw1",
        )
        is False
    )


async def test_device_coordinator_whole_gateway_speedtest_polls_and_clears(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Whole-gateway speedtest sets in-progress, polls until updated, and clears."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    updated_legacy = _legacy_dual_wan_gateway(rundate=1700000060)
    updated_legacy["speedtest-status"]["xput_download"] = 910.0

    network = _network_client(initial_legacy)
    await _setup_entry(hass, mock_config_entry, network)

    device_coord = mock_config_entry.runtime_data.device_coordinator
    facade = mock_config_entry.runtime_data.coordinator

    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    assert device_coord.targeted_speedtest_supported is None

    poll_gate = asyncio.Event()
    polls_started = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal polls_started
        polls_started += 1
        if polls_started == 1:
            await poll_gate.wait()
        if polls_started == 2:
            network.devices.get_legacy_site_devices.return_value = [updated_legacy]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=fake_sleep,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)

        # In-progress state is published immediately to DeviceCoordinator and Facade
        assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is True
        assert ("default", _GATEWAY_ID) in device_coord.speedtest_in_progress
        assert speedtest_in_progress_value(facade.data, "default", _GATEWAY_ID) is True
        network.speedtest.trigger.assert_awaited_once_with("default", _GATEWAY_MAC)

        # Concurrent duplicate trigger on the same gateway is rejected cleanly
        with pytest.raises(HomeAssistantError) as err_info:
            await device_coord.async_run_speedtest("default", _GATEWAY_ID)
        assert err_info.value.translation_domain == DOMAIN
        assert err_info.value.translation_key == "speedtest_in_progress"
        assert network.speedtest.trigger.await_count == 1

        # Let completion watcher finish once timestamp advances
        poll_gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    assert speedtest_in_progress_value(facade.data, "default", _GATEWAY_ID) is False
    assert facade.data["devices"]["default"][_GATEWAY_ID]["speedtest"][
        "download_mbps"
    ] == pytest.approx(910.0)


async def test_device_coordinator_targeted_speedtest_unsupported_falls_back_once(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    caplog: pytest.LogCaptureFixture,
    *,
    enable_custom_integrations: None,
) -> None:
    """Targeted UniFiUnsupportedError falls back once, logs warning, latches False."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    updated_legacy = _legacy_dual_wan_gateway(rundate=1700000120)

    network = _network_client(initial_legacy)

    async def trigger_side_effect(
        site_name: str,
        device_mac: str,
        *,
        interface_name: str | None = None,
    ) -> SpeedtestTriggerResult:
        if interface_name is not None:
            msg = "Targeted speedtest unsupported"
            raise UniFiUnsupportedError(msg)
        return SpeedtestTriggerResult(
            route="devmgr", targeted=False, interface_name=None
        )

    network.speedtest.trigger.side_effect = trigger_side_effect
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    async def fake_sleep(_seconds: float) -> None:
        network.devices.get_legacy_site_devices.return_value = [updated_legacy]

    with (
        caplog.at_level(logging.WARNING),
        patch(
            "custom_components.unifi_insights.coordinators.device._async_sleep",
            side_effect=fake_sleep,
        ),
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
        await hass.async_block_till_done(wait_background_tasks=True)

    assert device_coord.targeted_speedtest_supported is False
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    # First call tried targeted eth9, second fell back to whole-gateway
    assert network.speedtest.trigger.await_count == 2
    first_call, second_call = network.speedtest.trigger.await_args_list
    assert first_call.args == ("default", _GATEWAY_MAC)
    assert first_call.kwargs == {"interface_name": "eth9"}
    assert second_call.args == ("default", _GATEWAY_MAC)
    assert second_call.kwargs == {}

    # Warning names gateway and WAN, never leaks IP/MAC
    warning_text = "\n".join(
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    )
    assert "UDM-Pro" in warning_text
    assert "WAN2" in warning_text
    assert "203.0.113.20" not in warning_text
    assert _GATEWAY_MAC not in warning_text

    # Subsequent targeted call skips straight to whole-gateway without retrying targeted
    updated_legacy_2 = _legacy_dual_wan_gateway(rundate=1700000240)
    network.speedtest.trigger.reset_mock()

    async def fake_sleep_2(_seconds: float) -> None:
        network.devices.get_legacy_site_devices.return_value = [updated_legacy_2]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=fake_sleep_2,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
        await hass.async_block_till_done(wait_background_tasks=True)

    network.speedtest.trigger.assert_awaited_once_with("default", _GATEWAY_MAC)


async def test_device_coordinator_silent_targeted_timeout_falls_back_once_and_latches(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    caplog: pytest.LogCaptureFixture,
    *,
    enable_custom_integrations: None,
) -> None:
    """Silent targeted timeout falls back once to whole-gateway, logs, latches False."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    fallback_legacy = _legacy_dual_wan_gateway(rundate=1700000500)

    network = _network_client(initial_legacy)
    network.speedtest.trigger.return_value = SpeedtestTriggerResult(
        route="devmgr_speedtest",
        targeted=True,
        interface_name="eth9",
    )
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        # During the fallback watcher (after 2nd trigger), advance timestamp
        if network.speedtest.trigger.await_count >= 2:
            network.devices.get_legacy_site_devices.return_value = [fallback_legacy]

    with (
        caplog.at_level(logging.WARNING),
        patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_POLL_INTERVAL_SECONDS",
            15.0,
        ),
        patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_TIMEOUT_SECONDS",
            30.0,
        ),
        patch(
            "custom_components.unifi_insights.coordinators.device._async_sleep",
            side_effect=fake_sleep,
        ),
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
        await hass.async_block_till_done(wait_background_tasks=True)

    assert device_coord.targeted_speedtest_supported is False
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    # 2 polls timed out on targeted run, then 1 poll succeeded on fallback
    assert sleep_calls == [15.0, 15.0, 15.0]
    assert network.speedtest.trigger.await_count == 2
    assert network.speedtest.trigger.await_args_list[0].kwargs == {
        "interface_name": "eth9"
    }
    assert network.speedtest.trigger.await_args_list[1].kwargs == {}
    warning_text = "\n".join(
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    )
    assert "UDM-Pro" in warning_text
    assert "WAN2" in warning_text


async def test_device_coordinator_targeted_success_latches_supported_true(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Targeted speedtest advancing a per-WAN v2 timestamp latches supported True."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    network = _network_client(initial_legacy)
    network.speedtest.trigger.return_value = SpeedtestTriggerResult(
        route="v2_speedtest",
        targeted=True,
        interface_name="eth9",
    )
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    async def fake_sleep(_seconds: float) -> None:
        network.speedtest.get_history.return_value = [
            SpeedtestResult(
                wan_networkgroup="WAN2",
                download_mbps=320.0,
                upload_mbps=45.0,
                latency_ms=18.0,
                timestamp=datetime.fromtimestamp(1700000900, tz=UTC),
            )
        ]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=fake_sleep,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
        await hass.async_block_till_done(wait_background_tasks=True)

    assert device_coord.targeted_speedtest_supported is True
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    network.speedtest.trigger.assert_awaited_once_with(
        "default", _GATEWAY_MAC, interface_name="eth9"
    )


async def test_device_coordinator_unload_cancels_watcher_and_clears_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Unloading config entry cancels active speedtest watcher and clears flag."""
    network = _network_client(_legacy_dual_wan_gateway())
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    sleep_started = asyncio.Event()
    cancelled = False

    async def blocking_sleep(_seconds: float) -> None:
        nonlocal cancelled
        sleep_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=blocking_sleep,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
        await sleep_started.wait()
        assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is True

        assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert cancelled is True
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    assert device_coord.data["speedtest_in_progress"] == {}


async def test_device_coordinator_trigger_api_error_clears_in_progress_and_raises(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """API failure on trigger raises translated HomeAssistantError and clears flag."""
    network = _network_client(_legacy_dual_wan_gateway(), include_non_gateway=True)
    network.speedtest.trigger.side_effect = UniFiConnectionError("unreachable")
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    with pytest.raises(HomeAssistantError) as err_info:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
    assert err_info.value.translation_domain == DOMAIN
    assert err_info.value.translation_key == "speedtest_failed"
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False

    # Validation errors on non-gateway / unknown WAN
    with pytest.raises(ServiceValidationError) as non_gw_err:
        await device_coord.async_run_speedtest("default", _PDU_ID)
    assert non_gw_err.value.translation_key == "speedtest_device_not_gateway"

    with pytest.raises(ServiceValidationError) as bad_wan_err:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan3")
    assert bad_wan_err.value.translation_key == "speedtest_wan_not_found"

    # APIError also raises translated HomeAssistantError
    network.speedtest.trigger.side_effect = UniFiAPIError("controller error")
    with pytest.raises(HomeAssistantError) as api_err:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
    assert api_err.value.translation_key == "speedtest_failed"


async def test_speedtest_in_progress_binary_sensor_lifecycle(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Gateway exposes default-disabled RUNNING binary sensor tracking active runs."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    updated_legacy = _legacy_dual_wan_gateway(rundate=1700000090)
    network = _network_client(initial_legacy, include_non_gateway=True)
    await _setup_entry(hass, mock_config_entry, network)

    # Non-gateway device must NOT register speedtest_in_progress
    assert (
        entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"default_{_PDU_ID}_speedtest_in_progress"
        )
        is None
    )

    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_in_progress"
    )
    assert entity_id is not None
    reg_entry = entity_registry.async_get(entity_id)
    assert reg_entry is not None
    assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert reg_entry.entity_category is EntityCategory.DIAGNOSTIC
    assert reg_entry.original_device_class == BinarySensorDeviceClass.RUNNING

    # Enable the diagnostic entity and reload so it tracks live state
    entity_registry.async_update_entity(entity_id, disabled_by=None)
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=protect),
        ),
    ):
        assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "off"

    device_coord = mock_config_entry.runtime_data.device_coordinator
    gate = asyncio.Event()

    async def gated_sleep(_seconds: float) -> None:
        await gate.wait()
        network.devices.get_legacy_site_devices.return_value = [updated_legacy]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=gated_sleep,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
        await hass.async_block_till_done()

        in_flight = hass.states.get(entity_id)
        assert in_flight is not None
        assert in_flight.state == "on"

        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    finished = hass.states.get(entity_id)
    assert finished is not None
    assert finished.state == "off"


async def test_speedtest_buttons_single_wan_vs_multi_wan_and_press(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Multi-WAN gateway exposes gateway and per-WAN buttons; non-gateways omit."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    updated_legacy = _legacy_dual_wan_gateway(rundate=1700000180)
    network = _network_client(initial_legacy, include_non_gateway=True)
    await _setup_entry(hass, mock_config_entry, network)

    # Non-gateway has no speedtest button
    assert (
        entity_registry.async_get_entity_id(
            "button", DOMAIN, f"default_{_PDU_ID}_run_speedtest"
        )
        is None
    )

    gw_btn_id = entity_registry.async_get_entity_id(
        "button", DOMAIN, f"default_{_GATEWAY_ID}_run_speedtest"
    )
    wan1_btn_id = entity_registry.async_get_entity_id(
        "button", DOMAIN, f"default_{_GATEWAY_ID}_wan_run_speedtest_wan"
    )
    wan2_btn_id = entity_registry.async_get_entity_id(
        "button", DOMAIN, f"default_{_GATEWAY_ID}_wan_run_speedtest_wan2"
    )
    assert gw_btn_id is not None
    assert wan1_btn_id is not None
    assert wan2_btn_id is not None

    for eid in (gw_btn_id, wan1_btn_id, wan2_btn_id):
        entry = entity_registry.async_get(eid)
        assert entry is not None
        assert entry.disabled_by is None
        assert entry.entity_category is EntityCategory.DIAGNOSTIC

    # Pressing WAN2 button triggers targeted eth9 speedtest
    async def fast_sleep(_seconds: float) -> None:
        network.devices.get_legacy_site_devices.return_value = [updated_legacy]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=fast_sleep,
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {ATTR_ENTITY_ID: wan2_btn_id},
            blocking=True,
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    network.speedtest.trigger.assert_awaited_once_with(
        "default", _GATEWAY_MAC, interface_name="eth9"
    )

    # Pressing gateway Run speedtest button triggers whole-gateway speedtest
    network.speedtest.trigger.reset_mock()
    updated_legacy_2 = _legacy_dual_wan_gateway(rundate=1700000300)

    async def fast_sleep_2(_seconds: float) -> None:
        network.devices.get_legacy_site_devices.return_value = [updated_legacy_2]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=fast_sleep_2,
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            ButtonService.PRESS,
            {ATTR_ENTITY_ID: gw_btn_id},
            blocking=True,
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    network.speedtest.trigger.assert_awaited_once_with("default", _GATEWAY_MAC)


async def test_speedtest_buttons_single_wan_omits_per_wan_buttons(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Single-WAN gateway exposes only gateway Run speedtest (no per-WAN buttons)."""
    single_wan_legacy = {
        "mac": _GATEWAY_MAC,
        "type": "udm",
        "name": "UDM-Pro",
        "wan1": {"up": True, "ifname": "eth8", "ip": "198.51.100.10"},
        "last_wan_status": {"WAN": "online"},
        "last_wan_interfaces": {"WAN": {"ip": "198.51.100.10", "alive": True}},
    }
    network = _network_client(single_wan_legacy)
    await _setup_entry(hass, mock_config_entry, network)

    assert (
        entity_registry.async_get_entity_id(
            "button", DOMAIN, f"default_{_GATEWAY_ID}_run_speedtest"
        )
        is not None
    )
    assert (
        entity_registry.async_get_entity_id(
            "button", DOMAIN, f"default_{_GATEWAY_ID}_wan_run_speedtest_wan"
        )
        is None
    )


async def test_run_speedtest_service_registered_in_async_setup(
    hass: HomeAssistant,
    *,
    enable_custom_integrations: None,
) -> None:
    """unifi_insights.run_speedtest is registered during async_setup (action-setup)."""
    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.services.has_service(DOMAIN, "run_speedtest")


async def test_run_speedtest_service_routes_gateway_and_validates_wan(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    device_registry: dr.DeviceRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Action routes via service_targets, triggers speedtest, and validates inputs."""
    initial_legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    updated_legacy_1 = _legacy_dual_wan_gateway(rundate=1700000100)
    updated_legacy_2 = _legacy_dual_wan_gateway(rundate=1700000200)
    network = _network_client(initial_legacy, include_non_gateway=True)
    await _setup_entry(hass, mock_config_entry, network)

    gw_dev = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"default_{_GATEWAY_ID}"), mock_config_entry.entry_id
    )
    pdu_dev = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"default_{_PDU_ID}"), mock_config_entry.entry_id
    )
    assert gw_dev is not None
    assert pdu_dev is not None

    # 1. Valid gateway whole-gateway run via HA device_id
    async def sleep_1(_seconds: float) -> None:
        network.devices.get_legacy_site_devices.return_value = [updated_legacy_1]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=sleep_1,
    ):
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": gw_dev.id},
            blocking=True,
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    network.speedtest.trigger.assert_awaited_once_with("default", _GATEWAY_MAC)

    # 2. Valid gateway targeted WAN run (case-insensitive "WAN2")
    network.speedtest.trigger.reset_mock()

    async def sleep_2(_seconds: float) -> None:
        network.devices.get_legacy_site_devices.return_value = [updated_legacy_2]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=sleep_2,
    ):
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": gw_dev.id, "wan": "WAN2"},
            blocking=True,
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    network.speedtest.trigger.assert_awaited_once_with(
        "default", _GATEWAY_MAC, interface_name="eth9"
    )

    # 3. Non-gateway device -> translated ServiceValidationError
    with pytest.raises(ServiceValidationError) as non_gw_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": pdu_dev.id},
            blocking=True,
        )
    assert non_gw_err.value.translation_domain == DOMAIN
    assert non_gw_err.value.translation_key == "speedtest_device_not_gateway"

    # 4. Invalid WAN syntax -> translated ServiceValidationError
    with pytest.raises(ServiceValidationError) as invalid_wan_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": gw_dev.id, "wan": "wan9"},
            blocking=True,
        )
    assert invalid_wan_err.value.translation_domain == DOMAIN
    assert invalid_wan_err.value.translation_key == "speedtest_invalid_wan"

    # 5. Valid WAN name absent on this gateway -> translated ServiceValidationError
    with pytest.raises(ServiceValidationError) as missing_wan_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": gw_dev.id, "wan": "wan3"},
            blocking=True,
        )
    assert missing_wan_err.value.translation_domain == DOMAIN
    assert missing_wan_err.value.translation_key == "speedtest_wan_not_found"

    # 6. Unknown device -> translated ServiceValidationError
    with pytest.raises(ServiceValidationError) as unknown_dev_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": "nonexistent-device-id"},
            blocking=True,
        )
    assert unknown_dev_err.value.translation_domain == DOMAIN

    # 7. API failure -> translated HomeAssistantError
    network.speedtest.trigger.side_effect = UniFiConnectionError("gateway unreachable")
    with pytest.raises(HomeAssistantError) as api_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": gw_dev.id},
            blocking=True,
        )
    assert api_err.value.translation_domain == DOMAIN
    assert api_err.value.translation_key == "speedtest_failed"


async def test_speedtest_edge_cases_and_helpers_coverage(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    *,
    enable_custom_integrations: None,
) -> None:
    """Cover helpers, whole-gateway timeout, missing ifname, and diagnostics."""
    # Direct helper edge cases
    await _async_sleep(0)
    assert normalize_legacy_wan_interfaces("not-a-mapping") == {}  # type: ignore[arg-type]
    assert normalize_legacy_wan_interfaces(
        {
            "wan1": {"ifname": "if!   ", "name": "WAN1"},
            "wan2": {"name": "eth9"},
            "last_wan_interfaces": {
                123: {"ifname": "eth1"},
                "WAN": {"uplink_ifname": "if!eth8"},
                "BOGUS": {"ifname": "eth2"},
                "WAN2": "not-a-dict",
                "WAN3": {"ifname": "eth3"},
                "WAN4": {"name": "eth4"},
            },
        }
    ) == {"WAN1": "eth8", "WAN2": "eth9", "WAN3": "eth3", "WAN4": "eth4"}
    assert speedtest_in_progress_value("not-a-map", "default", "gw") is False  # type: ignore[arg-type]
    assert (
        speedtest_in_progress_value(
            {"speedtest_in_progress": {"default": "not-a-map"}}, "default", "gw"
        )
        is False
    )
    assert speedtest_timestamp_snapshot(None) == {}
    naive_dt = datetime(2026, 1, 1, 12, 0, 0)  # noqa: DTZ001
    aware_dt = datetime(2026, 1, 1, 12, 5, 0, tzinfo=UTC)
    snap = speedtest_timestamp_snapshot(
        {
            "speedtest": {"last_run": naive_dt},
            "speedtest_by_wan": {
                123: {"last_run": 100},
                "BOGUS": {"last_run": 100},
                "WAN1": {"last_run": naive_dt},
                "WAN2": {"last_run": aware_dt},
                "WAN3": {"last_run": 1700000000},
                "WAN4": "bad",
            },
        }
    )
    assert set(snap) == {"__gateway__", "WAN1", "WAN2", "WAN3"}
    assert speedtest_timestamp_advanced(snap, snap) is False
    assert speedtest_timestamp_advanced({"WAN1": 200.0}, {"WAN1": 100.0}) is False
    assert speedtest_timestamp_advanced({"WAN1": 100.0}, {"WAN1": 200.0}) is True

    # Setup dual-WAN gateway where WAN2 has NO ifname in legacy payload
    legacy_no_wan2_ifname = _legacy_dual_wan_gateway(
        rundate=1700000000, wan2_ifname=None
    )
    network = _network_client(legacy_no_wan2_ifname)
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    # Missing device raises device_not_found
    with pytest.raises(ServiceValidationError) as missing_err:
        await device_coord.async_run_speedtest("default", "no-such-device")
    assert missing_err.value.translation_key == "device_not_found"

    # Gateway log label falls back to device_id when name is blank
    assert device_coord._gateway_log_label({"name": "   "}, _GATEWAY_ID) == _GATEWAY_ID

    # Fallback interface lookup reads synthetic wan.ifname (stripping if! prefix)
    # and rejects invalid interface names.
    assert (
        device_coord._resolve_wan_interface_name(
            "default",
            "synth-gw",
            {"wans": [{"key": "wan2", "name": "WAN2", "ifname": "if!eth7"}]},
            "WAN2",
        )
        == "eth7"
    )
    assert (
        device_coord._resolve_wan_interface_name(
            "default",
            "synth-gw",
            {"wans": [{"key": "wan2", "name": "WAN2", "ifname": "bad iface"}]},
            "WAN2",
        )
        is None
    )
    assert (
        device_coord._resolve_wan_interface_name(
            "default",
            "synth-gw",
            {"wan2": {"ifname": "eth6"}},
            "WAN2",
        )
        == "eth6"
    )
    assert (
        device_coord._resolve_wan_interface_name(
            "default",
            "synth-gw",
            {"wans": [{"key": "wan2", "name": "WAN2"}]},
            "WAN2",
        )
        is None
    )

    # Targeted WAN with missing ifname logs warning and runs whole-gateway speedtest,
    # and whole-gateway timeout clears in_progress without latching targeted=False.
    with (
        caplog.at_level(logging.WARNING),
        patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_POLL_INTERVAL_SECONDS",
            15.0,
        ),
        patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_TIMEOUT_SECONDS",
            15.0,
        ),
        patch(
            "custom_components.unifi_insights.coordinators.device._async_sleep",
            return_value=None,
        ),
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
        await hass.async_block_till_done(wait_background_tasks=True)

    assert device_coord.targeted_speedtest_supported is None
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    assert "Unable to determine interface name for WAN2" in caplog.text

    # Targeted API error (non-unsupported) raises speedtest_failed and clears state
    network.speedtest.trigger.side_effect = UniFiConnectionError("dropped")
    with pytest.raises(HomeAssistantError) as target_api_err:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan")
    assert target_api_err.value.translation_key == "speedtest_failed"
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    network.speedtest.trigger.side_effect = None

    # Silent targeted timeout where fallback trigger itself raises logs warning & clears
    network.speedtest.trigger.side_effect = [
        SpeedtestTriggerResult(
            route="devmgr_speedtest", targeted=True, interface_name="eth8"
        ),
        UniFiConnectionError("fallback failed"),
    ]
    with (
        caplog.at_level(logging.WARNING),
        patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_POLL_INTERVAL_SECONDS",
            15.0,
        ),
        patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_TIMEOUT_SECONDS",
            15.0,
        ),
        patch(
            "custom_components.unifi_insights.coordinators.device._async_sleep",
            return_value=None,
        ),
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan")
        await hass.async_block_till_done(wait_background_tasks=True)

    assert device_coord.targeted_speedtest_supported is False
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    assert "Fallback whole-gateway speedtest trigger failed" in caplog.text
    network.speedtest.trigger.side_effect = None

    # Diagnostics surfaces targeted_speedtest_supported and live in_progress safely
    gate = asyncio.Event()

    async def gated_sleep(_seconds: float) -> None:
        await gate.wait()

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=gated_sleep,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
        diag = await async_get_config_entry_diagnostics(hass, mock_config_entry)
        assert "speedtest_in_progress" not in diag["data"]
        st_diag = diag["wan_derived"][0]["speedtest"]
        assert st_diag["targeted_speedtest_supported"] is False
        assert st_diag["in_progress"] is True
        # Pruning in-progress map for an unrelated site omits other sites
        assert device_coord._build_speedtest_in_progress_map({"other"}) == {}

        # Per-WAN button becomes unavailable if its WAN disappears from device data
        wan2_btn_id = entity_registry.async_get_entity_id(
            "button", DOMAIN, f"default_{_GATEWAY_ID}_wan_run_speedtest_wan2"
        )
        assert wan2_btn_id is not None
        assert hass.states.get(wan2_btn_id).state != "unavailable"  # type: ignore[union-attr]

        single_wan = _legacy_dual_wan_gateway(rundate=1700000999)
        single_wan.pop("wan2", None)
        single_wan["last_wan_status"] = {"WAN": "online"}
        single_wan["last_wan_interfaces"] = {
            "WAN": {"ip": "198.51.100.10", "alive": True}
        }
        network.devices.get_legacy_site_devices.return_value = [single_wan]
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(wan2_btn_id).state == "unavailable"  # type: ignore[union-attr]

    # build_wan_derived_diagnostics handles non-mapping speedtest_in_progress gracefully
    derived = build_wan_derived_diagnostics(
        {"default": {_GATEWAY_ID: {"model": "UDM-Pro"}}},
        targeted_speedtest_supported=True,
        speedtest_in_progress="malformed",
    )
    assert derived[0]["speedtest"]["targeted_speedtest_supported"] is True
    assert derived[0]["speedtest"]["in_progress"] is False


async def test_speedtest_missing_mac_and_concurrent_race_and_service_site_errors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Cover missing MAC, race guard, expired deadline, and service_targets errors."""
    legacy = _legacy_dual_wan_gateway(rundate=1700000000)
    network = _network_client(legacy)
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    # Missing MAC raises speedtest_failed
    gw = device_coord.data["devices"]["default"][_GATEWAY_ID]
    device_coord.data = {
        **device_coord.data,
        "devices": {
            "default": {
                _GATEWAY_ID: {
                    k: v
                    for k, v in gw.items()
                    if k not in ("macAddress", "mac", "mac_address")
                }
            }
        },
    }
    with pytest.raises(HomeAssistantError) as no_mac_err:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
    assert no_mac_err.value.translation_key == "speedtest_failed"

    # Restore device and test post-resolve concurrent speedtest race
    device_coord.data = {**device_coord.data, "devices": {"default": {_GATEWAY_ID: gw}}}
    orig_resolve = device_coord.config_coordinator.async_resolve_legacy_site_name

    async def racing_resolve(site_id: str, *, verified_only: bool = False) -> str:
        name = await orig_resolve(site_id, verified_only=verified_only)
        device_coord._speedtest_in_progress.add(("default", _GATEWAY_ID))
        return name

    with (
        patch.object(
            device_coord.config_coordinator,
            "async_resolve_legacy_site_name",
            side_effect=racing_resolve,
        ),
        pytest.raises(HomeAssistantError) as race_err,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
    assert race_err.value.translation_key == "speedtest_in_progress"
    device_coord._speedtest_in_progress.clear()

    # Deadline already expired breaks immediately without sleeping
    with patch(
        "custom_components.unifi_insights.coordinators.device.SPEEDTEST_TIMEOUT_SECONDS",
        0.0,
    ):
        assert (
            await device_coord._async_poll_until_speedtest_advances(
                "default", _GATEWAY_ID, {}
            )
            is False
        )

    # service_targets: unloaded devices section -> speedtest_site_required,
    # explicit site_id with unloaded devices -> device_not_found
    facade = mock_config_entry.runtime_data.coordinator
    orig_data = facade.data
    facade.data = {k: v for k, v in orig_data.items() if k != "devices"}
    with pytest.raises(ServiceValidationError) as site_req_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": _GATEWAY_ID},
            blocking=True,
        )
    assert site_req_err.value.translation_key == "speedtest_site_required"

    with pytest.raises(ServiceValidationError) as missing_dev_err:
        await hass.services.async_call(
            DOMAIN,
            "run_speedtest",
            {"device_id": _GATEWAY_ID, "site_id": "default"},
            blocking=True,
        )
    assert missing_dev_err.value.translation_key == "device_not_found"
    facade.data = orig_data

    # Defensive button availability when gateway goes offline or device disappears
    from custom_components.unifi_insights.button import (  # noqa: PLC0415
        UnifiInsightsWanSpeedtestButton,
    )

    wan_btn = UnifiInsightsWanSpeedtestButton(
        facade, "default", _GATEWAY_ID, "wan2", "WAN2"
    )
    assert wan_btn.available is True
    facade.data = {**orig_data, "devices": {"default": {}}}
    assert wan_btn.available is False
    with patch.object(
        UnifiInsightsWanSpeedtestButton, "device_data", None, create=True
    ):
        assert wan_btn.available is False
    facade.data = orig_data

    # Defensive async_shutdown clears orphaned in-progress state without a task
    device_coord._speedtest_in_progress.add(("default", _GATEWAY_ID))
    await device_coord.async_shutdown()
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False


async def test_speedtest_watcher_task_creation_error_rolls_back_and_closes_coro(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Task-creation failure closes watcher coro cleanly and rolls back in-progress."""
    import inspect  # noqa: PLC0415

    network = _network_client(_legacy_dual_wan_gateway(rundate=1700000000))
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator
    facade = mock_config_entry.runtime_data.coordinator

    captured: list[Any] = []

    def fail_create_task(
        _hass: HomeAssistant,
        target: Any,
        *,
        name: str | None = None,
        eager_start: bool = True,
    ) -> asyncio.Task[Any]:
        captured.append(target)
        msg = "config entry shutting down"
        raise RuntimeError(msg)

    with (
        patch.object(
            mock_config_entry,
            "async_create_background_task",
            side_effect=fail_create_task,
        ),
        pytest.raises(RuntimeError, match="config entry shutting down"),
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)

    assert len(captured) == 1
    assert inspect.getcoroutinestate(captured[0]) == inspect.CORO_CLOSED
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False
    assert ("default", _GATEWAY_ID) not in device_coord._speedtest_tasks
    assert speedtest_in_progress_value(facade.data, "default", _GATEWAY_ID) is False


async def test_speedtest_eager_task_factory_leaves_no_dangling_task(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """An eagerly completed watcher task must never be left in _speedtest_tasks."""
    network = _network_client(_legacy_dual_wan_gateway(rundate=1700000000))
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        with patch(
            "custom_components.unifi_insights.coordinators.device.SPEEDTEST_TIMEOUT_SECONDS",
            0.0,
        ):
            await device_coord.async_run_speedtest("default", _GATEWAY_ID)
    finally:
        loop.set_task_factory(previous_factory)

    assert ("default", _GATEWAY_ID) not in device_coord._speedtest_tasks
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False


async def test_speedtest_targeted_uses_adr010_malformed_response_boundary(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Targeted speedtest errors go through ADR-010 async_execute_command."""
    network = _network_client(_legacy_dual_wan_gateway(rundate=1700000000))
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    # Direct malformed 200 response on targeted trigger -> invalid_api_response
    network.speedtest.trigger.side_effect = UniFiResponseError(
        "missing required field", status_code=200
    )
    with pytest.raises(HomeAssistantError) as direct_err:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
    assert direct_err.value.translation_domain == DOMAIN
    assert direct_err.value.translation_key == "invalid_api_response"
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False

    # UniFiUnsupportedError -> fallback malformed 200 -> invalid_api_response
    network.speedtest.trigger.side_effect = [
        UniFiUnsupportedError("not supported"),
        UniFiResponseError("bad fallback payload", status_code=200),
    ]
    with pytest.raises(HomeAssistantError) as fallback_err:
        await device_coord.async_run_speedtest("default", _GATEWAY_ID, wan_key="wan2")
    assert fallback_err.value.translation_domain == DOMAIN
    assert fallback_err.value.translation_key == "invalid_api_response"
    assert device_coord.targeted_speedtest_supported is False
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False


async def test_device_coordinator_prunes_stale_gateway_caches_in_active_site(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Replacing a gateway in an active site prunes stale speedtest & WAN caches."""
    network = _network_client(_legacy_dual_wan_gateway(rundate=1700000000))
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    old_key = ("default", _GATEWAY_ID)
    assert old_key in device_coord._latched_speedtest_by_wan
    assert old_key in device_coord._latched_gateway_speedtest
    assert old_key in device_coord._wan_interfaces

    replacement_id = "gw-replacement-001"
    replacement_mac = "aa:bb:cc:dd:ee:99"
    replacement_v1 = copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API)
    replacement_v1["id"] = replacement_id
    replacement_v1["macAddress"] = replacement_mac
    replacement_legacy = _legacy_dual_wan_gateway(rundate=1700000500)
    replacement_legacy["mac"] = replacement_mac

    network.devices.get_all.return_value = [replacement_v1]
    network.devices.get_legacy_site_devices.return_value = [replacement_legacy]

    await device_coord.async_refresh()
    await hass.async_block_till_done()

    new_key = ("default", replacement_id)
    assert old_key not in device_coord._latched_speedtest_by_wan
    assert old_key not in device_coord._latched_gateway_speedtest
    assert old_key not in device_coord._wan_interfaces
    assert new_key in device_coord._latched_speedtest_by_wan
    assert new_key in device_coord._latched_gateway_speedtest
    assert new_key in device_coord._wan_interfaces


def test_speedtest_timestamp_advanced_ignores_failover_gateway_shift() -> None:
    """Failover changing __gateway__ without a per-WAN advance never finishes early."""
    # Failover from WAN1(T=100) to WAN2(T=200) shifts __gateway__ 100 -> 200.
    assert (
        speedtest_timestamp_advanced(
            {"__gateway__": 100.0, "WAN1": 100.0, "WAN2": 200.0},
            {"__gateway__": 200.0, "WAN1": 100.0, "WAN2": 200.0},
        )
        is False
    )
    # Genuine advance on WAN2 completes immediately.
    assert (
        speedtest_timestamp_advanced(
            {"__gateway__": 100.0, "WAN1": 100.0, "WAN2": 200.0},
            {"__gateway__": 300.0, "WAN1": 100.0, "WAN2": 300.0},
        )
        is True
    )
    # Newly appearing WAN with stale timestamp <= baseline_max does NOT complete.
    assert (
        speedtest_timestamp_advanced(
            {"__gateway__": 200.0, "WAN1": 200.0},
            {"__gateway__": 200.0, "WAN1": 200.0, "WAN2": 150.0},
        )
        is False
    )
    # Newly appearing WAN strictly newer than baseline_max completes.
    assert (
        speedtest_timestamp_advanced(
            {"__gateway__": 200.0, "WAN1": 200.0},
            {"__gateway__": 250.0, "WAN1": 200.0, "WAN2": 250.0},
        )
        is True
    )
    # Newly appearing WAN from empty baseline completes.
    assert speedtest_timestamp_advanced({}, {"WAN1": 100.0}) is True
    # Gateway-only advance when Active WAN is unknown and saved per-WAN keys stay
    # unchanged completes only if __gateway__ is strictly newer than baseline_max.
    assert (
        speedtest_timestamp_advanced(
            {"__gateway__": 100.0, "WAN1": 100.0, "WAN2": 200.0},
            {"__gateway__": 300.0, "WAN1": 100.0, "WAN2": 200.0},
        )
        is True
    )
    assert (
        speedtest_timestamp_advanced(
            {"__gateway__": 100.0, "WAN1": 100.0, "WAN2": 200.0},
            {"WAN1": 100.0, "WAN2": 200.0},
        )
        is False
    )
    # Gateway-only snapshots (no concrete per-WAN keys in either snapshot).
    assert speedtest_timestamp_advanced({}, {}) is False
    assert speedtest_timestamp_advanced({"__gateway__": 100.0}, {}) is False
    assert (
        speedtest_timestamp_advanced({"__gateway__": 100.0}, {"__gateway__": 100.0})
        is False
    )
    assert (
        speedtest_timestamp_advanced({"__gateway__": 100.0}, {"__gateway__": 200.0})
        is True
    )
    assert speedtest_timestamp_advanced({}, {"__gateway__": 100.0}) is True


async def test_speedtest_watcher_does_not_falsely_finish_on_wan_failover(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    *,
    enable_custom_integrations: None,
) -> None:
    """Failover from WAN1(T=100) to WAN2(T=200) during watcher keeps watcher active."""
    t_wan1 = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_wan2_old = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    t_wan2_new = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)

    wan1_active_legacy = _legacy_dual_wan_gateway(rundate=int(t_wan1.timestamp()))
    wan2_active_legacy = copy.deepcopy(wan1_active_legacy)
    wan2_active_legacy["uplink"] = {
        "ip": "203.0.113.20",
        "name": "eth9",
        "up": True,
    }

    network = _network_client(wan1_active_legacy)
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            download_mbps=500.0,
            upload_mbps=90.0,
            latency_ms=5.0,
            timestamp=t_wan1,
        ),
        SpeedtestResult(
            wan_networkgroup="WAN2",
            download_mbps=250.0,
            upload_mbps=40.0,
            latency_ms=12.0,
            timestamp=t_wan2_old,
        ),
    ]
    await _setup_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.device_coordinator

    poll_count = 0
    saw_in_progress_after_failover = False

    async def _step_sleep(_seconds: float) -> None:
        nonlocal poll_count, saw_in_progress_after_failover
        poll_count += 1
        if poll_count == 1:
            # Poll 1: Failover to WAN2 (T=200) without any new speedtest!
            network.devices.get_legacy_site_devices.return_value = [wan2_active_legacy]
        elif poll_count == 2:
            # Poll 1 did NOT falsely finish -> watcher is still active here!
            saw_in_progress_after_failover = device_coord.is_speedtest_in_progress(
                "default", _GATEWAY_ID
            )
            # Poll 2: Genuine new speedtest finishes on WAN2 (T=300).
            network.speedtest.get_history.return_value = [
                SpeedtestResult(
                    wan_networkgroup="WAN",
                    download_mbps=500.0,
                    upload_mbps=90.0,
                    latency_ms=5.0,
                    timestamp=t_wan1,
                ),
                SpeedtestResult(
                    wan_networkgroup="WAN2",
                    download_mbps=275.0,
                    upload_mbps=50.0,
                    latency_ms=10.0,
                    timestamp=t_wan2_new,
                ),
            ]

    with patch(
        "custom_components.unifi_insights.coordinators.device._async_sleep",
        side_effect=_step_sleep,
    ):
        await device_coord.async_run_speedtest("default", _GATEWAY_ID)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert poll_count == 2
    assert saw_in_progress_after_failover is True
    assert device_coord.is_speedtest_in_progress("default", _GATEWAY_ID) is False


async def test_speedtest_helper_and_transform_edge_cases() -> None:
    """Cover prune_sites, already-done shutdown task, and timestamp edge cases."""
    from custom_components.unifi_insights.coordinators.device_speedtest import (  # noqa: PLC0415
        DeviceSpeedtestHelper,
    )
    from custom_components.unifi_insights.speedtest_transforms import (  # noqa: PLC0415
        speedtest_last_run_value,
    )
    from custom_components.unifi_insights.wan_transforms import (  # noqa: PLC0415
        wan_ip_value,
    )

    assert wan_ip_value({}) is None
    naive_dt = speedtest_last_run_value(
        {"speedtest": {"last_run": "2026-12-14T01:00:00"}}
    )
    assert naive_dt == datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    assert speedtest_timestamp_snapshot({}) == {}
    assert (
        speedtest_timestamp_snapshot(
            {"speedtest_by_wan": {"WAN1": {"last_run": "not-a-date"}}}
        )
        == {}
    )

    helper = DeviceSpeedtestHelper()
    helper.latched_by_wan[("removed", "gw1")] = {"WAN1": {"download_mbps": 100.0}}
    helper.latched_gateway[("removed", "gw1")] = {"download_mbps": 100.0}
    helper.wan_interfaces[("removed", "gw1")] = {"WAN1": "eth8"}
    helper.prune_sites({"default"})
    assert ("removed", "gw1") not in helper.latched_by_wan
    assert ("removed", "gw1") not in helper.latched_gateway
    assert ("removed", "gw1") not in helper.wan_interfaces

    done_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await done_task
    helper.tasks[("default", "gw1")] = done_task
    published = False

    def _publish() -> None:
        nonlocal published
        published = True

    await helper.async_shutdown(_publish)
    assert helper.tasks == {}
    assert published is False
