# Plan 08: Permanent Device Deletion from SQLite in Kiosk & Dashboard Admin

**Target:** `smart_locker/database/models.py`, `scripts/migrate_db.py`, `smart_locker/database/repositories.py`, `smart_locker/services/device_registration.py`, `smart_locker/api/`, `smart_locker/frontend/app.js`, `smart_locker/frontend/dashboard.js`  
**Goal:** Allow admins to completely delete registered locker devices from the SQLite database through both the Kiosk Admin menu (`Manage Devices`) and the Dashboard Admin panel (`NFC tags / Devices`), safely preserving transaction history and cleaning up Excel `Location`.

---

## 1. Root Cause in Current Codebase

1. **No Delete Method or Endpoint Exists:**
   - `DeviceRepository` (`smart_locker/database/repositories.py:249-280`) only provides `unbind_tag()` and `set_locker_slot()`.
   - Neither `smart_locker/api/routes.py`, `smart_locker/frontend/app.js`, nor `smart_locker/frontend/dashboard.js` has a delete device action.
2. **Foreign Key Constraint on `TransactionLog.device_id` (`smart_locker/database/models.py:213`):**
   - `TransactionLog.device_id` is currently defined as:
     ```python
     device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), nullable=False)
     ```
   - Deleting a `Device` row that has ever been borrowed or returned will fail with an `IntegrityError` (or leave `tx.device` as `None`, crashing `dashboard_transactions` at `routes.py:2092` where `tx.device.name` is accessed without a null check).

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Make `TransactionLog.device_id` Nullable & Store Device Snapshot (`models.py` & `migrate_db.py`)
1. In `smart_locker/database/models.py`:
   - Change `TransactionLog.device_id` to `nullable=True` (`ForeignKey("devices.id", ondelete="SET NULL")`).
   - Add snapshot columns on `TransactionLog`:
     - `device_pm_snapshot: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)`
     - `device_name_snapshot: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)`
2. In `scripts/migrate_db.py`:
   - Rebuild `transaction_logs` if `device_id` or `user_id` is `NOT NULL` (SQLite table-rebuild pattern inside a single transaction with `PRAGMA foreign_keys=OFF`), adding `device_pm_snapshot`, `device_name_snapshot`, and `user_name_snapshot`, and backfilling existing rows from `devices` and `users`.

### Step 2.2: Implement `delete_device` in Repository & Service (`repositories.py` & `device_registration.py`)
1. In `DeviceRepository` (`smart_locker/database/repositories.py`):
   - Add `delete_device(device_id: int) -> Optional[dict]`:
     - Finds the `Device` row by `device_id`.
     - Backfills `device_pm_snapshot = device.pm_number` and `device_name_snapshot = device.name` and sets `device_id = None` on all `TransactionLog` rows where `TransactionLog.device_id == device.id`.
     - Deletes the `Device` row (`self.session.delete(device)`).
     - Returns the deleted device's metadata (`id`, `pm_number`, `name`, `locker_slot`).
2. In `DeviceRegistrationService` (`smart_locker/services/device_registration.py`):
   - Add `delete_registered_device(db: Session, device_id: int) -> dict`:
     - Acquires `USER_STATE_LOCK`.
     - If a `pending_tag_bind` is currently armed for `device_id`, cancels it.
     - Calls `DeviceRepository(db).delete_device(device_id)` and commits SQLite.
     - Clears the `Locker #N` location in the Excel workbook via `write_owner_location(pm_number, "")` (best-effort; never blocks SQLite deletion if the network share is unreachable).

### Step 2.3: Add Delete Endpoints in the API (`smart_locker/api/`)
1. **Kiosk Admin Endpoint:**
   - `DELETE /api/admin/devices/{device_id}` (and `POST /api/admin/devices/{device_id}/delete`, guarded by `require_admin_session`).
2. **Dashboard Admin Endpoint:**
   - `DELETE /api/dashboard/devices/{device_id}` (and `POST /api/dashboard/devices/{device_id}/delete`).

### Step 2.4: Add Delete Device Button in Kiosk Admin & Dashboard Admin UI
1. **Kiosk Admin (`smart_locker/frontend/app.js` — `populateBindList`, line 2515):**
   - On each registered device row in `Register / Manage Devices`, add a red **`Delete`** button alongside `Change slot`, `Change Owner`, and `Bind / Unbind tag`.
   - Clicking **`Delete`** prompts for confirmation: `"Delete <Name> (<PM>) from the locker database? Its slot and NFC tag will be freed."`
   - On confirm, calls `POST /api/admin/devices/{id}/delete`, refreshes the device list and slot grid, and shows a confirmation toast.
2. **Dashboard Admin (`smart_locker/frontend/dashboard.js` — `renderAdminOverlay`, line 520):**
   - In the `NFC tags` (renamed to **`Locker Devices & NFC Tags`**) table inside the 5-tap Admin overlay, add a **`Delete Device`** button in the `Actions` column for each device.
   - Clicking prompts for confirmation, calls `POST /api/dashboard/devices/{id}/delete`, and immediately refreshes the Admin overlay, Locker tab, and Inventory tab (`in_locker` becomes `false` so the device can be re-registered anytime).

---

## 3. Verification & Tests

1. **Database & Service Tests (`tests/test_device_registration.py`):**
   - Register a device, borrow and return it (creating `TransactionLog` rows), then call `delete_registered_device`.
   - Verify the device is completely gone from SQLite `devices`.
   - Verify its slot and NFC tag can be immediately reused by another device.
   - Verify `TransactionLog` rows survive with `device_id = None`, `device_pm_snapshot`, and `device_name_snapshot` intact.
2. **API Tests (`tests/api/`):**
   - Test both `POST /api/admin/devices/{id}/delete` and `POST /api/dashboard/devices/{id}/delete`.
   - Verify `GET /api/dashboard/transactions` returns the historical transactions for the deleted device without errors.
