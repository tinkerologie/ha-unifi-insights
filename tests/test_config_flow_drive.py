# Copyright 2026 UniFi Insights contributors
"""Tests for UniFi Drive local config, reauth, and reconfigure flows."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_API_KEY, CONF_HOST, CONF_VERIFY_SSL
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiNotFoundError,
    UniFiResponseError,
)
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DriveStorageInfo,
    DriveStoragePool,
    DriveSystemInfo,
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
