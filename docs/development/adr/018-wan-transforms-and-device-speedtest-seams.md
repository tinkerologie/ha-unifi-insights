# ADR-018 — Extract `wan_transforms.py` and `coordinators/device_speedtest.py` seams

- **Date:** 2026-12-14
- **Status:** Accepted
- **Issue:** [#585](https://github.com/tinkerologie/ha-unifi-insights/issues/585)

## Context

Adding local WAN reachability, IPv4/IPv6 extraction, local `geo_info` ISP
metadata, v2 per-WAN speedtest reconciliation, and manual speedtest trigger
orchestration expanded both `data_transforms.py` and `coordinators/device.py`
past the non-platform module size guidance in [ADR-007](007-flat-home-assistant-module-layout.md)
and [ADR-011](011-platform-modules-and-flat-layout-homes.md).

## Decision

1. **Extract `wan_transforms.py` as a pure flat sibling module** mirroring
   `innerspace_transforms.py`. It holds the pure WAN, IPv4/IPv6, local
   `geo_info`, speedtest normalization/reconciliation, restore validation, and
   speedtest watcher timestamp functions. It imports only standard library
   modules and `homeassistant.util.dt` (no coordinator, entity, or integration
   imports). `data_transforms.py` re-exports its public symbols so existing
   imports and `__all__` remain unchanged, and `tests/test_data_transforms.py`
   enforces the pure-import contract on both modules.
2. **Extract `coordinators/device_speedtest.py` as an internal helper seam**
   mirroring `coordinators/device_inventory.py` and `coordinators/config_sections.py`.
   It owns session-scoped speedtest runtime state (`v2_supported`,
   `targeted_supported`, `in_progress`, background watcher tasks, WAN interface
   caches, and latched speedtest records), v2 history polling, site gateway
   reconciliation, and completion watcher orchestration.
   `UnifiInsightsDeviceCoordinator` composes `DeviceSpeedtestHelper` and remains
   the sole public write owner per [ADR-010](010-one-owner-per-write-command.md).

## Alternatives

- **Keep all WAN/speedtest code inline in `data_transforms.py` and
  `coordinators/device.py`:** violates the ADR-011 module size budget and mixes
  WAN/speedtest runtime state with general device polling.
- **Create a standalone speedtest coordinator:** splits gateway device state
  across two coordinators and complicates atomic device snapshot publication.

## Consequences

- `wan_transforms.py` stays under the 2,000-line ADR-011 budget and can be
  tested in complete isolation without Home Assistant coordinators or entities.
- `coordinators/device_speedtest.py` isolates speedtest runtime state and
  watcher lifecycle while keeping `UnifiInsightsDeviceCoordinator` as the single
  public entry point and snapshot owner.
- All public imports from `data_transforms.py` and public methods/properties on
  `UnifiInsightsDeviceCoordinator` remain backward-compatible.

## Amendment (2026-12-23, #635)

`wan_transforms.py` reached 1,999 lines, just below the 2,000-line ADR-011 cap
for non-platform modules. We moved the pure gateway speedtest transforms into a
flat sibling module, `speedtest_transforms.py`, mirroring
`wan_load_balancing.py`. This module owns monotonic per-WAN reconciliation,
restore validation, and watcher timestamp helpers. `wan_transforms.py` stays
pure and has no relative imports. `speedtest_transforms.py` imports only
standard library modules, `homeassistant.util.dt`, and pure `.wan_transforms`
helpers. `data_transforms.py` re-exports every public symbol from both modules
with no breaking changes.

## Amendment (2026-12-28, #642)

Parallelizing startup probes, coordinator refreshes, and per-site/family reads
required headroom under the [ADR-011](011-platform-modules-and-flat-layout-homes.md)
non-platform line caps (`coordinators/device.py` was `3,200/3,200`,
`coordinators/protect.py` was `2,097/2,100`, and `__init__.py` was `1,869/2,000`).
We record three flat internal seams under `coordinators/`:

1. **`coordinators/device_fetch.py`** — Site-level v1/legacy/VPN fetch,
   per-device statistics/port-metrics/details reads, and shared leaf-read
   semaphore coordination for `UnifiInsightsDeviceCoordinator`, mirroring
   `coordinators/device_speedtest.py`. `UnifiInsightsDeviceCoordinator` remains
   the sole snapshot and write owner per [ADR-010](010-one-owner-per-write-command.md).
2. **`coordinators/protect_poll.py`** — Concurrent Protect family poll
   orchestration, periodic reconcile ticks, and bounded sensor coalescing for
   `UnifiInsightsProtectCoordinator`. All cache writes remain routed through
   `protect_events.py` via `_apply()` ([ADR-012](012-pure-protect-state-reconciler.md)).
3. **`coordinators/startup.py`** — Entry startup task owner
   (`async_refresh_initial_data` and `AccessStartup`) that overlaps Config,
   Device, Protect, InnerSpace, Drive, and eligible Access initial refreshes
   with Config-first error precedence and full task draining on failure or
   cancellation. During that first refresh only, `UnifiInsightsConfigCoordinator`
   hands `UnifiInsightsDeviceCoordinator` a private one-shot immutable
   `StartupSiteView` once sites and legacy site names settle, while Device holds
   snapshot publication, stale-device cleanup, and 5 s WAN fast-poller
   activation until Config succeeds. Subsequent Device polls and all write
   commands continue reading Config's published mapping per ADR-010.
