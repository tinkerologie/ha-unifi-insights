# Copyright 2026 UniFi Insights contributors
"""Tests for local 5-second gateway WAN polling and active_wan_link (#597)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from unifi_official_api import (
    ConnectionType,
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiResponseError,
    UniFiTimeoutError,
    UniFiUnsupportedError,
)

from custom_components.unifi_insights.binary_sensor import async_setup_entry
from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONNECTION_TYPE_LOCAL,
    CONNECTION_TYPE_REMOTE,
    DOMAIN,
    SCAN_INTERVAL_GATEWAY_WAN,
)
from custom_components.unifi_insights.coordinators.config import (
    UnifiInsightsConfigCoordinator,
)
from custom_components.unifi_insights.coordinators.device import (
    UnifiInsightsDeviceCoordinator,
)
from custom_components.unifi_insights.coordinators.facade import (
    UnifiInsightsFacadeCoordinator,
)
from custom_components.unifi_insights.coordinators.gateway_wan_poll import (
    GatewayWanFastPoller,
    apply_gateway_wan_sample,
    discover_gateway_targets,
    merge_legacy_wan_fields,
    record_legacy_wan_seqs,
)
from custom_components.unifi_insights.data_transforms import (
    NETWORK_FACTS_KEY,
    active_wan_link_value,
    normalize_legacy_active_wan_link,
    normalize_legacy_uplink_rates,
)
from tests.fixtures.entities import EntityCollector

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _gateway_legacy_payload(
    *,
    rx_bytes_r: float = 125_000,
    tx_bytes_r: float = 25_000,
    uplink_ip: str = "203.0.113.10",
    uplink_up: bool = True,
    uplink_name: str = "wan1",
    wan1_up: bool = True,
    wan3_up: bool = True,
) -> dict[str, Any]:
    """Build a realistic Classic /stat/device/{mac} gateway sample."""
    return {
        "mac": "aa:bb:cc:dd:ee:01",
        "type": "udm",
        "uplink": {
            "rx_bytes-r": rx_bytes_r,
            "tx_bytes-r": tx_bytes_r,
            "ip": uplink_ip,
            "up": uplink_up,
            "name": uplink_name,
        },
        "wan1": {
            "up": wan1_up,
            "ip": "203.0.113.10",
            "ifname": "eth8",
            "name": "WAN1",
        },
        "wan3": {
            "up": wan3_up,
            "ip": "198.51.100.20",
            "ifname": "eth10",
            "name": "WAN3",
        },
        "last_wan_status": {
            "WAN": "ONLINE" if wan1_up else "OFFLINE",
            "WAN3": "ONLINE" if wan3_up else "OFFLINE",
        },
    }


def test_wan_link_and_uplink_rate_transforms() -> None:
    """Active uplink link state and uplink RX/TX rates parse strictly."""
    assert normalize_legacy_active_wan_link({"uplink": {"up": True}}) is True
    assert normalize_legacy_active_wan_link({"uplink": {"up": False}}) is False
    assert normalize_legacy_active_wan_link({"uplink": {"up": "yes"}}) is None
    assert normalize_legacy_active_wan_link({}) is None

    assert active_wan_link_value({"active_wan_link": False}) is False
    assert active_wan_link_value({"uplink": {"up": True}}) is True
    assert active_wan_link_value({}) is None

    assert normalize_legacy_uplink_rates(
        {"uplink": {"rx_bytes-r": 1000, "tx_bytes-r": 0}}
    ) == (1000, 0)
    assert normalize_legacy_uplink_rates(
        {"uplink": {"rx_bytes-r": True, "tx_bytes-r": -1}}
    ) == (None, None)
    assert normalize_legacy_uplink_rates({}) == (None, None)


def test_merge_legacy_wan_fields_and_discover_targets() -> None:
    """merge_legacy_wan_fields sets WAN fields; discover_gateway_targets finds GWs."""
    dev: dict[str, Any] = {
        "id": "gw-1",
        "macAddress": "AA:BB:CC:DD:EE:01",
        "features": ["gateway"],
    }
    rich_legacy = {
        **_gateway_legacy_payload(uplink_up=True),
        "ipv6": ["2001:db8::1"],
        "geo_info": {"WAN": {"isp_name": "FiberISP"}},
        "speedtest-status": {
            "xput_download": 900.0,
            "xput_upload": 450.0,
            "latency": 4,
            "rundate": 1_700_000_000,
        },
    }
    merge_legacy_wan_fields(dev, rich_legacy)
    assert dev["active_wan_link"] is True
    assert dev["wan_ip"] == "203.0.113.10"
    assert dev["wan_ipv6"] == "2001:db8::1"
    assert dev["wan_geo"]["WAN1"]["isp_name"] == "FiberISP"
    assert dev["speedtest"]["download_mbps"] == 900.0

    # Non-gateway device with no WAN fields stays untouched
    non_gw: dict[str, Any] = {"id": "ap-1", "features": ["accessPoint"]}
    merge_legacy_wan_fields(non_gw, {"type": "uap"})
    assert "wan_ip" not in non_gw
    assert "active_wan_link" not in non_gw

    snapshot: dict[str, Any] = {
        "devices": {
            "site-1": {
                "gw-1": dev,
                "sw-1": {
                    "id": "sw-1",
                    "macAddress": "aa:bb:cc:dd:ee:02",
                    "features": ["switching"],
                },
                "gw-no-mac": {"id": "gw-no-mac", "features": ["gateway"]},
                "bad": "not-a-mapping",
            },
            "bad-site": "not-a-mapping",
        }
    }
    targets = discover_gateway_targets(
        snapshot,
        lambda site_id: "default" if site_id == "site-1" else None,
    )
    assert len(targets) == 1
    assert targets[0].site_id == "site-1"
    assert targets[0].device_id == "gw-1"
    assert targets[0].legacy_site_name == "default"
    assert targets[0].mac == "aa:bb:cc:dd:ee:01"

    # Missing or blank classic site name skips the site (never sends raw v1 UUID)
    assert discover_gateway_targets(snapshot, lambda _s: None) == ()
    assert discover_gateway_targets(snapshot, lambda _s: "   ") == ()
    assert discover_gateway_targets({}, lambda _s: None) == ()


def test_apply_gateway_wan_sample_copy_on_write_and_failover() -> None:
    """apply_gateway_wan_sample tracks failover without mutating input."""
    initial_snapshot: dict[str, Any] = {
        "devices": {
            "site-1": {
                "gw-1": {
                    "id": "gw-1",
                    "macAddress": "aa:bb:cc:dd:ee:01",
                    "features": ["gateway"],
                    "state": "ONLINE",
                    "wan_ip": "203.0.113.10",
                    "wan_ipv6": "2606:4700:4700::1111",
                    "active_wan": {
                        "id": "wan1",
                        "display_name": "WAN1",
                        "match_source": "explicit",
                    },
                    "active_wan_link": True,
                }
            }
        },
        "stats": {
            "site-1": {
                "gw-1": {
                    "uplink": {"rxRateBps": 80_000, "txRateBps": 16_000},
                }
            }
        },
        "clients": {"site-1": {}},
        NETWORK_FACTS_KEY: {},
    }
    frozen_before = deepcopy(initial_snapshot)

    # Missing site / missing device / unusable sample return None
    assert (
        apply_gateway_wan_sample(
            {}, site_id="site-1", device_id="gw-1", legacy_device={}
        )
        is None
    )
    assert (
        apply_gateway_wan_sample(
            initial_snapshot, site_id="missing", device_id="gw-1", legacy_device={}
        )
        is None
    )
    assert (
        apply_gateway_wan_sample(
            {"devices": {"site-1": {"gw-1": "bad"}}},
            site_id="site-1",
            device_id="gw-1",
            legacy_device={},
        )
        is None
    )
    assert (
        apply_gateway_wan_sample(
            initial_snapshot, site_id="site-1", device_id="gw-1", legacy_device={}
        )
        is None
    )

    # Failover to WAN3 with live RX/TX bytes/s
    after_failover = apply_gateway_wan_sample(
        initial_snapshot,
        site_id="site-1",
        device_id="gw-1",
        legacy_device=_gateway_legacy_payload(
            rx_bytes_r=250_000,
            tx_bytes_r=50_000,
            uplink_ip="198.51.100.20",
            uplink_up=True,
            uplink_name="wan3",
            wan1_up=False,
            wan3_up=True,
        ),
    )
    assert initial_snapshot == frozen_before
    assert after_failover is not None
    gw = after_failover["devices"]["site-1"]["gw-1"]
    assert gw["active_wan"]["id"] == "WAN3"
    assert gw["wan_ip"] == "198.51.100.20"
    assert "wan_ipv6" not in gw
    assert gw["active_wan_link"] is True

    # Failover sample with IPv6 updates wan_ipv6 cleanly
    with_ipv6 = apply_gateway_wan_sample(
        after_failover,
        site_id="site-1",
        device_id="gw-1",
        legacy_device={
            **_gateway_legacy_payload(
                uplink_ip="198.51.100.20",
                uplink_name="wan3",
                wan1_up=False,
                wan3_up=True,
            ),
            "wan3": {
                "up": True,
                "ip": "198.51.100.20",
                "ipv6": ["2606:4700:4700::3333"],
                "ifname": "eth10",
                "name": "WAN3",
            },
        },
    )
    assert with_ipv6 is not None
    assert with_ipv6["devices"]["site-1"]["gw-1"]["wan_ipv6"] == "2606:4700:4700::3333"
    gw_facts = after_failover[NETWORK_FACTS_KEY]["site-1"].devices["gw-1"]
    assert gw_facts.rx_bps == pytest.approx(2_000_000.0)
    assert gw_facts.tx_bps == pytest.approx(400_000.0)

    # Same-WAN drop: active_wan stays WAN1 while active_wan_link becomes False
    after_drop = apply_gateway_wan_sample(
        after_failover,
        site_id="site-1",
        device_id="gw-1",
        legacy_device=_gateway_legacy_payload(
            rx_bytes_r=0,
            tx_bytes_r=0,
            uplink_ip="203.0.113.10",
            uplink_up=False,
            uplink_name="wan1",
            wan1_up=False,
            wan3_up=False,
        ),
    )
    assert after_drop is not None
    assert after_drop["devices"]["site-1"]["gw-1"]["active_wan"]["id"] == "WAN1"
    assert after_drop["devices"]["site-1"]["gw-1"]["active_wan_link"] is False

    # All WANs down with no uplink match clears stale active_wan
    after_cleared = apply_gateway_wan_sample(
        after_drop,
        site_id="site-1",
        device_id="gw-1",
        legacy_device={
            "uplink": {"up": False},
            "wan1": {"up": False},
            "wan3": {"up": False},
            "last_wan_status": {"WAN": "OFFLINE", "WAN3": "OFFLINE"},
        },
    )
    assert after_cleared is not None
    assert "active_wan" not in after_cleared["devices"]["site-1"]["gw-1"]

    # Failback to WAN1
    after_failback = apply_gateway_wan_sample(
        after_drop,
        site_id="site-1",
        device_id="gw-1",
        legacy_device=_gateway_legacy_payload(
            rx_bytes_r=500_000,
            tx_bytes_r=100_000,
            uplink_ip="203.0.113.10",
            uplink_up=True,
            uplink_name="wan1",
            wan1_up=True,
            wan3_up=True,
        ),
    )
    assert after_failback is not None
    gw_back = after_failback["devices"]["site-1"]["gw-1"]
    assert gw_back["active_wan"]["id"] == "WAN1"
    assert gw_back["wan_ip"] == "203.0.113.10"
    assert gw_back["active_wan_link"] is True

    # Missing/non-boolean uplink.up and missing ip clear stale values to None
    after_unknown = apply_gateway_wan_sample(
        after_failback,
        site_id="site-1",
        device_id="gw-1",
        legacy_device={"uplink": {"up": "not-a-bool"}},
    )
    assert after_unknown is not None
    assert "active_wan_link" not in after_unknown["devices"]["site-1"]["gw-1"]
    assert "wan_ip" not in after_unknown["devices"]["site-1"]["gw-1"]

    # Single-direction rate samples (rx-only and tx-only) work cleanly
    rx_only = apply_gateway_wan_sample(
        after_failback,
        site_id="site-1",
        device_id="gw-1",
        legacy_device={"uplink": {"rx_bytes-r": 12_500}},
    )
    assert rx_only is not None
    assert rx_only[NETWORK_FACTS_KEY]["site-1"].devices["gw-1"].rx_bps == pytest.approx(
        100_000.0
    )

    tx_only = apply_gateway_wan_sample(
        rx_only,
        site_id="site-1",
        device_id="gw-1",
        legacy_device={"uplink": {"tx_bytes-r": 6_250}},
    )
    assert tx_only is not None
    assert tx_only[NETWORK_FACTS_KEY]["site-1"].devices["gw-1"].tx_bps == pytest.approx(
        50_000.0
    )


async def test_gateway_wan_fast_poller_local_remote_backoff_and_shutdown(
    hass: HomeAssistant,
) -> None:
    """Fast poller runs only on local entries with gateways and cleans up."""
    # Remote entries stay permanently disabled
    remote_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_REMOTE},
    )
    remote_client = MagicMock()
    remote_poller = GatewayWanFastPoller(
        hass,
        remote_entry,
        remote_client,
        get_data=dict,
        publish_data=lambda _d: None,
    )
    assert remote_poller.is_disabled is True
    remote_poller.sync_from_snapshot(
        {
            "devices": {
                "site-1": {
                    "gw-1": {
                        "id": "gw-1",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "features": ["gateway"],
                    }
                }
            }
        },
        lambda _s: "default",
    )
    assert remote_poller.is_running is False
    await remote_poller.async_poll_once()

    # Local entry lifecycle
    local_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL},
    )
    local_entry.add_to_hass(hass)
    snapshot: dict[str, Any] = {
        "devices": {
            "site-1": {
                "gw-1": {
                    "id": "gw-1",
                    "macAddress": "aa:bb:cc:dd:ee:01",
                    "features": ["gateway"],
                    "state": "ONLINE",
                }
            }
        },
        "stats": {"site-1": {"gw-1": {}}},
        "clients": {"site-1": {}},
        NETWORK_FACTS_KEY: {},
    }
    published: list[dict[str, Any]] = []

    def _publish(new_data: dict[str, Any]) -> None:
        nonlocal snapshot
        snapshot = new_data
        published.append(new_data)

    network_client = MagicMock()
    network_client.connection_type = ConnectionType.LOCAL
    network_client.devices.get_legacy_device_stats = AsyncMock(
        return_value=_gateway_legacy_payload(rx_bytes_r=100_000, tx_bytes_r=20_000)
    )
    poller = GatewayWanFastPoller(
        hass,
        local_entry,
        network_client,
        get_data=lambda: snapshot,
        publish_data=_publish,
    )

    # Empty snapshot does not start timer
    poller.sync_from_snapshot({"devices": {}}, lambda _s: None)
    assert poller.is_running is False

    # Gateway discovered starts 5s timer; removing all gateways stops it cleanly
    poller.sync_from_snapshot(snapshot, lambda _s: "default")
    assert poller.is_running is True
    poller.sync_from_snapshot({"devices": {}}, lambda _s: None)
    assert poller.is_running is False
    poller.sync_from_snapshot(snapshot, lambda _s: "default")
    assert poller.is_running is True

    # Trigger 5-second tick
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL_GATEWAY_WAN)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(published) == 1
    assert published[-1]["devices"]["site-1"]["gw-1"]["active_wan_link"] is True

    # Concurrent snapshot published mid-await must never be clobbered (ADR-013)
    async def _stats_with_concurrent_refresh(*_args: Any) -> dict[str, Any]:
        nonlocal snapshot
        snapshot = {
            **snapshot,
            "clients": {"site-1": {"new-client": {"id": "new-client"}}},
        }
        return _gateway_legacy_payload(rx_bytes_r=300_000, tx_bytes_r=60_000)

    network_client.devices.get_legacy_device_stats = AsyncMock(
        side_effect=_stats_with_concurrent_refresh
    )
    await poller.async_poll_once()
    assert len(published) == 2
    assert "new-client" in published[-1]["clients"]["site-1"]
    assert published[-1][NETWORK_FACTS_KEY]["site-1"].devices[
        "gw-1"
    ].rx_bps == pytest.approx(2_400_000.0)

    # Empty reply does not publish
    network_client.devices.get_legacy_device_stats = AsyncMock(return_value={})
    await poller.async_poll_once()
    assert len(published) == 2

    # Transient error triggers backoff and skips tick during backoff window
    network_client.devices.get_legacy_device_stats = AsyncMock(
        side_effect=UniFiTimeoutError("timed out")
    )
    await poller.async_poll_once()
    assert poller.is_disabled is False
    assert poller.is_running is True
    calls_before = network_client.devices.get_legacy_device_stats.await_count
    poller._handle_tick()
    assert network_client.devices.get_legacy_device_stats.await_count == calls_before

    # Connection error also backs off without disabling, and long outages never overflow
    poller._backoff_until = 0.0
    poller._consecutive_failures = 1500
    network_client.devices.get_legacy_device_stats = AsyncMock(
        side_effect=UniFiConnectionError("blip")
    )
    await poller.async_poll_once()
    assert poller.is_disabled is False
    assert poller._backoff_until > 0.0

    # reconcile_full_refresh orders WAN readings by request sequence:
    # 1. Newer fast-poll sample wins over an older full refresh (full_seq < fast_seq)
    # 2. Failed full legacy read (full_seq=0) applies a fast-poll sample ONLY if
    #    it was fetched during this refresh (latest_seq > poll_start_seq)
    # 3. Newer full refresh (full_seq > fast_seq) keeps full refresh, retires the
    #    superseded fast sample so a later failed full read cannot resurrect it,
    #    and blocks late-arriving older fast polls from overwriting it
    stale_full_refresh: dict[str, Any] = {
        "devices": {
            "site-1": {
                "gw-1": {
                    "id": "gw-1",
                    "macAddress": "aa:bb:cc:dd:ee:01",
                    "features": ["gateway"],
                    "active_wan_link": False,
                }
            }
        },
        "stats": {"site-1": {"gw-1": {}}},
    }
    preserved = poller.reconcile_full_refresh(
        stale_full_refresh,
        device_legacy_seqs={("site-1", "gw-1"): 1},
        fallback_published_seqs={},
    )
    assert preserved["devices"]["site-1"]["gw-1"]["active_wan_link"] is True

    # Live fast sample published during a refresh whose legacy read failed wins
    # (even when the fast request started before the full refresh began)
    preserved_on_failure = poller.reconcile_full_refresh(
        stale_full_refresh,
        device_legacy_seqs={},
        fallback_published_seqs={("site-1", "gw-1"): 1},
    )
    assert preserved_on_failure["devices"]["site-1"]["gw-1"]["active_wan_link"] is True

    # Newer full refresh retires the superseded fast sample permanently
    newer_seq = poller.next_wan_seq() + 10
    kept_full = poller.reconcile_full_refresh(
        stale_full_refresh,
        device_legacy_seqs={("site-1", "gw-1"): newer_seq},
        fallback_published_seqs=poller.published_seqs_snapshot(),
    )
    assert kept_full["devices"]["site-1"]["gw-1"]["active_wan_link"] is False

    # Subsequent failed legacy read (full_seq=0) must NOT resurrect retired sample
    failed_after_newer = poller.reconcile_full_refresh(
        stale_full_refresh,
        device_legacy_seqs={},
        fallback_published_seqs=poller.published_seqs_snapshot(),
    )
    assert failed_after_newer["devices"]["site-1"]["gw-1"]["active_wan_link"] is False

    # Late-arriving older fast poll (sample_seq < _published_wan_seq) is dropped
    poller._backoff_until = 0.0
    poller._wan_seq = 1  # force sample_seq below newer_seq
    published_before = len(published)
    network_client.devices.get_legacy_device_stats = AsyncMock(
        return_value=_gateway_legacy_payload(uplink_up=True)
    )
    await poller.async_poll_once()
    assert len(published) == published_before
    poller._wan_seq = newer_seq + 1

    # Fast request that started BEFORE full refresh began, then published AFTER
    # full refresh copied its fallback state (legacy failed), MUST be preserved!
    fallback_before_fast = poller.published_seqs_snapshot()
    fast_gate = asyncio.Event()

    async def _gated_fast_stats(*_args: Any) -> dict[str, Any]:
        await fast_gate.wait()
        return _gateway_legacy_payload(uplink_up=True)

    network_client.devices.get_legacy_device_stats = AsyncMock(
        side_effect=_gated_fast_stats
    )
    in_flight_fast = asyncio.create_task(poller.async_poll_once())
    await asyncio.sleep(0)
    # Full refresh starts while in_flight_fast already grabbed its sequence number
    fallback_during_fast = poller.published_seqs_snapshot()
    assert fallback_during_fast == fallback_before_fast
    fast_gate.set()
    await in_flight_fast
    preserved_started_early = poller.reconcile_full_refresh(
        stale_full_refresh,
        device_legacy_seqs={},
        fallback_published_seqs=fallback_during_fast,
    )
    assert (
        preserved_started_early["devices"]["site-1"]["gw-1"]["active_wan_link"] is True
    )

    # Reconciling against a snapshot where the gateway was removed leaves it unchanged
    empty_snapshot: dict[str, Any] = {"devices": {}, "stats": {}}
    assert (
        poller.reconcile_full_refresh(
            empty_snapshot,
            device_legacy_seqs={},
            fallback_published_seqs=fallback_during_fast,
        )
        is empty_snapshot
    )

    # Pre-poll fast sample already published before full refresh started is
    # retired (not reused indefinitely) when legacy fails
    already_published = poller.published_seqs_snapshot()
    not_reused = poller.reconcile_full_refresh(
        stale_full_refresh,
        device_legacy_seqs={},
        fallback_published_seqs=already_published,
    )
    assert not_reused["devices"]["site-1"]["gw-1"]["active_wan_link"] is False

    # record_legacy_wan_seqs handles None target, zero seq, and unmatched devices
    seq_map: dict[tuple[str, str], int] = {}
    record_legacy_wan_seqs("site-1", [], lambda _d: None, 5, None)
    record_legacy_wan_seqs("site-1", [{"id": "gw-1"}], lambda _d: {}, 0, seq_map)
    assert seq_map == {}
    record_legacy_wan_seqs(
        "site-1",
        [{"id": "gw-1"}, {"id": "sw-1"}],
        lambda d: {"mac": "aa"} if d["id"] == "gw-1" else None,
        7,
        seq_map,
    )
    assert seq_map == {("site-1", "gw-1"): 7}

    # Overlapping in-flight task is skipped by tick
    poller._backoff_until = 0.0
    gate = asyncio.Event()

    async def _slow_stats(*_args: Any) -> dict[str, Any]:
        await gate.wait()
        return _gateway_legacy_payload()

    network_client.devices.get_legacy_device_stats = AsyncMock(side_effect=_slow_stats)
    poller._handle_tick()
    poller._handle_tick()  # skipped because task is still running
    assert poller._task is not None
    await poller.async_shutdown()
    assert poller.is_running is False
    assert poller._task is None


@pytest.mark.parametrize(
    "error",
    [
        UniFiResponseError("not found", status_code=404),
        UniFiResponseError("method not allowed", status_code=405),
        UniFiUnsupportedError("unsupported"),
        UniFiAuthenticationError("unauthorized", status_code=401),
    ],
)
async def test_gateway_wan_fast_poller_disables_on_permanent_error(
    hass: HomeAssistant,
    error: Exception,
) -> None:
    """404, 405, unsupported, and auth errors disable the fast poller cleanly."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL},
    )
    network_client = MagicMock()
    network_client.connection_type = ConnectionType.LOCAL
    network_client.devices.get_legacy_device_stats = AsyncMock(side_effect=error)
    snapshot: dict[str, Any] = {
        "devices": {
            "site-1": {
                "gw-1": {
                    "id": "gw-1",
                    "macAddress": "aa:bb:cc:dd:ee:01",
                    "features": ["gateway"],
                }
            }
        }
    }
    poller = GatewayWanFastPoller(
        hass,
        entry,
        network_client,
        get_data=lambda: snapshot,
        publish_data=lambda _d: None,
    )
    poller.sync_from_snapshot(snapshot, lambda _s: "default")
    assert poller.is_running is True

    await poller.async_poll_once()
    assert poller.is_disabled is True
    assert poller.is_running is False
    # Calling tick/sync after disable is a no-op
    poller._handle_tick()
    poller.sync_from_snapshot(snapshot, lambda _s: None)
    assert poller.is_running is False


async def test_active_wan_link_binary_sensor_tracks_uplink_up_independently(
    hass: HomeAssistant,
) -> None:
    """active_wan_link tracks uplink.up independently of wan_status."""
    network_client = MagicMock()
    network_client.connection_type = ConnectionType.LOCAL
    gw_model = MagicMock()
    gw_model.model_dump.return_value = {
        "id": "gw-1",
        "name": "UDM Pro",
        "macAddress": "aa:bb:cc:dd:ee:01",
        "features": ["gateway"],
        "state": "ONLINE",
    }
    sw_model = MagicMock()
    sw_model.model_dump.return_value = {
        "id": "sw-1",
        "name": "Core Switch",
        "macAddress": "aa:bb:cc:dd:ee:02",
        "features": ["switching"],
        "state": "ONLINE",
    }
    network_client.devices.get_all = AsyncMock(return_value=[gw_model, sw_model])
    network_client.clients.get_all = AsyncMock(return_value=[])
    network_client.devices.get_statistics = AsyncMock(return_value=None)
    network_client.devices.get_port_metrics = AsyncMock(
        side_effect=UniFiUnsupportedError("no port")
    )
    network_client.devices.get_legacy_site_devices = AsyncMock(
        return_value=[
            _gateway_legacy_payload(uplink_up=True, wan1_up=True, wan3_up=True)
        ]
    )
    network_client.devices.get_legacy_device_stats = AsyncMock(
        return_value=_gateway_legacy_payload(
            uplink_up=False, wan1_up=False, wan3_up=True, uplink_name="wan1"
        )
    )
    network_client.vpn.get_site_to_site = AsyncMock(return_value=[])
    network_client.speedtest.get_history = AsyncMock(
        side_effect=UniFiUnsupportedError("no v2")
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "192.168.1.1",
            "api_key": "test-key",
            "verify_ssl": False,
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
        },
        unique_id="test-console-wan-link",
    )
    entry.add_to_hass(hass)

    config_coord = UnifiInsightsConfigCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=None,
        entry=entry,
    )
    config_coord.data = {
        "sites": {
            "site-1": {
                "id": "site-1",
                "name": "Default",
                "internalReference": "default",
            }
        },
        "legacy_site_names": {"site-1": "default"},
        "wifi": {},
        "firewall_rules": {},
        "vouchers": {},
        "latest_vouchers": {},
        "port_forwards": {},
        "traffic_rules": {},
        "nat_rules": {},
        "static_routes": {},
        "site_vpns": {},
        "policy_based_routes": {},
        "vpn_clients": {},
        "rule_changes": {},
        "network_info": {},
        "client_links": {},
        "internet_activity": {},
        "internet_activity_unavailable": set(),
        "internet_activity_status": {},
    }
    device_coord = UnifiInsightsDeviceCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=None,
        entry=entry,
        config_coordinator=config_coord,
    )
    facade = UnifiInsightsFacadeCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=None,
        entry=entry,
        config_coordinator=config_coord,
        device_coordinator=device_coord,
        protect_coordinator=None,
    )
    entry.runtime_data = SimpleNamespace(
        coordinator=facade,
        network_client=network_client,
        protect_client=None,
        access_coordinator=None,
        drive_coordinator=None,
        mobility_coordinator=None,
        carrier_fabric_coordinator=None,
        site_manager_coordinator=None,
    )

    try:
        await device_coord.async_refresh()

        collected: list[Any] = []
        await async_setup_entry(hass, entry, EntityCollector(collected))

        active_link_entities = [
            ent
            for ent in collected
            if getattr(ent, "entity_description", None) is not None
            and ent.entity_description.key == "active_wan_link"
        ]
        # Created ONLY for gateway, NOT for switch
        assert len(active_link_entities) == 1
        active_link_entity = active_link_entities[0]
        wan_status_entity = next(
            ent
            for ent in collected
            if getattr(ent, "entity_description", None) is not None
            and ent.entity_description.key == "wan_status"
        )

        assert active_link_entity.is_on is True
        assert wan_status_entity.is_on is True

        # 5s fast poll: uplink.up drops to False while WAN3 keeps wan_status ON
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL_GATEWAY_WAN)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert active_link_entity.is_on is False
        assert wan_status_entity.is_on is True

        # Concurrent full refresh reading older WAN1 state must not overwrite
        # a newer fast-poll WAN3 failover fetched while full stats are in flight.
        in_stats = asyncio.Event()
        release_stats = asyncio.Event()

        async def _gated_get_statistics(*_args: Any, **_kwargs: Any) -> MagicMock:
            in_stats.set()
            await release_stats.wait()
            return MagicMock(model_dump=lambda **_kw: {"uplink": {"rxRateBps": 100}})

        network_client.devices.get_legacy_site_devices = AsyncMock(
            return_value=[
                _gateway_legacy_payload(
                    uplink_ip="203.0.113.10",
                    uplink_up=True,
                    uplink_name="wan1",
                    wan1_up=True,
                    wan3_up=True,
                )
            ]
        )
        network_client.devices.get_statistics = AsyncMock(
            side_effect=_gated_get_statistics
        )
        network_client.devices.get_legacy_device_stats = AsyncMock(
            return_value=_gateway_legacy_payload(
                rx_bytes_r=400_000,
                tx_bytes_r=80_000,
                uplink_ip="198.51.100.20",
                uplink_up=False,
                uplink_name="wan3",
                wan1_up=False,
                wan3_up=True,
            )
        )

        full_task = asyncio.create_task(device_coord._async_update_data())
        await in_stats.wait()
        # Fast poll runs AFTER full refresh's legacy read and publishes WAN3/down
        await device_coord._gateway_wan_poller.async_poll_once()
        assert (
            device_coord.data["devices"]["site-1"]["gw-1"]["active_wan"]["id"] == "WAN3"
        )
        assert (
            device_coord.data["devices"]["site-1"]["gw-1"]["active_wan_link"] is False
        )

        release_stats.set()
        await full_task
        # Finishing the older full refresh MUST preserve WAN3 and active_wan_link=False
        gw_after = device_coord.data["devices"]["site-1"]["gw-1"]
        assert gw_after["active_wan"]["id"] == "WAN3"
        assert gw_after["active_wan_link"] is False
        assert gw_after["wan_ip"] == "198.51.100.20"
    finally:
        await facade.async_shutdown()
        await device_coord.async_shutdown()
