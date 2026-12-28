# Copyright 2026 UniFi Insights contributors
"""Unit tests for device_fetch module helpers and seams."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from http import HTTPStatus
from types import SimpleNamespace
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
    return client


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
        v1_devices_error=None,
    )
    assert (skipped.devices, skipped.failed, skipped.seq) == ([], False, 0)
    assert seq_calls == 0

    client.devices.get_legacy_site_devices.side_effect = RuntimeError("down")
    soft_fail = await async_fetch_site_legacy_devices(
        network_client=client,
        site_id="s1",
        legacy_site_name="default",
        next_wan_seq=next_seq,
        v1_devices_error=None,
    )
    assert soft_fail.failed is True
    assert soft_fail.seq == 1

    v1_err = UniFiResponseError("500", status_code=500)
    with pytest.raises(UniFiResponseError) as exc_info:
        await async_fetch_site_legacy_devices(
            network_client=client,
            site_id="s1",
            legacy_site_name="default",
            next_wan_seq=next_seq,
            v1_devices_error=v1_err,
        )
    assert exc_info.value is v1_err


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
    client.devices.get_port_metrics.return_value = SimpleNamespace(
        port_bytes={1: SimpleNamespace(rx_bytes=100, tx_bytes=200)},
        poe_ports={1: 4.5},
        poe_total_w=4.5,
        cpu_utilization_pct=11.0,
        memory_utilization_pct=22.0,
        uptime_sec=99,
    )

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
        legacy_device={"system-stats": {"cpu": "55.0"}},
        clients_by_uplink=None,
        previous_stats_by_site={},
        stats_failures={},
        reused_stats=set(),
        model_to_dict=_model_to_dict,
        is_unsupported_response=_is_unsupported,
    )
    assert stats["port_bytes"] == {1: {"rx_bytes": 100, "tx_bytes": 200}}
    assert stats["poe_ports"] == {1: 4.5}
    assert stats["poe_total_w"] == 4.5
    assert stats["cpu_utilization_pct"] == 11.0
    assert stats["memory_utilization_pct"] == 22.0
    assert stats["uptimeSec"] == 10
    assert stats["clients"] == [{"id": "c1", "uplinkDeviceId": "d1"}]
    assert stats["id"] == "d1"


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
async def test_async_process_site_v1_legacy_unverified_and_fallback() -> None:
    """async_process_site handles empty legacy list and v1-to-legacy transitions."""
    client = _make_network_client()
    client.devices.get_all.return_value = [
        {"id": "d1", "macAddress": "AA:BB:CC:DD:EE:FF"}
    ]
    client.clients.get_all.return_value = [{"id": "c1", "uplinkDeviceId": "d1"}]
    client.devices.get_legacy_site_devices.return_value = []
    speedtest = MagicMock()
    speedtest.async_reconcile_site_gateways = AsyncMock()
    fallback_sites = {"s1"}
    wan_failures = {"s1": 2}
    reused_calls: list[str] = []

    result = await async_process_site(
        network_client=client,
        site_id="s1",
        legacy_site_name="default",
        device_legacy_seqs={},
        next_wan_seq=lambda: 7,
        aliases={},
        legacy_fallback_sites=fallback_sites,
        legacy_wan_failures=wan_failures,
        reuse_previous_wans=lambda sid, _: reused_calls.append(sid),
        speedtest=speedtest,
        legacy_enricher=_make_enricher(),
        process_device=AsyncMock(
            return_value=("d1", {"id": "d1", "macAddress": "AA:BB:CC:DD:EE:FF"}, {})
        ),
        fetch_device_details=AsyncMock(return_value=("d1", None, None)),
        model_to_dict=_model_to_dict,
    )
    assert result.source == "v1"
    assert result.legacy_macs == LEGACY_UNVERIFIED
    assert "s1" not in fallback_sites
    assert "s1" not in wan_failures
    assert reused_calls == []
    speedtest.async_reconcile_site_gateways.assert_awaited_once()

    # Empty legacy list on v1 500 re-raises v1 error rather than wiping devices.
    client.devices.get_all.side_effect = UniFiResponseError("500", status_code=500)
    with pytest.raises(UniFiResponseError):
        await async_process_site(
            network_client=client,
            site_id="s1",
            legacy_site_name="default",
            device_legacy_seqs={},
            next_wan_seq=lambda: 8,
            aliases={},
            legacy_fallback_sites=fallback_sites,
            legacy_wan_failures=wan_failures,
            reuse_previous_wans=lambda sid, _: reused_calls.append(sid),
            speedtest=speedtest,
            legacy_enricher=_make_enricher(),
            process_device=AsyncMock(),
            fetch_device_details=AsyncMock(),
            model_to_dict=_model_to_dict,
        )

    # Legacy fallback with devices rewrites aliased IDs and records fallback site.
    client.devices.get_legacy_site_devices.return_value = [
        {"_id": "leg1", "mac": "AA:BB:CC:DD:EE:FF"}
    ]
    fallback_result = await async_process_site(
        network_client=client,
        site_id="s1",
        legacy_site_name="default",
        device_legacy_seqs={},
        next_wan_seq=lambda: 9,
        aliases={"s1": {"aa:bb:cc:dd:ee:ff": "alias-d1"}},
        legacy_fallback_sites=fallback_sites,
        legacy_wan_failures=wan_failures,
        reuse_previous_wans=lambda sid, _: reused_calls.append(sid),
        speedtest=speedtest,
        legacy_enricher=_make_enricher(),
        process_device=AsyncMock(return_value=("alias-d1", {"id": "alias-d1"}, {})),
        fetch_device_details=AsyncMock(return_value=("alias-d1", None, None)),
        model_to_dict=_model_to_dict,
    )
    assert fallback_result.source == "legacy"
    assert fallback_result.device_macs == {"alias-d1": "aa:bb:cc:dd:ee:ff"}
    assert "s1" in fallback_sites
