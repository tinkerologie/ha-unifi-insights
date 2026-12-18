# Copyright 2026 UniFi Insights contributors
"""Helpers for tests of option changes that are applied without a reload."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.unifi_insights.const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry


def registry_state(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Snapshot every identity and customisation of the entry's registry rows."""
    devices = {
        device.id: (
            frozenset(device.identifiers),
            device.name,
            device.name_by_user,
            device.area_id,
            device.disabled_by,
        )
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    }
    entities = {
        entity.entity_id: (
            entity.unique_id,
            entity.device_id,
            entity.name,
            entity.area_id,
            entity.disabled_by,
        )
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }
    return {"devices": devices, "entities": entities}


def customise_registry_rows(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """
    Customise a device and a client tracker row of the entry.

    The tracker is for a client the coordinator does not report while client
    tracking is off, so setup's tracker reconciliation would remove it: a
    reload would fail a check that the rows are preserved.
    """
    area = ar.async_get(hass).async_create("Rack")
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "default_device1")},
        name="Test Device (192.168.1.10)",
    )
    dr.async_get(hass).async_update_device(
        device.id, name_by_user="My switch", area_id=area.id
    )
    tracker = er.async_get(hass).async_get_or_create(
        "device_tracker",
        DOMAIN,
        f"{DOMAIN}_aa:bb:cc:00:00:01",
        config_entry=entry,
        device_id=device.id,
    )
    er.async_get(hass).async_update_entity(
        tracker.entity_id,
        name="My phone",
        area_id=area.id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )


async def set_options(
    hass: HomeAssistant, entry: MockConfigEntry, options: dict[str, Any]
) -> None:
    """Save the options of an entry and let its update listeners finish."""
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
