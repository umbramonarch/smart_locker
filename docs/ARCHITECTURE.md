# Smart Locker Architecture & Developer Reference

This document is the technical map of the Smart Locker codebase. It explains how the 8 Python layers, the zero-build Kiosk/Dashboard frontend, the SQLite + Excel synchronization engine, and the repository static analysis tools fit together.

---

## 1. Documentation Map (Where to Look)

| Document | Audience & Purpose |
|---|---|
| [`README.md`](../README.md) | High-level overview, quickstart commands, and feature summary. |
| [`AGENTS.md`](../AGENTS.md) | Concise command & convention cheat-sheet for AI coding agents and developers. |
| [`PROJECT-NOTES.md`](../PROJECT-NOTES.md) | Project guardrails (`Do` / `Don't`), hardware risk rules, and invariant summaries. |
| [`GUIDE.md`](../GUIDE.md) | Step-by-step operator and Raspberry Pi appliance manual (installation, `.env`, USB `.zip` updates, troubleshooting). |
| [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) | **This file** — package boundaries, data flows, state machines, and static analysis contracts. |
| [`docs/adr/`](adr/) | Immutable Architecture Decision Records (`0001` through `0009`) explaining *why* key trade-offs were made. |
| [`docs/plans/`](plans/README.md) | Active implementation plans (completed plans `01`–`12` are archived in `docs/plans/archive/`). |
| [`CHANGELOG.md`](../CHANGELOG.md) | User-visible changes per release and under `[Unreleased]`. |

---

## 2. Layered Python Architecture (`smart_locker/`)

`smart_locker/` is organized into 8 subpackages with strict upward/downward import rules enforced by `python -m scripts.lint_repo` and `tests/test_architecture.py`:

```mermaid
flowchart TB
    api["api/<br/>FastAPI routers, schemas, SSE fan-out"]
    auth["auth/<br/>session_manager, authenticator, tap_router"]
    services["services/<br/>locker_service, user_service, device_registration,<br/>owner_edit, calibration, time_sync, appliance"]
    sync["sync/<br/>source_import, location_writeback, inventory_reader,<br/>excel_sync, scheduler, photo_watcher, dashboard_launcher"]
    database["database/<br/>SQLAlchemy 2.0 models, engine, repositories"]
    domain["domain/<br/>identifiers, dates (pure leaf)"]
    security["security/<br/>AES-256-GCM, HMAC-SHA256, key_manager (leaf)"]
    nfc["nfc/<br/>pyscard reader, fake_reader, observers (leaf)"]

    api --> auth
    api --> services
    api --> sync
    api --> database
    api --> domain
    api --> security
    api --> nfc

    auth --> services
    auth --> database
    auth --> domain
    auth --> security
    auth --> nfc

    services --> sync
    services --> database
    services --> domain
    services --> security

    sync --> services
    sync --> database
    sync --> domain

    database --> domain
```

### Layer Import Contract (`scripts/lint_repo.py`)

| Subpackage | Allowed `smart_locker.*` Imports | Responsibility |
|---|---|---|
| `domain` | *(none — pure leaf)* | Pure PM identifier normalization (`normalize_pm`, `pm_match_key`), date parsing, and injectable UTC clock (`utc_now`). |
| `security` | *(none — leaf)* | `AES-256-GCM` UID encryption, `HMAC-SHA256` UID/tag digest calculation, and `.env` key loading. |
| `nfc` | *(none — leaf)* | `pyscard` PC/SC monitor, `ACR1252U` APDU commands, and `FakeNFCReader` for hardware-free dev/E2E testing. |
| `database` | `domain` | SQLAlchemy 2.0 ORM models (`User`, `Device`, `Registrant`, `TransactionLog`) and repository query methods (`repositories.py`). |
| `sync` | `database`, `domain`, `services` | Excel catalog import (`source_import.py`), `Location` write-back (`location_writeback.py`), live Inventory reader, photo watcher, and background scheduler. |
| `services` | `auth`, `database`, `domain`, `security`, `sync` | Borrow/return business rules (`locker_service.py`), cardless/enrolled user lifecycle, calibration state, offline clock sync, and `.zip` appliance updates. |
| `auth` | `database`, `domain`, `nfc`, `security`, `services` | Single-user kiosk session lifecycle (`SessionManager`), HMAC card lookup, and NFC tap classification (`tap_router.py`). |
| `api` | `auth`, `database`, `domain`, `nfc`, `security`, `services`, `sync` | FastAPI route modules (`kiosk_routes.py`, `admin_routes.py`, `dashboard_routes.py`, `system_routes.py`), request validation (`schemas.py`), and SSE fan-out (`deps.py`). **Never imports `sqlalchemy.select` directly.** |

---

## 3. Data Ownership & Synchronization Model (SQLite vs. Excel)

The system uses a split-ownership model between local SQLite (`smart_locker.db` on the Pi SD card, never on CIFS — [ADR 0002](adr/0002-sqlite-on-pi-not-cifs.md)) and the master Excel catalog (`SMART_LOCKER_SOURCE_EXCEL_PATH` on `/mnt/locker` — [ADR 0004](adr/0004-excel-catalog-vs-locker-rows.md), [ADR 0005](adr/0005-location-writeback-by-pm.md)):

1. **Excel Owns Catalog Metadata (`source_import.py`)**:
   - Periodic sync (startup + every 5 minutes + manual **Sync now**) refreshes `name`, `device_type`, `serial_number`, `manufacturer`, `model`, and `calibration_due` for devices **already registered in SQLite**.
   - Sync **never** inserts new locker rows (only **Register Device** inserts a locker row) and **never** overwrites `locker_slot`, `tag_hmac`, `status`, `current_borrower_id`, `image_path`, or `description`.
   - Person names found in the Excel `Location` column populate the `registrants` table for self-service kiosk card enrollment.
2. **SQLite Owns Locker State & Write-Back (`location_writeback.py`)**:
   - Whenever a locker device is borrowed, returned, registered, owner-edited, or deleted, SQLite commits first and schedules a background write-back of **only the `Location` cell** matched by `pm_number`.
   - `AVAILABLE` (or non-borrowed) writes `SMART_LOCKER_IN_LOCKER_TOKEN` (default `Locker`); `BORROWED` writes the borrower's `display_name`; deleting an available device clears `Location` to `""` (persisted in `pending_cleared_pms.json` if the SMB share is temporarily unreachable).
3. **Owner Editing Across Kiosk & Dashboard**:
   - **Non-locker PMs** (on Dashboard **Inventory**): `owner_edit.py` writes directly to the Excel `Location` column.
   - **Locker PMs** (in the Dashboard 5-tap Admin overlay via **Owner** or Kiosk **Register Device**; read-only on the main **Inventory** and **Locker** tabs): updates SQLite first (`LockerService`) and mirrors the change to Excel via `location_writeback.py`. Assigning a device to a name without an enrolled card auto-creates a cardless `User` (`uid_hmac=None`, `encrypted_card_uid=None`, shown as `Pending Card`) who claims that row when they later self-register or are registered at the kiosk.

---

## 4. Key Runtime Flows

### A. NFC Tap Routing & Two-Step Return -> Borrow (`tap_router.py`)
Every card/sticker tap on the ACR1252U (or `POST /api/dev/tap`) is classified by HMAC-SHA256:
- **Pending Admin/Self Registration or Tag Bind armed**: consumes the tap to enroll the user card or bind `devices.tag_hmac`.
- **Work Card Tap**:
  - From `idle`: authenticates user, starts session, broadcasts `auth_success` SSE.
  - During an active session: ends the current session (`session_ended` SSE) so the next user can tap.
- **Device Tag Tap**:
  - From `idle` on a **borrowed** device: performs an unattended return (`return_unattended`) and opens `#overlay-slot` (`Put in slot N`).
  - From `idle` on an **available** device: emits `device_action` failure (`"Tap your work card first."`).
  - During an active session on an **available** device: borrows the device for the session user and opens `#overlay-slot` (`Take from slot N` + any calibration due/overdue warning).
  - During an active session on a **borrowed** device (borrowed by self *or* a colleague):
    - **Tap 1**: returns the device to the locker, credits the original borrower on `TransactionLog` with `performed_by` recording the tapping user, and displays `"Tap device tag again to borrow under your name · or tap anywhere to continue"`.
    - **Tap 2**: borrows the now-available device under the logged-in user.

### B. Permanent Deletion & Audit Snapshot Preservation (`models.py`, `migrate_db.py`)
- `TransactionLog` stores `user_name_snapshot`, `device_pm_snapshot`, and `device_name_snapshot` alongside nullable `user_id` and `device_id` (`ON DELETE SET NULL`).
- Deleting a user (`DELETE /api/dashboard/users/{id}`) or deleting a device (`DELETE /api/admin/devices/{id}/delete`, `DELETE /api/dashboard/devices/{id}/delete`) never orphans or erases historical borrow/return rows.

### C. Offline Browser-to-Pi Clock Sync & LAN Trust Model (`time_sync.py`, [ADR 0008](adr/0008-dashboard-auth-model.md))
- Every `/api/dashboard/*` endpoint, `GET /api/registrants` (`admin_names`), and `POST /api/system/time-sync` are public on the trusted locker LAN ([ADR 0008](adr/0008-dashboard-auth-model.md)), while kiosk session mutations, SSE (`/api/events`), and power/update actions remain loopback-only (`require_loopback` / `require_session`).
- Because the Pi runs offline without a hardware RTC, opening `/dashboard` (and every 15 minutes or on tab focus) sends `POST /api/system/time-sync` with the browser's `epoch_ms` (`2025-01-01..2100-01-01`). If drift exceeds `5 s` and does not rewind behind the trustworthy `TransactionLog` audit floor (rows stamped at or before the current clock, snapshotted before the last accepted forward jump and retired only on a genuine correction to the pre-jump baseline), the backend sets the Pi OS clock via `sudo -n /usr/bin/date -u -s @<epoch>` (or maintains an in-memory UTC offset on dev hosts) and broadcasts `device_updated` so calibration badges update immediately.
- On a chain opened within 6 h of boot (`LAN_CATCH_UP_BOOT_WINDOW_SECONDS`), an applied sync within 1 h (`LAN_REANCHOR_MAX_SKEW_SECONDS`) re-anchors the baseline only (`maybe_reanchor_lan_forward_floor`, up to 30 days past the floor via `LAN_CATCH_UP_MAX_OUTAGE_SECONDS`): by arrival order, a slow PC or forward-only polls keep the pre-power-off floor open until a rewind lands at or below the baseline (200), dead-band polls never re-anchor or retire (200), and only a fast PC followed by a truthful PC retires the chain before a backdate (403); once a backdate is accepted, the next truthful forward poll snapshots at the backdated cutoff and the backdate / truthful-poll loop repeats until `sudo systemctl restart smart-locker` runs with the clock back at real time (see [ADR 0008](adr/0008-dashboard-auth-model.md) for the full decision and residual-risk table).

---

## 5. Static Analysis & Quality Gate Suite

Run all checks locally before opening a Pull Request:

```bash
# 1. Python linter + bugbear/refurb/bandit/unused-import rules
ruff check .

# 2. Strict static type checking across all 70 source files
mypy --config-file mypy.ini smart_locker config scripts

# 3. Dead-code and dependency hygiene checks
vulture smart_locker config scripts --min-confidence 100 --ignore-names sig,frame,observable
deptry . --known-first-party smart_locker --known-first-party config --known-first-party scripts --ignore DEP002,DEP003,DEP004

# 4. Repository & frontend cross-stack analyzer (layers, headers, DOM IDs, CSS vars,
#    OpenAPI/SSE, OSK, LF & .env, version/tag parity, Markdown/ADR links, data-* actions,
#    update-zip exclusions, appliance security invariants, AST duplicate-code detection)
python -m scripts.lint_repo

# 5. Full hardware-free test suite
python -m pytest tests/ -v
```
