# Copyright 2026 UniFi Insights contributors
"""
Lifecycle of the optional devices option (issue #610, ADR-019).

A policy-only change is applied in place: no reload, and no registry row or
entity state changes. Any other change still reloads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component

from custom_components.unifi_insights import _applied_options
from custom_components.unifi_insights.const import (
    CONF_GROUP_DEVICES_BY_UPLINK,
    CONF_OPTIONAL_DEVICES,
    CONF_TRACK_WIFI_CLIENTS,
    DOMAIN,
)
from tests.fixtures.options_lifecycle import (
    customise_registry_rows,
    registry_state,
    set_options,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

POLICY = {CONF_OPTIONAL_DEVICES: {"default": ["device1"]}}
APPLIED = {"default": frozenset({"device1"})}


def _states(hass: HomeAssistant) -> dict[str, Any]:
    return {state.entity_id: state.as_dict() for state in hass.states.async_all()}


async def test_policy_change_applies_in_place_without_reload(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Setting and clearing the policy leaves rows and states untouched."""
    entry_id = init_integration.entry_id
    customise_registry_rows(hass, init_integration)
    rows = registry_state(hass, entry_id)
    states = _states(hass)
    runtime = init_integration.runtime_data
    assert rows["entities"]
    assert states
    assert runtime.optional_devices == {}

    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        await set_options(hass, init_integration, POLICY)
        assert runtime.optional_devices == APPLIED
        assert registry_state(hass, entry_id) == rows
        assert _states(hass) == states

        await set_options(hass, init_integration, {})
        assert runtime.optional_devices == {}

    reload.assert_not_called()
    assert init_integration.runtime_data is runtime
    assert init_integration.state is ConfigEntryState.LOADED
    assert registry_state(hass, entry_id) == rows
    assert _states(hass) == states


async def test_policy_and_grouping_change_together_in_place(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Both presentation options can change in one save."""
    runtime = init_integration.runtime_data
    with patch.object(
        hass.config_entries, "async_reload", new_callable=AsyncMock
    ) as reload:
        await set_options(
            hass, init_integration, {**POLICY, CONF_GROUP_DEVICES_BY_UPLINK: True}
        )

    reload.assert_not_called()
    assert runtime.optional_devices == APPLIED
    assert runtime.group_devices_by_uplink is True


async def test_policy_and_other_option_change_reloads(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The policy plus any other option goes through the reload path."""
    with patch.object(
        hass.config_entries, "async_reload", new_callable=AsyncMock
    ) as reload:
        await set_options(
            hass, init_integration, {**POLICY, CONF_TRACK_WIFI_CLIENTS: True}
        )

    reload.assert_awaited_once_with(init_integration.entry_id)
    assert init_integration.runtime_data.optional_devices == {}


async def test_policy_saved_during_setup_applies_without_reload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_network_client: MagicMock,
    mock_protect_client: MagicMock,
    *,
    mock_local_auth: MagicMock,
    enable_custom_integrations: None,
) -> None:
    """A policy saved at the last await of setup is applied, not lost."""
    assert await async_setup_component(hass, DOMAIN, {})
    entry = mock_config_entry
    entry.add_to_hass(hass)

    async def reconcile_and_save(*_args: Any, **_kwargs: Any) -> None:
        hass.config_entries.async_update_entry(entry, options=POLICY)

    with (
        patch(
            "custom_components.unifi_insights.async_reconcile_device_groups_panel",
            side_effect=reconcile_and_save,
        ),
        patch.object(
            hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
        ) as reload,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    reload.assert_not_called()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.optional_devices == APPLIED


async def test_policy_persists_across_reload(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Setup reads the stored policy again."""
    await set_options(hass, init_integration, POLICY)
    before = init_integration.runtime_data

    assert await hass.config_entries.async_reload(init_integration.entry_id)
    await hass.async_block_till_done()

    assert init_integration.runtime_data is not before
    assert init_integration.runtime_data.optional_devices == APPLIED


def test_applied_options_ignores_optional_devices() -> None:
    """The policy never makes the effective options differ."""
    assert _applied_options(POLICY) == _applied_options({})
