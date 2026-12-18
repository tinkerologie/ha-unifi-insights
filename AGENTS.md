# AI Agent Instructions

## Mandatory Development Workflow for AI Agents

All AI coding assistants MUST strictly adhere to this sequence on every change:

1. **Issue-First:** Never write code or open a PR without an existing GitHub Issue.
2. **Issue Template:** Create issues using the official forms (`01-bug-report.yml` for bugs, `02-enhancement-request.yml` for enhancements).
3. **Branch Discipline:** Always work on a dedicated branch (`feat/<issue-id>-<description>` or `fix/<issue-id>-<description>`). NEVER commit directly to `main`.
4. **Changelog:** Update `CHANGELOG.md` under `## [Unreleased]` only (never inside dated release sections on non-release PRs).
5. **Local Verification:** Run `./script/check`, `./script/mypy`, and `pytest` locally before committing; all checks must pass with zero errors and zero warnings.
6. **PR Template:** Complete every section of `.github/pull_request_template.md`, link the issue (`Closes #<id>` / `Fixes #<id>`, or `Part of #<id>` for partial work; `None` is maintainers-only housekeeping), and check all Pre-Submission Governance boxes with real terminal output.
7. **Draft PR First:** ALWAYS open pull requests as draft (`gh pr create --draft`).
8. **CI Verification:** Wait for CI workflows to run on the draft PR and verify all status checks pass.
9. **Ready for Review:** Only mark the PR ready (`gh pr ready`) once all checks pass and due diligence is verified.
10. **Review Clearance:** Review and resolve all available review comments (Copilot Free PR review is not a required service). Ensure Codecov reports zero errors, zero warnings, and no coverage drop.

## Project Identity & Core Commands

- **Integration:** UniFi Insights | **Domain:** `unifi_insights` | **Class prefix:** `UnifiInsights` (all top-level `*Entity` / `*EntityDescription` classes start with `Unifi`) | **Repo:** `tinkerologie/ha-unifi-insights`
- **Directories:** `custom_components/unifi_insights/` (integration, `coordinators/`, built `frontend/`), `frontend/` (TypeScript + Lit card source), `tests/`, `script/`, `config/` (local HA)

```bash
./script/check                 # Primary pre-commit check: Pyright + Ruff + codespell + Hassfest (if .local/ha-core exists)
./script/lint                  # Auto-format and fix with Ruff
./script/mypy                  # Strict mypy against project HA venv
pre-commit run --all-files     # Full hook suite (ruff, codespell, yamllint, prettier, mypy, pyright, hassfest)
pytest                         # Tests (95% total coverage enforced locally; use --no-cov for quick targeted runs)
pytest --cov-report=xml && python script/check_coverage_per_file.py coverage.xml --fail-under 95
./script/develop               # Start local HA (force restart: pkill -f "hass --config" || true && ./script/develop)
```

- **Local HA:** Restart after modifying Python files, `manifest.json`, `services.yaml`, translations, or config flow. Logs live in `config/home-assistant.log`; enable debug logging with `custom_components.unifi_insights: debug` in `config/configuration.yaml`.
- **Frontend cards (`frontend/`):** Run `cd frontend && npm ci && npm run lint && npm run typecheck && npm test -- --coverage && npm run build && npm run size` and commit rebuilt `custom_components/unifi_insights/frontend/*.js`.

## Non-Obvious Guardrails

### Upstream-First API Library (ADR-008)

- All device I/O goes through `unifi-official-api` from PyPI using `async_get_clientsession(hass)` (`inject-websession`).
- NEVER add ad-hoc HTTP clients, vendor library code, or monkey-patch/shim library behavior.
- **Fix upstream first:** fix missing or broken endpoints, models, or exceptions in `tinkerologie/unifi-official-api`, release a new version, then raise the identical pin in `custom_components/unifi_insights/manifest.json`, `pyproject.toml`, and `requirements.txt` (read `manifest.json` for current pins).

### Architecture & Module Layout (ADR-007 / ADR-010 / ADR-011 / ADR-013)

- Keep strict layering: `Entities → Coordinator → API Client` (never skip layers).
- Store per-entry runtime state in `entry.runtime_data` (`UnifiInsightsData` / `CarrierFabricData`) — never in `hass.data[DOMAIN]` (`HassKey` is for component singletons only).
- Read facade records via `data_transforms.py` lookups and never mutate snapshots (ADR-013).
- Route every write command directly through its owning coordinator (`async_execute_command`, ADR-010).
- Place every entity in its flat platform module (17 platforms, one section per source), keep non-platform modules `<= 2,000` lines, and never create `helpers/`, `common/`, `shared/`, or `lib/` packages.
- Use `get_field()` and `first_not_none()` so camelCase/snake_case and falsy `0`/`False` values are never dropped.

### Home Assistant Quality Scale (Bronze–Platinum, Mandatory)

Strictly satisfy all applicable rules from <https://developers.home-assistant.io/docs/core/integration-quality-scale/rules> (targeting HA 2026.10+):

- **Bronze:** `action-setup`, `appropriate-polling`, `brands`, `common-modules`, `config-flow` (`data_description`), `config-flow-test-coverage`, `dependency-transparency`, `entity-event-setup`, `entity-unique-id`, `has-entity-name`, `runtime-data`, `test-before-configure`, `test-before-setup`, `unique-config-entry`
- **Silver:** `action-exceptions`, `config-entry-unloading`, `entity-unavailable`, `integration-owner`, `log-when-unavailable`, `parallel-updates`, `reauthentication-flow`, `test-coverage` (≥95% per-file branch coverage)
- **Gold:** `devices`, `diagnostics` (3-layer redaction), `discovery`, `discovery-update-info`, `dynamic-devices`, `entity-category`, `entity-device-class`, `entity-disabled-by-default`, `entity-translations`, `exception-translations`, `icon-translations`, `reconfiguration-flow`, `repair-issues`, `stale-devices`
- **Platinum:** `async-dependency`, `inject-websession`, `strict-typing`
- Call out non-applicable rules briefly in your summary; explicitly flag any conflict with a developer request before proceeding.

### Breaking Changes

- NEVER change entity IDs, unique IDs, config entry data schemas, state/attribute formats, service signatures, or remove config options without explicit developer approval.
- Warn first with concrete user impact and migration options. When approved, document with a `BREAKING CHANGE:` commit footer and `CHANGELOG.md` entry.

### Translations, Docs & UniFi API References

- Keep `strings.json` and `custom_components/unifi_insights/translations/en.json` identical; NEVER edit non-English `translations/*.json` automatically.
- Keep content separated: agent instructions (`.github/instructions/`, `AGENTS.md`), developer docs (`docs/`), user docs (`README.md`), and uncommitted scratch notes (`.ai-scratch/`). Ask before creating permanent docs; never drop random markdown files in code directories or `.github/`.
- **UniFi Developer Portal (`developer.ui.com`):** HTML docs are JS-rendered shells. Always resolve current service versions from `https://developer.ui.com/llms.txt`, then fetch `https://developer.ui.com/{service}/{version}/llms.txt` and `https://developer.ui.com/{service}/{version}/openapi.json`.

### Working With Developers & Execution Discipline

- **Conflicts:** Clarify intent and confirm before deviating from documented instructions; suggest instruction updates for permanent changes.
- **Scope:** Implement a single logical feature completely; propose a plan before large refactorings (>10 files or architectural changes); use Conventional Commits (`feat:`, `fix:`, `chore:`, `refactor:`, `docs:`, `test:`).
- **Error recovery & research:** Stop after 3 failed validation attempts and explain what you tried. Make a decision or ask after ~10 file reads rather than looping.
- **Tooling:** Batch independent read-only calls in parallel; run terminal commands sequentially and never edit the same file in parallel.

## Context Pointers (Read Before Editing Matching Areas)

Reach for the matching reference whenever a task touches its area:

- **Entities, base classes, MRO, HA 2026.8–2026.11+ Device Registry & lifecycle hooks** (`via_device_id`, `config_entry_id`, dataclass `DeviceInfo`, `async_entity_id_changed`, `RestoreEntity`) → `.github/instructions/entities.instructions.md`
- **Multi-coordinator architecture, write commands (ADR-010), stale device cleanup, availability logging** → `.github/instructions/coordinator.instructions.md`
- **Config, options, SSDP discovery, reauth, reconfigure flows, unique IDs, `probatio` schemas, selectors** → `.github/instructions/config_flow.instructions.md`
- **Service actions (`async_setup` registration, `service_targets.py` routing, HA 2026.10+ helpers, translated errors)** → `.github/instructions/service_actions.instructions.md` & `.github/instructions/services_yaml.instructions.md`
- **`unifi-official-api` client usage, exception mapping, capability probing, `data_transforms.py`** → `.github/instructions/api.instructions.md`
- **Diagnostics three-layer redaction (`TO_REDACT`, client/WiFi redaction, `_anonymize_macs`)** → `.github/instructions/diagnostics.instructions.md`
- **Repair issues (`ir.async_create_issue`, `RepairsFlow`)** → `.github/instructions/repairs.instructions.md`
- **Translations (`strings.json`, `translations/en.json`) & icon translations (`icons.json`)** → `.github/instructions/translations.instructions.md`
- **Manifest metadata, dependencies, and authoritative version pins** → `custom_components/unifi_insights/manifest.json` & `.github/instructions/manifest.instructions.md`
- **Tests, fixtures, ≥95% per-file branch coverage, deprecation guards, `ha-next` compatibility** → `.github/instructions/tests.instructions.md`
- **Language & config style** (Python 3.14+, YAML, JSON, Markdown, `config/configuration.yaml`) → `.github/instructions/{python,yaml,json,markdown,configuration_yaml}.instructions.md`
- **Frontend Lovelace cards** (`--ha-*` tokens, `getGridOptions()`, `hass.formatEntityName`, a11y, bundled chunks) → `frontend/` & `docs/development/adr/005-bundled-dashboard-cards-with-versioned-contracts.md`
- **Domain terminology** → `GLOSSARY.md`
- **Architecture Decision Records (ADR-001 through ADR-019)** → `docs/development/adr/`
- **Compact review checklist & other agent entry points** → `.github/copilot-instructions.md` (`CLAUDE.md` and `GEMINI.md` point here)

## Issue & PR Governance

Full org-wide rules live in [GOVERNANCE.md](https://github.com/tinkerologie/.github/blob/main/GOVERNANCE.md):

- Open an issue first (`[Bug]:` or `[Enhancement]:` prefix) and link it in **Related Issues** (`Closes #`, `Fixes #`, `Resolves #`, or `Part of #`; `None` is maintainers-only housekeeping).
- Contributors without write access may have at most 2 open non-draft PRs and must not edit files already modified by another open PR (`CHANGELOG.md`, translations, `README.md`, built bundles).
- Fix every numbered item reported by Tinkerologie-Bot, rebase on `main` before review, and resolve `conflicts` first (keeping all `[Unreleased]` entries).
- Meet `codecov/patch` (≥90% patch coverage; never weaken coverage gates) and respect stale/protected-label exemptions in `.github/workflows/stale.yml`.
