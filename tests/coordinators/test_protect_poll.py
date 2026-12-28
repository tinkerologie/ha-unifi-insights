# Copyright 2026 UniFi Insights contributors
"""Unit tests for Protect poll cycle and reconcile orchestration."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiConnectionError,
    UniFiResponseError,
    UniFiTimeoutError,
)

from custom_components.unifi_insights.coordinators.polling import (
    PollCycleTracker,
    PollOutcome,
)
from custom_components.unifi_insights.coordinators.protect_events import (
    PollCompleted,
    PollStarted,
)
from custom_components.unifi_insights.coordinators.protect_poll import (
    MAX_SENSOR_REFRESH_LOOP_ITERATIONS,
    async_reconcile_external_arm_profiles,
    async_reconcile_nvr_arm_mode,
    async_reconcile_sirens,
    async_refresh_sensors,
    async_run_protect_poll,
    async_run_reconcile_refresh,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def _empty_protect_data() -> dict[str, Any]:
    """Return minimal Protect data mapping with every collection key."""
    return {
        "cameras": {},
        "lights": {},
        "sensors": {},
        "nvrs": {},
        "chimes": {},
        "viewers": {},
        "liveviews": {},
        "fobs": {},
        "link_stations": {},
        "alarm_hubs": {},
        "sirens": {},
        "speakers": {},
        "external_arm_profiles": {},
        "global_alarm_manager": False,
    }


_DEFAULT_CLIENT = object()


class _FakePollHost:
    """Minimal ProtectPollHost test double that records orchestration calls."""

    def __init__(
        self,
        *,
        protect_client: Any = _DEFAULT_CLIENT,
        external_alarm_manager: bool = False,
    ) -> None:
        self.hass_mock = MagicMock()
        self.entry_mock = MagicMock()
        self.entry_mock.async_create_background_task = lambda _hass, coro, *, name: (
            asyncio.create_task(coro, name=name)
        )
        self.hass = cast("HomeAssistant", self.hass_mock)
        self.config_entry = cast("ConfigEntry", self.entry_mock)
        self.protect_client = protect_client
        self.data = _empty_protect_data()
        self._poll_cycles = PollCycleTracker()
        self._sensor_task_outcomes: dict[asyncio.Task[None], PollOutcome] = {}
        self._sensor_refresh_task: asyncio.Task[None] | None = None
        self._sensor_refresh_pending = False
        self.external_alarm_manager = external_alarm_manager
        self.calls: list[str] = []
        self.failures: list[Exception] = []
        self.successes = 0
        self.notifications = 0
        self.sensor_refresh_args: list[tuple[bool, bool]] = []
        self.nvr_published = False
        self.nvr_after_fetch: dict[str, Any] | None = None
        self.global_alarm_after_probe: bool | None = None
        self.sirens_after_fetch: dict[str, Any] | None = None
        self.profiles_after_fetch: dict[str, Any] | None = None
        self.fail_on: dict[str, Exception] = {}
        self.sensor_fetch_hook: Any = None

    def _record(self, name: str) -> None:
        self.calls.append(name)
        if err := self.fail_on.get(name):
            raise err

    def async_update_listeners(self) -> None:
        self.notifications += 1
        self.calls.append("notify")

    def _apply(self, event: Any) -> Any:
        self.calls.append(f"apply:{type(event).__name__}")
        return None

    def _mark_poll_complete(self) -> None:
        self._record("mark_poll_complete")

    def _any_nvr_uses_external_alarm_manager(self) -> bool:
        return self.external_alarm_manager

    def _disable_external_arm_profiles(self) -> None:
        self._record("disable_external_arm_profiles")

    async def _run_sensor_fetch(self, outcome: PollOutcome) -> None:
        del outcome
        self.calls.append("run_sensor_fetch")
        if self.sensor_fetch_hook is not None:
            await self.sensor_fetch_hook()
        if err := self.fail_on.get("run_sensor_fetch"):
            raise err

    async def async_refresh_sensors(
        self, *, notify: bool = True, raise_on_error: bool = False
    ) -> None:
        self.sensor_refresh_args.append((notify, raise_on_error))
        self._record("async_refresh_sensors")

    async def _reconcile_nvr_arm_mode(self) -> None:
        self._record("reconcile_nvr_arm_mode")

    async def _reconcile_sirens(self) -> None:
        self._record("reconcile_sirens")

    async def _reconcile_external_arm_profiles(self) -> None:
        self._record("reconcile_external_arm_profiles")

    async def _fetch_cameras(self) -> None:
        self._record("cameras")

    async def _fetch_lights(self) -> None:
        self._record("lights")

    async def _fetch_nvr(self) -> bool:
        self._record("nvr")
        if self.nvr_after_fetch is not None:
            self.data["nvrs"] = self.nvr_after_fetch
        return self.nvr_published

    async def _probe_global_alarm_manager(self) -> None:
        self._record("probe_gam")
        if self.global_alarm_after_probe is not None:
            self.data["global_alarm_manager"] = self.global_alarm_after_probe

    async def _fetch_chimes(self) -> None:
        self._record("chimes")

    async def _fetch_viewers(self) -> None:
        self._record("viewers")

    async def _fetch_liveviews(self) -> None:
        self._record("liveviews")

    async def _fetch_fobs(self) -> None:
        self._record("fobs")

    async def _fetch_link_stations(self) -> None:
        self._record("link_stations")

    async def _fetch_alarm_hubs(self) -> None:
        self._record("alarm_hubs")

    async def _fetch_sirens(self) -> None:
        self._record("sirens")
        if self.sirens_after_fetch is not None:
            self.data["sirens"] = self.sirens_after_fetch

    async def _fetch_speakers(self) -> None:
        self._record("speakers")

    async def _fetch_external_arm_profiles(self) -> None:
        self._record("external_arm_profiles")
        if self.profiles_after_fetch is not None:
            self.data["external_arm_profiles"] = self.profiles_after_fetch

    def _handle_auth_error(self, err: UniFiAuthenticationError) -> None:
        self.calls.append("handle_auth_error")
        raise ConfigEntryAuthFailed(str(err)) from err

    def _handle_connection_error(self, err: UniFiConnectionError) -> None:
        self.calls.append("handle_connection_error")
        msg = f"conn:{err}"
        raise RuntimeError(msg) from err

    def _handle_timeout_error(self, err: UniFiTimeoutError) -> None:
        self.calls.append("handle_timeout_error")
        msg = f"timeout:{err}"
        raise RuntimeError(msg) from err

    def _handle_response_error(self, err: UniFiResponseError) -> None:
        self.calls.append("handle_response_error")
        msg = f"resp:{err}"
        raise RuntimeError(msg) from err

    def _handle_generic_error(self, err: Exception) -> None:
        self.calls.append("handle_generic_error")
        msg = f"generic:{err}"
        raise RuntimeError(msg) from err

    def _record_poll_failure(self, err: Exception) -> None:
        self.failures.append(err)

    def _record_poll_success(self) -> None:
        self.successes += 1


class TestProtectPollOrchestration:
    """Tests for async_run_protect_poll."""

    @pytest.mark.asyncio
    async def test_no_protect_client_returns_existing_data(self) -> None:
        """Missing protect_client short-circuits without running any fetch."""
        host = _FakePollHost(protect_client=None)
        result = await async_run_protect_poll(host)
        assert result is host.data
        assert host.calls == []
        assert host.successes == 0

    @pytest.mark.asyncio
    async def test_serial_fetch_order_and_boundaries(self) -> None:
        """Families run serially inside PollStarted/PollCompleted boundaries."""
        host = _FakePollHost(external_alarm_manager=False)
        result = await async_run_protect_poll(host)

        assert result is host.data
        assert host.sensor_refresh_args == [(False, True)]
        assert host.calls == [
            f"apply:{PollStarted.__name__}",
            "cameras",
            "lights",
            "async_refresh_sensors",
            "nvr",
            "probe_gam",
            "chimes",
            "viewers",
            "liveviews",
            "fobs",
            "link_stations",
            "alarm_hubs",
            "sirens",
            "speakers",
            "disable_external_arm_profiles",
            "mark_poll_complete",
            f"apply:{PollCompleted.__name__}",
        ]
        assert host.successes == 1
        assert host.failures == []

    @pytest.mark.asyncio
    async def test_external_arm_profiles_fetched_when_enabled(self) -> None:
        """External arm profiles are fetched instead of disabled when enabled."""
        host = _FakePollHost(external_alarm_manager=True)
        await async_run_protect_poll(host)

        assert "external_arm_profiles" in host.calls
        assert "disable_external_arm_profiles" not in host.calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("err", "expected_handler", "expected_recorded_backoff", "expected_auth"),
        [
            (ConfigEntryAuthFailed("bad auth"), None, False, True),
            (
                UniFiAuthenticationError("unauth", status_code=401),
                "handle_auth_error",
                False,
                True,
            ),
            (
                UniFiConnectionError("offline"),
                "handle_connection_error",
                False,
                False,
            ),
            (
                UniFiTimeoutError("timed out"),
                "handle_timeout_error",
                True,
                False,
            ),
            (
                UniFiResponseError("rate limit", status_code=429),
                "handle_response_error",
                True,
                False,
            ),
            (
                UniFiResponseError("bad request", status_code=400),
                "handle_response_error",
                False,
                False,
            ),
            (ValueError("boom"), "handle_generic_error", False, False),
        ],
    )
    async def test_exception_precedence_and_backoff_recording(
        self,
        err: Exception,
        expected_handler: str | None,
        expected_recorded_backoff: bool,  # noqa: FBT001
        expected_auth: bool,  # noqa: FBT001
    ) -> None:
        """Each exception class routes to its exact handler and cycle flags."""
        host = _FakePollHost()
        host.fail_on["lights"] = err
        recorded: list[tuple[Exception, bool, bool]] = []
        orig_record = host._poll_cycles.record_cycle_exception

        def _spy_record(
            exc: Exception,
            *,
            recorded_backoff: bool = False,
            auth_failed: bool = False,
        ) -> None:
            recorded.append((exc, recorded_backoff, auth_failed))
            orig_record(exc, recorded_backoff=recorded_backoff, auth_failed=auth_failed)

        host._poll_cycles.record_cycle_exception = _spy_record  # type: ignore[method-assign]

        with pytest.raises((ConfigEntryAuthFailed, RuntimeError)):
            await async_run_protect_poll(host)

        assert recorded == [(err, expected_recorded_backoff, expected_auth)]
        if expected_handler is None:
            assert not any(c.startswith("handle_") for c in host.calls)
        else:
            assert host.calls[-1] == expected_handler
        assert host._poll_cycles._active_cycles == 0
        assert host.successes == 0


class TestProtectReconcileAndSensorRefresh:
    """Tests for reconcile helpers and sensor refresh coalescing."""

    @pytest.mark.asyncio
    async def test_reconcile_refresh_routes_auth_failed_to_reauth(self) -> None:
        """Auth failure on sensor reconcile starts reauth and continues cycle."""
        host = _FakePollHost()
        host.fail_on["async_refresh_sensors"] = ConfigEntryAuthFailed("expired")

        await async_run_reconcile_refresh(host)

        host.entry_mock.async_start_reauth.assert_called_once_with(host.hass)
        assert "reconcile_nvr_arm_mode" in host.calls
        assert "reconcile_sirens" in host.calls
        assert "reconcile_external_arm_profiles" in host.calls
        assert host._poll_cycles._active_cycles == 0
        assert host.successes == 0

    @pytest.mark.asyncio
    async def test_reconcile_helpers_notify_only_on_change(self) -> None:
        """Reconcile helpers notify listeners only when relevant state changed."""
        host = _FakePollHost(external_alarm_manager=True)

        await async_reconcile_nvr_arm_mode(host)
        await async_reconcile_sirens(host)
        await async_reconcile_external_arm_profiles(host)
        assert host.notifications == 0

        host.nvr_published = True
        host.nvr_after_fetch = {"nvr1": {"armed": True}}
        await async_reconcile_nvr_arm_mode(host)
        assert host.notifications == 0

        host.nvr_published = False
        host.nvr_after_fetch = {"nvr1": {"armed": False}}
        await async_reconcile_nvr_arm_mode(host)
        assert host.notifications == 1

        host.global_alarm_after_probe = True
        await async_reconcile_nvr_arm_mode(host)
        assert host.notifications == 2

        host.sirens_after_fetch = {"siren1": {"active": True}}
        await async_reconcile_sirens(host)
        assert host.notifications == 3

        host.profiles_after_fetch = {"p1": {"armed": True}}
        await async_reconcile_external_arm_profiles(host)
        assert host.notifications == 4

    @pytest.mark.asyncio
    async def test_refresh_sensors_coalesces_waiter_and_caps_loop(self) -> None:
        """Overlapping callers coalesce onto one follow-up capped at MAX iterations."""
        host = _FakePollHost()
        fetches = 0

        async def _always_mark_pending() -> None:
            nonlocal fetches
            fetches += 1
            host._sensor_refresh_pending = True

        host.sensor_fetch_hook = _always_mark_pending
        await async_refresh_sensors(host, notify=False, raise_on_error=True)

        assert fetches == MAX_SENSOR_REFRESH_LOOP_ITERATIONS
        assert host._sensor_refresh_task is None

    @pytest.mark.asyncio
    async def test_refresh_sensors_no_client_returns_immediately(self) -> None:
        """Missing protect_client short-circuits sensor refresh."""
        host = _FakePollHost(protect_client=None)
        await async_refresh_sensors(host)
        assert host.calls == []
        assert host.notifications == 0

    @pytest.mark.asyncio
    async def test_refresh_sensors_owner_error_and_auth_paths(self) -> None:
        """Owner loop raises auth failures and honors raise_on_error for others."""
        host = _FakePollHost()
        host.fail_on["run_sensor_fetch"] = RuntimeError("outage")

        await async_refresh_sensors(host, notify=False, raise_on_error=False)
        assert host.notifications == 0

        with pytest.raises(RuntimeError, match="outage"):
            await async_refresh_sensors(host, notify=True, raise_on_error=True)
        assert host.notifications == 1

        host.fail_on["run_sensor_fetch"] = ConfigEntryAuthFailed("expired")
        with pytest.raises(ConfigEntryAuthFailed, match="expired"):
            await async_refresh_sensors(host, notify=True, raise_on_error=False)

    @pytest.mark.asyncio
    async def test_refresh_sensors_waiter_paths(self) -> None:
        """Waiter marks pending follow-up and propagates auth/fetch errors."""
        host = _FakePollHost()
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated_fetch() -> None:
            started.set()
            await release.wait()
            if err := host.fail_on.get("waiter_err"):
                raise err

        host.sensor_fetch_hook = _gated_fetch

        # Non-auth failure path
        host.fail_on["waiter_err"] = RuntimeError("transient")
        owner = asyncio.create_task(
            async_refresh_sensors(host, notify=False, raise_on_error=False)
        )
        await started.wait()
        waiter = asyncio.create_task(
            async_refresh_sensors(host, notify=True, raise_on_error=True)
        )
        await asyncio.sleep(0)
        assert host._sensor_refresh_pending is True
        release.set()
        await owner
        with pytest.raises(RuntimeError, match="transient"):
            await waiter
        assert host.notifications == 1

        # Auth failure path
        started.clear()
        release.clear()
        host.notifications = 0
        host.fail_on["waiter_err"] = ConfigEntryAuthFailed("auth expired")
        owner = asyncio.create_task(
            async_refresh_sensors(host, notify=False, raise_on_error=False)
        )
        await started.wait()
        waiter = asyncio.create_task(
            async_refresh_sensors(host, notify=False, raise_on_error=False)
        )
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(ConfigEntryAuthFailed, match="auth expired"):
            await owner
        with pytest.raises(ConfigEntryAuthFailed, match="auth expired"):
            await waiter
        assert host.notifications == 0
