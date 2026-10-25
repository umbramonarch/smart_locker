# Repository Guidelines

## Project Structure & Module Organization

- `smart_locker/`: Core Python package (`app.py` entry point, `api/` FastAPI routes and SSE stream, `auth/` session and tap routing, `nfc/` pyscard reader and fake reader harness, `security/` AES-256-GCM and HMAC-SHA256, `database/` SQLAlchemy models and repositories, `services/` domain logic and calibration warnings, `sync/` Excel source import, location write-back, on-demand export, and photo watcher).
- `smart_locker/frontend/`: Vanilla HTML/CSS/JS for the touch kiosk (`index.html`, `app.js`, `keyboard.js`, `style.css`), network dashboard (`dashboard.*`), and device images (`images/`).
- `config/`: Central settings (`settings.py`) and rotating file/console logger setup (`logging_config.py`).
- `scripts/`: CLI utilities (`bootstrap_dev.py`, `generate_key.py`, `init_db.py`, `migrate_db.py`, `enroll_card.py`, `enroll_device_tag.py`, `import_devices.py`, `update_device.py`, `sync_source.py`, `seed_fake_nfc.py`, `export_openapi.py`, `package_update.py`, `copy_update.py`, `lint_repo.py`).
- `deploy/`: Raspberry Pi 4 appliance provisioning (`install/`, `systemd/`, `kiosk/`, `mount/`, `wheelhouse/`, `system-packages/`).
- `tests/`: Hardware-free pytest suite (`tests/`, `tests/api/`, `tests/e2e/`).
- `docs/`: Technical architecture guide (`docs/ARCHITECTURE.md`), Architecture Decision Records (`docs/adr/`), implementation plans (`docs/plans/` and `docs/plans/archive/`), and exported OpenAPI 3.1 schema (`docs/openapi.json`).

## Build, Test, and Development Commands

- `python -m venv venv && .\venv\Scripts\Activate`: Create and activate the virtual environment (Python 3.11+ on dev; Python 3.13 pinned on Pi).
- `pip install -r requirements.txt -r requirements-dev.txt`: Install pinned runtime, test, and development dependencies (`requirements.txt` and `requirements-dev.txt` are authoritative; there is no `pyproject.toml`).
- `python -m scripts.bootstrap_dev`: Idempotent local development bootstrap (creates/configures `.env`, initializes DB tables, adds sample devices, and seeds preset fake cards/tags).
- `python -m scripts.generate_key`: Generate base64 AES-256-GCM and HMAC-SHA256 keys for `.env`.
- `python -m scripts.init_db` / `python -m scripts.migrate_db`: Initialize or migrate the local SQLite database.
- `python -m smart_locker.app`: Start the FastAPI + Uvicorn server on `http://localhost:8000` (single worker only).
- `ruff check .`: Run Ruff linter and complexity checks (`ruff.toml`).
- `mypy --config-file mypy.ini smart_locker config scripts`: Run strict static type checks.
- `python -m scripts.lint_repo`: Run repository architecture, header, frontend DOM/CSS/OpenAPI/SSE, and deploy LF/env-parity static analysis.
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

## Commit & Pull Request Guidelines

- Never commit product work directly to `main`. Branch from `main` using `feature/`, `fix/`, `refactor/`, `docs/`, `chore/`, `hotfix/`, or `spike/`.
- Use imperative commit subjects with optional scope, e.g., `feat: expand locker and dashboard management` or `fix(frontend): guard handover overlay hide timer`.
- Open merge requests against `main`, keep diffs scoped to the issue, update `CHANGELOG.md` under `[Unreleased]` for user-visible changes, and delete the branch after merge.
- `main` branch protection rules are codified in `.github/branch-protection.json`. Apply or re-apply them with `gh api -X PUT repos/anas11alshaer/smart_locker/branches/main/protection --input .github/branch-protection.json`.

## Security & Appliance Rules

- Never log or expose raw NFC card or device-tag UIDs; store only `uid_hmac`/`tag_hmac` (HMAC-SHA256) and AES-256-GCM ciphertext.
- Keep `.env` and `smart_locker.db` on local storage (never on the CIFS share or in Git). Never enable `SMART_LOCKER_FAKE_READER` in production.
