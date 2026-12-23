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

As `wan_transforms.py` reached 1,999 lines against ADR-011's 2,000-line
non-platform module cap, the pure gateway speedtest transforms, monotonic
per-WAN reconciliation, restore validation, and watcher timestamp functions
were extracted into a flat sibling module `speedtest_transforms.py` (mirroring
`wan_load_balancing.py`). `wan_transforms.py` remains 100% pure with zero
relative imports, `speedtest_transforms.py` imports only standard library
modules, `homeassistant.util.dt`, and pure `.wan_transforms` primitives, and
`data_transforms.py` continues to re-export every public symbol from both
modules without breaking changes.
