# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive local config, reauth, and reconfigure flows."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_VERIFY_SSL, STATE_ON
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiNotFoundError,
    UniFiResponseError,
)
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DrivePhysicalDisk,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
)

from custom_components.unifi_insights.config_flow import UnifiInsightsConfigFlow
from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONF_CONSOLE_ID,
    CONF_CONSOLE_NAME,
    CONNECTION_TYPE_LOCAL,
    DOMAIN,
)
from tests.fixtures.innerspace import build_innerspace_project

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _unsupported_network_cm() -> MagicMock:
    client = MagicMock()
    client.sites = MagicMock()
    client.sites.get_all = AsyncMock(
        side_effect=UniFiNotFoundError("Not found", status_code=404)
    )
    client.devices = MagicMock()
    client.devices.get_all = AsyncMock(return_value=[])
    client.close = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _unsupported_protect_cm() -> MagicMock:
    client = MagicMock()
    client.cameras = MagicMock()
    client.cameras.get_all = AsyncMock(
        side_effect=UniFiNotFoundError("Not found", status_code=404)
    )
    client.nvr = MagicMock()
    client.nvr.get = AsyncMock(return_value=None)
    client.close = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


async def _submit_local(
    hass: HomeAssistant,
    *,
    host: str = "https://192.168.1.50",
    api_key: str = "drive_api_key",
) -> config_entries.ConfigFlowResult:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL},
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_HOST: host,
            CONF_API_KEY: api_key,
            CONF_VERIFY_SSL: False,
        },
    )


async def test_local_flow_drive_only_unas_uses_drive_mac_identity(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Drive-only UNAS console succeeds locally and derives unique_id from Drive MAC."""
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[DriveStoragePool(id="pool-1", status="HEALTHY")]
    )
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="AA-BB-CC-DD-EE-55",
        name="Studio UNAS Pro",
        shortname="UNASPRO",
    )
    mock_drive_client.get_device_info.return_value = DriveDeviceInfo(model="UNAS Pro")

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await _submit_local(hass)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "aa:bb:cc:dd:ee:55"
    assert result["data"][CONF_CONSOLE_ID] == "aa:bb:cc:dd:ee:55"
    assert result["data"][CONF_CONSOLE_NAME] == "Studio UNAS Pro"


async def test_local_flow_drive_only_without_mac_falls_back_to_host(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Drive-only console without system MAC falls back to normalized host."""
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(name="UNAS")

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await _submit_local(hass, host="https://192.168.1.51")

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "https://192.168.1.51"
    assert CONF_CONSOLE_ID not in result["data"]


async def test_local_flow_multi_app_prefers_network_and_protect_over_drive(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Network (1st) and Protect (2nd) MACs win over Drive (3rd) in config flow."""
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="DD:DD:DD:DD:DD:DD",
        name="Drive Name",
    )

    net_client = MagicMock()
    net_client.sites.get_all = AsyncMock(
        return_value=[MagicMock(id="default", name="Default")]
    )
    net_client.devices.get_all = AsyncMock(
        return_value=[
            MagicMock(
                type="udm",
                model="UDM Pro",
                name="Gateway",
                mac="11:11:11:11:11:11",
                macAddress="11:11:11:11:11:11",
                is_gateway=True,
            )
        ]
    )
    net_cm = MagicMock()
    net_cm.__aenter__ = AsyncMock(return_value=net_client)
    net_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=net_cm,
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await _submit_local(hass)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "11:11:11:11:11:11"
    assert result["data"][CONF_CONSOLE_ID] == "11:11:11:11:11:11"

    # When Network is unsupported and Protect has an NVR MAC, Protect wins (2nd).
    prot_client = MagicMock()
    prot_client.cameras.get_all = AsyncMock(return_value=[])
    prot_client.nvr.get = AsyncMock(
        return_value=MagicMock(
            id="nvr1", mac="22:22:22:22:22:22", name="UNVR", display_name=None
        )
    )
    prot_cm = MagicMock()
    prot_cm.__aenter__ = AsyncMock(return_value=prot_client)
    prot_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=prot_cm,
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        result_prot = await _submit_local(hass, host="https://192.168.1.52")

    assert result_prot["type"] == FlowResultType.CREATE_ENTRY
    assert result_prot["result"].unique_id == "22:22:22:22:22:22"


@pytest.mark.parametrize(
    ("drive_error", "expected_errors"),
    [
        (UniFiConnectionError("Redirect 302"), {"base": "cannot_connect"}),
        (
            UniFiAuthenticationError("Unauthorized", status_code=401),
            {CONF_API_KEY: "invalid_auth"},
        ),
        (
            UniFiResponseError("Malformed storage", status_code=200),
            {"base": "site_parse_error"},
        ),
        (
            UniFiNotFoundError("Not found", status_code=404),
            {"base": "api_unsupported"},
        ),
    ],
    ids=["drive-3xx-html", "drive-401", "drive-malformed", "drive-404"],
)
async def test_local_flow_drive_error_mapping(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
    drive_error: Exception,
    expected_errors: dict[str, str],
) -> None:
    """Drive probe failures map cleanly to local config flow form errors."""
    mock_drive_client.get_storage.side_effect = drive_error

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
    ):
        result = await _submit_local(hass)

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == expected_errors


async def test_local_reauth_and_reconfigure_drive_only_console(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Reauth and reconfigure work on a Drive-only UNAS console."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="UniFi - Studio UNAS Pro",
        unique_id="aa:bb:cc:dd:ee:55",
        data={
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
            CONF_HOST: "https://192.168.1.50",
            CONF_API_KEY: "old_key",
            CONF_VERIFY_SSL: False,
            CONF_CONSOLE_ID: "aa:bb:cc:dd:ee:55",
        },
    )
    entry.add_to_hass(hass)

    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="aa:bb:cc:dd:ee:55", name="Studio UNAS Pro"
    )

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch("custom_components.unifi_insights.async_setup_entry", return_value=True),
    ):
        reauth = await entry.start_reauth_flow(hass)
        reauth_done = await hass.config_entries.flow.async_configure(
            reauth["flow_id"],
            user_input={CONF_API_KEY: "new_key"},
        )
        assert reauth_done["type"] == FlowResultType.ABORT
        assert reauth_done["reason"] == "reauth_successful"
        assert entry.data[CONF_API_KEY] == "new_key"

        reconf = await entry.start_reconfigure_flow(hass)
        reconf_done = await hass.config_entries.flow.async_configure(
            reconf["flow_id"],
            user_input={
                CONF_HOST: "https://192.168.1.60",
                CONF_API_KEY: "newer_key",
                CONF_VERIFY_SSL: True,
            },
        )
        assert reconf_done["type"] == FlowResultType.ABORT
        assert reconf_done["reason"] == "reconfigure_successful"
        assert entry.data[CONF_HOST] == "https://192.168.1.60"
        assert entry.data[CONF_API_KEY] == "newer_key"
        assert entry.unique_id == "aa:bb:cc:dd:ee:55"


async def test_local_flow_innerspace_plus_drive_resolves_drive_mac_and_blocks_duplicate(
    hass: HomeAssistant,
    mock_innerspace_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """InnerSpace + Drive console resolves drive_mac and aborts duplicate re-add."""
    mock_innerspace_client.get_project.return_value = build_innerspace_project()
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:66",
        name="Studio UNAS Pro",
    )

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        first = await _submit_local(hass, host="https://192.168.1.55")
        assert first["type"] == FlowResultType.CREATE_ENTRY
        assert first["result"].unique_id == "aa:bb:cc:dd:ee:66"
        assert first["data"][CONF_CONSOLE_ID] == "aa:bb:cc:dd:ee:66"
        assert first["data"][CONF_CONSOLE_NAME] == "UniFi InnerSpace"

        duplicate = await _submit_local(hass, host="https://192.168.1.99")
        assert duplicate["type"] == FlowResultType.ABORT
        assert duplicate["reason"] == "already_configured"


async def test_local_flow_macless_network_plus_drive_blocks_duplicate(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """MAC-less Network + Drive console resolves drive_mac and aborts duplicate."""
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        mac="AA:BB:CC:DD:EE:77",
        name="Studio UNAS Pro",
    )

    net_client = MagicMock()
    net_client.sites.get_all = AsyncMock(
        return_value=[SimpleNamespace(id="default", name="Default Site")]
    )
    net_client.devices.get_all = AsyncMock(return_value=[])
    net_cm = MagicMock()
    net_cm.__aenter__ = AsyncMock(return_value=net_client)
    net_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=net_cm,
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        first = await _submit_local(hass, host="https://192.168.1.56")
        assert first["type"] == FlowResultType.CREATE_ENTRY
        assert first["result"].unique_id == "aa:bb:cc:dd:ee:77"
        assert first["data"][CONF_CONSOLE_ID] == "aa:bb:cc:dd:ee:77"
        assert first["data"][CONF_CONSOLE_NAME] == "Default Site"

        duplicate = await _submit_local(hass, host="https://192.168.1.98")
        assert duplicate["type"] == FlowResultType.ABORT
        assert duplicate["reason"] == "already_configured"


async def test_local_flow_innerspace_plus_macless_drive_unsafe_host_rejected(
    hass: HomeAssistant,
    mock_innerspace_client: MagicMock,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """InnerSpace + MAC-less Drive with unsafe host fails identity check."""
    mock_innerspace_client.get_project.return_value = build_innerspace_project()
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(name="UNAS")

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
    ):
        result = await _submit_local(hass, host="same_key", api_key="same_key")

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "console_identity_unavailable"}


async def test_drive_reconfigure_promotes_host_fallback_and_migrates_records_in_place(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """Reconfiguring host-fallback Drive entry migrates records in place."""
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo(
        pools=[
            DriveStoragePool(
                id="pool-1",
                number=1,
                name="Main Storage",
                status="HEALTHY",
                total_bytes=1000,
                used_bytes=250,
                free_bytes=750,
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
            )
        ],
    )
    mock_drive_client.get_device_info.return_value = DriveDeviceInfo(
        name="Studio UNAS Pro", model="UNAS Pro", firmware_version="4.1.11"
    )
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        name="Studio UNAS Pro", deviceState="ONLINE"
    )

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=_unsupported_network_cm(),
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            return_value=MagicMock(
                sites=MagicMock(
                    get_all=AsyncMock(
                        side_effect=UniFiNotFoundError("No Network", status_code=404)
                    )
                ),
                close=AsyncMock(),
            ),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            return_value=MagicMock(
                cameras=MagicMock(
                    get_all=AsyncMock(
                        side_effect=UniFiNotFoundError("No Protect", status_code=404)
                    )
                ),
                close=AsyncMock(),
            ),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch("custom_components.unifi_insights.LocalAuth"),
    ):
        created = await _submit_local(hass, host="https://192.168.1.51")
        assert created["type"] == FlowResultType.CREATE_ENTRY
        entry = created["result"]
        await hass.async_block_till_done()

        assert entry.unique_id == "https://192.168.1.51"
        assert entry.data[CONF_CONSOLE_ID] == "https://192.168.1.51"

        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
        old_hub = "drive_https://192.168.1.51"
        hub_dev = dev_reg.async_get_device_by_identifier(
            (DOMAIN, old_hub), entry.entry_id
        )
        pool_dev = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{old_hub}_pool_pool-1"), entry.entry_id
        )
        disk_dev = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{old_hub}_disk_disk-1"), entry.entry_id
        )
        assert hub_dev is not None
        assert pool_dev is not None
        assert disk_dev is not None

        online_eid = ent_reg.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{old_hub}_drive_online"
        )
        pool_usage_eid = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{old_hub}_pool_pool-1_drive_pool_usage"
        )
        disk_temp_eid = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{old_hub}_disk_disk-1_drive_disk_temperature"
        )
        assert online_eid is not None
        assert pool_usage_eid is not None
        assert disk_temp_eid is not None
        entities_before = len(
            er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        )

        # Unload before reconfigure (update listener is removed on unload) so HA's
        # reload-helper deprecation check stays clean, then reconfigure and re-setup.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        # Drive now reports hardware MAC -> reconfigure entry
        mock_drive_client.get_system_info.return_value = DriveSystemInfo(
            mac="AA:BB:CC:DD:EE:88",
            name="Studio UNAS Pro",
            deviceState="ONLINE",
        )
        reconf = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            },
        )
        reconf_done = await hass.config_entries.flow.async_configure(
            reconf["flow_id"],
            user_input={
                CONF_HOST: "https://192.168.1.51",
                CONF_API_KEY: "drive_api_key",
                CONF_VERIFY_SSL: False,
            },
        )
        await hass.async_block_till_done()

        assert reconf_done["type"] == FlowResultType.ABORT
        assert reconf_done["reason"] == "reconfigure_successful"
        assert entry.unique_id == "aa:bb:cc:dd:ee:88"
        assert entry.data[CONF_CONSOLE_ID] == "aa:bb:cc:dd:ee:88"

        if entry.state is not ConfigEntryState.LOADED:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        new_hub = "drive_aa:bb:cc:dd:ee:88"
        migrated_hub = dev_reg.async_get_device_by_identifier(
            (DOMAIN, new_hub), entry.entry_id
        )
        migrated_pool = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{new_hub}_pool_pool-1"), entry.entry_id
        )
        migrated_disk = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{new_hub}_disk_disk-1"), entry.entry_id
        )
        assert migrated_hub is not None
        assert migrated_pool is not None
        assert migrated_disk is not None
        assert migrated_hub.id == hub_dev.id
        assert migrated_pool.id == pool_dev.id
        assert migrated_disk.id == disk_dev.id

        assert (
            ent_reg.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{new_hub}_drive_online"
            )
            == online_eid
        )
        assert (
            ent_reg.async_get_entity_id(
                "sensor", DOMAIN, f"{new_hub}_pool_pool-1_drive_pool_usage"
            )
            == pool_usage_eid
        )
        assert (
            ent_reg.async_get_entity_id(
                "sensor", DOMAIN, f"{new_hub}_disk_disk-1_drive_disk_temperature"
            )
            == disk_temp_eid
        )
        assert (
            len(er.async_entries_for_config_entry(ent_reg, entry.entry_id))
            == entities_before
        )
        online_state = hass.states.get(online_eid)
        pool_state = hass.states.get(pool_usage_eid)
        disk_state = hass.states.get(disk_temp_eid)
        assert online_state is not None
        assert online_state.state == STATE_ON
        assert pool_state is not None
        assert float(pool_state.state) == pytest.approx(25.0)
        assert disk_state is not None
        assert float(disk_state.state) == pytest.approx(35.0)

        # Verify rollback when async_update_reload_and_abort fails
        flow = UnifiInsightsConfigFlow()
        flow.hass = hass
        with (
            patch.object(
                UnifiInsightsConfigFlow,
                "async_update_reload_and_abort",
                side_effect=RuntimeError("reload failed"),
            ),
            pytest.raises(RuntimeError, match="reload failed"),
        ):
            flow._async_update_site_entry_and_abort(
                entry,
                {**entry.data, CONF_CONSOLE_ID: "aa:bb:cc:dd:ee:99"},
                "aa:bb:cc:dd:ee:99",
                unique_id="aa:bb:cc:dd:ee:99",
                reason="reconfigure_successful",
            )
        assert (
            dev_reg.async_get_device_by_identifier((DOMAIN, new_hub), entry.entry_id)
            is not None
        )
        assert (
            ent_reg.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{new_hub}_drive_online"
            )
            == online_eid
        )

        # Verify site entities roll back if async_rekey_drive_records raises
        site_ent = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "aa:bb:cc:dd:ee:88_default_site_total_clients",
            config_entry=entry,
            translation_key="site_total_clients",
        )
        with (
            patch(
                "custom_components.unifi_insights.config_flow.async_rekey_drive_records",
                side_effect=RuntimeError("drive rekey failed"),
            ),
            pytest.raises(RuntimeError, match="drive rekey failed"),
        ):
            flow._async_update_site_entry_and_abort(
                entry,
                {**entry.data, CONF_CONSOLE_ID: "aa:bb:cc:dd:ee:99"},
                "aa:bb:cc:dd:ee:99",
                unique_id="aa:bb:cc:dd:ee:99",
                reason="reconfigure_successful",
            )
        migrated_site_ent = ent_reg.async_get(site_ent.entity_id)
        assert migrated_site_ent is not None
        assert (
            migrated_site_ent.unique_id
            == "aa:bb:cc:dd:ee:88_default_site_total_clients"
        )


async def test_local_flow_macless_network_plus_macless_drive_uses_host_identity(
    hass: HomeAssistant,
    mock_drive_client: NonCallableMagicMock,
) -> None:
    """With no MAC from Network or Drive the console host is the identity."""
    mock_drive_client.get_storage.side_effect = None
    mock_drive_client.get_storage.return_value = DriveStorageInfo()
    mock_drive_client.get_system_info.return_value = DriveSystemInfo(
        name="Studio UNAS Pro"
    )

    net_client = MagicMock()
    net_client.sites.get_all = AsyncMock(
        return_value=[SimpleNamespace(id="default", name="Default Site")]
    )
    net_client.devices.get_all = AsyncMock(return_value=[])
    net_cm = MagicMock()
    net_cm.__aenter__ = AsyncMock(return_value=net_client)
    net_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch(
            "custom_components.unifi_insights.config_flow.UniFiNetworkClient",
            return_value=net_cm,
        ),
        patch(
            "custom_components.unifi_insights.config_flow.UniFiProtectClient",
            return_value=_unsupported_protect_cm(),
        ),
        patch("custom_components.unifi_insights.config_flow.LocalAuth"),
        patch(
            "custom_components.unifi_insights.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await _submit_local(hass, host="https://192.168.1.57")

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # No MAC from Network or Drive: the console host is the identity.
    assert result["result"].unique_id == "https://192.168.1.57"
    assert CONF_CONSOLE_ID not in result["data"]
