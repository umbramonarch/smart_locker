"""
File: test_architecture.py
Description: AST-based architecture tests. Enforce the layered import
             boundaries across smart_locker/, keep SQLAlchemy select(...) out of
             the API route modules, check the dynamic GET /api/config contract,
             and pin docs/openapi.json to the live FastAPI schema.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_architecture.py -v
       Imports are collected with ast.walk, so function-level (lazy) imports
       are checked as well as module-level ones.
"""

import ast
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts import lint_repo
from smart_locker.api.routes import router
from smart_locker.api.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = REPO_ROOT / "smart_locker"
PACKAGE_NAME = PACKAGE_ROOT.name
API_DIR = PACKAGE_ROOT / "api"

LAYER_RULES: dict[str, set[str]] = {
    "domain": {"database", "sync", "services", "api"},
    "security": {"database", "sync", "services", "api"},
    "database": {"sync", "services", "api"},
    "sync": {"api"},
    "services": {"api"},
}

ROUTE_MODULES = (
    "kiosk_routes.py",
    "admin_routes.py",
    "dashboard_routes.py",
    "system_routes.py",
)

CONFIG_ENV_VARS = (
    "SMART_LOCKER_ASSET_LABEL",
    "SMART_LOCKER_MAX_BORROWS",
    "SMART_LOCKER_CALIBRATION_WARN_DAYS",
    "SMART_LOCKER_MIN_SLOTS",
    "SMART_LOCKER_MAX_LOCKER_SLOT",
    "SMART_LOCKER_PENDING_BIND_TTL",
    "SMART_LOCKER_SESSION_TIMEOUT",
)

CONFIG_KEYS = {
    "asset_label",
    "max_borrows",
    "calibration_warn_days",
    "default_visible_slots",
    "max_locker_slot",
    "pending_bind_ttl_seconds",
    "session_timeout_seconds",
}


def _parse(path: Path) -> ast.Module:
    """Parse a Python source file into an AST.

    Args:
        path: Source file to parse.

    Returns:
        The parsed module.
    """
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _relative_id(path: Path) -> str:
    """Return a stable, forward-slash path label for assertion messages."""
    return path.relative_to(PACKAGE_ROOT.parent).as_posix()


def _imported_smart_locker_layers(path: Path) -> set[str]:
    """Collect the top-level smart_locker sub-packages a file imports.

    Handles ``import smart_locker.x``, ``from smart_locker.x import y``,
    ``from smart_locker import x``, and relative imports resolved against the
    file's own package.

    Args:
        path: Source file to inspect.

    Returns:
        Names of the smart_locker sub-packages (``api``, ``database``, ...)
        the file imports from.
    """
    package_parts = list(path.relative_to(PACKAGE_ROOT.parent).parent.parts)
    layers: set[str] = set()

    def add(dotted: str) -> None:
        parts = dotted.split(".")
        if parts[0] == PACKAGE_NAME and len(parts) > 1:
            layers.add(parts[1])

    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package_parts[: len(package_parts) - (node.level - 1)]
                module = ".".join([*base, *(node.module.split(".") if node.module else [])])
            else:
                module = node.module or ""
            add(module)
            if module == PACKAGE_NAME:
                for alias in node.names:
                    layers.add(alias.name)
    return layers


def _layer_files() -> list[tuple[str, Path]]:
    """List every (layer, file) pair governed by LAYER_RULES."""
    return [
        (layer, path)
        for layer in LAYER_RULES
        for path in sorted((PACKAGE_ROOT / layer).rglob("*.py"))
    ]


def _select_usages(path: Path) -> list[str]:
    """Find direct SQLAlchemy ``select`` imports or calls in a file.

    Args:
        path: Source file to inspect.

    Returns:
        Human-readable descriptions of each offending node.
    """
    offences: list[str] = []
    sqlalchemy_aliases: set[str] = set()
    select_names: set[str] = set()
    tree = _parse(path)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "sqlalchemy":
            for alias in node.names:
                if alias.name == "select":
                    select_names.add(alias.asname or alias.name)
                    offences.append(f"line {node.lineno}: from {node.module} import select")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "sqlalchemy":
                    sqlalchemy_aliases.add(alias.asname or alias.name.split(".")[0])

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and (func.id == "select" or func.id in select_names):
            offences.append(f"line {node.lineno}: {func.id}(...)")
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "select"
            and isinstance(func.value, ast.Name)
            and func.value.id in sqlalchemy_aliases
        ):
            offences.append(f"line {node.lineno}: {func.value.id}.select(...)")
    return offences


class TestImportBoundaries:
    """Each layer imports only from the layers below it."""

    def test_layers_discovered(self):
        """Guard against the scan silently covering no files."""
        scanned = {layer for layer, _ in _layer_files()}
        assert scanned == set(LAYER_RULES)

    @pytest.mark.parametrize(
        ("layer", "path"),
        _layer_files(),
        ids=lambda value: _relative_id(value) if isinstance(value, Path) else str(value),
    )
    def test_layer_does_not_import_forbidden_layers(self, layer, path):
        """No file in a layer imports a layer that sits above it."""
        forbidden = LAYER_RULES[layer]
        violations = _imported_smart_locker_layers(path) & forbidden
        assert not violations, (
            f"{_relative_id(path)} ({layer} layer) must not import "
            f"{sorted(violations)}"
        )

    def test_every_package_file_parses(self):
        """Every .py file under smart_locker/ is valid syntax for the scanner."""
        files = sorted(PACKAGE_ROOT.rglob("*.py"))
        assert files
        for path in files:
            _parse(path)

class TestRouteModulesAvoidRawSelect:
    """Route modules delegate every query to repositories and services."""

    @pytest.mark.parametrize("module", ROUTE_MODULES)
    def test_route_module_has_no_select(self, module):
        """No direct sqlalchemy select import or select(...) call."""
        path = API_DIR / module
        assert path.is_file()
        assert not _select_usages(path), (
            f"{_relative_id(path)} builds SQL directly: {_select_usages(path)}"
        )

    def test_select_detector_flags_direct_use(self, tmp_path):
        """The detector catches the import and call forms it guards against."""
        offender = tmp_path / "offender.py"
        offender.write_text(
            "import sqlalchemy as sa\n"
            "from sqlalchemy import select as sel\n"
            "a = sel(1)\n"
            "b = sa.select(1)\n",
            encoding="utf-8",
        )
        found = _select_usages(offender)
        assert len(found) == 3


class TestConfigEndpointContract:
    """GET /api/config exposes every key and re-reads env on each request."""

    @pytest.fixture()
    def config_client(self, monkeypatch):
        """Client against the aggregated router with a clean config env."""
        for name in CONFIG_ENV_VARS:
            monkeypatch.delenv(name, raising=False)
        app = FastAPI()
        app.include_router(router)
        return TestClient(app, client=("127.0.0.1", 50000))

    def test_default_keys_and_values(self, config_client):
        """Unset env returns the behavior-preserving defaults."""
        resp = config_client.get("/api/config")

        assert resp.status_code == 200
        assert resp.json() == {
            "asset_label": "PM number",
            "max_borrows": 15,
            "calibration_warn_days": 14,
            "default_visible_slots": 12,
            "max_locker_slot": 500,
            "pending_bind_ttl_seconds": 60,
            "session_timeout_seconds": 120,
        }

    def test_env_changes_apply_without_restart(self, config_client, monkeypatch):
        """monkeypatch.setenv changes the next response of the same client."""
        before = config_client.get("/api/config").json()
        assert set(before) == CONFIG_KEYS

        monkeypatch.setenv("SMART_LOCKER_ASSET_LABEL", "Asset ID")
        monkeypatch.setenv("SMART_LOCKER_MAX_BORROWS", "7")
        monkeypatch.setenv("SMART_LOCKER_CALIBRATION_WARN_DAYS", "30")
        monkeypatch.setenv("SMART_LOCKER_MIN_SLOTS", "20")
        monkeypatch.setenv("SMART_LOCKER_MAX_LOCKER_SLOT", "60")
        monkeypatch.setenv("SMART_LOCKER_PENDING_BIND_TTL", "90")
        monkeypatch.setenv("SMART_LOCKER_SESSION_TIMEOUT", "300")

        after = config_client.get("/api/config").json()

        assert after == {
            "asset_label": "Asset ID",
            "max_borrows": 7,
            "calibration_warn_days": 30,
            "default_visible_slots": 20,
            "max_locker_slot": 60,
            "pending_bind_ttl_seconds": 90,
            "session_timeout_seconds": 300,
        }
        assert after != before


class TestOpenApiSchemaExport:
    """docs/openapi.json must stay identical to the live FastAPI schema."""

    def test_openapi_json_matches_live_schema(self):
        """Full dict equality: any route, docstring, or schema drift fails CI.

        FastAPI embeds each route handler's docstring as the operation's
        ``description``, so even a wording tweak drifts the exported schema.
        Regenerate the file with ``python -m scripts.export_openapi``.
        """
        exported = json.loads((REPO_ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))

        assert exported == create_app().openapi()


class TestRepositoryStaticAnalyzer:
    """Full repository static analysis (scripts/lint_repo.py) passes."""

    def test_all_eight_subpackages_obey_layer_boundaries(self):
        """All 8 smart_locker subpackages obey ALLOWED_LAYER_IMPORTS."""
        assert lint_repo.check_layer_boundaries(REPO_ROOT) == []

    def test_file_headers_and_filename_parity(self):
        """Every Python and frontend file has a valid header block."""
        assert lint_repo.check_file_headers(REPO_ROOT) == []

    def test_frontend_dom_ids_and_no_duplicates(self):
        """No duplicate HTML IDs and every static JS getElementById resolves."""
        assert lint_repo.check_frontend_dom_ids(REPO_ROOT) == []

    def test_frontend_css_variables_defined(self):
        """Every CSS custom property var(--foo) without fallback is defined."""
        assert lint_repo.check_frontend_css_variables(REPO_ROOT) == []

    def test_frontend_api_paths_and_sse_events_match_backend(self):
        """Frontend /api/... calls match docs/openapi.json and SSE events match."""
        assert lint_repo.check_frontend_api_and_sse_contracts(REPO_ROOT) == []

    def test_kiosk_inputs_suppress_native_osk(self):
        """Every text/search <input> in index.html sets inputmode='none'."""
        assert lint_repo.check_kiosk_inputs_suppress_native_osk(REPO_ROOT) == []

    def test_deploy_lf_endings_and_env_template_parity(self):
        """Deploy files use LF and .env templates document all settings.py vars."""
        assert lint_repo.check_deploy_and_env_templates(REPO_ROOT) == []

    def test_env_template_check_catches_missing_env_int_or_unanchored_var(
        self, tmp_path
    ):
        """check_deploy_and_env_templates checks _env_int vars and anchored KEY= lines."""
        (tmp_path / "config").mkdir()
        (tmp_path / "deploy").mkdir()
        (tmp_path / "config" / "settings.py").write_text(
            'A = os.getenv("SMART_LOCKER_FOO", "1")\n'
            'B = _env_int("SMART_LOCKER_BAR", 5, minimum=1)\n',
            encoding="utf-8",
        )
        # Mentioning SMART_LOCKER_BAR only in prose (not ^#?\s*KEY=) must fail.
        (tmp_path / ".env.example").write_text(
            "SMART_LOCKER_FOO=1\n# See SMART_LOCKER_BAR in docs\n",
            encoding="utf-8",
        )
        (tmp_path / "deploy" / ".env.pi.example").write_bytes(
            b"SMART_LOCKER_FOO=1\n# SMART_LOCKER_BAR=5\n"
        )
        errs = lint_repo.check_deploy_and_env_templates(tmp_path)
        assert errs == [
            "config/settings.py variable SMART_LOCKER_BAR missing from .env.example"
        ]

    def test_version_and_release_metadata_parity(self):
        """smart_locker.__version__, OpenAPI, CHANGELOG, README, and git tags match."""
        assert lint_repo.check_version_and_release_metadata(REPO_ROOT) == []

    def test_version_check_catches_drift_and_invalid_rc_tags(self, tmp_path):
        """check_version_and_release_metadata flags OpenAPI/CHANGELOG/README/tag drift."""
        (tmp_path / "smart_locker").mkdir()
        (tmp_path / "docs").mkdir()
        (tmp_path / ".git" / "refs" / "tags").mkdir(parents=True)
        (tmp_path / "smart_locker" / "__init__.py").write_text(
            '__version__ = "0.2.0"\n', encoding="utf-8"
        )
        (tmp_path / "docs" / "openapi.json").write_text(
            json.dumps({"info": {"version": "0.1.0"}}), encoding="utf-8"
        )
        (tmp_path / "CHANGELOG.md").write_text(
            "## [Unreleased]\n\n## [0.1.0] — 2026-08-20\n", encoding="utf-8"
        )
        (tmp_path / "README.md").write_text(
            "tagged `v0.1.0` (2026-08-20)\n", encoding="utf-8"
        )
        (tmp_path / ".git" / "refs" / "tags" / "v0.1.0").write_text(
            "abc\n", encoding="utf-8"
        )
        (tmp_path / ".git" / "refs" / "tags" / "v0.2.0-rc1").write_text(
            "def\n", encoding="utf-8"
        )

        errs = lint_repo.check_version_and_release_metadata(tmp_path)
        assert len(errs) == 5
        assert any("docs/openapi.json info.version='0.1.0'" in e for e in errs)
        assert any("CHANGELOG.md latest release heading [0.1.0]" in e for e in errs)
        assert any("README.md Status section" in e for e in errs)
        assert any("v0.2.0-rc1" in e for e in errs)
        assert any("Highest git tag 'v0.1.0'" in e for e in errs)

    def test_version_check_allows_one_release_ahead_on_release_branch(self, tmp_path):
        """check_version_and_release_metadata allows bumping to next release before tagging."""
        (tmp_path / "smart_locker").mkdir()
        (tmp_path / "docs").mkdir()
        (tmp_path / ".git" / "refs" / "tags").mkdir(parents=True)
        (tmp_path / "smart_locker" / "__init__.py").write_text(
            '__version__ = "0.3.0"\n', encoding="utf-8"
        )
        (tmp_path / "docs" / "openapi.json").write_text(
            json.dumps({"info": {"version": "0.3.0"}}), encoding="utf-8"
        )
        (tmp_path / "CHANGELOG.md").write_text(
            "## [Unreleased]\n\n## [0.3.0] — 2026-10-25\n\n## [0.2.0] — 2026-09-01\n",
            encoding="utf-8",
        )
        (tmp_path / "README.md").write_text(
            "tagged `v0.3.0` (2026-10-25)\n", encoding="utf-8"
        )
        (tmp_path / ".git" / "refs" / "tags" / "v0.1.0").write_text(
            "abc\n", encoding="utf-8"
        )
        (tmp_path / ".git" / "refs" / "tags" / "v0.2.0").write_text(
            "def\n", encoding="utf-8"
        )

        assert lint_repo.check_version_and_release_metadata(tmp_path) == []

        # Skipping a version (e.g. 0.4.0 when highest tag is v0.2.0) is still rejected
        (tmp_path / "smart_locker" / "__init__.py").write_text(
            '__version__ = "0.4.0"\n', encoding="utf-8"
        )
        (tmp_path / "docs" / "openapi.json").write_text(
            json.dumps({"info": {"version": "0.4.0"}}), encoding="utf-8"
        )
        (tmp_path / "CHANGELOG.md").write_text(
            "## [0.4.0] — 2026-10-25\n", encoding="utf-8"
        )
        (tmp_path / "README.md").write_text(
            "tagged `v0.4.0` (2026-10-25)\n", encoding="utf-8"
        )
        errs = lint_repo.check_version_and_release_metadata(tmp_path)
        assert len(errs) == 1
        assert "Highest git tag 'v0.2.0'" in errs[0]

    def test_internal_doc_and_adr_links_resolve(self):
        """Every relative Markdown link and Python ADR reference resolves on disk."""
        assert lint_repo.check_internal_doc_and_adr_links(REPO_ROOT) == []

    def test_doc_and_adr_link_check_catches_missing_targets(self, tmp_path):
        """check_internal_doc_and_adr_links catches broken links and deleted ADRs."""
        (tmp_path / "docs" / "adr").mkdir(parents=True)
        (tmp_path / "smart_locker").mkdir()
        (tmp_path / "docs" / "adr" / "0001-uid-hmac-and-aes.md").write_text(
            "# ADR 0001\n", encoding="utf-8"
        )
        (tmp_path / "README.md").write_text(
            "See [Guide](missing-guide.md) and [OK](docs/adr/0001-uid-hmac-and-aes.md).\n",
            encoding="utf-8",
        )
        (tmp_path / "smart_locker" / "sample.py").write_text(
            "# See docs/adr/0008-dashboard-auth-model.md and ADR 0099\n",
            encoding="utf-8",
        )
        errs = lint_repo.check_internal_doc_and_adr_links(tmp_path)
        assert len(errs) == 3
        assert any("missing-guide.md" in e for e in errs)
        assert any("0008-dashboard-auth-model.md" in e for e in errs)
        assert any("ADR 0099" in e for e in errs)

    def test_frontend_data_action_parity(self):
        """Every closest('[data-...]') delegation selector in JS is rendered."""
        assert lint_repo.check_frontend_data_action_parity(REPO_ROOT) == []

    def test_frontend_data_action_check_catches_dead_selector(self, tmp_path):
        """check_frontend_data_action_parity flags unrendered data-* delegation hooks and accepts dataset assignments."""
        fe = tmp_path / "smart_locker" / "frontend"
        fe.mkdir(parents=True)
        (fe / "index.html").write_text("<div data-live='1'></div>", encoding="utf-8")
        (fe / "app.js").write_text(
            "// Mentioning data-dead-btn in a comment, duplicate selector, or dataset read/comparison is not rendering\n"
            "el.closest('[data-live]'); el.closest('[data-via-dataset]');\n"
            "el.dataset.viaDataset = '1';\n"
            "el.closest('[data-dead-btn]'); el.closest('[data-dead-btn]');\n"
            "if (el.dataset.deadBtn === '1') { console.log(el.dataset.deadBtn); }\n",
            encoding="utf-8",
        )
        (fe / "dashboard.html").write_text("", encoding="utf-8")
        (fe / "dashboard.js").write_text("", encoding="utf-8")

        errs = lint_repo.check_frontend_data_action_parity(tmp_path)
        assert len(errs) == 1
        assert "data-dead-btn" in errs[0]

    def test_update_zip_exclusion_parity(self):
        """package_update.py, appliance.py, and update.sh share identical skip sets."""
        assert lint_repo.check_update_zip_exclusion_parity(REPO_ROOT) == []

    def test_update_zip_exclusion_check_catches_drift(self, tmp_path):
        """check_update_zip_exclusion_parity detects drifted exclusion lists."""
        (tmp_path / "scripts").mkdir()
        (tmp_path / "smart_locker" / "services").mkdir(parents=True)
        (tmp_path / "deploy" / "install").mkdir(parents=True)
        (tmp_path / "scripts" / "package_update.py").write_text(
            'SKIP_DIR_NAMES = frozenset({".git", "logs"})\n'
            'SKIP_FILE_NAMES = frozenset({".env"})\n'
            'SKIP_FILE_SUFFIXES = (".db", ".key")\n',
            encoding="utf-8",
        )
        (tmp_path / "smart_locker" / "services" / "appliance.py").write_text(
            '_SKIP_EXTRACT_DIRS = frozenset({".git", "logs"})\n'
            '_SKIP_EXTRACT_FILES = frozenset({".env"})\n'
            '_SKIP_EXTRACT_SUFFIXES = (".db",)\n',
            encoding="utf-8",
        )
        (tmp_path / "deploy" / "install" / "update.sh").write_text(
            'SKIP_DIRS = {".git", "logs"}\n'
            'SKIP_FILES = {".env"}\n'
            'SKIP_SUFFIXES = (".db",)\n',
            encoding="utf-8",
        )

        errs = lint_repo.check_update_zip_exclusion_parity(tmp_path)
        assert len(errs) == 1
        assert "suffixes" in errs[0]

    def test_appliance_security_invariants(self):
        """Appliance security and CIFS invariants pass across the repository."""
        assert lint_repo.check_appliance_security_invariants(REPO_ROOT) == []

    def test_appliance_security_check_catches_violations(self, tmp_path):
        """check_appliance_security_invariants catches PollingObserver, FAKE_READER, and source .env."""
        (tmp_path / "smart_locker").mkdir()
        (tmp_path / "deploy").mkdir()
        (tmp_path / "smart_locker" / "bad.py").write_text(
            "from watchdog.observers.polling import PollingObserver\n",
            encoding="utf-8",
        )
        (tmp_path / "deploy" / "bad.sh").write_text(
            "#!/bin/bash\nSMART_LOCKER_FAKE_READER=1\nsource /app/.env\n",
            encoding="utf-8",
        )

        errs = lint_repo.check_appliance_security_invariants(tmp_path)
        assert len(errs) == 3
        assert any("PollingObserver" in e for e in errs)
        assert any("SMART_LOCKER_FAKE_READER" in e for e in errs)
        assert any("sources .env" in e for e in errs)

    def test_duplicate_code_detection_passes(self):
        """No duplicate Python function implementations exist across the codebase."""
        assert lint_repo.check_duplicate_code(REPO_ROOT) == []

    def test_duplicate_code_check_catches_copy_paste_functions(self, tmp_path):
        """check_duplicate_code flags two functions with identical AST bodies (>= 5 statements)."""
        (tmp_path / "smart_locker").mkdir()
        body = (
            "    a = 1\n"
            "    b = 2\n"
            "    c = a + b\n"
            "    d = c * 2\n"
            "    return d\n"
        )
        (tmp_path / "smart_locker" / "mod_a.py").write_text(
            f"def alpha():\n    '''Doc A.'''\n{body}\n", encoding="utf-8"
        )
        (tmp_path / "smart_locker" / "mod_b.py").write_text(
            f"def beta():\n    '''Doc B.'''\n{body}\n", encoding="utf-8"
        )

        errs = lint_repo.check_duplicate_code(tmp_path)
        assert len(errs) == 1
        assert "mod_a.py:1 (alpha)" in errs[0]
        assert "mod_b.py:1 (beta)" in errs[0]

    def test_cli_main_returns_zero(self):
        """python -m scripts.lint_repo exits 0 on the clean repository."""
        assert lint_repo.main() == 0

