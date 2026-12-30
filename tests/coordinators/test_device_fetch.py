# Copyright 2026 UniFi Insights contributors
"""Unit tests for device_fetch module helpers and seams."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiNotFoundError,
    UniFiResponseError,
    UniFiTimeoutError,
)

from custom_components.unifi_insights.const import SCAN_INTERVAL_DEVICE_DETAILS
from custom_components.unifi_insights.coordinators.device_fetch import (
    MAX_STATS_REUSE_POLLS,
    LegacySiteEnricher,
    async_fetch_device_details,
    async_fetch_site_legacy_devices,
    async_fetch_site_v1_data,
    async_fetch_vpn_connections,
    async_gather_settled,
    async_process_device,
    async_process_site,
    details_due,
    fill_missing_stat,
    has_official_details_id,
    legacy_system_stats,
    merge_legacy_system_stats,
    published_radio_details,
    radio_details_due,
    unavailable_port_details,
)
from custom_components.unifi_insights.coordinators.device_inventory import (
    LEGACY_UNVERIFIED,
)
from custom_components.unifi_insights.coordinators.device_speedtest import (
    DeviceSpeedtestHelper,
)


def _model_to_dict(model: object) -> dict[str, object]:
    """Serialize simple test models to dicts."""
    if isinstance(model, dict):
        return dict(model)
    dump = getattr(model, "model_dump", None)
    if callable(dump):
        dumped = dump(by_alias=True)
        if isinstance(dumped, dict):
            return dumped
    msg = f"Unsupported model type: {type(model).__name__}"
    raise TypeError(msg)


def _is_unsupported(err: Exception) -> bool:
    """Match HTTP 404/405 style unsupported errors."""
    return isinstance(err, UniFiNotFoundError)


def _normalize_mac(value: object) -> str | None:
    """Normalize MAC strings identically to UnifiInsightsDeviceCoordinator."""
    if not isinstance(value, str) or not value:
        return None
    return value.strip().lower()


def _make_enricher() -> LegacySiteEnricher:
    """Build a minimal LegacySiteEnricher for unit tests."""

    def _legacy_for(
        device: dict[str, object],
        legacy_by_mac: dict[str, dict[str, object]],
    ) -> dict[str, object] | None:
        mac = _normalize_mac(device.get("mac") or device.get("macAddress"))
        return legacy_by_mac.get(mac) if mac is not None else None

    def _legacy_to_v1(legacy: dict[str, object]) -> dict[str, object]:
        mapped = dict(legacy)
        if "_id" in legacy and "id" not in mapped:
            mapped["id"] = legacy["_id"]
        if "mac" in legacy and "macAddress" not in mapped:
            mapped["macAddress"] = legacy["mac"]
        return mapped

    def _merge_led(device: dict[str, object], legacy: dict[str, object] | None) -> None:
        if legacy is not None and "led_override" in legacy:
            device["led_override"] = legacy["led_override"]

    def _raw_outlets(record: object) -> dict[str, object]:
        if not isinstance(record, dict):
            return {}
        return {
            key: record[key]
            for key in ("outlet_table", "outlet_overrides")
            if key in record
        }

    def _merge_fields(
        device: dict[str, object],
        legacy_by_mac: dict[str, dict[str, object]],
        *,
        legacy_as_primary: bool,
    ) -> None:
        leg = _legacy_for(device, legacy_by_mac)
        if leg is not None and not legacy_as_primary:
            device["merged"] = True

    return LegacySiteEnricher(
        normalize_mac=_normalize_mac,
        legacy_device_for=_legacy_for,
        legacy_device_to_v1_dict=_legacy_to_v1,
        merge_legacy_led_data=_merge_led,
        raw_outlet_arrays=_raw_outlets,
        merge_device_fields=_merge_fields,
    )


def _make_network_client() -> MagicMock:
    """Create a mocked UniFiNetworkClient with async endpoints."""
    client = MagicMock()
    client.devices.get_all = AsyncMock(return_value=[])
    client.clients.get_all = AsyncMock(return_value=[])
    client.devices.get_legacy_site_devices = AsyncMock(return_value=[])
    client.devices.get_statistics = AsyncMock(return_value=None)
    client.devices.get_port_metrics = AsyncMock(
        return_value=SimpleNamespace(
            port_bytes={},
            poe_ports={},
            poe_total_w=None,
            cpu_utilization_pct=None,
            memory_utilization_pct=None,
            uptime_sec=None,
        )
    )
    client.devices.get = AsyncMock(return_value=None)
    client.vpn_clients.list_vpn_connections = AsyncMock(return_value=[])
    client.speedtest.get_history = AsyncMock(return_value=[])
    return client


async def _run_process_site(client: MagicMock, **overrides: Any) -> Any:
    """Invoke async_process_site with compact unit-test defaults."""
    kwargs: dict[str, Any] = {
        "network_client": client,
        "site_id": "s1",
        "legacy_site_name": "default",
        "device_legacy_seqs": {},
        "next_wan_seq": lambda: 1,
        "aliases": {},
        "legacy_fallback_sites": set(),
        "legacy_wan_failures": {},
        "reuse_previous_wans": lambda _sid, _devs: None,
        "speedtest": DeviceSpeedtestHelper(),
        "legacy_enricher": _make_enricher(),
        "process_device": AsyncMock(),
        "fetch_device_details": AsyncMock(),
        "model_to_dict": _model_to_dict,
    }
    kwargs.update(overrides)
    return await async_process_site(**kwargs)


def test_stat_fill_and_legacy_system_stats_precedence() -> None:
    """fill_missing_stat and legacy_system_stats resolve fallback order cleanly."""
    stats: dict[str, object] = {"cpu": 10.0}
    fill_missing_stat(stats, "cpuUtilizationPct", ("cpu",), "25.5", float)
    assert "cpuUtilizationPct" not in stats

    fill_missing_stat(stats, "memoryUtilizationPct", ("mem",), "not-a-float", float)
    assert "memoryUtilizationPct" not in stats

    fill_missing_stat(stats, "uptimeSec", ("uptime",), "120", int)
    assert stats["uptimeSec"] == 120

    legacy = {
        "system-stats": {"cpu": "12.5"},
        "sys_stats": {"mem": "42.0"},
        "uptime": "999",
    }
    assert legacy_system_stats(legacy) == ("12.5", "42.0", "999")

    merged: dict[str, object] = {}
    merge_legacy_system_stats(merged, legacy)
    assert merged == {
        "cpuUtilizationPct": 12.5,
        "memoryUtilizationPct": 42.0,
        "uptimeSec": 999,
    }


def test_detail_gate_helpers() -> None:
    """Detail scheduling and official-ID helpers honor interval and source rules."""
    assert unavailable_port_details(None) == {"reported": False, "available": False}
    assert unavailable_port_details({"reported": True, "available": True}) == {
        "reported": True,
        "available": False,
    }

    radios = {"s1": {"d1": {"available": True}}}
    assert published_radio_details(radios, "s1", "d1") == {"available": True}
    assert published_radio_details(radios, "s1", "missing") is None

    assert details_due("s1", "d1", last_attempts={}, monotonic=lambda: 10.0) is True
    interval = SCAN_INTERVAL_DEVICE_DETAILS.total_seconds()
    assert (
        details_due(
            "s1", "d1", last_attempts={("s1", "d1"): 10.0}, monotonic=lambda: 10.0
        )
        is False
    )
    assert (
        details_due(
            "s1",
            "d1",
            last_attempts={("s1", "d1"): 10.0},
            monotonic=lambda: 10.0 + interval,
        )
        is True
    )
    assert (
        radio_details_due(
            "s1",
            {"id": "d1", "features": ["switching"]},
            "d1",
            last_attempts={},
            monotonic=lambda: 1.0,
        )
        is False
    )
    assert (
        radio_details_due(
            "s1",
            {
                "id": "aa:bb:cc:dd:ee:ff",
                "mac": "aa:bb:cc:dd:ee:ff",
                "features": ["accessPoint"],
            },
            "aa:bb:cc:dd:ee:ff",
            last_attempts={},
            monotonic=lambda: 1.0,
        )
        is False
    )
    assert (
        radio_details_due(
            "s1",
            {"id": "d1", "features": ["accessPoint"]},
            "d1",
            last_attempts={},
            monotonic=lambda: 1.0,
        )
        is True
    )
    assert (
        has_official_details_id(
            "s1",
            {"id": "aa:bb:cc:dd:ee:ff", "mac": "aa:bb:cc:dd:ee:ff"},
            "aa:bb:cc:dd:ee:ff",
            "v1",
            aliases={},
            normalize_mac=_normalize_mac,
        )
        is False
    )
    assert (
        has_official_details_id(
            "s1",
            {"id": "dev-1"},
            "dev-1",
            "v1",
            aliases={},
            normalize_mac=_normalize_mac,
        )
        is True
    )
    assert (
        has_official_details_id(
            "s1",
            {"id": "dev-1", "mac": "AA:BB:CC:DD:EE:FF"},
            "dev-1",
            "legacy",
            aliases={"s1": {"aa:bb:cc:dd:ee:ff": "dev-1"}},
            normalize_mac=_normalize_mac,
        )
        is True
    )
    assert timedelta(seconds=interval) == SCAN_INTERVAL_DEVICE_DETAILS


@pytest.mark.asyncio
async def test_async_fetch_vpn_connections() -> None:
    """VPN connections return None when unavailable or unmapped, dict on success."""
    client = _make_network_client()
    assert (
        await async_fetch_vpn_connections(
            network_client=client, site_id="s1", legacy_site_name=None
        )
        is None
    )

    client.vpn_clients.list_vpn_connections.return_value = [
        {"network_id": "n1", "name": "WG"}
    ]
    assert await async_fetch_vpn_connections(
        network_client=client, site_id="s1", legacy_site_name="default"
    ) == {"n1": {"network_id": "n1", "name": "WG"}}

    client.vpn_clients.list_vpn_connections.side_effect = RuntimeError("boom")
    assert (
        await async_fetch_vpn_connections(
            network_client=client, site_id="s1", legacy_site_name="default"
        )
        is None
    )


@pytest.mark.asyncio
async def test_async_fetch_site_v1_data_fallback_and_retry() -> None:
    """v1 fetch retries clients once after a devices 500 with legacy site name."""
    client = _make_network_client()
    client.devices.get_all.side_effect = UniFiResponseError(
        "err", status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )
    client.clients.get_all.side_effect = [
        UniFiTimeoutError("first"),
        [{"id": "c1"}],
    ]

    result = await async_fetch_site_v1_data(
        network_client=client, site_id="s1", legacy_site_name="default"
    )
    assert isinstance(result.v1_devices_error, UniFiResponseError)
    assert result.clients_models == [{"id": "c1"}]
    assert client.clients.get_all.await_count == 2

    # Without legacy_site_name, HTTP 500 propagates directly.
    client.devices.get_all.side_effect = UniFiResponseError(
        "err", status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )
    client.clients.get_all.side_effect = None
    with pytest.raises(UniFiResponseError):
        await async_fetch_site_v1_data(
            network_client=client, site_id="s1", legacy_site_name=None
        )

    # When devices succeed, a clients error propagates without retrying.
    client.devices.get_all.side_effect = None
    client.devices.get_all.return_value = [{"id": "d1"}]
    client.clients.get_all.side_effect = UniFiTimeoutError("clients fail")
    with pytest.raises(UniFiTimeoutError):
        await async_fetch_site_v1_data(
            network_client=client, site_id="s1", legacy_site_name="default"
        )


@pytest.mark.asyncio
async def test_async_fetch_site_legacy_devices() -> None:
    """Legacy fetch consumes sequence numbers only when a classic name exists."""
    client = _make_network_client()
    seq_calls = 0

    def next_seq() -> int:
        nonlocal seq_calls
        seq_calls += 1
        return seq_calls

    skipped = await async_fetch_site_legacy_devices(
        network_client=client,
        site_id="s1",
        legacy_site_name=None,
        next_wan_seq=next_seq,
    )
    assert (skipped.devices, skipped.failed, skipped.seq) == ([], False, 0)
    assert seq_calls == 0

    client.devices.get_legacy_site_devices.side_effect = RuntimeError("down")
    soft_fail = await async_fetch_site_legacy_devices(
        network_client=client,
        site_id="s1",
        legacy_site_name="default",
        next_wan_seq=next_seq,
    )
    assert soft_fail.failed is True
    assert soft_fail.seq == 1
    assert isinstance(soft_fail.error, RuntimeError)


@pytest.mark.asyncio
async def test_async_process_device_reuse_and_auth() -> None:
    """Per-device stats reuse previous data up to MAX_STATS_REUSE_POLLS."""
    client = _make_network_client()
    failures: dict[str, int] = {}
    reused: set[str] = set()
    previous = {"s1": {"d1": {"cpuUtilizationPct": 5.0}}}
    device = {"id": "d1", "name": "Switch", "mac": "aa:bb:cc:dd:ee:ff"}

    client.devices.get_statistics.side_effect = UniFiTimeoutError("timeout")
    for attempt in range(1, MAX_STATS_REUSE_POLLS + 1):
        reused.clear()
        _, _, stats = await async_process_device(
            network_client=client,
            get_site=lambda _: {"internalReference": "default"},
            site_id="s1",
            device_dict=device,
            clients=[{"id": "c1", "uplinkDeviceId": "d1"}],
            legacy_site_name=None,
            legacy_device=None,
            clients_by_uplink=None,
            previous_stats_by_site=previous,
            stats_failures=failures,
            reused_stats=reused,
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
        )
        assert stats == {"cpuUtilizationPct": 5.0}
        assert "d1" in reused
        assert failures["d1"] == attempt

    # Exceeding MAX_STATS_REUSE_POLLS drops stale stats.
    reused.clear()
    _, _, dropped = await async_process_device(
        network_client=client,
        get_site=lambda _: {"internalReference": "default"},
        site_id="s1",
        device_dict=device,
        clients=[],
        legacy_site_name=None,
        legacy_device=None,
        clients_by_uplink=None,
        previous_stats_by_site=previous,
        stats_failures=failures,
        reused_stats=reused,
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )
    assert dropped == {}
    assert "d1" not in reused

    # Unsupported response clears failure count without raising.
    client.devices.get_statistics.side_effect = UniFiNotFoundError("gone")
    _, _, unsupported = await async_process_device(
        network_client=client,
        get_site=lambda _: None,
        site_id="s1",
        device_dict=device,
        clients=[],
        legacy_site_name="default",
        legacy_device=None,
        clients_by_uplink={},
        previous_stats_by_site=previous,
        stats_failures=failures,
        reused_stats=reused,
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )
    assert unsupported == {}
    assert "d1" not in failures

    # Authentication error propagates so reauth starts.
    client.devices.get_statistics.side_effect = UniFiAuthenticationError("unauth")
    with pytest.raises(UniFiAuthenticationError):
        await async_process_device(
            network_client=client,
            get_site=lambda _: None,
            site_id="s1",
            device_dict=device,
            clients=[],
            legacy_site_name="default",
            legacy_device=None,
            clients_by_uplink={},
            previous_stats_by_site=previous,
            stats_failures=failures,
            reused_stats=reused,
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
        )


@pytest.mark.asyncio
async def test_async_process_device_client_scan_and_legacy_metrics() -> None:
    """Stats merge port metrics, legacy system stats, and scanned clients."""
    client = _make_network_client()
    client.devices.get_statistics.return_value = {"uptimeSec": 10}

    _, _, stats = await async_process_device(
        network_client=client,
        get_site=MagicMock(side_effect=RuntimeError("lookup failed")),
        site_id="s1",
        device_dict={"id": "d1", "mac": "aa:bb:cc:dd:ee:ff"},
        clients=[
            {"id": "c1", "uplinkDeviceId": "d1"},
            {"id": "c2", "uplinkDeviceId": "other"},
        ],
        legacy_site_name=None,
        legacy_device={
            "port_table": [
                {
                    "port_idx": 1,
                    "rx_bytes": 100,
                    "tx_bytes": 200,
                    "port_poe": True,
                    "poe_power": "4.5",
                }
            ],
            "total_used_power": "4.5",
            "system-stats": {"cpu": "11.0", "mem": "22.0", "uptime": 99},
        },
        clients_by_uplink=None,
        previous_stats_by_site={},
        stats_failures={},
        reused_stats=set(),
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )
    client.devices.get_port_metrics.assert_not_awaited()
    assert stats["port_bytes"] == {1: {"rx_bytes": 100, "tx_bytes": 200}}
    assert stats["poe_ports"] == {1: 4.5}
    assert stats["poe_total_w"] == 4.5
    assert stats["cpu_utilization_pct"] == 11.0
    assert stats["memory_utilization_pct"] == 22.0
    assert stats["uptimeSec"] == 10
    assert stats["clients"] == [{"id": "c1", "uplinkDeviceId": "d1"}]
    assert stats["id"] == "d1"


@pytest.mark.asyncio
async def test_async_process_device_parses_port_metrics_from_legacy_record() -> None:
    """Port bytes, PoE and total come from legacy_device without an extra request."""
    client = _make_network_client()
    client.devices.get_statistics.return_value = {"cpuUtilizationPct": 20.0}

    _, _, stats = await async_process_device(
        network_client=client,
        get_site=lambda _: None,
        site_id="s1",
        device_dict={"id": "d1", "mac": "aa:bb:cc:dd:ee:ff"},
        clients=[],
        legacy_site_name="default",
        legacy_device={
            "port_table": [
                {
                    "port_idx": 1,
                    "rx_bytes": 1234,
                    "tx_bytes": 5678,
                    "port_poe": True,
                    "poe_power": "7.25",
                },
                {
                    "port_idx": 2,
                    "rx_bytes": 10,
                    "tx_bytes": 20,
                    "port_poe": False,
                    "poe_power": "0.00",
                },
            ],
            "total_used_power": "9.5",
        },
        clients_by_uplink={},
        previous_stats_by_site={},
        stats_failures={},
        reused_stats=set(),
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )

    client.devices.get_port_metrics.assert_not_awaited()
    assert stats["port_bytes"] == {
        1: {"rx_bytes": 1234, "tx_bytes": 5678},
        2: {"rx_bytes": 10, "tx_bytes": 20},
    }
    assert stats["poe_ports"] == {1: 7.25}
    assert stats["poe_total_w"] == 9.5
    assert stats["cpuUtilizationPct"] == 20.0


@pytest.mark.asyncio
async def test_async_process_device_absorbs_parse_port_metrics_error() -> None:
    """A malformed legacy record costs only port metrics and makes no request."""
    client = _make_network_client()
    client.devices.get_statistics.return_value = {"cpuUtilizationPct": 17.5}

    _, _, stats = await async_process_device(
        network_client=client,
        get_site=lambda _: None,
        site_id="s1",
        device_dict={"id": "d1", "mac": "aa:bb:cc:dd:ee:ff"},
        clients=[],
        legacy_site_name="default",
        legacy_device={"port_table": [{"port_idx": float("inf")}]},
        clients_by_uplink={},
        previous_stats_by_site={},
        stats_failures={},
        reused_stats=set(),
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )

    client.devices.get_port_metrics.assert_not_awaited()
    assert stats["cpuUtilizationPct"] == 17.5
    assert "port_bytes" not in stats
    assert "poe_ports" not in stats


@pytest.mark.asyncio
async def test_async_process_site_fetches_port_metrics_only_for_missing_device() -> (
    None
):
    """Only devices missing from /stat/device trigger a per-device port read."""
    client = _make_network_client()
    present_mac = "aa:bb:cc:dd:ee:01"
    missing_mac = "aa:bb:cc:dd:ee:02"
    client.devices.get_all.return_value = [
        {"id": "d1", "name": "Present", "macAddress": present_mac},
        {"id": "d2", "name": "Missing", "macAddress": missing_mac},
    ]
    client.devices.get_legacy_site_devices.return_value = [
        {
            "mac": present_mac,
            "port_table": [
                {
                    "port_idx": 1,
                    "rx_bytes": 50,
                    "tx_bytes": 75,
                    "port_poe": True,
                    "poe_power": "3.0",
                }
            ],
            "total_used_power": "3.0",
        }
    ]
    client.devices.get_statistics.return_value = {"cpuUtilizationPct": 10.0}

    async def _process_device(
        site_id: str,
        device: dict[str, object],
        clients: list[dict[str, object]],
        *,
        legacy_site_name: str | None = None,
        legacy_device: dict[str, object] | None = None,
        clients_by_uplink: dict[str, list[dict[str, object]]] | None = None,
    ) -> tuple[str, dict[str, object], dict[str, object]]:
        return await async_process_device(
            network_client=client,
            get_site=lambda _: None,
            site_id=site_id,
            device_dict=device,
            clients=clients,
            legacy_site_name=legacy_site_name,
            legacy_device=legacy_device,
            clients_by_uplink=clients_by_uplink,
            previous_stats_by_site={},
            stats_failures={},
            reused_stats=set(),
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
        )

    async def _fetch_details(
        _site_id: str, device: dict[str, object], _source: str
    ) -> tuple[str, dict[str, object] | None, object]:
        return str(device["id"]), None, None

    result = await _run_process_site(
        client,
        process_device=_process_device,
        fetch_device_details=_fetch_details,
    )

    client.devices.get_port_metrics.assert_awaited_once_with("default", missing_mac)
    assert result.stats["d1"]["port_bytes"] == {1: {"rx_bytes": 50, "tx_bytes": 75}}
    assert result.stats["d1"]["poe_total_w"] == 3.0


@pytest.mark.asyncio
async def test_async_fetch_device_details_success_and_error() -> None:
    """Device details fetch populates radio/port records and marks failures."""
    client = _make_network_client()
    model = MagicMock()
    model.model_dump.return_value = {
        "interfaces": {
            "radios": [{"band": "ng", "channel": 6}],
            "ports": [{"idx": 1, "state": "UP"}],
        }
    }
    client.devices.get.return_value = model
    last_attempts: dict[tuple[str, str], float] = {}
    semaphore = asyncio.Semaphore(2)
    device = {"id": "d1", "features": ["accessPoint", "switching"]}

    dev_id, radio, ports = await async_fetch_device_details(
        network_client=client,
        site_id="s1",
        device=device,
        source="v1",
        radio_details_by_site={},
        port_details_by_site={},
        aliases={},
        last_attempts=last_attempts,
        details_semaphore=semaphore,
        normalize_mac=_normalize_mac,
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
        monotonic=lambda: 100.0,
    )
    assert dev_id == "d1"
    assert radio is not None
    assert radio["available"] is True
    assert ports is not None
    assert ports["available"] is True
    assert last_attempts[("s1", "d1")] == 100.0

    # Immediate repeat call is throttled and reuses cached records.
    _, cached_radio, cached_ports = await async_fetch_device_details(
        network_client=client,
        site_id="s1",
        device=device,
        source="v1",
        radio_details_by_site={"s1": {"d1": radio}},
        port_details_by_site={"s1": {"d1": ports}},
        aliases={},
        last_attempts=last_attempts,
        details_semaphore=semaphore,
        normalize_mac=_normalize_mac,
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
        monotonic=lambda: 101.0,
    )
    assert cached_radio == radio
    assert cached_ports == ports
    assert client.devices.get.await_count == 1

    # Auth error propagates unless unsupported.
    client.devices.get.side_effect = UniFiAuthenticationError("unauth")
    with pytest.raises(UniFiAuthenticationError):
        await async_fetch_device_details(
            network_client=client,
            site_id="s1",
            device=device,
            source="v1",
            radio_details_by_site={"s1": {"d1": radio}},
            port_details_by_site={"s1": {"d1": ports}},
            aliases={},
            last_attempts={},
            details_semaphore=semaphore,
            normalize_mac=_normalize_mac,
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
            monotonic=lambda: 500.0,
        )

    # Non-auth failure marks cached radio/port records unavailable.
    client.devices.get.side_effect = UniFiTimeoutError("timeout")
    _, failed_radio, failed_ports = await async_fetch_device_details(
        network_client=client,
        site_id="s1",
        device=device,
        source="v1",
        radio_details_by_site={"s1": {"d1": radio}},
        port_details_by_site={"s1": {"d1": ports}},
        aliases={},
        last_attempts={},
        details_semaphore=semaphore,
        normalize_mac=_normalize_mac,
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
        monotonic=lambda: 500.0,
    )
    assert failed_radio is not None
    assert failed_radio["available"] is False
    assert failed_ports is not None
    assert failed_ports["available"] is False


@pytest.mark.asyncio
async def test_async_process_site_v1_empty_legacy_marks_unverified() -> None:
    """Empty legacy response on healthy v1 poll marks legacy MACs unverified."""
    client = _make_network_client()
    client.devices.get_all.return_value = [
        {"id": "d1", "macAddress": "AA:BB:CC:DD:EE:FF"}
    ]
    client.clients.get_all.return_value = [{"id": "c1", "uplinkDeviceId": "d1"}]
    client.devices.get_legacy_site_devices.return_value = []
    fallback_sites = {"s1"}
    wan_failures = {"s1": 2}
    reused_calls: list[str] = []

    result = await _run_process_site(
        client,
        next_wan_seq=lambda: 7,
        legacy_fallback_sites=fallback_sites,
        legacy_wan_failures=wan_failures,
        reuse_previous_wans=lambda sid, _: reused_calls.append(sid),
        process_device=AsyncMock(
            return_value=("d1", {"id": "d1", "macAddress": "AA:BB:CC:DD:EE:FF"}, {})
        ),
        fetch_device_details=AsyncMock(return_value=("d1", None, None)),
    )
    assert result.source == "v1"
    assert result.legacy_macs == LEGACY_UNVERIFIED
    assert "s1" not in fallback_sites
    assert "s1" not in wan_failures
    assert reused_calls == []
    # Non-gateway device does not trigger v2 speedtest history polling.
    client.speedtest.get_history.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_process_site_id_less_device_publishes_no_wan_interfaces() -> None:
    """A device without an id is never keyed into the published WAN interfaces."""
    client = _make_network_client()
    client.devices.get_all.return_value = [
        {"macAddress": "aa:bb:cc:dd:ee:01"},
        {"id": "gw", "macAddress": "aa:bb:cc:dd:ee:02"},
    ]
    client.devices.get_legacy_site_devices.return_value = [
        {"_id": "leg1", "mac": "aa:bb:cc:dd:ee:01", "wan1": {"ifname": "eth7"}},
        {"_id": "leg2", "mac": "aa:bb:cc:dd:ee:02", "wan1": {"ifname": "eth8"}},
    ]

    result = await _run_process_site(
        client,
        process_device=AsyncMock(return_value=("gw", {"id": "gw"}, {})),
        fetch_device_details=AsyncMock(return_value=("gw", None, None)),
    )

    assert result.wan_interfaces == {"gw": {"WAN1": "eth8"}}


@pytest.mark.asyncio
async def test_async_process_site_v1_500_empty_legacy_raises() -> None:
    """Empty legacy list on v1 HTTP 500 re-raises v1 error instead of wiping data."""
    client = _make_network_client()
    client.devices.get_all.side_effect = UniFiResponseError("500", status_code=500)
    client.devices.get_legacy_site_devices.return_value = []

    with pytest.raises(UniFiResponseError):
        await _run_process_site(client, next_wan_seq=lambda: 8)


@pytest.mark.asyncio
async def test_async_process_site_v1_500_legacy_fallback_rewrites_aliases() -> None:
    """v1 HTTP 500 falls back to legacy devices and preserves aliased IDs."""
    client = _make_network_client()
    client.devices.get_all.side_effect = UniFiResponseError("500", status_code=500)
    client.devices.get_legacy_site_devices.return_value = [
        {"_id": "leg1", "mac": "AA:BB:CC:DD:EE:FF"}
    ]
    fallback_sites: set[str] = set()

    fallback_result = await _run_process_site(
        client,
        next_wan_seq=lambda: 9,
        aliases={"s1": {"aa:bb:cc:dd:ee:ff": "alias-d1"}},
        legacy_fallback_sites=fallback_sites,
        process_device=AsyncMock(return_value=("alias-d1", {"id": "alias-d1"}, {})),
        fetch_device_details=AsyncMock(return_value=("alias-d1", None, None)),
    )
    assert fallback_result.source == "legacy"
    assert fallback_result.device_macs == {"alias-d1": "aa:bb:cc:dd:ee:ff"}
    assert "s1" in fallback_sites


@pytest.mark.asyncio
async def test_async_process_site_overlaps_v1_and_legacy_reads() -> None:
    """v1 devices, clients, and legacy site reads execute concurrently."""
    client = _make_network_client()
    all_entered = asyncio.Event()
    entered: set[str] = set()

    async def _enter(name: str, payload: list[dict[str, object]]) -> list[object]:
        entered.add(name)
        if len(entered) == 3:
            all_entered.set()
        await asyncio.wait_for(all_entered.wait(), timeout=2.0)
        return list(payload)

    async def _get_all_devices(_sid: str) -> list[object]:
        return await _enter(
            "devices", [{"id": "d1", "macAddress": "aa:bb:cc:dd:ee:ff"}]
        )

    async def _get_all_clients(_sid: str) -> list[object]:
        return await _enter("clients", [{"id": "c1", "uplinkDeviceId": "d1"}])

    async def _get_legacy(_name: str) -> list[object]:
        return await _enter("legacy", [{"_id": "leg1", "mac": "aa:bb:cc:dd:ee:ff"}])

    client.devices.get_all.side_effect = _get_all_devices
    client.clients.get_all.side_effect = _get_all_clients
    client.devices.get_legacy_site_devices.side_effect = _get_legacy

    result = await _run_process_site(
        client,
        process_device=AsyncMock(
            return_value=("d1", {"id": "d1", "macAddress": "aa:bb:cc:dd:ee:ff"}, {})
        ),
        fetch_device_details=AsyncMock(return_value=("d1", None, None)),
        semaphore=asyncio.Semaphore(3),
    )
    assert entered == {"devices", "clients", "legacy"}
    assert result.source == "v1"


@pytest.mark.asyncio
async def test_async_fetch_site_legacy_sequences_wan_after_permit() -> None:
    """WAN sequence number is allocated only after acquiring the read permit."""
    client = _make_network_client()
    sem = asyncio.Semaphore(1)
    seq = 0

    def _next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    client.devices.get_legacy_site_devices = AsyncMock(return_value=[])
    await sem.acquire()
    fetch_task = asyncio.create_task(
        async_fetch_site_legacy_devices(
            network_client=client,
            site_id="s1",
            legacy_site_name="default",
            next_wan_seq=_next_seq,
            semaphore=sem,
        )
    )
    await asyncio.sleep(0)
    assert seq == 0
    # A concurrent fast-poll takes seq=1 while legacy fetch waits for a permit.
    fast_poll_seq = _next_seq()
    assert fast_poll_seq == 1
    sem.release()
    legacy_result = await fetch_task
    assert legacy_result.seq == 2
    assert legacy_result.seq > fast_poll_seq


@pytest.mark.asyncio
async def test_async_process_site_v1_500_legacy_error_raises_v1_error() -> None:
    """v1 HTTP 500 combined with legacy failure re-raises the original v1 error."""
    client = _make_network_client()
    v1_500 = UniFiResponseError("500", status_code=HTTPStatus.INTERNAL_SERVER_ERROR)
    legacy_err = RuntimeError("legacy down")
    client.devices.get_all.side_effect = v1_500
    client.devices.get_legacy_site_devices.side_effect = legacy_err

    with pytest.raises(UniFiResponseError) as exc_info:
        await _run_process_site(client)
    assert exc_info.value is v1_500
    assert exc_info.value.__cause__ is legacy_err


@pytest.mark.asyncio
async def test_async_process_site_v1_403_cancels_and_drains_legacy() -> None:
    """When v1 fails with 403 while legacy is in flight, legacy drains cleanly."""
    client = _make_network_client()
    legacy_started = asyncio.Event()
    legacy_drained = False

    async def _slow_legacy(_name: str) -> list[dict[str, object]]:
        nonlocal legacy_drained
        legacy_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            legacy_drained = True
        return []

    async def _fail_403(_sid: str) -> list[object]:
        await legacy_started.wait()
        err = UniFiResponseError("Forbidden", status_code=HTTPStatus.FORBIDDEN)
        raise err

    client.devices.get_all.side_effect = _fail_403
    client.devices.get_legacy_site_devices.side_effect = _slow_legacy

    with pytest.raises(UniFiResponseError) as forbidden_info:
        await _run_process_site(client, next_wan_seq=lambda: 2)
    assert forbidden_info.value.status_code == HTTPStatus.FORBIDDEN
    assert legacy_drained is True


@pytest.mark.asyncio
async def test_async_process_site_overlaps_speedtest_with_telemetry_and_details() -> (
    None
):
    """Speedtest history overlaps stats/port metrics/details and reconciles after."""
    client = _make_network_client()
    gw_mac = "aa:bb:cc:dd:ee:01"
    gw_v1: dict[str, object] = {
        "id": "gw1",
        "name": "Gateway",
        "macAddress": gw_mac,
        "model": "UDM-Pro",
        "features": ["accessPoint"],
        "wans": [{"name": "WAN1"}],
        "active_wan": {"id": "WAN1"},
    }
    gw_legacy: dict[str, object] = {
        "_id": "leg-gw1",
        "mac": gw_mac,
        "type": "udm",
        "speedtest-status": {
            "xput_download": 900.0,
            "xput_upload": 450.0,
            "latency": 5,
            "rundate": 1_700_000_000,
        },
    }
    v2_record = {
        "wan_networkgroup": "WAN",
        "interface_name": "eth8",
        "download_mbps": 910.0,
        "upload_mbps": 460.0,
        "latency_ms": 4.0,
        "timestamp": 1_700_000_100,
    }
    client.devices.get_all.return_value = [dict(gw_v1)]
    client.clients.get_all.return_value = []
    client.devices.get_legacy_site_devices.return_value = [dict(gw_legacy)]

    all_three = asyncio.Event()
    entered: set[str] = set()
    seen_speedtest_mid_wave: list[bool] = []

    async def _barrier(name: str) -> None:
        entered.add(name)
        if len(entered) == 3:
            all_three.set()
        await asyncio.wait_for(all_three.wait(), timeout=2.0)

    async def _get_history(_site: str) -> list[dict[str, object]]:
        await _barrier("speedtest")
        return [v2_record]

    async def _get_stats(_sid: str, *, device_id: str) -> dict[str, object]:
        assert device_id == "gw1"
        await _barrier("stats")
        return {"cpuUtilizationPct": 12.0}

    async def _get_details(_sid: str, _did: str) -> MagicMock:
        await _barrier("details")
        model = MagicMock()
        model.model_dump.return_value = {"interfaces": {"radios": []}}
        return model

    client.speedtest.get_history.side_effect = _get_history
    client.devices.get_statistics.side_effect = _get_stats
    client.devices.get.side_effect = _get_details

    sem = asyncio.Semaphore(6)
    details_sem = asyncio.Semaphore(4)
    speedtest = DeviceSpeedtestHelper()

    async def _process_device(
        site_id: str,
        device: dict[str, object],
        clients: list[dict[str, object]],
        *,
        legacy_site_name: str | None = None,
        legacy_device: dict[str, object] | None = None,
        clients_by_uplink: dict[str, list[dict[str, object]]] | None = None,
    ) -> tuple[str, dict[str, object], dict[str, object]]:
        seen_speedtest_mid_wave.append("speedtest" in device)
        return await async_process_device(
            network_client=client,
            get_site=lambda _: None,
            site_id=site_id,
            device_dict=device,
            clients=clients,
            legacy_site_name=legacy_site_name,
            legacy_device=legacy_device,
            clients_by_uplink=clients_by_uplink,
            previous_stats_by_site={},
            stats_failures={},
            reused_stats=set(),
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
            semaphore=sem,
        )

    async def _fetch_details(
        site_id: str, device: dict[str, object], source: str
    ) -> tuple[str, dict[str, object] | None, object]:
        seen_speedtest_mid_wave.append("speedtest" in device)
        return await async_fetch_device_details(
            network_client=client,
            site_id=site_id,
            device=device,
            source="v1" if source == "v1" else "legacy",
            radio_details_by_site={},
            port_details_by_site={},
            aliases={},
            last_attempts={},
            details_semaphore=details_sem,
            normalize_mac=_normalize_mac,
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
            monotonic=lambda: 100.0,
            semaphore=sem,
        )

    result = await _run_process_site(
        client,
        speedtest=speedtest,
        process_device=_process_device,
        fetch_device_details=_fetch_details,
        semaphore=sem,
    )

    assert entered == {"speedtest", "stats", "details"}
    client.devices.get_port_metrics.assert_not_awaited()
    # Neither device stats nor details saw a mid-wave speedtest mutation.
    assert seen_speedtest_mid_wave == [False, False]
    assert "speedtest" in result.devices["gw1"]
    assert "speedtest_by_wan" in result.devices["gw1"]


@pytest.mark.asyncio
async def test_speedtest_v2_latch_is_monotonic_under_concurrent_sites() -> None:
    """A 404/405 latch to False is never flipped back to True by an in-flight site."""
    helper = DeviceSpeedtestHelper()
    client = _make_network_client()
    both_entered = asyncio.Event()
    latched_false = asyncio.Event()
    entered: list[str] = []

    async def _get_history(site_name: str) -> list[dict[str, object]]:
        entered.append(site_name)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        if site_name == "site_a":
            err = UniFiResponseError("Not Found", status_code=HTTPStatus.NOT_FOUND)
            raise err
        await asyncio.wait_for(latched_false.wait(), timeout=2.0)
        return [{"interface_name": "WAN1", "download_mbps": 100.0}]

    client.speedtest.get_history.side_effect = _get_history

    async def _run_site_a() -> list[object] | None:
        res = await helper.async_fetch_v2_history(client, "sa", "site_a")
        latched_false.set()
        return res

    res_a, res_b = await asyncio.gather(
        _run_site_a(),
        helper.async_fetch_v2_history(client, "sb", "site_b"),
    )
    assert res_a is None
    assert res_b == [{"interface_name": "WAN1", "download_mbps": 100.0}]
    assert helper.v2_supported is False


@pytest.mark.asyncio
async def test_async_process_device_overlaps_stats_and_port_metrics() -> None:
    """get_statistics and get_port_metrics overlap; v1 stats win and auth propagates."""
    client = _make_network_client()
    both_entered = asyncio.Event()
    port_metrics_done = asyncio.Event()
    entered: set[str] = set()

    async def _stats(_sid: str, *, device_id: str) -> dict[str, object]:
        assert device_id == "d1"
        entered.add("stats")
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        # Finish port_metrics first to prove v1 precedence is order-independent.
        await asyncio.wait_for(port_metrics_done.wait(), timeout=2.0)
        return {
            "cpuUtilizationPct": 25.0,
            "memoryUtilizationPct": 40.0,
            "uptimeSec": 100,
        }

    async def _ports(_site: str, _mac: str) -> object:
        entered.add("port_metrics")
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        port_metrics_done.set()
        return SimpleNamespace(
            port_bytes={1: SimpleNamespace(rx_bytes=10, tx_bytes=20)},
            poe_ports={1: 5.0},
            poe_total_w=5.0,
            cpu_utilization_pct=99.0,
            memory_utilization_pct=88.0,
            uptime_sec=999,
        )

    client.devices.get_statistics.side_effect = _stats
    client.devices.get_port_metrics.side_effect = _ports

    _, _, stats = await async_process_device(
        network_client=client,
        get_site=lambda _: None,
        site_id="s1",
        device_dict={"id": "d1", "mac": "aa:bb:cc:dd:ee:ff"},
        clients=[],
        legacy_site_name="default",
        legacy_device=None,
        clients_by_uplink={},
        previous_stats_by_site={},
        stats_failures={},
        reused_stats=set(),
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
        semaphore=asyncio.Semaphore(2),
    )
    assert entered == {"stats", "port_metrics"}
    assert stats["cpuUtilizationPct"] == 25.0
    assert stats["memoryUtilizationPct"] == 40.0
    assert stats["uptimeSec"] == 100
    assert "cpu_utilization_pct" not in stats
    assert "memory_utilization_pct" not in stats
    assert "uptime_sec" not in stats
    assert stats["poe_total_w"] == 5.0

    # Port metrics failure is absorbed without affecting v1 stats.
    client.devices.get_statistics = AsyncMock(return_value={"cpuUtilizationPct": 15.0})
    client.devices.get_port_metrics = AsyncMock(side_effect=RuntimeError("boom"))
    _, _, absorbed = await async_process_device(
        network_client=client,
        get_site=lambda _: None,
        site_id="s1",
        device_dict={"id": "d1", "mac": "aa:bb:cc:dd:ee:ff"},
        clients=[],
        legacy_site_name="default",
        legacy_device=None,
        clients_by_uplink={},
        previous_stats_by_site={},
        stats_failures={},
        reused_stats=set(),
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )
    assert absorbed["cpuUtilizationPct"] == 15.0

    # Auth error from get_statistics cancels and drains in-flight get_port_metrics.
    port_started = asyncio.Event()
    port_drained = False

    async def _slow_ports(_site: str, _mac: str) -> object:
        nonlocal port_drained
        port_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            port_drained = True
        return None

    async def _auth_fail(_sid: str, *, device_id: str) -> dict[str, object]:
        assert device_id == "d1"
        await port_started.wait()
        err = UniFiAuthenticationError("revoked")
        raise err

    client.devices.get_statistics.side_effect = _auth_fail
    client.devices.get_port_metrics.side_effect = _slow_ports

    with pytest.raises(UniFiAuthenticationError):
        await async_process_device(
            network_client=client,
            get_site=lambda _: None,
            site_id="s1",
            device_dict={"id": "d1", "mac": "aa:bb:cc:dd:ee:ff"},
            clients=[],
            legacy_site_name="default",
            legacy_device=None,
            clients_by_uplink={},
            previous_stats_by_site={},
            stats_failures={},
            reused_stats=set(),
            model_to_dict=_model_to_dict,
            is_unsupported_response=_is_unsupported,
        )
    assert port_drained is True


@pytest.mark.asyncio
async def test_async_gather_settled_drains_on_error_and_cancellation() -> None:
    """async_gather_settled drains sibling tasks on both errors and cancellation."""
    assert await async_gather_settled([]) == []

    # Task 0 pending while task 1 raises: task 0 is drained and task 1's error wins.
    t0_started = asyncio.Event()
    t0_drained = False

    async def _pending_sibling() -> str:
        nonlocal t0_drained
        t0_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            t0_drained = True
        return "never"

    async def _failing_sibling() -> str:
        await t0_started.wait()
        err = ValueError("boom")
        raise err

    with pytest.raises(ValueError, match="boom"):
        await async_gather_settled((_pending_sibling(), _failing_sibling()))
    assert t0_drained is True

    # Outer cancellation drains inner tasks under both return_exceptions modes.
    for return_exceptions in (False, True):
        started = asyncio.Event()
        drained = False

        async def _inner(ev: asyncio.Event = started) -> None:
            nonlocal drained
            ev.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                drained = True

        outer = asyncio.create_task(
            async_gather_settled((_inner(),), return_exceptions=return_exceptions)
        )
        await started.wait()
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert drained is True
