# Plan 07: Permanent User Deletion & Duplicate/Placeholder User Cleanup

**Target:** `smart_locker/database/models.py`, `scripts/migrate_db.py`, `smart_locker/database/repositories.py`, `smart_locker/services/user_service.py`, `smart_locker/api/`, `smart_locker/frontend/dashboard.js`, `smart_locker/frontend/dashboard.html`  
**Goal:** Allow admins to permanently delete duplicate, placeholder, or obsolete users from SQLite (not just soft-disable `is_active = False`) through the Dashboard Admin and Kiosk Admin, resolving any stuck/duplicate user rows in the database.

---

## 1. Root Cause in Current Codebase

1. **Soft-Remove Only (`smart_locker/api/routes.py:2310-2379`):**
   - `POST /api/dashboard/users/{user_id}/remove` only sets `user.is_active = False`.
   - The `User` row, its `display_name`, and its `uid_hmac` remain in SQLite forever.
2. **Why This Blocks Fixing Duplicate/Dummy Users:**
   - If a placeholder or duplicate user was created with a name (e.g., `"John Doe"`) or with a wrong card, soft-removing it leaves the row in `users`.
   - `dashboard_rename_user` (`routes.py:2203`) checks `select(User).where(func.lower(User.display_name) == name.lower())` across **all** rows (even inactive ones), throwing `409 Conflict: The name '...' is already used by another user.`
   - If the card was tied to the wrong row, `uid_hmac` also stays locked to that inactive row.
3. **Foreign Key Constraints on `TransactionLog` (`smart_locker/database/models.py:206, 226`):**
   - `TransactionLog.user_id` has `ForeignKey("users.id"), nullable=False`.
   - `TransactionLog.performed_by_id` has `ForeignKey("users.id"), nullable=True`.
   - Deleting a `User` row requires `TransactionLog.user_id` to be nullable (with the user's name preserved in a snapshot column or notes) so audit logs remain intact when a user row is permanently deleted.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Make `TransactionLog.user_id` Nullable & Add `user_name_snapshot` (`models.py` & `migrate_db.py`)
1. In `smart_locker/database/models.py`:
   - Change `TransactionLog.user_id` to `nullable=True` (`ForeignKey("users.id", ondelete="SET NULL")`).
   - Add `user_name_snapshot: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)` on `TransactionLog` so even after a user is permanently deleted, transaction history still displays their name.
2. In `scripts/migrate_db.py`:
   - Add migration support to make `transaction_logs.user_id` nullable and add `user_name_snapshot VARCHAR(100)` (backfilling `user_name_snapshot` from `users.display_name` for existing rows).

### Step 2.2: Add Permanent User Delete & Merge/Reassign in `UserService` (`smart_locker/services/user_service.py`)
Add `delete_user_permanently(db: Session, user_id: int, reassign_to_user_id: Optional[int] = None)`:
1. Acquire `_admin_user_lock` and `USER_STATE_LOCK`.
2. Guard against deleting the last active admin (`409 Cannot delete the last active admin`).
3. **Handle any devices currently borrowed by `user_id` (`Device.current_borrower_id == user_id`):**
   - **If `reassign_to_user_id` is provided** (or if another `User` row with the same case-insensitive `display_name` exists):
     - Reassign `device.current_borrower_id = target_user.id` and update `TransactionLog.user_id = target_user.id`.
   - **Otherwise:**
     - Automatically return/unlink the devices (`device.current_borrower_id = None`, `device.status = DeviceStatus.AVAILABLE`) and schedule Excel `Location` write-back (`Locker #N`).
4. Preserve audit history before deleting:
   - Set `TransactionLog.user_name_snapshot = user.display_name` and `TransactionLog.user_id = None` for all logs referencing `user_id`.
   - Set `TransactionLog.performed_by_id = None` where `performed_by_id == user_id`.
5. Delete the `User` row (`db.delete(user)`) and commit.
6. End any live kiosk session belonging to `user_id`.

### Step 2.3: Expose Permanent Delete Endpoint & Dashboard UI Controls
1. Add `DELETE /api/dashboard/users/{user_id}` (and `POST /api/dashboard/users/{user_id}/delete` for firewall/proxy compatibility).
2. In `smart_locker/frontend/dashboard.js` (`renderAdminOverlay` — `Registered Users` table):
   - Show user status clearly:
     - `Active` (with card)
     - `Pending Card` (cardless user created via owner assignment)
     - `Inactive` (soft-disabled)
   - Alongside `Rename`, `Role`, and `Deactivate`, add a **`Delete`** button (with confirmation prompt: *"Permanently delete user '<Name>' from the database? Any devices assigned to this row will be unlinked or merged."*).

---

## 3. Verification & Tests

1. **Unit & API Tests (`tests/api/test_dashboard_users.py`):**
   - Create a duplicate/placeholder user row, assign a device and transaction log to it, then call `DELETE /api/dashboard/users/{id}`.
   - Verify the `User` row is completely removed from SQLite `users`.
   - Verify `GET /api/dashboard/transactions` still succeeds and displays `user_name_snapshot` without crashing on `tx.user is None`.
   - Verify another user can now be renamed to the deleted user's name without a `409 Conflict`.
   - Verify deleting the last active admin is still refused with `409`.
