"""
File: lint_repo.py
Description: Zero-dependency repository static analyzer for Smart Locker.
             Enforces 8-layer Python import boundaries, bans raw SQLAlchemy
             select() in API routes, validates file header blocks across Python
             and frontend files, checks HTML/JS DOM ID integrity, CSS custom
             property definitions, Frontend-to-OpenAPI route & SSE contracts,
             kiosk touch-input OSK guards, and deploy LF/env-template parity.
Project: smart_locker/scripts
Notes: Usage: python -m scripts.lint_repo
       Also exercised directly by pytest in tests/test_architecture.py.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = REPO_ROOT / "smart_locker"
FRONTEND_DIR = PACKAGE_ROOT / "frontend"

# Allowed intra-package dependencies per smart_locker/<layer>/ subpackage.
# Leaf layers (domain, security, nfc) import no other smart_locker layers;
# database imports only domain; middle layers (sync, services, auth) never
# import api; api is the top layer.
ALLOWED_LAYER_IMPORTS: dict[str, frozenset[str]] = {
    "domain": frozenset(),
    "security": frozenset(),
    "nfc": frozenset(),
    "database": frozenset({"domain"}),
    "sync": frozenset({"database", "domain", "services"}),
    "services": frozenset({"auth", "database", "domain", "security", "sync"}),
    "auth": frozenset({"database", "domain", "nfc", "security", "services"}),
    "api": frozenset(
        {"auth", "database", "domain", "nfc", "security", "services", "sync"}
    ),
}

# Dynamic DOM IDs created in JS rather than static HTML markup.
DYNAMIC_KIOSK_DOM_IDS: frozenset[str] = frozenset(
    {
        "kbd",
        "kbd-keys",
        "kbd-label",
        "kbd-preview-text",
        "dev-nfc-bar",
        "toast-container",
    }
)


def _rel(path: Path, root: Path = REPO_ROOT) -> str:
    """Return forward-slash path relative to repository root."""
    return path.relative_to(root).as_posix()


def imported_smart_locker_layers(path: Path, repo_root: Path = REPO_ROOT) -> set[str]:
    """Collect the top-level ``smart_locker`` sub-packages imported by ``path``."""
    pkg_root = repo_root / "smart_locker"
    pkg_name = pkg_root.name
    package_parts = list(path.relative_to(repo_root).parent.parts)
    layers: set[str] = set()

    def add(dotted: str) -> None:
        parts = dotted.split(".")
        if parts[0] == pkg_name and len(parts) > 1:
            layers.add(parts[1])

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package_parts[: len(package_parts) - (node.level - 1)]
                module = ".".join(
                    [*base, *(node.module.split(".") if node.module else [])]
                )
            else:
                module = node.module or ""
            add(module)
            if module == pkg_name:
                for alias in node.names:
                    layers.add(alias.name)
    return layers


def check_layer_boundaries(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify all 8 subpackages in ``smart_locker/`` obey ALLOWED_LAYER_IMPORTS."""
    errors: list[str] = []
    pkg_root = repo_root / "smart_locker"
    known_layers = set(ALLOWED_LAYER_IMPORTS)

    for layer, allowed in ALLOWED_LAYER_IMPORTS.items():
        layer_dir = pkg_root / layer
        if not layer_dir.is_dir():
            errors.append(f"Missing expected package layer directory: smart_locker/{layer}")
            continue
        for path in sorted(layer_dir.rglob("*.py")):
            imported = imported_smart_locker_layers(path, repo_root) & known_layers
            imported.discard(layer)
            disallowed = imported - allowed
            if disallowed:
                errors.append(
                    f"{_rel(path, repo_root)} ({layer} layer) imports disallowed "
                    f"layer(s): {sorted(disallowed)}"
                )
    return errors


def check_api_no_raw_select(repo_root: Path = REPO_ROOT) -> list[str]:
    """Ensure API route modules delegate SQL queries to repositories."""
    errors: list[str] = []
    api_dir = repo_root / "smart_locker" / "api"
    for path in sorted(api_dir.glob("*_routes.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and (node.module or "").split(".")[0] == "sqlalchemy"
            ):
                for alias in node.names:
                    if alias.name == "select":
                        errors.append(
                            f"{_rel(path, repo_root)}:{node.lineno} imports "
                            "sqlalchemy.select directly"
                        )
    return errors


def check_file_headers(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify top-of-file header blocks and ``File:`` filename accuracy."""
    errors: list[str] = []
    py_dirs = ("smart_locker", "config", "scripts", "tests")
    for d in py_dirs:
        base = repo_root / d
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            head = "\n".join(
                path.read_text(encoding="utf-8").splitlines()[:25]
            )
            if "File:" not in head or "Description:" not in head or "Project:" not in head:
                errors.append(
                    f"{_rel(path, repo_root)}: missing File:/Description:/Project: header"
                )
                continue
            m = re.search(r"File:\s*(\S+)", head)
            if m and Path(m.group(1)).name != path.name:
                errors.append(
                    f"{_rel(path, repo_root)}: header 'File: {m.group(1)}' "
                    f"does not match filename '{path.name}'"
                )

    fe_dir = repo_root / "smart_locker" / "frontend"
    for ext in ("*.js", "*.css", "*.html"):
        for path in sorted(fe_dir.glob(ext)):
            head = "\n".join(
                path.read_text(encoding="utf-8").splitlines()[:25]
            )
            has_standard = (
                "File:" in head and "Description:" in head and "Project:" in head
            )
            has_jsdoc = (
                "@fileoverview" in head and "@project" in head and "@description" in head
            )
            if not (has_standard or has_jsdoc):
                errors.append(
                    f"{_rel(path, repo_root)}: missing top-of-file metadata header"
                )
                continue
            m = re.search(r"File:\s*(\S+)", head)
            if m and Path(m.group(1)).name != path.name:
                errors.append(
                    f"{_rel(path, repo_root)}: header 'File: {m.group(1)}' "
                    f"does not match filename '{path.name}'"
                )
    return errors


class _HTMLIdAndInputParser(HTMLParser):
    """Collect HTML ``id`` attributes (with duplicates) and ``<input>`` tags."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.duplicate_ids: list[str] = []
        self.inputs: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        el_id = attr_map.get("id")
        if el_id:
            if el_id in self.ids:
                self.duplicate_ids.append(el_id)
            self.ids.add(el_id)
        if tag == "input":
            self.inputs.append(attr_map)


def check_frontend_dom_ids(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify no duplicate HTML IDs and every static JS getElementById resolves."""
    errors: list[str] = []
    fe_dir = repo_root / "smart_locker" / "frontend"

    index_parser = _HTMLIdAndInputParser()
    index_parser.feed((fe_dir / "index.html").read_text(encoding="utf-8"))
    if index_parser.duplicate_ids:
        errors.append(
            f"smart_locker/frontend/index.html has duplicate IDs: "
            f"{sorted(set(index_parser.duplicate_ids))}"
        )

    dash_parser = _HTMLIdAndInputParser()
    dash_parser.feed((fe_dir / "dashboard.html").read_text(encoding="utf-8"))
    if dash_parser.duplicate_ids:
        errors.append(
            f"smart_locker/frontend/dashboard.html has duplicate IDs: "
            f"{sorted(set(dash_parser.duplicate_ids))}"
        )

    get_by_id_re = re.compile(r"""getElementById\(\s*['"]([^'"]+)['"]\s*\)""")

    for js_name in ("app.js", "keyboard.js"):
        js_path = fe_dir / js_name
        referenced = set(get_by_id_re.findall(js_path.read_text(encoding="utf-8")))
        missing = referenced - index_parser.ids - DYNAMIC_KIOSK_DOM_IDS
        if missing:
            errors.append(
                f"smart_locker/frontend/{js_name} references DOM IDs missing from "
                f"index.html: {sorted(missing)}"
            )

    dash_js = fe_dir / "dashboard.js"
    dash_referenced = set(get_by_id_re.findall(dash_js.read_text(encoding="utf-8")))
    dash_missing = dash_referenced - dash_parser.ids
    if dash_missing:
        errors.append(
            f"smart_locker/frontend/dashboard.js references DOM IDs missing from "
            f"dashboard.html: {sorted(dash_missing)}"
        )

    return errors


def check_frontend_css_variables(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify every CSS custom property ``var(--name)`` without fallback is defined."""
    errors: list[str] = []
    fe_dir = repo_root / "smart_locker" / "frontend"
    def_re = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:")
    set_prop_re = re.compile(r"""setProperty\(\s*['"](--[a-zA-Z0-9_-]+)['"]""")
    use_re = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)\s*\)")

    kiosk_defs = (
        set(def_re.findall((fe_dir / "style.css").read_text(encoding="utf-8")))
        | set(def_re.findall((fe_dir / "index.html").read_text(encoding="utf-8")))
        | set(set_prop_re.findall((fe_dir / "app.js").read_text(encoding="utf-8")))
    )
    kiosk_uses = set(use_re.findall((fe_dir / "style.css").read_text(encoding="utf-8")))
    kiosk_undef = kiosk_uses - kiosk_defs
    if kiosk_undef:
        errors.append(
            f"smart_locker/frontend/style.css uses undefined CSS custom "
            f"properties: {sorted(kiosk_undef)}"
        )

    dash_defs = (
        set(def_re.findall((fe_dir / "dashboard.css").read_text(encoding="utf-8")))
        | set(def_re.findall((fe_dir / "dashboard.html").read_text(encoding="utf-8")))
        | set(set_prop_re.findall((fe_dir / "dashboard.js").read_text(encoding="utf-8")))
    )
    dash_uses = set(
        use_re.findall((fe_dir / "dashboard.css").read_text(encoding="utf-8"))
    )
    dash_undef = dash_uses - dash_defs
    if dash_undef:
        errors.append(
            f"smart_locker/frontend/dashboard.css uses undefined CSS custom "
            f"properties: {sorted(dash_undef)}"
        )

    return errors


def _normalize_route_shape(path: str) -> str:
    """Replace path parameters (``{id}`` or ``${...}``) with ``{}`` for matching."""
    path = path.split("?", maxsplit=1)[0]
    path = re.sub(r"\$\{[^}]+\}", "{}", path)
    return re.sub(r"\{[^}]+\}", "{}", path)


def check_frontend_api_and_sse_contracts(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify JS ``/api/...`` calls match ``docs/openapi.json`` and SSE events match."""
    errors: list[str] = []
    openapi_path = repo_root / "docs" / "openapi.json"
    if not openapi_path.is_file():
        return ["docs/openapi.json is missing"]

    spec = json.loads(openapi_path.read_text(encoding="utf-8"))
    openapi_shapes = {_normalize_route_shape(p) for p in spec.get("paths", {})}

    fe_dir = repo_root / "smart_locker" / "frontend"
    api_lit_re = re.compile(r"""['"`](/api/[a-zA-Z0-9_./${}-]+)['"`]""")

    for js_name in ("app.js", "dashboard.js"):
        text = (fe_dir / js_name).read_text(encoding="utf-8")
        for raw_url in sorted(set(api_lit_re.findall(text))):
            shape = _normalize_route_shape(raw_url)
            if shape not in openapi_shapes:
                errors.append(
                    f"smart_locker/frontend/{js_name} references unknown API path "
                    f"'{raw_url}' (not in docs/openapi.json)"
                )

    # Check SSE events broadcast by backend vs handled by app.js
    api_dir = repo_root / "smart_locker" / "api"
    push_re = re.compile(r"""_push_sse\(\s*['"]([^'"]+)['"]""")
    backend_sse: set[str] = set()
    for py_path in sorted(api_dir.glob("*.py")):
        backend_sse.update(push_re.findall(py_path.read_text(encoding="utf-8")))

    app_js = (fe_dir / "app.js").read_text(encoding="utf-8")
    listen_re = re.compile(r"""addEventListener\(\s*['"]([^'"]+)['"]""")
    frontend_sse = set(listen_re.findall(app_js))

    unhandled_sse = backend_sse - frontend_sse
    if unhandled_sse:
        errors.append(
            f"Backend _push_sse events not handled in app.js: {sorted(unhandled_sse)}"
        )

    return errors


def check_kiosk_inputs_suppress_native_osk(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify every text input in index.html has ``inputmode=\"none\"``."""
    errors: list[str] = []
    index_path = repo_root / "smart_locker" / "frontend" / "index.html"
    parser = _HTMLIdAndInputParser()
    parser.feed(index_path.read_text(encoding="utf-8"))

    for inp in parser.inputs:
        inp_type = (inp.get("type") or "text").lower()
        if inp_type in {"text", "search", "tel", "url", "email", "number"}:
            if inp.get("inputmode") != "none":
                errors.append(
                    f"smart_locker/frontend/index.html <input id={inp.get('id')!r}> "
                    "is missing inputmode=\"none\" (required for kiosk custom OSK)"
                )
    return errors


def check_deploy_and_env_templates(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify deploy scripts use LF line endings and .env templates cover settings.py."""
    errors: list[str] = []
    deploy_dir = repo_root / "deploy"
    lf_suffixes = {".sh", ".service", ".desktop", ".snippet"}

    for path in sorted(deploy_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix in lf_suffixes or path.name == ".env.pi.example":
            raw = path.read_bytes()
            if b"\r\n" in raw:
                errors.append(
                    f"{_rel(path, repo_root)} contains CRLF line endings (must be LF)"
                )

    settings_text = (repo_root / "config" / "settings.py").read_text(encoding="utf-8")
    env_vars = set(
        re.findall(
            r"""(?:os\.getenv|_env_\w+)\(\s*['"](SMART_LOCKER_[A-Z0-9_]+)['"]""",
            settings_text,
        )
    )
    # Dev-only or internal test vars not meant for Pi production template
    pi_optional_vars = {"SMART_LOCKER_FAKE_READER", "SMART_LOCKER_FAKE_DEFAULT_UID"}

    env_example = (repo_root / ".env.example").read_text(encoding="utf-8")
    for var in sorted(env_vars):
        if not re.search(rf"(?m)^#?\s*{re.escape(var)}=", env_example):
            errors.append(f"config/settings.py variable {var} missing from .env.example")

    pi_example = (deploy_dir / ".env.pi.example").read_text(encoding="utf-8")
    for var in sorted(env_vars - pi_optional_vars):
        if not re.search(rf"(?m)^#?\s*{re.escape(var)}=", pi_example):
            errors.append(
                f"config/settings.py variable {var} missing from deploy/.env.pi.example"
            )

    return errors


def run_all_checks(repo_root: Path = REPO_ROOT) -> list[str]:
    """Run all repository static analysis checks and return any error messages."""
    return [
        *check_layer_boundaries(repo_root),
        *check_api_no_raw_select(repo_root),
        *check_file_headers(repo_root),
        *check_frontend_dom_ids(repo_root),
        *check_frontend_css_variables(repo_root),
        *check_frontend_api_and_sse_contracts(repo_root),
        *check_kiosk_inputs_suppress_native_osk(repo_root),
        *check_deploy_and_env_templates(repo_root),
    ]


def main() -> int:
    """CLI entry point for ``python -m scripts.lint_repo``."""
    errors = run_all_checks(REPO_ROOT)
    if errors:
        print(f"Repository static analysis found {len(errors)} issue(s):")
        for err in errors:
            print(f"  - {err}")
        return 1
    print(
        "Repository static analysis passed "
        "(layers, SQL boundaries, headers, DOM IDs, CSS vars, OpenAPI/SSE, OSK, deploy LF & .env)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
