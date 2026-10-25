# Repository Guidelines

## Project Structure & Module Organization

- `smart_locker/`: Core Python package (`__init__.py` canonical `__version__`, `app.py` entry point, `api/` FastAPI routes and SSE stream, `auth/` session and tap routing, `domain/` pure identifier/date helpers, `nfc/` pyscard reader and fake reader harness, `security/` AES-256-GCM and HMAC-SHA256, `database/` SQLAlchemy models and repositories, `services/` domain logic and calibration warnings, `sync/` Excel source import, location write-back, on-demand export, and photo watcher).
- `smart_locker/frontend/`: Vanilla HTML/CSS/JS for the touch kiosk (`index.html`, `app.js`, `keyboard.js`, `style.css`), network dashboard (`dashboard.*`), and device images (`images/`).
- `config/`: Central settings (`settings.py`) and rotating file/console logger setup (`logging_config.py`).
- `scripts/`: CLI utilities (`bootstrap_dev.py`, `generate_key.py`, `init_db.py`, `migrate_db.py`, `enroll_card.py`, `enroll_device_tag.py`, `import_devices.py`, `update_device.py`, `sync_source.py`, `seed_fake_nfc.py`, `export_openapi.py`, `package_update.py`, `copy_update.py`, `lint_repo.py`).
- `deploy/`: Raspberry Pi 4 appliance provisioning (`install/`, `systemd/`, `kiosk/`, `mount/`, `wheelhouse/`, `system-packages/`).
- `tests/`: Hardware-free pytest suite (`tests/`, `tests/api/`, `tests/e2e/`).
- `docs/`: Technical architecture guide (`docs/ARCHITECTURE.md`), Architecture Decision Records (`docs/adr/`), implementation plans (`docs/plans/` and `docs/plans/archive/`), and exported OpenAPI 3.1 schema (`docs/openapi.json`).
- `.factory/skills/`: Repository-local agent skills (`verify-smart-locker`, `release-and-static-analysis`).

## Build, Test, and Development Commands

- `python -m venv venv && .\venv\Scripts\Activate`: Create and activate the virtual environment (Python 3.11+ on dev; Python 3.13 pinned on Pi).
- `pip install -r requirements.txt -r requirements-dev.txt`: Install pinned runtime, test, and development dependencies (`requirements.txt` and `requirements-dev.txt` are authoritative; there is no `pyproject.toml`).
- `python -m scripts.bootstrap_dev`: Idempotent local development bootstrap (creates/configures `.env`, initializes DB tables, adds sample devices, and seeds preset fake cards/tags).
- `python -m scripts.generate_key`: Generate base64 AES-256-GCM and HMAC-SHA256 keys for `.env`.
- `python -m scripts.init_db` / `python -m scripts.migrate_db`: Initialize or migrate the local SQLite database.
- `python -m smart_locker.app`: Start the FastAPI + Uvicorn server on `http://localhost:8000` (single worker only).
- `ruff check .`: Run Ruff linter and complexity checks (`ruff.toml`).
- `mypy --config-file mypy.ini smart_locker config scripts`: Run strict static type checks.
- `python -m scripts.lint_repo`: Run cross-stack static analysis (8-layer imports, SQL `select()` ban, headers, DOM IDs, CSS variables, OpenAPI/SSE contracts, OSK `inputmode="none"`, deploy LF & `.env` parity, version/tag parity, Markdown/ADR links, `data-*` action attributes, update-zip exclusions, appliance security invariants, and AST duplicate-code detection).
- `python -m pytest tests/ -v`: Run the full hardware-free test suite (`pytest.ini`, `.coveragerc`, CI runs in `.github/workflows/ci.yml`).
- `python -m scripts.export_openapi`: Regenerate `docs/openapi.json` from the FastAPI application.
- `python -m scripts.package_update --dest D:\` (or `python -m scripts.copy_update --dest D:\`): Build `smart_locker_update.zip` for USB or shared-folder deployment to the Raspberry Pi.

## Coding Style & Naming Conventions

- Follow `.editorconfig`: UTF-8, 4-space indentation for Python, 2-space indentation for JS/HTML/CSS/YAML/JSON/Markdown.
- Keep `deploy/` scripts and unit files strictly LF (`end_of_line = lf`).
- Include a top-of-file header block (`File:`, `Description:`, `Project: smart_locker`, `Notes:`) in every Python, JS, CSS, and HTML file.
- Use Google-style docstrings in Python (`snake_case` functions/modules, `PascalCase` classes) and JSDoc comments in JavaScript.

## Testing Guidelines

- Framework: `pytest` with FastAPI `TestClient`, isolated SQLite fixtures (`tests/conftest.py`), and the fake-reader E2E harness (`tests/e2e/`). No physical NFC reader is required.
- Name test files `test_<feature>.py` under `tests/`, `tests/api/`, or `tests/e2e/`.
- Every change must pass `python -m pytest tests/ -v` on Python 3.11 and 3.13 before merging.

## Commit, Release & Pull Request Guidelines

- Never commit product work directly to `main`. Branch from `main` using `feature/`, `fix/`, `refactor/`, `docs/`, `chore/`, `hotfix/`, or `spike/`.
- Use imperative commit subjects with optional scope, e.g., `feat: expand locker and dashboard management` or `fix(frontend): guard handover overlay hide timer`.
- Open merge requests against `main`, keep diffs scoped to the issue, update `CHANGELOG.md` under `[Unreleased]` for user-visible changes, and delete the branch after merge.
- **Release Tagging (`vX.Y.Z`)**: Only place annotated `vMAJOR.MINOR.PATCH` tags on `main` merge commits (never use `-rc` or `-beta` hyphen suffixes, which invert GNU `sort -V` ordering in `deploy/install/update.sh`). Keep `smart_locker/__init__.py` (`__version__`), `docs/openapi.json` (`info.version`), `CHANGELOG.md` (`## [X.Y.Z]`), `README.md` (`## Status`), and the highest Git tag synchronized (or one SemVer release ahead while preparing `chore/release-vX.Y.Z` before tagging `main`); pushing a `vX.Y.Z` tag triggers `.github/workflows/release.yml`. Rebase any open branches onto `main` after a release tag is pushed so local `lint_repo` runs after `git fetch --tags` stay synchronized.
- **Dependency Release Age Policy**: `.github/dependabot.yml` enforces a 7-day minimum release age (`cooldown.default-days: 7`) before adopting new PyPI or GitHub Actions releases.
- `main` branch protection rules are codified in `.github/branch-protection.json`. Apply or re-apply them with `gh api -X PUT repos/anas11alshaer/smart_locker/branches/main/protection --input .github/branch-protection.json`.

## Security & Appliance Rules

- Never log or expose raw NFC card or device-tag UIDs; store only `uid_hmac`/`tag_hmac` (HMAC-SHA256) and AES-256-GCM ciphertext.
- Keep `.env` and `smart_locker.db` on local storage (never on the CIFS share or in Git). Never enable `SMART_LOCKER_FAKE_READER` in production.

## Rule Enforcement Map (`scripts/lint_repo.py` & CI)

| Repository Rule / Invariant | Enforced By |
|---|---|
| 8-layer package import boundaries (`domain`, `security`, `nfc`, `database`, `sync`, `services`, `auth`, `api`) | `scripts/lint_repo.py::check_layer_boundaries`, `tests/test_architecture.py` |
| No raw `sqlalchemy.select` in `smart_locker/api/*_routes.py` | `scripts/lint_repo.py::check_api_no_raw_select`, `tests/test_architecture.py` |
| Top-of-file metadata header & `File:` filename match across `.py`, `.js`, `.css`, `.html` | `scripts/lint_repo.py::check_file_headers` |
| HTML `id` uniqueness & JS `getElementById(...)` target existence | `scripts/lint_repo.py::check_frontend_dom_ids` |
| CSS `var(--*)` custom property definitions across Kiosk and Dashboard | `scripts/lint_repo.py::check_frontend_css_variables` |
| Frontend `/api/...` routes & SSE listeners match `docs/openapi.json` and `_push_sse` | `scripts/lint_repo.py::check_frontend_api_and_sse_contracts`, `tests/test_architecture.py` |
| Kiosk text `<input>` elements include `inputmode="none"` for custom OSK | `scripts/lint_repo.py::check_kiosk_inputs_suppress_native_osk` |
| `deploy/` Unix `LF` line endings & `.env.example` / `deploy/.env.pi.example` parity with `config/settings.py` | `scripts/lint_repo.py::check_deploy_and_env_templates` |
| Release version & tag parity (`smart_locker.__version__`, `docs/openapi.json`, `CHANGELOG.md`, `README.md`, `vX.Y.Z` tags) | `scripts/lint_repo.py::check_version_and_release_metadata` |
| Relative Markdown links & `ADR NNNN` code citations resolve to existing files | `scripts/lint_repo.py::check_internal_doc_and_adr_links` |
| Frontend `closest('[data-...]')` delegation selectors match rendered attributes | `scripts/lint_repo.py::check_frontend_data_action_parity` |
| `smart_locker_update.zip` exclusion set parity across `package_update.py`, `appliance.py`, and `update.sh` | `scripts/lint_repo.py::check_update_zip_exclusion_parity` |
| No `PollingObserver`, no `FAKE_READER` in `deploy/`, no `source .env` in shell scripts | `scripts/lint_repo.py::check_appliance_security_invariants` |
| No duplicate Python function implementations (`>= 5` statements) across `smart_locker`, `config`, `scripts` | `scripts/lint_repo.py::check_duplicate_code` |
| N+1 ORM query prevention via `selectinload` | `tests/test_repositories.py::test_device_list_queries_eager_load_current_borrower_without_n_plus_1` |
