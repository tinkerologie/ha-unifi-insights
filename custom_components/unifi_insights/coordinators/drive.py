# Copyright 2026 UniFi Insights contributors
"""Standalone UniFi Drive coordinator for local UNAS/Drive monitoring."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from homeassistant.const import CONF_API_KEY
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from unifi_official_api import UniFiAuthenticationError, UniFiError
from unifi_official_api.drive import (
    DriveDeviceInfo,
    DriveFanControl,
    DriveNetworkIO,
    DriveStorageInfo,
    DriveSystemInfo,
)

from custom_components.unifi_insights.console_identity import (
    normalize_console_namespace,
)
from custom_components.unifi_insights.const import (
    CONF_CONSOLE_ID,
    DOMAIN,
    DRIVE_DEVICE_PREFIX,
    SCAN_INTERVAL_DRIVE,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from unifi_official_api.drive import UniFiDriveClient

_LOGGER = logging.getLogger(__name__)

DRIVE_PROBLEM_STATUSES: Final = frozenset(
    {
        "degraded",
        "failed",
        "failing",
        "warning",
        "error",
        "critical",
        "offline",
        "unhealthy",
        "bad",
        "prefail",
        "corrupted",
        "crashed",
        "missing",
        "fault",
        "faulted",
    }
)


def drive_status_is_problem(status: object) -> bool:
    """Return True when a Drive pool or disk status indicates a problem."""
    return isinstance(status, str) and status.strip().lower() in DRIVE_PROBLEM_STATUSES


def drive_storage_counts(
    data: Mapping[str, Any],
) -> tuple[int, int, int, int] | None:
    """Return (pool_count, disk_count, degraded_pools, unhealthy_disks) or None."""
    storage = data.get("storage")
    if not isinstance(storage, Mapping):
        return None
    raw_pools = storage.get("pools")
    raw_disks = storage.get("disks")
    pools = raw_pools if isinstance(raw_pools, list) else []
    disks = raw_disks if isinstance(raw_disks, list) else []
    degraded_pools = sum(
        1
        for pool in pools
        if isinstance(pool, Mapping) and drive_status_is_problem(pool.get("status"))
    )
    unhealthy_disks = sum(
        1
        for disk in disks
        if isinstance(disk, Mapping)
        and (
            drive_status_is_problem(disk.get("status"))
            or drive_status_is_problem(disk.get("smart_status"))
        )
    )
    return len(pools), len(disks), degraded_pools, unhealthy_disks


def _resolve_optional_read[ModelT: (DriveNetworkIO, DriveFanControl)](
    result: object,
    model_type: type[ModelT],
    label: str,
) -> tuple[bool, dict[str, Any]]:
    """Isolate optional Drive endpoint results without failing core telemetry."""
    if isinstance(result, model_type):
        return True, result.model_dump()
    if isinstance(result, Exception):
        _LOGGER.debug(
            "Drive coordinator: optional %s unavailable (%s)",
            label,
            type(result).__name__,
        )
    return False, {}


def _system_info_to_dict(system_info: DriveSystemInfo | None) -> dict[str, Any]:
    """Serialize ``DriveSystemInfo`` to a normalized plain dict."""
    if not isinstance(system_info, DriveSystemInfo):
        return {}
    return {
        "mac": system_info.mac,
        "normalized_mac": system_info.normalized_mac,
        "name": system_info.name,
        "shortname": system_info.shortname,
        "device_state": system_info.device_state,
        "cloud_connected": system_info.cloud_connected,
    }


def resolve_drive_hub_id(
    entry: ConfigEntry, system_info: Mapping[str, Any] | None = None
) -> str:
    """Resolve a stable, credential-free identifier for the Drive hub device."""
    credentials = (entry.data.get(CONF_API_KEY),)
    for candidate in (
        entry.data.get(CONF_CONSOLE_ID),
        system_info.get("normalized_mac") if isinstance(system_info, Mapping) else None,
        entry.unique_id,
    ):
        namespace = normalize_console_namespace(candidate, credentials=credentials)
        if namespace is not None:
            return namespace
    return entry.entry_id


class UnifiInsightsDriveCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Standalone coordinator for local UniFi Drive storage and device telemetry."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: UniFiDriveClient,
        *,
        initial_system_info: DriveSystemInfo | None = None,
    ) -> None:
        """Initialize the UniFi Drive coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_drive",
            update_interval=SCAN_INTERVAL_DRIVE,
        )
        self.client = client
        self._system_info: DriveSystemInfo | None = (
            initial_system_info
            if isinstance(initial_system_info, DriveSystemInfo)
            else None
        )
        self._unavailable_logged = False
        self.data = self._empty_snapshot()

    def _empty_snapshot(self) -> dict[str, Any]:
        """Return an empty Drive coordinator snapshot."""
        return {
            "system_info": _system_info_to_dict(self._system_info),
            "device_info": {},
            "storage": {"pools": [], "disks": [], "cache_slots": []},
            "network_io": {},
            "fan_control": {},
            "network_io_available": False,
            "fan_control_available": False,
            "last_update": None,
        }

    @property
    def network_io_available(self) -> bool:
        """Return True when the latest poll obtained valid network-io telemetry."""
        return bool(
            isinstance(self.data, Mapping) and self.data.get("network_io_available")
        )

    @property
    def fan_control_available(self) -> bool:
        """Return True when the latest poll obtained valid fan-control telemetry."""
        return bool(
            isinstance(self.data, Mapping) and self.data.get("fan_control_available")
        )

    @property
    def hub_id(self) -> str:
        """Return the stable hub namespace for this Drive entry."""
        system_info = (
            self.data.get("system_info") if isinstance(self.data, dict) else None
        )
        return resolve_drive_hub_id(self.config_entry, system_info)

    @property
    def hub_identifier(self) -> str:
        """Return the Home Assistant device identifier for the Drive hub."""
        return f"{DRIVE_DEVICE_PREFIX}{self.hub_id}"

    async def _async_update_data(self) -> dict[str, Any]:
        """Poll core and isolated optional UniFi Drive endpoints."""
        (
            storage_result,
            device_result,
            network_io_result,
            fan_control_result,
        ) = await asyncio.gather(
            self.client.get_storage(),
            self.client.get_device_info(),
            self.client.get_network_io(),
            self.client.get_fan_control(),
            return_exceptions=True,
        )

        # Never swallow task cancellation or process exit signals.
        for result in (
            storage_result,
            device_result,
            network_io_result,
            fan_control_result,
        ):
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result

        # Auth rejections (401/403 JSON) on core reads take precedence over
        # transient errors.
        for result in (storage_result, device_result):
            if isinstance(result, UniFiAuthenticationError):
                msg = f"UniFi Drive authentication failed ({type(result).__name__})"
                raise ConfigEntryAuthFailed(msg) from result

        for result in (storage_result, device_result):
            if isinstance(result, BaseException):
                if not self._unavailable_logged:
                    self._unavailable_logged = True
                    _LOGGER.info(
                        "UniFi Drive is unavailable (%s)", type(result).__name__
                    )
                msg = f"Error fetching UniFi Drive data ({type(result).__name__})"
                raise UpdateFailed(msg) from result

        if self._system_info is None:
            try:
                system_info = await self.client.get_system_info()
            except UniFiError as err:
                _LOGGER.debug(
                    "Drive coordinator: optional system info unavailable (%s)",
                    type(err).__name__,
                )
            else:
                if isinstance(system_info, DriveSystemInfo):
                    self._system_info = system_info

        if self._unavailable_logged:
            self._unavailable_logged = False
            _LOGGER.info("UniFi Drive is back online")

        storage_dict = (
            storage_result.model_dump()
            if isinstance(storage_result, DriveStorageInfo)
            else {"pools": [], "disks": [], "cache_slots": []}
        )
        device_dict = (
            device_result.model_dump()
            if isinstance(device_result, DriveDeviceInfo)
            else {}
        )
        network_io_available, network_io_dict = _resolve_optional_read(
            network_io_result, DriveNetworkIO, "network-io"
        )
        fan_control_available, fan_control_dict = _resolve_optional_read(
            fan_control_result, DriveFanControl, "fan-control"
        )

        return {
            "system_info": _system_info_to_dict(self._system_info),
            "device_info": device_dict,
            "storage": storage_dict,
            "network_io": network_io_dict,
            "fan_control": fan_control_dict,
            "network_io_available": network_io_available,
            "fan_control_available": fan_control_available,
            "last_update": datetime.now(tz=UTC),
        }
