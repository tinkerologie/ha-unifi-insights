# Copyright 2026 UniFi Insights contributors
"""Tests for connection-aware poll intervals and adaptive backoff (#558)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiRateLimitError,
    UniFiResponseError,
    UniFiTimeoutError,
)

from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONNECTION_TYPE_LOCAL,
    CONNECTION_TYPE_REMOTE,
    DOMAIN,
    SCAN_INTERVAL_DEVICE,
    SCAN_INTERVAL_DEVICE_REMOTE,
    SCAN_INTERVAL_PROTECT,
    SCAN_INTERVAL_PROTECT_REMOTE,
)
from custom_components.unifi_insights.coordinators.config import (
    UnifiInsightsConfigCoordinator,
)
from custom_components.unifi_insights.coordinators.device import (
    UnifiInsightsDeviceCoordinator,
)
from custom_components.unifi_insights.coordinators.polling import (
    ACTIVE_POLL_OUTCOME,
    AdaptivePollBackoff,
    PollCycleTracker,
    PollOutcome,
    base_poll_interval,
    extract_retry_after_seconds,
    is_backoff_eligible_error,
    unsupported_resource_reason,
)
from custom_components.unifi_insights.coordinators.protect import (
    UnifiInsightsProtectCoordinator,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def test_base_poll_interval_selects_by_connection_type() -> None:
    """Remote entries use the remote base interval; local and unspecified use local."""
    local_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL},
    )
    remote_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_REMOTE},
    )
    default_entry = MockConfigEntry(domain=DOMAIN, data={})

    assert (
        base_poll_interval(
            local_entry,
            local_interval=SCAN_INTERVAL_DEVICE,
            remote_interval=SCAN_INTERVAL_DEVICE_REMOTE,
        )
        == SCAN_INTERVAL_DEVICE
    )
    assert (
        base_poll_interval(
            remote_entry,
            local_interval=SCAN_INTERVAL_DEVICE,
            remote_interval=SCAN_INTERVAL_DEVICE_REMOTE,
        )
        == SCAN_INTERVAL_DEVICE_REMOTE
    )
    assert (
        base_poll_interval(
            default_entry,
            local_interval=SCAN_INTERVAL_PROTECT,
            remote_interval=SCAN_INTERVAL_PROTECT_REMOTE,
        )
        == SCAN_INTERVAL_PROTECT
    )


@pytest.mark.parametrize(
    ("err", "expected"),
    [
        (UniFiResponseError("HTML", status_code=200), "non-JSON response"),
        (
            UniFiResponseError("refused", status_code=400, api_error_code="BAD_STATE"),
            "HTTP 400, BAD_STATE",
        ),
        (UniFiResponseError("refused", status_code=400), "HTTP 400"),
        (UniFiResponseError("conflict", status_code=409), "HTTP 409"),
        (UniFiResponseError("redirect", status_code=302), None),
        (UniFiResponseError("timeout", status_code=408), None),
        (UniFiResponseError("too many", status_code=429), None),
        (UniFiRateLimitError("limited", status_code=429), None),
        (UniFiResponseError("server", status_code=500), None),
    ],
)
def test_unsupported_resource_reason(
    err: UniFiResponseError, expected: str | None
) -> None:
    """2xx and 4xx refusals read as unsupported; 3xx, 408, 429 and 5xx fail (#616)."""
    assert unsupported_resource_reason(err) == expected


def test_backoff_error_classification_and_retry_after() -> None:
    """Only 408, timeout, and 429 are backoff-eligible; auth and 5xx are excluded."""
    assert is_backoff_eligible_error(UniFiTimeoutError("timed out")) is True
    assert (
        is_backoff_eligible_error(UniFiRateLimitError("limited", status_code=429))
        is True
    )
    assert (
        is_backoff_eligible_error(UniFiResponseError("timeout", status_code=408))
        is True
    )
    assert (
        is_backoff_eligible_error(UniFiResponseError("too many", status_code=429))
        is True
    )
    assert (
        is_backoff_eligible_error(UniFiResponseError("bad gateway", status_code=502))
        is False
    )
    assert (
        is_backoff_eligible_error(UniFiAuthenticationError("unauth", status_code=401))
        is False
    )
    assert is_backoff_eligible_error(UniFiConnectionError("refused")) is False

    rate_err = UniFiRateLimitError("limited", status_code=429, retry_after=150)
    assert extract_retry_after_seconds(rate_err) == 150.0
    assert (
        extract_retry_after_seconds(
            UniFiRateLimitError("limited", status_code=429, retry_after=0)
        )
        is None
    )
    assert (
        extract_retry_after_seconds(
            UniFiRateLimitError("limited", status_code=429, retry_after=-5)
        )
        is None
    )
    assert extract_retry_after_seconds(UniFiTimeoutError("timed out")) is None
    bad_bool = UniFiRateLimitError("limited", status_code=429)
    bad_bool.retry_after = True  # type: ignore[assignment]
    assert extract_retry_after_seconds(bad_bool) is None


def test_adaptive_poll_backoff_lifecycle() -> None:
    """Backoff doubles after 2 errors to 300s cap and resets after 3 successes."""
    backoff = AdaptivePollBackoff(timedelta(seconds=60))
    err_408 = UniFiResponseError("timeout", status_code=408)

    # First isolated failure does not lengthen interval
    assert backoff.record_failure(err_408) is None
    assert backoff.current_interval == timedelta(seconds=60)
    assert backoff.is_backed_off is False

    # Second consecutive failure doubles to 120s
    assert backoff.record_failure(err_408) == timedelta(seconds=120)
    assert backoff.current_interval == timedelta(seconds=120)
    assert backoff.is_backed_off is True

    # Third consecutive failure with Retry-After=260 honors Retry-After (<= 300s)
    err_429_hint = UniFiRateLimitError("limited", status_code=429, retry_after=260)
    assert backoff.record_failure(err_429_hint) == timedelta(seconds=260)

    # Fourth consecutive failure caps at 300s
    assert backoff.record_failure(UniFiTimeoutError("timeout")) == timedelta(
        seconds=300
    )
    # Subsequent failures at cap return None (already capped)
    assert backoff.record_failure(err_408) is None
    assert backoff.current_interval == timedelta(seconds=300)

    # Partial recovery (2 successes) interrupted by a non-backoff error resets streak
    assert backoff.record_success() is None
    assert backoff.record_success() is None
    assert backoff.record_failure(UniFiConnectionError("blip")) is None
    assert backoff.current_interval == timedelta(seconds=300)

    # Three consecutive successes restore base interval
    assert backoff.record_success() is None
    assert backoff.record_success() is None
    assert backoff.record_success() == timedelta(seconds=60)
    assert backoff.current_interval == timedelta(seconds=60)
    assert backoff.is_backed_off is False

    # Additional successes at base interval return None
    assert backoff.record_success() is None


def test_coordinator_base_intervals_local_vs_remote(hass: HomeAssistant) -> None:
    """Device/Protect coordinators and reconcile timer use 60s remote, 30s local."""
    network_client = MagicMock()
    protect_client = MagicMock()

    for conn_type, expected_device, expected_protect in (
        (CONNECTION_TYPE_LOCAL, SCAN_INTERVAL_DEVICE, SCAN_INTERVAL_PROTECT),
        (
            CONNECTION_TYPE_REMOTE,
            SCAN_INTERVAL_DEVICE_REMOTE,
            SCAN_INTERVAL_PROTECT_REMOTE,
        ),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_CONNECTION_TYPE: conn_type},
        )
        config_coord = UnifiInsightsConfigCoordinator(
            hass=hass,
            network_client=network_client,
            protect_client=protect_client,
            entry=entry,
        )
        device_coord = UnifiInsightsDeviceCoordinator(
            hass=hass,
            network_client=network_client,
            protect_client=protect_client,
            entry=entry,
            config_coordinator=config_coord,
        )
        protect_coord = UnifiInsightsProtectCoordinator(
            hass=hass,
            network_client=network_client,
            protect_client=protect_client,
            entry=entry,
        )
        assert device_coord.update_interval == expected_device
        assert protect_coord.update_interval == expected_protect
        assert protect_coord._sensor_reconcile_interval == expected_protect
        assert timedelta(seconds=30) == SCAN_INTERVAL_PROTECT


async def test_device_coordinator_backoff_and_auth_bypass(hass: HomeAssistant) -> None:
    """Device coordinator backs off on 408/429, resets cleanly, and skips auth."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_REMOTE},
    )
    network_client = MagicMock()
    config_coord = UnifiInsightsConfigCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=None,
        entry=entry,
    )
    config_coord.data = {"sites": {"site-1": {"id": "site-1", "name": "default"}}}
    device_coord = UnifiInsightsDeviceCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=None,
        entry=entry,
        config_coordinator=config_coord,
    )

    # Auth error bypasses backoff completely
    network_client.clients.get_all = AsyncMock(return_value=[])
    network_client.devices.get_all = AsyncMock(
        side_effect=UniFiAuthenticationError("expired", status_code=401)
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await device_coord._async_update_data()
    assert device_coord.update_interval == SCAN_INTERVAL_DEVICE_REMOTE

    # Two consecutive 408s trigger backoff (60s -> 120s)
    network_client.devices.get_all = AsyncMock(
        side_effect=UniFiResponseError("timeout", status_code=408)
    )
    with pytest.raises(UpdateFailed):
        await device_coord._async_update_data()
    assert device_coord.update_interval == timedelta(seconds=60)

    with pytest.raises(UpdateFailed):
        await device_coord._async_update_data()
    assert device_coord.update_interval == timedelta(seconds=120)

    # Third failure (429 with Retry-After=200) lengthens to 240s (max(240, 200))
    network_client.devices.get_all = AsyncMock(
        side_effect=UniFiRateLimitError(
            "rate limited", status_code=429, retry_after=200
        )
    )
    with pytest.raises(UpdateFailed):
        await device_coord._async_update_data()
    assert device_coord.update_interval == timedelta(seconds=240)

    # Three consecutive clean polls restore 60s
    config_coord.data = {"sites": {}}
    for expected in (
        timedelta(seconds=240),
        timedelta(seconds=240),
        timedelta(seconds=60),
    ):
        await device_coord._async_update_data()
        assert device_coord.update_interval == expected


async def test_protect_coordinator_backoff_syncs_reconcile_timer(
    hass: HomeAssistant,
) -> None:
    """Protect coordinator backs off on the 2nd absorbed 408/429/timeout poll."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_REMOTE},
    )
    network_client = MagicMock()
    protect_client = MagicMock()
    protect_client.cameras.get_all_result = AsyncMock(
        side_effect=UniFiTimeoutError("remote timeout")
    )
    protect_client.lights.get_all_result = AsyncMock(
        side_effect=UniFiTimeoutError("remote timeout")
    )
    protect_client.sensors.get_all_result = AsyncMock(
        side_effect=UniFiTimeoutError("remote timeout")
    )
    protect_client.nvr.get = AsyncMock(side_effect=UniFiTimeoutError("remote timeout"))
    protect_client.chimes.get_all_result = AsyncMock(return_value=MagicMock(records=[]))
    protect_client.viewers.get_all_result = AsyncMock(
        return_value=MagicMock(records=[])
    )
    protect_client.liveviews.get_all = AsyncMock(return_value=[])

    protect_coord = UnifiInsightsProtectCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=protect_client,
        entry=entry,
    )
    protect_coord._fetch_fobs = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_link_stations = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_alarm_hubs = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_sirens = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_speakers = AsyncMock()  # type: ignore[method-assign]
    protect_coord._probe_global_alarm_manager = AsyncMock()  # type: ignore[method-assign]
    protect_coord._start_sensor_reconcile_timer()
    assert protect_coord._unsub_sensor_reconcile is not None

    try:
        # Poll 1: reconciler absorbs timeout; stays at 60s
        await protect_coord._async_update_data()
        assert protect_coord.update_interval == timedelta(seconds=60)

        # Poll 2: 2nd consecutive timeout backs off to 120s immediately (not poll 5!)
        await protect_coord._async_update_data()
        assert protect_coord.update_interval == timedelta(seconds=120)
        assert protect_coord._sensor_reconcile_interval == timedelta(seconds=120)

        # Non-backoff errors (NVR connection blips) do not count as clean recovery
        empty_result = MagicMock(records=[], complete=True)
        protect_client.cameras.get_all_result = AsyncMock(return_value=empty_result)
        protect_client.lights.get_all_result = AsyncMock(return_value=empty_result)
        protect_client.sensors.get_all_result = AsyncMock(return_value=empty_result)
        protect_client.nvr.get = AsyncMock(
            side_effect=UniFiConnectionError("transient nvr blip")
        )
        for _ in range(3):
            await protect_coord._async_update_data()
        assert protect_coord.update_interval == timedelta(seconds=120)

        # Clean independent reconcile ticks restore 60s when full polls pause
        protect_client.nvr.get = AsyncMock(return_value={"id": "nvr-1"})
        protect_coord._reconcile_sirens = AsyncMock()  # type: ignore[method-assign]
        protect_coord._reconcile_external_arm_profiles = AsyncMock()  # type: ignore[method-assign]
        for _ in range(3):
            await protect_coord._reconcile_sensor_refresh()

        assert protect_coord.update_interval == timedelta(seconds=60)
        assert protect_coord._sensor_reconcile_interval == timedelta(seconds=60)

        # Repeated timeouts on independent reconcile ticks also trigger backoff
        protect_client.sensors.get_all_result = AsyncMock(
            side_effect=UniFiTimeoutError("reconcile timeout")
        )
        await protect_coord._reconcile_sensor_refresh()
        assert protect_coord.update_interval == timedelta(seconds=60)
        await protect_coord._reconcile_sensor_refresh()
        assert protect_coord.update_interval == timedelta(seconds=120)
        assert protect_coord._sensor_reconcile_interval == timedelta(seconds=120)

        # Base coordinator with adaptive_backoff=False treats record calls as no-ops
        config_coord = UnifiInsightsConfigCoordinator(
            hass=hass,
            network_client=network_client,
            protect_client=None,
            entry=entry,
        )
        config_coord._record_poll_success()
        config_coord._record_poll_failure(UniFiTimeoutError("ignored"))
    finally:
        protect_coord._stop_sensor_reconcile_timer()


def test_poll_cycle_tracker_all_overlap_interleavings() -> None:
    """PollCycleTracker covers optional errors, merges, and epoch settling."""
    # Optional non-backoff error (e.g. 400 on unsupported family) stays clean
    opt = PollOutcome()
    opt.note_error(UniFiResponseError("bad req", status_code=400), optional=True)
    assert opt.had_error is False
    assert opt.backoff_error is None
    # Optional backoff error (429/408/timeout) still records backoff
    err_429 = UniFiRateLimitError("slow down", status_code=429)
    opt.note_error(err_429, optional=True)
    assert opt.had_error is True
    assert opt.backoff_error is err_429
    # Second backoff error keeps the first
    opt.note_error(UniFiTimeoutError("second"), optional=True)
    assert opt.backoff_error is err_429

    # Core non-backoff error marks had_error without backoff_error
    core = PollOutcome()
    core.note_error(UniFiConnectionError("blip"))
    assert core.had_error is True
    assert core.backoff_error is None
    # Merging another PollOutcome propagates both flags
    merged = PollOutcome()
    merged.merge(PollOutcome())
    assert merged.had_error is False
    merged.merge(opt)
    assert merged.had_error is True
    assert merged.backoff_error is err_429

    # merge_task_outcome is a no-op with no active caller
    PollCycleTracker.merge_task_outcome(opt, UniFiTimeoutError("t"))

    failures: list[Exception] = []
    successes: list[int] = []
    tracker = PollCycleTracker()

    # 1. Clean full poll finishes while overlapping reconcile is still running;
    #    reconcile later times out -> no premature record_success(); fails once
    rec1, rec1_tok = tracker.begin_cycle()
    full1, full1_tok = tracker.begin_cycle()
    tracker.finish_cycle(
        full1,
        full1_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert successes == []
    assert failures == []
    timeout_err = UniFiTimeoutError("follow-up timeout")
    rec1.note_error(timeout_err)
    tracker.finish_cycle(
        rec1,
        rec1_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert successes == []
    assert failures == [timeout_err]

    # 2. Full poll escalates timeout (already recorded backoff) while reconcile
    #    also sees 429 -> epoch drains without double-counting failure
    failures.clear()
    rec2, rec2_tok = tracker.begin_cycle()
    full2, full2_tok = tracker.begin_cycle()
    tracker.record_cycle_exception(timeout_err, recorded_backoff=True)
    tracker.finish_cycle(
        full2,
        full2_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    rec2.note_error(err_429)
    tracker.finish_cycle(
        rec2,
        rec2_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert failures == []
    assert successes == []

    # 3. Full poll raises non-backoff connection error while reconcile is clean
    #    -> epoch does NOT record a clean recovery success
    rec3, rec3_tok = tracker.begin_cycle()
    full3, full3_tok = tracker.begin_cycle()
    tracker.record_cycle_exception(UniFiConnectionError("blip"))
    tracker.finish_cycle(
        full3,
        full3_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    tracker.finish_cycle(
        rec3,
        rec3_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert failures == []
    assert successes == []

    # 4. Overlapping clean full poll + clean reconcile -> exactly ONE success
    rec4, rec4_tok = tracker.begin_cycle()
    full4, full4_tok = tracker.begin_cycle()
    tracker.finish_cycle(
        full4,
        full4_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert successes == []
    tracker.finish_cycle(
        rec4,
        rec4_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert successes == [1]

    # 5. Auth failure aborts the epoch (neither failure nor recovery recorded)
    successes.clear()
    rec5, rec5_tok = tracker.begin_cycle()
    full5, full5_tok = tracker.begin_cycle()
    tracker.record_cycle_exception(
        UniFiAuthenticationError("expired", status_code=401), auth_failed=True
    )
    tracker.finish_cycle(
        full5,
        full5_tok,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    tracker.finish_cycle(
        rec5,
        rec5_tok,
        auth_failed=True,
        record_failure=failures.append,
        record_success=lambda: successes.append(1),
    )
    assert failures == []
    assert successes == []

    # 6. merge_task_outcome with active caller merges raised error
    caller = PollOutcome()
    ctok = ACTIVE_POLL_OUTCOME.set(caller)
    try:
        PollCycleTracker.merge_task_outcome(None, timeout_err)
        assert caller.backoff_error is timeout_err
    finally:
        ACTIVE_POLL_OUTCOME.reset(ctok)


async def test_protect_overlapping_reconcile_and_full_poll_records_backoff_once(
    hass: HomeAssistant,
) -> None:
    """Overlapping full poll + reconcile follow-up timeout preserves failure streak."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_REMOTE},
    )
    entry.add_to_hass(hass)
    network_client = MagicMock()
    protect_client = MagicMock()
    empty_result = MagicMock(records=[], complete=True)
    protect_client.cameras.get_all_result = AsyncMock(return_value=empty_result)
    protect_client.lights.get_all_result = AsyncMock(return_value=empty_result)
    protect_client.nvr.get = AsyncMock(return_value={"id": "nvr-1"})
    protect_client.chimes.get_all_result = AsyncMock(return_value=empty_result)
    protect_client.viewers.get_all_result = AsyncMock(return_value=empty_result)
    protect_client.liveviews.get_all = AsyncMock(return_value=[])

    protect_coord = UnifiInsightsProtectCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=protect_client,
        entry=entry,
    )
    protect_coord._fetch_fobs = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_link_stations = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_alarm_hubs = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_sirens = AsyncMock()  # type: ignore[method-assign]
    protect_coord._fetch_speakers = AsyncMock()  # type: ignore[method-assign]
    protect_coord._probe_global_alarm_manager = AsyncMock()  # type: ignore[method-assign]
    protect_coord._reconcile_sirens = AsyncMock()  # type: ignore[method-assign]
    protect_coord._reconcile_external_arm_profiles = AsyncMock()  # type: ignore[method-assign]

    # Burst 1: shared sensor task times out while both reconcile and full poll await it
    in_fetch = asyncio.Event()
    release = asyncio.Event()

    async def _gated_sensor_timeout() -> MagicMock:
        in_fetch.set()
        await release.wait()
        err_msg = "timeout"
        raise UniFiTimeoutError(err_msg)

    protect_client.sensors.get_all_result = AsyncMock(side_effect=_gated_sensor_timeout)
    reconcile_task = asyncio.create_task(protect_coord._reconcile_sensor_refresh())
    await in_fetch.wait()
    full_poll_task = asyncio.create_task(protect_coord._async_update_data())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(reconcile_task, full_poll_task)
    assert protect_coord.update_interval == timedelta(seconds=60)

    # Burst 2: reconcile fetch #1 succeeds, full poll joins it (scheduling follow-up
    # fetch #2) and finishes cleanly BEFORE follow-up fetch #2 times out. The clean
    # full poll must not clear burst 1's failure count, so burst 2 hits 120s backoff!
    in_first = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    calls = 0

    async def _succeed_then_timeout() -> MagicMock:
        nonlocal calls
        calls += 1
        if calls == 1:
            in_first.set()
            await release_first.wait()
            return empty_result
        await release_second.wait()
        err_msg = "follow-up timeout"
        raise UniFiTimeoutError(err_msg)

    protect_client.sensors.get_all_result = AsyncMock(side_effect=_succeed_then_timeout)
    rec_task2 = asyncio.create_task(protect_coord._reconcile_sensor_refresh())
    await in_first.wait()
    full_task2 = asyncio.create_task(protect_coord._async_update_data())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release_first.set()
    # Full poll completes cleanly while reconcile's follow-up fetch #2 is still gated
    await full_task2
    assert protect_coord.update_interval == timedelta(seconds=60)
    release_second.set()
    await rec_task2
    assert protect_coord.update_interval == timedelta(seconds=120)
