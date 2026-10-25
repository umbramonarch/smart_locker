---
name: verify-smart-locker
description: Launch, health-check, and interactively verify Smart Locker Kiosk and Dashboard flows end-to-end using the hardware-free FakeNFCReader harness. Use when verifying UI, API, NFC tap routing, clock sync, or software-update changes before declaring a task done.
---

# Verify Smart Locker (Control Glass Verification Skill)

Use this skill to prove runtime behavior against the real FastAPI + SQLite + `FakeNFCReader` application before reporting work as done. Compilation or unit tests passing alone is not sufficient when routes, NFC state transitions, or frontend screens changed.

## 1. Launch (Idempotent Bootstrap)

Ensure the local development environment is provisioned with encryption/HMAC keys, sample devices (`PM-001`, `PM-002`, `PM-003`), and preset fake NFC cards (`040000A1`, `040000A2`, `040000A3`) and device tags (`050000B1`, `050000B2`, `050000B3`):

```bash
python -m scripts.bootstrap_dev
```

## 2. Doctor (Read-Only Readiness Check)

Verify environment and static invariants before driving the application:

```bash
python -m scripts.bootstrap_dev --check
python -m scripts.lint_repo
```

Both commands must exit `0` before proceeding.

## 3. Drive (End-to-End Verification Flows)

For deterministic, self-contained verification without leaving orphan background processes, drive the live `create_app()` ASGI stack via `TestClient` or start `python -m smart_locker.app` on `http://127.0.0.1:8000`:

```bash
python -c "
from fastapi.testclient import TestClient
from smart_locker.api.server import create_app

with TestClient(create_app(), client=('127.0.0.1', 50000)) as client:
    health = client.get('/api/health').json()
    cfg = client.get('/api/config').json()
    dash = client.get('/dashboard')
    kiosk = client.get('/')
    assert health['status'] == 'ok', health
    assert cfg['max_borrows'] >= 1, cfg
    assert dash.status_code == 200 and kiosk.status_code == 200
    print('Verified:', health['status'], 'version:', create_app().version)
"
```

## 4. Feature Map (Surfaces & Observable Proof)

| Surface / Feature | Entry Point (`smart_locker/`) | How to Drive | Observable Proof of Correctness |
|---|---|---|---|
| **Kiosk Idle & Session Auth** | `frontend/index.html`, `frontend/app.js`, `auth/tap_router.py` | `POST /api/dev/tap` with `{"uid": "040000A1"}` or click dev tap bar `Card 1` | `GET /api/session` returns active user; `auth_success` SSE event emitted with `borrowed_count` and `max_borrows`. |
| **Two-Step Return -> Borrow NFC Tap** | `auth/tap_router.py`, `services/locker_service.py` | Log in as user B, tap borrowed device sticker (`050000B1`) once to return, tap again to borrow | 1st tap returns device to `AVAILABLE` and logs `RETURN` with `performed_by_id`; 2nd tap borrows device for user B (`tests/e2e/test_vacation_return_reborrow.py`). |
| **Calibration Warning Banner** | `services/calibration.py`, `frontend/app.js` | Borrow a device whose `calibration_due <= today` | Borrow succeeds (`200`), returns `calibration_state` (`due_today` or `overdue`) and `calibration_warning`, and records warning in `TransactionLog.notes`. |
| **Dynamic Locker Slot Grid** | `api/schemas.py`, `frontend/app.js`, `frontend/dashboard.js` | `GET /api/config` (`default_visible_slots`, `max_locker_slot`); `POST /api/dashboard/slot` | Slot picker grows on demand up to `max_locker_slot` (`500`) and allows shared slots. |
| **Kiosk 5-Tap Admin Mode** | `api/admin_routes.py`, `frontend/app.js` | `POST /api/admin/session` (loopback) or tap `#idle-clock` 5 times within 3 s | Main menu heading shows `ADMIN` and user badge shows `ADMIN · as <name>`. |
| **Dashboard Read-Only Tabs & 5-Tap Admin Overlay** | `api/dashboard_routes.py`, `frontend/dashboard.js` | Load `/dashboard`; tap `#dash-clock` 5 times within 8 s | Locker borrower/slot cells are read-only on main `Inventory`/`Locker` tabs; 5-tap Admin overlay exposes `Owner`, `Slot`, `Unbind`, `Delete`, user `Rename`/`Role`/`Deactivate`/`Delete`, and `Transaction History` with `PM Number` search. |
| **Offline Browser Clock Sync** | `services/time_sync.py`, `api/system_routes.py` | `POST /api/system/time-sync` with `{"epoch_ms": ...}` | Forward/bounded syncs return `200`; non-loopback rewinds below the `TransactionLog` audit floor return `403`. |
| **Single-Zip Pi Software Update** | `scripts/package_update.py`, `services/appliance.py`, `deploy/install/update.sh` | Run `python -m pytest tests/test_package_update.py -v` | `smart_locker_update.zip` contains LF-normalized scripts and `VERSION`, excludes `.env`/`*.db*`/photos, and enforces `sort -V` version gating. |

## 5. Evidence & Cleanup

- Record the exact commands executed and their exit statuses/assertions in your response.
- Never leave temporary files, `.zip` archives, or untracked test databases in the repository root (`git status --porcelain` must match the pre-verification state).
