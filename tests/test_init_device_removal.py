# Copyright 2026 UniFi Insights contributors
"""Manual device removal of InnerSpace and client devices (#555, #556)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.unifi_insights import async_remove_config_entry_device
from custom_components.unifi_insights.const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

RECORD_ID = "rec-1"
PLAN_ID = "plan-1"
MAC = "aa:bb:cc:dd:ee:ff"


def _innerspace(
    *, success: bool = True, devices: Any = None, floor_plans: Any = None
) -> SimpleNamespace:
    """Return an InnerSpace coordinator stand-in."""
    return SimpleNamespace(
        last_update_success=success,
        data={
            "devices": {RECORD_ID: {"id": RECORD_ID}} if devices is None else devices,
            "floor_plans": (
                {PLAN_ID: {"id": PLAN_ID, "image_url": "https://x/plan.png"}}
                if floor_plans is None
                else floor_plans
            ),
        },
    )


def _entry(hass: HomeAssistant, innerspace: Any = None) -> MockConfigEntry:
    """Return a Network entry whose runtime data polls one site."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="console")
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        coordinator=SimpleNamespace(data={}),
        config_coordinator=SimpleNamespace(
            get_site_ids=lambda: ["default"],
            available_sites={"default": {}},
            last_update_success=True,
        ),
        mobility_coordinator=None,
        drive_coordinator=None,
        protect_coordinator=None,
        innerspace_coordinator=innerspace,
    )
    return entry


def _device(identifier: str) -> Any:
    """Return a device registry entry stand-in with one identifier."""
    return MagicMock(identifiers={(DOMAIN, identifier)}, id="device-id")


@pytest.mark.parametrize(
    "identifier",
    [f"innerspace_{RECORD_ID}", f"innerspace_floor_plan_{PLAN_ID}"],
)
async def test_innerspace_device_removable_without_coordinator(
    hass: HomeAssistant, identifier: str
) -> None:
    """An entry without InnerSpace can never update these devices again."""
    entry = _entry(hass, innerspace=None)
    assert await async_remove_config_entry_device(hass, entry, _device(identifier))


@pytest.mark.parametrize(
    "identifier",
    [f"innerspace_{RECORD_ID}", f"innerspace_floor_plan_{PLAN_ID}"],
)
async def test_innerspace_device_refused_while_reported(
    hass: HomeAssistant, identifier: str
) -> None:
    """A record or floor plan the coordinator still reports stays protected."""
    entry = _entry(hass, innerspace=_innerspace())
    assert not await async_remove_config_entry_device(hass, entry, _device(identifier))


@pytest.mark.parametrize(
    "identifier",
    ["innerspace_gone", "innerspace_floor_plan_gone"],
)
async def test_innerspace_device_removable_once_no_longer_reported(
    hass: HomeAssistant, identifier: str
) -> None:
    """A successful poll that no longer reports it proves it is gone."""
    entry = _entry(hass, innerspace=_innerspace())
    assert await async_remove_config_entry_device(hass, entry, _device(identifier))


async def test_innerspace_floor_plan_without_image_is_removable(
    hass: HomeAssistant,
) -> None:
    """Only a plan with an image gets a device, as the automatic cleanup rules."""
    coordinator = _innerspace(floor_plans={PLAN_ID: {"id": PLAN_ID}})
    entry = _entry(hass, innerspace=coordinator)
    assert await async_remove_config_entry_device(
        hass, entry, _device(f"innerspace_floor_plan_{PLAN_ID}")
    )


@pytest.mark.parametrize(
    "coordinator",
    [
        pytest.param(_innerspace(success=False), id="failed-poll"),
        pytest.param(_innerspace(devices=[], floor_plans=[]), id="malformed-data"),
    ],
)
async def test_innerspace_device_refused_without_trustworthy_poll(
    hass: HomeAssistant, coordinator: Any
) -> None:
    """A failed poll, or data of the wrong shape, proves nothing."""
    entry = _entry(hass, innerspace=coordinator)
    for identifier in ("innerspace_gone", "innerspace_floor_plan_gone"):
        assert not await async_remove_config_entry_device(
            hass, entry, _device(identifier)
        )


async def test_innerspace_record_named_like_a_floor_plan(hass: HomeAssistant) -> None:
    """A live record whose id starts with ``floor_plan_`` keeps its device."""
    coordinator = _innerspace(
        devices={"floor_plan_x": {"id": "floor_plan_x"}}, floor_plans={}
    )
    entry = _entry(hass, innerspace=coordinator)
    assert not await async_remove_config_entry_device(
        hass, entry, _device("innerspace_floor_plan_x")
    )


async def test_innerspace_floor_plans_of_wrong_shape_prove_nothing(
    hass: HomeAssistant,
) -> None:
    """Records fine but floor plans malformed: a plan device is kept."""
    entry = _entry(hass, innerspace=_innerspace(floor_plans=[]))
    assert not await async_remove_config_entry_device(
        hass, entry, _device("innerspace_floor_plan_gone")
    )


def _client_device(
    hass: HomeAssistant, entry: MockConfigEntry, *identifiers: str
) -> dr.DeviceEntry:
    """Register a device with the given identifiers of this integration."""
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, identifier) for identifier in identifiers},
    )


async def test_empty_client_device_is_removable(hass: HomeAssistant) -> None:
    """A client device that holds no entity can be deleted (#556)."""
    entry = _entry(hass)
    device = _client_device(hass, entry, f"client_{MAC}")
    assert await async_remove_config_entry_device(hass, entry, device)


@pytest.mark.parametrize(
    "disabled_by", [None, er.RegistryEntryDisabler.USER], ids=["enabled", "disabled"]
)
async def test_client_device_with_tracker_is_refused(
    hass: HomeAssistant, disabled_by: er.RegistryEntryDisabler | None
) -> None:
    """A client device still holding its tracker, enabled or not, stays."""
    entry = _entry(hass)
    device = _client_device(hass, entry, f"client_{MAC}")
    er.async_get(hass).async_get_or_create(
        "device_tracker",
        DOMAIN,
        f"default_{MAC}",
        config_entry=entry,
        device_id=device.id,
        disabled_by=disabled_by,
    )
    assert not await async_remove_config_entry_device(hass, entry, device)


async def test_client_device_with_another_identifier_is_refused(
    hass: HomeAssistant,
) -> None:
    """Only a device that is purely a client device falls under the client rule."""
    entry = _entry(hass)
    device = _client_device(hass, entry, f"client_{MAC}", "protect_camera_1")
    assert not await async_remove_config_entry_device(hass, entry, device)
