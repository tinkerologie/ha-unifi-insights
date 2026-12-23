# Copyright 2026 UniFi Insights contributors
"""Tests for script/import_smoke.py."""

from __future__ import annotations

import ast
import importlib.util
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from .fixtures.deprecations import HANDLER as DEPRECATION_REPORTS
from .fixtures.deprecations import DeprecationReportHandler

if TYPE_CHECKING:
    from collections.abc import Generator

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "script" / "import_smoke.py"


@pytest.fixture(scope="module")
def smoke() -> Any:
    """Load the import_smoke script as a module."""
    spec = importlib.util.spec_from_file_location("import_smoke", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def fake_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Path]:
    """Return a scratch import root and forget the modules imported from it."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    before = set(sys.modules)
    yield tmp_path
    for name in set(sys.modules) - before:
        del sys.modules[name]


def _package(root: Path, files: dict[str, str]) -> Path:
    package_dir = root / "smoke_ns" / "fake_integration"
    for name, source in {"__init__.py": "", **files}.items():
        path = package_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    (root / "smoke_ns" / "__init__.py").write_text("")
    return package_dir


def test_module_names_lists_the_package_first(smoke: Any) -> None:
    """The real integration is listed package first, then by depth."""
    names = smoke.module_names()

    assert names[0] == "custom_components.unifi_insights"
    assert "custom_components.unifi_insights.sensor" in names
    assert "custom_components.unifi_insights.coordinators" in names
    depths = [name.count(".") for name in names]
    assert depths == sorted(depths)


def test_clean_package_passes(
    smoke: Any, fake_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A package without deprecated use exits 0."""
    package_dir = _package(fake_root, {"ok.py": "VALUE = 1\n"})

    assert smoke.run(package_dir) == 0
    assert "No deprecated use by unifi_insights found" in capsys.readouterr().out


def test_deprecations_reports_and_import_errors_fail(
    smoke: Any, fake_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Own warnings, HA reports and broken imports fail; others are listed."""
    (fake_root / "smoke_third_party.py").write_text(
        "import warnings\n"
        "warnings.warn('library internals', DeprecationWarning, stacklevel=1)\n"
    )
    package_dir = _package(
        fake_root,
        {
            "own.py": (
                "import warnings\n"
                "import smoke_third_party\n"
                "warnings.warn('own use', DeprecationWarning, stacklevel=1)\n"
                "warnings.warn('not a deprecation', UserWarning, stacklevel=1)\n"
            ),
            "reported.py": (
                "import logging\n"
                "logging.getLogger('homeassistant.helpers.frame').warning(\n"
                "    \"Detected that custom integration 'unifi_insights' uses X\"\n"
                ")\n"
            ),
            "broken.py": "from smoke_missing import thing\n",
        },
    )

    try:
        assert smoke.run(package_dir) == 1
    finally:
        DEPRECATION_REPORTS.pop_reports()

    out = capsys.readouterr().out
    assert "3 problem(s) in unifi_insights" in out
    assert "DeprecationWarning: own use" in out
    assert "Home Assistant report: homeassistant.helpers.frame" in out
    assert "import smoke_ns.fake_integration.broken failed" in out
    assert "ignored third-party DeprecationWarning: library internals" in out
    assert "not a deprecation" not in out


REPORTS = {
    "frame helper": "Detected that custom integration 'unifi_insights' uses X",
    "deprecated constant": "The deprecated constant X was used from unifi_insights.",
    "deprecated entity attribute": (
        "custom_components.unifi_insights.climate::UnifiInsightsClimate provides "
        "the deprecated temperature_unit, this will stop working in Home Assistant "
        "2027.11, use native_temperature_unit instead, please report it"
    ),
}
NOT_REPORTS = {
    "other integration": "Detected that custom integration 'other' uses X",
    "other entity class": (
        "custom_components.other.sensor::OtherSensor provides the deprecated x"
    ),
    "domain prefix": (
        "custom_components.unifi_insights_extra.sensor::Extra provides the deprecated x"
    ),
}


def _handlers(smoke: Any) -> list[Any]:
    return [smoke.ReportHandler(), DeprecationReportHandler()]


def _emit(handler: logging.Handler, message: str) -> None:
    handler.emit(
        logging.LogRecord(
            "homeassistant.helpers.deprecation",
            logging.WARNING,
            __file__,
            1,
            message,
            None,
            None,
        )
    )


@pytest.mark.parametrize("message", REPORTS.values(), ids=REPORTS.keys())
def test_report_patterns_match_every_home_assistant_format(
    smoke: Any, message: str
) -> None:
    """The smoke script and the test fixture both keep each report format."""
    for handler in _handlers(smoke):
        _emit(handler, message)
        assert handler.reports == [f"homeassistant.helpers.deprecation: {message}"]


@pytest.mark.parametrize("message", NOT_REPORTS.values(), ids=NOT_REPORTS.keys())
def test_report_patterns_ignore_other_integrations(smoke: Any, message: str) -> None:
    """Reports about another integration are not attributed to this one."""
    for handler in _handlers(smoke):
        _emit(handler, message)
        assert handler.reports == []


_INTEGRATION_ROOT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "unifi_insights"
)
_EXEMPT_PLATFORM_MODULES: frozenset[str] = frozenset(
    {
        "alarm_control_panel.py",
        "binary_sensor.py",
        "button.py",
        "camera.py",
        "cover.py",
        "device_tracker.py",
        "event.py",
        "image.py",
        "light.py",
        "lock.py",
        "media_player.py",
        "number.py",
        "select.py",
        "sensor.py",
        "siren.py",
        "switch.py",
        "update.py",
    }
)
_DEFAULT_NON_PLATFORM_LINE_CAP = 2000
_LEGACY_LINE_CAPS: dict[str, int] = {
    "coordinators/device.py": 3200,
    "data_transforms.py": 2700,
    "coordinators/protect_events.py": 2150,
    "coordinators/protect.py": 2100,
}


def test_non_platform_modules_respect_line_count_caps() -> None:
    """Enforce ADR-011 non-platform module line-count caps (<= 2,000 or legacy cap)."""
    violations: list[str] = []
    for path in sorted(_INTEGRATION_ROOT.rglob("*.py")):
        rel = path.relative_to(_INTEGRATION_ROOT).as_posix()
        if rel in _EXEMPT_PLATFORM_MODULES:
            continue
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        cap = _LEGACY_LINE_CAPS.get(rel, _DEFAULT_NON_PLATFORM_LINE_CAP)
        if line_count > cap:
            violations.append(f"{rel}: {line_count} lines (cap {cap})")
    assert not violations, (
        "Non-platform modules exceeded ADR-011 line-count cap: " + ", ".join(violations)
    )


def test_entity_and_description_classes_use_unifi_prefix() -> None:
    """Every top-level *Entity and *EntityDescription class starts with 'Unifi'."""
    violations: list[str] = []
    for path in sorted(_INTEGRATION_ROOT.rglob("*.py")):
        rel = path.relative_to(_INTEGRATION_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        violations.extend(
            f"{rel}:{node.lineno} {node.name}"
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name.endswith(("Entity", "EntityDescription"))
            and not node.name.startswith("Unifi")
        )
    assert not violations, (
        "Entity/EntityDescription classes must start with 'Unifi': "
        + ", ".join(violations)
    )


def test_readme_documents_every_service_action() -> None:
    """Every service key in services.yaml is documented in README.md."""
    repo_root = Path(__file__).resolve().parents[1]
    services = yaml.safe_load(
        (_INTEGRATION_ROOT / "services.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(services, dict)
    assert services

    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"\bunifi_insights\.([a-z0-9_]+)\b", readme))
    missing = sorted(
        f"unifi_insights.{name}" for name in services if name not in documented
    )
    assert not missing, (
        "Services declared in services.yaml are missing from README.md: "
        + ", ".join(missing)
    )
