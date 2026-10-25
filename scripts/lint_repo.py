"""
File: lint_repo.py
Description: Zero-dependency repository static analyzer for Smart Locker.
             Enforces 8-layer Python import boundaries, bans raw SQLAlchemy
             select() in API routes, validates file header blocks across Python
             and frontend files, checks HTML/JS DOM ID integrity, CSS custom
             property definitions, Frontend-to-OpenAPI route & SSE contracts,
             kiosk touch-input OSK guards, deploy LF/env-template parity,
             version/release-tag metadata parity, Markdown & ADR link integrity,
             frontend data-* event-delegation parity, update-zip exclusion
             parity, appliance security invariants, and AST duplicate-code detection.
Project: smart_locker/scripts
Notes: Usage: python -m scripts.lint_repo
       Also exercised directly by pytest in tests/test_architecture.py.
"""

from __future__ import annotations

import ast
import collections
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
            errors.append(
                f"Missing expected package layer directory: smart_locker/{layer}"
            )
            continue
        for path in sorted(layer_dir.rglob("*.py")):
            imported = imported_smart_locker_layers(path, repo_root) & known_layers
            imported.discard(layer)
            disallowed = imported - allowed
            if disallowed:
                errors.append(
                    f"{_rel(path, repo_root)} ({layer} layer) imports disallowed "
                    f"layer(s): {sorted(disallowed)} (allowed: {sorted(allowed)}; "
                    "move shared helpers to a lower layer such as domain/ or database/)"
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
                            "sqlalchemy.select directly (delegate queries to "
                            "smart_locker/database/repositories.py instead)"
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
            head = "\n".join(path.read_text(encoding="utf-8").splitlines()[:25])
            if (
                "File:" not in head
                or "Description:" not in head
                or "Project:" not in head
            ):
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
            head = "\n".join(path.read_text(encoding="utf-8").splitlines()[:25])
            has_standard = (
                "File:" in head and "Description:" in head and "Project:" in head
            )
            has_jsdoc = (
                "@fileoverview" in head
                and "@project" in head
                and "@description" in head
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
        | set(
            set_prop_re.findall((fe_dir / "dashboard.js").read_text(encoding="utf-8"))
        )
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
        return [
            "docs/openapi.json is missing (generate with 'python -m scripts.export_openapi')"
        ]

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
                    f"'{raw_url}' (not in docs/openapi.json; run "
                    "'python -m scripts.export_openapi' or fix the URL)"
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


def _discover_git_tags(repo_root: Path) -> set[str]:
    """Collect git tag names from ``.git/refs/tags`` and ``.git/packed-refs``."""
    tags: set[str] = set()
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        return tags
    refs_tags = git_dir / "refs" / "tags"
    if refs_tags.is_dir():
        for p in refs_tags.rglob("*"):
            if p.is_file():
                tags.add(p.relative_to(refs_tags).as_posix())
    packed = git_dir / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "^")):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1].startswith("refs/tags/"):
                tags.add(parts[1][len("refs/tags/") :])
    return tags


def check_version_and_release_metadata(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify release version consistency across __init__.py, OpenAPI, docs, and git tags.

    Enforces:
      1. ``smart_locker/__init__.py`` defines ``__version__ = "X.Y.Z"`` (strict SemVer).
      2. ``docs/openapi.json`` ``info.version`` equals ``__version__``.
      3. ``CHANGELOG.md`` top dated release heading ``## [X.Y.Z]`` equals ``__version__``.
      4. ``README.md`` ``## Status`` references ``tagged `v{__version__}```.
      5. All git tags match ``^v\\d+\\.\\d+\\.\\d+$`` (no ``-rc``/``-alpha`` tags that
         invert GNU ``sort -V`` ordering in ``deploy/install/update.sh``), and
         ``v{__version__}`` either equals the highest tag or is one SemVer release
         ahead with a matching ``CHANGELOG.md`` ``## [X.Y.Z]`` heading.
    """
    errors: list[str] = []
    init_path = repo_root / "smart_locker" / "__init__.py"
    if not init_path.is_file():
        return ["smart_locker/__init__.py is missing"]

    init_text = init_path.read_text(encoding="utf-8")
    m_ver = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_text)
    if not m_ver:
        return [
            "smart_locker/__init__.py is missing __version__ = 'X.Y.Z' "
            "(define canonical release version in smart_locker/__init__.py)"
        ]

    version = m_ver.group(1)
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        errors.append(
            f"smart_locker/__init__.py __version__={version!r} must match "
            "'MAJOR.MINOR.PATCH' (e.g. '0.2.0')"
        )
        return errors

    openapi_path = repo_root / "docs" / "openapi.json"
    if openapi_path.is_file():
        spec = json.loads(openapi_path.read_text(encoding="utf-8"))
        openapi_ver = spec.get("info", {}).get("version")
        if openapi_ver != version:
            errors.append(
                f"docs/openapi.json info.version={openapi_ver!r} does not match "
                f"smart_locker.__version__={version!r} (run 'python -m scripts.export_openapi')"
            )

    changelog_path = repo_root / "CHANGELOG.md"
    rel_headers: list[str] = []
    if changelog_path.is_file():
        cl_text = changelog_path.read_text(encoding="utf-8")
        rel_headers = re.findall(r"(?m)^## \[(\d+\.\d+\.\d+)\]", cl_text)
        if not rel_headers:
            errors.append(
                "CHANGELOG.md has no '## [X.Y.Z]' release section headings"
            )
        elif rel_headers[0] != version:
            errors.append(
                f"CHANGELOG.md latest release heading [{rel_headers[0]}] does not match "
                f"smart_locker.__version__={version!r}"
            )

    readme_path = repo_root / "README.md"
    if readme_path.is_file():
        readme_text = readme_path.read_text(encoding="utf-8")
        if f"tagged `v{version}`" not in readme_text:
            errors.append(
                f"README.md Status section does not reference 'tagged `v{version}`' "
                f"(update README.md to match smart_locker.__version__={version!r})"
            )

    tags = _discover_git_tags(repo_root)
    if tags:
        invalid_tags = sorted(t for t in tags if not re.fullmatch(r"v\d+\.\d+\.\d+", t))
        if invalid_tags:
            errors.append(
                f"Git tags {invalid_tags} do not match 'vMAJOR.MINOR.PATCH' "
                "(pre-release suffixes like -rc1 invert GNU sort -V in deploy/install/update.sh)"
            )
        valid_tags = [t for t in tags if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
        if valid_tags:
            highest_tag = max(
                valid_tags,
                key=lambda t: tuple(int(part) for part in t[1:].split(".")),
            )
            highest_ver = tuple(int(part) for part in highest_tag[1:].split("."))
            cur_ver = tuple(int(part) for part in version.split("."))
            next_releases = {
                (highest_ver[0], highest_ver[1], highest_ver[2] + 1),
                (highest_ver[0], highest_ver[1] + 1, 0),
                (highest_ver[0] + 1, 0, 0),
            }
            has_matching_changelog = bool(rel_headers and rel_headers[0] == version)
            is_valid_ahead = cur_ver in next_releases and has_matching_changelog
            if cur_ver != highest_ver and not is_valid_ahead:
                errors.append(
                    f"Highest git tag {highest_tag!r} does not match "
                    f"smart_locker.__version__='v{version}' "
                    "(must equal highest tag or be one release ahead with a matching "
                    f"CHANGELOG.md '## [{version}]' heading; rebase onto main if a "
                    "newer release tag was fetched)"
                )

    return errors


def check_internal_doc_and_adr_links(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify Markdown relative links and Python ADR citations resolve on disk."""
    errors: list[str] = []
    md_files: list[Path] = [
        repo_root / name
        for name in (
            "README.md",
            "AGENTS.md",
            "GUIDE.md",
            "PROJECT-NOTES.md",
            "CHANGELOG.md",
        )
        if (repo_root / name).is_file()
    ]
    for sub in ("docs", "deploy"):
        sub_dir = repo_root / sub
        if sub_dir.is_dir():
            md_files.extend(sorted(sub_dir.rglob("*.md")))

    link_re = re.compile(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)]*)?\)")
    for md in md_files:
        text_no_code = re.sub(
            r"```.*?```", "", md.read_text(encoding="utf-8"), flags=re.DOTALL
        )
        for target in link_re.findall(text_no_code):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            resolved = (md.parent / target).resolve()
            if not resolved.exists():
                errors.append(
                    f"{_rel(md, repo_root)} links to missing path '{target}'"
                )

    adr_dir = repo_root / "docs" / "adr"
    adr_names = {p.name for p in adr_dir.glob("*.md")} if adr_dir.is_dir() else set()
    adr_nums = {
        p.name[:4]
        for p in adr_dir.glob("[0-9][0-9][0-9][0-9]-*.md")
        if adr_dir.is_dir()
    }

    for d in ("smart_locker", "config", "scripts", "tests"):
        base = repo_root / d
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            if py.name in {"lint_repo.py", "test_architecture.py"}:
                continue
            txt = py.read_text(encoding="utf-8")
            for adr_file in re.findall(r"docs/adr/([0-9]{4}-[a-zA-Z0-9_-]+\.md)", txt):
                if adr_file not in adr_names:
                    errors.append(
                        f"{_rel(py, repo_root)} references missing ADR file "
                        f"'docs/adr/{adr_file}'"
                    )
            for adr_num in re.findall(r"\bADR[- ]+([0-9]{4})\b", txt):
                if adr_num not in adr_nums:
                    errors.append(
                        f"{_rel(py, repo_root)} references missing ADR {adr_num} "
                        "(no matching docs/adr/NNNN-*.md file)"
                    )

    return errors


def check_frontend_data_action_parity(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify JS closest('[data-...]') delegation attributes are emitted in HTML/JS."""
    errors: list[str] = []
    fe_dir = repo_root / "smart_locker" / "frontend"
    closest_re = re.compile(r"closest\([^\)]*\[(data-[a-zA-Z0-9_-]+)")

    for js_name, html_name in (
        ("app.js", "index.html"),
        ("dashboard.js", "dashboard.html"),
    ):
        js_path = fe_dir / js_name
        html_path = fe_dir / html_name
        if not (js_path.is_file() and html_path.is_file()):
            continue
        js_text = js_path.read_text(encoding="utf-8")
        combined = js_text + "\n" + html_path.read_text(encoding="utf-8")
        for attr in sorted(set(closest_re.findall(js_text))):
            camel = re.sub(
                r"-([a-zA-Z0-9])", lambda m: m.group(1).upper(), attr[5:]
            )
            render_re = re.compile(
                rf"(?:(?<!\[)\b{re.escape(attr)}\s*=|"
                rf"setAttribute\(\s*['\"]{re.escape(attr)}['\"]|"
                rf"\.dataset\.{re.escape(camel)}\s*=(?!=)|"
                rf"\.dataset\[\s*['\"]{re.escape(camel)}['\"]\s*\]\s*=(?!=))"
            )
            if not render_re.search(combined):
                errors.append(
                    f"smart_locker/frontend/{js_name} delegates on '[{attr}]' "
                    f"but '{attr}' is never rendered in {js_name} or {html_name} "
                    "(remove dead handler or render the attribute)"
                )

    return errors


def check_update_zip_exclusion_parity(repo_root: Path = REPO_ROOT) -> list[str]:
    """Verify update-archive exclusion sets match across package_update, appliance, and update.sh."""
    errors: list[str] = []
    pkg_path = repo_root / "scripts" / "package_update.py"
    app_path = repo_root / "smart_locker" / "services" / "appliance.py"
    sh_path = repo_root / "deploy" / "install" / "update.sh"
    if not (pkg_path.is_file() and app_path.is_file() and sh_path.is_file()):
        return errors

    def _extract_str_set(text: str, var_name: str) -> set[str]:
        m = re.search(
            rf"{re.escape(var_name)}(?:\s*:[^=]+)?\s*=\s*(?:frozenset\s*\(\s*)?[\{{\(]([^}}\)]+)[\}}\)]",
            text,
            re.DOTALL,
        )
        if not m:
            return set()
        found = set(re.findall(r'["\']([^"\']+)["\']', m.group(1)))
        if "UPDATE_ZIP_NAME" in m.group(1):
            found.add("smart_locker_update.zip")
        return found

    pkg_text = pkg_path.read_text(encoding="utf-8")
    app_text = app_path.read_text(encoding="utf-8")
    sh_text = sh_path.read_text(encoding="utf-8")

    triples = (
        ("dirs", "SKIP_DIR_NAMES", "_SKIP_EXTRACT_DIRS", "SKIP_DIRS"),
        ("files", "SKIP_FILE_NAMES", "_SKIP_EXTRACT_FILES", "SKIP_FILES"),
        ("suffixes", "SKIP_FILE_SUFFIXES", "_SKIP_EXTRACT_SUFFIXES", "SKIP_SUFFIXES"),
    )
    for label, pkg_var, app_var, sh_var in triples:
        pkg_set = _extract_str_set(pkg_text, pkg_var)
        app_set = _extract_str_set(app_text, app_var)
        sh_set = _extract_str_set(sh_text, sh_var)
        if not (pkg_set and app_set and sh_set):
            errors.append(
                f"Failed to parse update-zip exclusion {label} sets across "
                "scripts/package_update.py, smart_locker/services/appliance.py, "
                "and deploy/install/update.sh"
            )
            continue
        if pkg_set != app_set or app_set != sh_set:
            errors.append(
                f"Update-zip {label} exclusion sets drifted across "
                f"package_update.py ({sorted(pkg_set)}), "
                f"appliance.py ({sorted(app_set)}), and "
                f"update.sh ({sorted(sh_set)}) — keep all three synchronized"
            )

    return errors


def check_appliance_security_invariants(repo_root: Path = REPO_ROOT) -> list[str]:
    """Enforce appliance security and CIFS invariants from AGENTS.md and PROJECT-NOTES.md."""
    errors: list[str] = []
    pkg_dir = repo_root / "smart_locker"
    if pkg_dir.is_dir():
        for py in sorted(pkg_dir.rglob("*.py")):
            txt = py.read_text(encoding="utf-8")
            if "PollingObserver" in txt:
                errors.append(
                    f"{_rel(py, repo_root)} references watchdog PollingObserver "
                    "(use timer polling in smart_locker/sync/scheduler.py for CIFS paths)"
                )

    deploy_dir = repo_root / "deploy"
    if deploy_dir.is_dir():
        for path in sorted(deploy_dir.rglob("*")):
            if not path.is_file() or path.suffix in {".whl", ".deb", ".gz", ".zip"}:
                continue
            txt = path.read_text(encoding="utf-8", errors="replace")
            if re.search(
                r"(?m)^\s*(?:export\s+)?SMART_LOCKER_FAKE_READER\s*=\s*(?:1|true|yes)\b",
                txt,
                re.IGNORECASE,
            ):
                errors.append(
                    f"{_rel(path, repo_root)} enables SMART_LOCKER_FAKE_READER in "
                    "deploy/ (never enable fake reader in production configs)"
                )
            if path.suffix == ".sh":
                if re.search(
                    r"(?m)^\s*(?:source|\.)\s+[^\n#]*\.env\b",
                    txt,
                ):
                    errors.append(
                        f"{_rel(path, repo_root)} sources .env as shell code "
                        "(parse KEY=VALUE lines safely instead of sourcing .env)"
                    )

    return errors


def check_duplicate_code(repo_root: Path = REPO_ROOT) -> list[str]:
    """Detect duplicate AST function bodies (>= 5 statements) across smart_locker, config, and scripts."""
    errors: list[str] = []
    by_signature: dict[str, list[tuple[str, int, str]]] = collections.defaultdict(list)

    for d in ("smart_locker", "config", "scripts"):
        base = repo_root / d
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    body = node.body
                    if (
                        body
                        and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                    ):
                        body = body[1:]
                    if len(body) >= 5:
                        sig = ast.dump(
                            ast.Module(body=body, type_ignores=[]),
                            include_attributes=False,
                        )
                        by_signature[sig].append(
                            (_rel(py, repo_root), node.lineno, node.name)
                        )

    for locations in by_signature.values():
        if len(locations) > 1:
            formatted = ", ".join(
                f"{rel}:{line} ({func})" for rel, line, func in sorted(locations)
            )
            errors.append(
                f"Duplicate function implementation detected across: {formatted} "
                "(extract a shared helper to eliminate copy-paste code)"
            )

    return sorted(errors)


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
        *check_version_and_release_metadata(repo_root),
        *check_internal_doc_and_adr_links(repo_root),
        *check_frontend_data_action_parity(repo_root),
        *check_update_zip_exclusion_parity(repo_root),
        *check_appliance_security_invariants(repo_root),
        *check_duplicate_code(repo_root),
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
        "(layers, SQL boundaries, headers, DOM IDs, CSS vars, OpenAPI/SSE, OSK, "
        "deploy LF & .env, version/tags, doc/ADR links, data-* actions, zip exclusions, "
        "security invariants, duplicate code)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
