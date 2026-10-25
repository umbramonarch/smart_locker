# Plan 01: Clean, Modular Python Architecture & Verification Test Suite

**Target:** `smart_locker/`, `config/`, `tests/`  
**Goal:** Refactor the backend into strict high-to-low decoupled layers with zero hardcoded business constants, and verify the architecture and behavior with an automated `pytest` suite.

---

## 1. Problem Statement & Current State

1. **Monolithic API Layer (`smart_locker/api/routes.py`):**
   - Currently 2,561 lines in a single file.
   - Mixes HTTP request/response handling, Pydantic request models, raw SQLAlchemy queries (`db.execute(select(...))`), thread locks (`_admin_user_lock`), and inline service orchestration.
2. **Inverted / Sideways Layer Dependencies:**
   - `smart_locker/database/repositories.py` lazy-imports `pm_match_key` from `smart_locker/sync/source_import.py` (database layer depending on sync layer).
   - `smart_locker/services/calibration.py` lazy-imports `parse_calibration_due` from `smart_locker/sync/source_import.py`.
   - `smart_locker/services/locker_service.py` and `smart_locker/services/device_registration.py` directly invoke `smart_locker/sync/location_writeback.py` inside low-level database commit paths.
3. **Hardcoded Values Across Layers:**
   - Limits and UI defaults (`MAX_BORROWS`, `MAX_LOCKER_SLOT`, timeouts, labels) are partially duplicated in `config/settings.py`, `smart_locker/frontend/app.js`, and `smart_locker/frontend/index.html`.

---

## 2. Target Architecture (High-to-Low Dependency Flow)

```text
+-------------------------------------------------------------------+
| Presentation / Delivery Layer                                     |
| smart_locker/api/ (FastAPI routers, schemas, SSE)                 |
| smart_locker/frontend/ (Kiosk & Dashboard UI driven by /api/config)|
+-------------------------------------------------------------------+
                                 |
                                 v
+-------------------------------------------------------------------+
| Application / Service Layer                                       |
| smart_locker/services/ (locker, user, device_admin, owner_edit,   |
|                         calibration, time_sync, appliance)        |
+-------------------------------------------------------------------+
                    |                           |
                    v                           v
+-----------------------------------+   +---------------------------+
| Persistence Layer                 |   | External Sync / Adapters  |
| smart_locker/database/            |   | smart_locker/sync/        |
| (models.py, repositories.py)      |   | (Excel import/writeback)  |
+-----------------------------------+   +---------------------------+
                    \                           /
                     v                         v
+-------------------------------------------------------------------+
| Domain & Configuration Layer (Lowest Level — zero upward imports) |
| smart_locker/domain/ (identifiers, dates, enums/types)            |
| smart_locker/security/ (HMAC-SHA256, AES-256-GCM)                 |
| config/settings.py (all configurable parameters from .env)        |
+-------------------------------------------------------------------+
```

### Strict Layer Rules
- **`config/` & `smart_locker/domain/` & `smart_locker/security/`:** Import only Python standard library (and `cryptography`). Never import `database`, `sync`, `services`, or `api`.
- **`smart_locker/database/`:** Imports only `config/` and `smart_locker/domain/`. Never imports `sync/`, `services/`, or `api/`.
- **`smart_locker/sync/`:** Imports `config/`, `smart_locker/domain/`, and `smart_locker/database/`. Never imports `api/`.
- **`smart_locker/services/`:** Orchestrates `database/` and `sync/`. Contains all business rules and locking.
- **`smart_locker/api/`:** Thin HTTP/SSE controllers that validate inputs via Pydantic schemas and call `services/`. Zero raw `db.execute(select(...))` queries in route handlers.

---

## 3. Step-by-Step Implementation Plan

### Step 3.1: Create `smart_locker/domain/` for Shared Low-Level Utilities
1. Create `smart_locker/domain/__init__.py`.
2. Create `smart_locker/domain/identifiers.py`:
   - Move `normalize_pm(value)` and `pm_match_key(value)` out of `smart_locker/sync/source_import.py` into `smart_locker/domain/identifiers.py`.
   - Re-export them in `smart_locker/sync/source_import.py` so existing callers remain backward-compatible.
3. Create `smart_locker/domain/dates.py`:
   - Move `parse_calibration_due(value)` out of `smart_locker/sync/source_import.py` into `smart_locker/domain/dates.py`.
   - Update `smart_locker/database/repositories.py` and `smart_locker/services/calibration.py` to import from `smart_locker.domain` instead of `smart_locker.sync`.

### Step 3.2: Centralize All Configuration in `config/settings.py`
1. Ensure every tunable value is defined in `config/settings.py` via `_env_int`, `_env_str`, or `_env_bool` with sensible defaults:
   - `MAX_BORROWS` (default `15`)
   - `DEFAULT_VISIBLE_SLOTS` (default `12`)
   - `MAX_LOCKER_SLOT` (default `0` = unlimited, or configurable max e.g. `200`)
   - `SESSION_TIMEOUT_SECONDS` (default `30`)
   - `PENDING_BIND_TTL_SECONDS` (default `60`)
   - `CALIBRATION_WARN_DAYS` (default `14`)
   - `ASSET_LABEL` (default `"PM Number"`)
2. Expose these runtime settings in `GET /api/config` so neither `app.js` nor `dashboard.js` hardcodes any operational limits.

### Step 3.3: Move Inline Database Logic Out of `api/routes.py` into Services & Repositories
1. Expand `UserRepository` (`smart_locker/database/repositories.py`) and `UserService` (`smart_locker/services/user_service.py`) to encapsulate:
   - `list_users_for_admin()`
   - `rename_user(user_id, new_name)`
   - `set_user_role(user_id, role)`
   - `deactivate_user(user_id)`
   - `delete_user(user_id)` (hard delete — see Plan 07)
2. Expand `DeviceRepository` and `DeviceRegistrationService` / `LockerService` to encapsulate:
   - `delete_device(device_id)` (hard delete — see Plan 08)
   - `assign_device_borrower(device_id, owner_name)` (SQLite-first owner edit — see Plan 06)

### Step 3.4: Split `smart_locker/api/routes.py` into Modular Routers
Split `smart_locker/api/routes.py` into focused router modules under `smart_locker/api/`:
- `smart_locker/api/schemas.py` — All Pydantic request/response models (`RegisterRequest`, `DeviceRegisterBody`, `SlotUpdateBody`, `OwnerUpdateBody`, `UserRenameBody`, `UserRoleBody`, `TimeSyncBody`, etc.).
- `smart_locker/api/deps.py` — Shared FastAPI dependencies (`get_db`, `require_session`, `require_admin_session`, etc.).
- `smart_locker/api/kiosk_routes.py` — Kiosk session, borrow, return, device list, self-registration, SSE `/api/events`.
- `smart_locker/api/admin_routes.py` — Kiosk 5-tap admin endpoints (sync, device register, slot change, tag bind/unbind, device delete, stop/shutdown/update).
- `smart_locker/api/dashboard_routes.py` — Network dashboard endpoints (`/api/dashboard/inventory`, `/api/dashboard/devices`, `/api/dashboard/transactions`, `/api/dashboard/users/*`, `/api/dashboard/tags/*`).
- `smart_locker/api/system_routes.py` — `/api/health`, `/api/config`, `/api/system/time-sync`, `/api/dev/*`.
- `smart_locker/api/routes.py` — Thin aggregator that mounts the sub-routers on `router = APIRouter()` and re-exports symbols expected by existing tests.

---

## 4. Verification Test Suite (`tests/test_architecture.py` & Full Regression Suite)

Create `tests/test_architecture.py` to enforce the modular architecture automatically in CI and local runs:

1. **Import Boundary AST Tests:**
   - Parse every `.py` file in `smart_locker/` using Python's `ast` module.
   - Assert `smart_locker/domain/*` and `smart_locker/security/*` never import `smart_locker.database`, `smart_locker.sync`, `smart_locker.services`, or `smart_locker.api`.
   - Assert `smart_locker/database/*` never imports `smart_locker.sync`, `smart_locker.services`, or `smart_locker.api`.
   - Assert `smart_locker/sync/*` never imports `smart_locker.api`.
   - Assert `smart_locker/services/*` never imports `smart_locker.api`.
2. **No Raw SQL in Route Modules Test:**
   - Assert route modules (`kiosk_routes.py`, `admin_routes.py`, `dashboard_routes.py`, `system_routes.py`) do not construct raw `select(...)` queries directly, delegating all persistence to `services/` and `repositories/`.
3. **Config-Driven Contract Test:**
   - Verify `GET /api/config` returns `asset_label`, `max_borrows`, `calibration_warn_days`, `default_visible_slots`, and `max_locker_slot`, and that changing environment variables dynamically updates `/api/config` output.
4. **OpenAPI & Full Suite Verification:**
   - Run `python -m pytest tests/ -v` and `ruff check .` to confirm 100% compatibility across all existing and new tests.
