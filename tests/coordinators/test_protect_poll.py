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
        self.fail_on: dict[str, BaseException] = {}
        self.hooks: dict[str, Any] = {}
        self.sensor_fetch_hook: Any = None

    def _record(self, name: str) -> None:
        self.calls.append(name)
        if err := self.fail_on.get(name):
            raise err

    async def _run_step(self, name: str) -> None:
        self.calls.append(name)
        if hook := self.hooks.get(name):
            await hook()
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
        await self._run_step("async_refresh_sensors")

    async def _reconcile_nvr_arm_mode(self) -> None:
        self._record("reconcile_nvr_arm_mode")

    async def _reconcile_sirens(self) -> None:
        self._record("reconcile_sirens")

    async def _reconcile_external_arm_profiles(self) -> None:
        self._record("reconcile_external_arm_profiles")

    async def _fetch_cameras(self) -> None:
        await self._run_step("cameras")

    async def _fetch_lights(self) -> None:
        await self._run_step("lights")

    async def _fetch_nvr(self) -> bool:
        await self._run_step("nvr")
        if self.nvr_after_fetch is not None:
            self.data["nvrs"] = self.nvr_after_fetch
        return self.nvr_published

    async def _probe_global_alarm_manager(self) -> None:
        await self._run_step("probe_gam")
        if self.global_alarm_after_probe is not None:
            self.data["global_alarm_manager"] = self.global_alarm_after_probe

    async def _fetch_chimes(self) -> None:
        await self._run_step("chimes")

    async def _fetch_viewers(self) -> None:
        await self._run_step("viewers")

    async def _fetch_liveviews(self) -> None:
        await self._run_step("liveviews")

    async def _fetch_fobs(self) -> None:
        await self._run_step("fobs")

    async def _fetch_link_stations(self) -> None:
        await self._run_step("link_stations")

    async def _fetch_alarm_hubs(self) -> None:
        await self._run_step("alarm_hubs")

    async def _fetch_sirens(self) -> None:
        await self._run_step("sirens")
        if self.sirens_after_fetch is not None:
            self.data["sirens"] = self.sirens_after_fetch

    async def _fetch_speakers(self) -> None:
        await self._run_step("speakers")

    async def _fetch_external_arm_profiles(self) -> None:
        await self._run_step("external_arm_profiles")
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
    async def test_poll_boundaries_and_nvr_chain_order(self) -> None:
        """All families run inside PollStarted/PollCompleted with NVR chain ordered."""
        host = _FakePollHost(external_alarm_manager=False)
        result = await async_run_protect_poll(host)

        assert result is host.data
        assert host.sensor_refresh_args == [(False, True)]
        assert host.calls[0] == f"apply:{PollStarted.__name__}"
        assert host.calls[-2:] == [
            "mark_poll_complete",
            f"apply:{PollCompleted.__name__}",
        ]
        middle = host.calls[1:-2]
        expected_steps = [
            "cameras",
            "lights",
            "async_refresh_sensors",
            "nvr",
            "probe_gam",
            "disable_external_arm_profiles",
            "chimes",
            "viewers",
            "liveviews",
            "fobs",
            "link_stations",
            "alarm_hubs",
            "sirens",
            "speakers",
        ]
        assert sorted(middle) == sorted(expected_steps)
        assert (
            middle.index("nvr")
            < middle.index("probe_gam")
            < middle.index("disable_external_arm_profiles")
        )
        assert host.successes == 1
        assert host.failures == []

    @pytest.mark.asyncio
    async def test_external_arm_profiles_fetched_when_enabled(self) -> None:
        """External arm profiles are fetched after NVR and GAM probe when enabled."""
        host = _FakePollHost(external_alarm_manager=True)
        await async_run_protect_poll(host)

        assert "external_arm_profiles" in host.calls
        assert "disable_external_arm_profiles" not in host.calls
        assert (
            host.calls.index("nvr")
            < host.calls.index("probe_gam")
            < host.calls.index("external_arm_profiles")
        )

    @pytest.mark.asyncio
    async def test_independent_families_run_concurrently_while_nvr_chain_is_serial(
        self,
    ) -> None:
        """All 12 family tasks overlap while NVR -> GAM -> profiles stays serial."""
        host = _FakePollHost(external_alarm_manager=True)
        top_level_families = (
            "cameras",
            "lights",
            "async_refresh_sensors",
            "nvr",
            "chimes",
            "viewers",
            "liveviews",
            "fobs",
            "link_stations",
            "alarm_hubs",
            "sirens",
            "speakers",
        )
        started: dict[str, asyncio.Event] = {
            name: asyncio.Event() for name in top_level_families
        }
        release_top_level = asyncio.Event()
        gam_started = asyncio.Event()
        release_gam = asyncio.Event()

        def _make_barrier(name: str) -> Any:
            async def _hook() -> None:
                started[name].set()
                await release_top_level.wait()

            return _hook

        for family in top_level_families:
            host.hooks[family] = _make_barrier(family)

        async def _gam_hook() -> None:
            gam_started.set()
            await release_gam.wait()

        host.hooks["probe_gam"] = _gam_hook

        async with asyncio.timeout(5):
            poll_task = asyncio.create_task(async_run_protect_poll(host))
            for event in started.values():
                await event.wait()

            # PollStarted ran first; NVR followers and PollCompleted have not run yet.
            assert host.calls[0] == f"apply:{PollStarted.__name__}"
            assert "probe_gam" not in host.calls
            assert "external_arm_profiles" not in host.calls
            assert "mark_poll_complete" not in host.calls
            assert f"apply:{PollCompleted.__name__}" not in host.calls

            release_top_level.set()
            await gam_started.wait()
            assert "external_arm_profiles" not in host.calls
            assert "mark_poll_complete" not in host.calls

            release_gam.set()
            await poll_task

        assert (
            host.calls.index("nvr")
            < host.calls.index("probe_gam")
            < host.calls.index("external_arm_profiles")
            < host.calls.index("mark_poll_complete")
            < host.calls.index(f"apply:{PollCompleted.__name__}")
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "auth_err",
        [
            pytest.param(ConfigEntryAuthFailed("bad auth"), id="config_entry_auth"),
            pytest.param(
                UniFiAuthenticationError("unauth", status_code=401),
                id="unifi_auth",
            ),
        ],
    )
    async def test_siblings_settle_and_auth_error_beats_transient_error(
        self, auth_err: Exception
    ) -> None:
        """All sibling tasks finish before poll exit and auth errors win over others."""
        host = _FakePollHost()
        cameras_failed = asyncio.Event()
        sibling_finished = asyncio.Event()

        async def _cameras_hook() -> None:
            cameras_failed.set()

        async def _lights_hook() -> None:
            await cameras_failed.wait()

        async def _speakers_hook() -> None:
            await cameras_failed.wait()
            await asyncio.sleep(0)
            sibling_finished.set()

        host.hooks["cameras"] = _cameras_hook
        host.hooks["lights"] = _lights_hook
        host.hooks["speakers"] = _speakers_hook
        host.fail_on["cameras"] = UniFiTimeoutError("cameras timed out")
        host.fail_on["lights"] = auth_err

        with pytest.raises(ConfigEntryAuthFailed):
            await async_run_protect_poll(host)

        assert sibling_finished.is_set()
        assert "mark_poll_complete" not in host.calls
        assert f"apply:{PollCompleted.__name__}" not in host.calls
        assert host.successes == 0
        assert host._poll_cycles._active_cycles == 0

    @pytest.mark.asyncio
    async def test_error_precedence_base_exception_and_declared_family_order(
        self,
    ) -> None:
        """BaseException beats auth; equal-priority errors follow declared order."""
        # 1. Non-Exception BaseException beats ConfigEntryAuthFailed.
        host_cancel = _FakePollHost()
        host_cancel.fail_on["cameras"] = ConfigEntryAuthFailed("expired")
        host_cancel.fail_on["sirens"] = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await async_run_protect_poll(host_cancel)
        assert "mark_poll_complete" not in host_cancel.calls
        assert f"apply:{PollCompleted.__name__}" not in host_cancel.calls
        assert host_cancel._poll_cycles._active_cycles == 0

        # 2. Declared family order among equal-priority auth errors (lights < sensors).
        host_auth = _FakePollHost()
        host_auth.fail_on["lights"] = UniFiAuthenticationError(
            "lights auth", status_code=401
        )
        host_auth.fail_on["async_refresh_sensors"] = ConfigEntryAuthFailed(
            "sensors auth"
        )
        with pytest.raises(ConfigEntryAuthFailed, match="lights auth"):
            await async_run_protect_poll(host_auth)
        assert "handle_auth_error" in host_auth.calls

        # 3. Declared family order among non-auth errors even when a later
        # family fails first.
        host_order = _FakePollHost()
        chimes_failed = asyncio.Event()

        async def _lights_wait_hook() -> None:
            await chimes_failed.wait()

        async def _chimes_fail_hook() -> None:
            chimes_failed.set()

        host_order.hooks["lights"] = _lights_wait_hook
        host_order.hooks["chimes"] = _chimes_fail_hook
        host_order.fail_on["lights"] = UniFiConnectionError("lights conn")
        host_order.fail_on["chimes"] = UniFiTimeoutError("chimes timeout")

        with pytest.raises(RuntimeError, match="conn:lights conn"):
            await async_run_protect_poll(host_order)
        assert host_order.calls[-1] == "handle_connection_error"
        assert "mark_poll_complete" not in host_order.calls
        assert f"apply:{PollCompleted.__name__}" not in host_order.calls

    @pytest.mark.asyncio
    async def test_external_cancellation_cancels_and_drains_all_family_tasks(
        self,
    ) -> None:
        """Cancelling the poll cancels and drains every in-flight family task."""
        host = _FakePollHost()
        top_level_families = (
            "cameras",
            "lights",
            "async_refresh_sensors",
            "nvr",
            "chimes",
            "viewers",
            "liveviews",
            "fobs",
            "link_stations",
            "alarm_hubs",
            "sirens",
            "speakers",
        )
        started: dict[str, asyncio.Event] = {
            name: asyncio.Event() for name in top_level_families
        }
        drained: set[str] = set()
        never = asyncio.Event()

        def _make_cancellable(name: str) -> Any:
            async def _hook() -> None:
                started[name].set()
                try:
                    await never.wait()
                finally:
                    # Yield once during cleanup to prove the poll awaits draining.
                    await asyncio.sleep(0)
                    drained.add(name)

            return _hook

        for family in top_level_families:
            host.hooks[family] = _make_cancellable(family)

        async with asyncio.timeout(5):
            poll_task = asyncio.create_task(async_run_protect_poll(host))
            for event in started.values():
                await event.wait()

            poll_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await poll_task

        assert drained == set(top_level_families)
        assert "mark_poll_complete" not in host.calls
        assert f"apply:{PollCompleted.__name__}" not in host.calls
        assert host._poll_cycles._active_cycles == 0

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
        assert "mark_poll_complete" not in host.calls
        assert f"apply:{PollCompleted.__name__}" not in host.calls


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
