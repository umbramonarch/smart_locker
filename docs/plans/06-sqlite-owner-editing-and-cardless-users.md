# Plan 06: SQLite-First Owner/Borrower Editing & Cardless (Vacation) User Support

**Target:** `smart_locker/database/models.py`, `scripts/migrate_db.py`, `smart_locker/database/repositories.py`, `smart_locker/services/owner_edit.py`, `smart_locker/services/user_service.py`, `smart_locker/api/`, `smart_locker/frontend/dashboard.js`, `smart_locker/frontend/dashboard.html`, `smart_locker/frontend/app.js`, `smart_locker/frontend/index.html`  
**Goal:** Allow admins to change or clear the borrower/owner of locker-registered devices from both the Dashboard and the Kiosk Admin menu, with SQLite as the primary source of truth (mirrored to Excel `Location`), and properly handle both already-registered users and vacationing colleagues who have not registered their NFC card yet.

---

## 1. Root Cause in Current Codebase

1. **Backend Explicitly Blocks Locker Devices (`smart_locker/services/owner_edit.py:117-121`):**
   - `set_owner()` checks if `pm_key in _locker_pm_keys(db)` and raises `LockerOwned("This device is in the locker. Change owner at the kiosk.")`.
2. **Frontend Disables Owner Editing for Locker Devices (`smart_locker/frontend/dashboard.js`):**
   - `renderInventory()` (`dashboard.js:325`): Only makes the `Location` cell clickable when `!d.in_locker`.
   - `renderDevices()` (`dashboard.js:364`, **Locker** tab): Renders `borrower_name` as plain, unclickable text (`<td>`).
3. **Foreign Key & Card UID Binding (`smart_locker/database/models.py:85, 183`):**
   - `Device.current_borrower_id` is an integer foreign key pointing to `users.id`.
   - `User.uid_hmac` (`models.py:85`) and `User.encrypted_uid` (`models.py:92`) are currently `nullable=False`.
   - Because of this:
     - If an admin assigns a device to an **already-registered user**, the backend must look up that exact `User` row by `display_name` (case-insensitive) and set `device.current_borrower_id = user.id` + `device.status = DeviceStatus.BORROWED`.
     - If an admin assigns a device to a **colleague on vacation who has never registered their NFC card**, there is no `User` row in SQLite yet. Creating a user with a fake/random `uid_hmac` causes a duplicate user conflict when that colleague later comes back and tries to register their physical card.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Support Cardless ("Pending Card") Users in SQLite (`models.py` & `migrate_db.py`)
1. Allow `User.uid_hmac` (`VARCHAR(64)`) and `User.encrypted_uid` (`LargeBinary`) to be **nullable (`NULL`)** in `smart_locker/database/models.py`:
   - In SQLite, a `UNIQUE` index on `uid_hmac` allows multiple `NULL` values while enforcing uniqueness for all non-null card HMACs.
   - A `User` row with `uid_hmac IS NULL` represents a **registered borrower whose physical NFC card has not been tapped/linked yet** (e.g., a colleague on vacation assigned a device by an admin).
2. Update `scripts/migrate_db.py` to rebuild the `users` table constraint if `uid_hmac` / `encrypted_uid` have `NOT NULL` constraints on existing databases, preserving all user IDs, roles, names, and foreign keys.
3. Update `UserService.self_register()` and `UserService.register_user()` (`smart_locker/services/user_service.py`):
   - When a user registers their physical NFC card with `display_name`:
     - Check if a `User` row with `lower(display_name) == lower(name)` already exists:
       - **If `existing_user.uid_hmac is None` (cardless user created by admin):** Claim that existing `User` row! Set `existing_user.uid_hmac = new_uid_hmac`, `existing_user.encrypted_uid = new_encrypted_uid`, `existing_user.is_active = True`. Because `existing_user.id` does not change, **every device already assigned to them in `devices.current_borrower_id` is immediately linked to their physical NFC card!**
       - **If `existing_user.uid_hmac is not None`:** Reject with a clear message (`"A user with this name already has a card registered."`) so a second duplicate row is never created.

### Step 2.2: Make SQLite the Primary Source of Truth in `owner_edit.py`
Update `set_owner(db, pm_number, owner)` in `smart_locker/services/owner_edit.py`:
1. Look up the device in SQLite `devices` by `pm_number` (using `DeviceRepository.get_by_pm()`).
2. **If the device is registered in SQLite (`device is not None`):**
   - Acquire `USER_STATE_LOCK` so kiosk taps and dashboard edits never race.
   - **Case A: Assigning to an owner (`owner` is a non-empty name and not `"available"` / `"locker"`):**
     1. Look up existing `User` in SQLite by case-insensitive `display_name`:
        ```python
        user = user_repo.get_by_display_name_ci(owner_clean)
        ```
     2. If no `User` exists yet, create a cardless `User` row (`display_name=owner_clean, uid_hmac=None, encrypted_uid=None, role=UserRole.USER, is_active=True`).
     3. If the user existed but was soft-deactivated (`is_active == False`), reactivate them (`user.is_active = True`).
     4. Update the device in SQLite:
        - If previously borrowed by someone else, log a `TransactionType.RETURN` for the previous borrower (`notes="owner changed via admin"`).
        - Set `device.status = DeviceStatus.BORROWED`.
        - Set `device.current_borrower_id = user.id`.
        - Log a `TransactionType.BORROW` for `user.id` (`notes="assigned via admin"`).
     5. Commit SQLite first, then write `owner_clean` to the Excel `Location` column via `write_owner_location(pm_number, owner_clean)`.
   - **Case B: Returning to Locker / Clearing Borrower (`owner == ""` or `"Available"` / `"In Locker"`):**
     1. If `device.status == DeviceStatus.BORROWED`, log a `TransactionType.RETURN` for `device.current_borrower_id` (`notes="returned to locker via admin"`).
     2. Set `device.status = DeviceStatus.AVAILABLE`.
     3. Set `device.current_borrower_id = None`.
     4. Commit SQLite first, then write `f"Locker #{device.locker_slot}"` (or `""` if no slot) to the Excel `Location` column.
3. **If the device is NOT in SQLite (Excel-only catalog row):**
   - Keep existing behavior: update the Excel `Location` column directly.

### Step 2.3: Enable Owner Editing in the Dashboard UI (`dashboard.js` & `dashboard.html`)
1. **Locker Tab (`renderDevices` in `smart_locker/frontend/dashboard.js:364`):**
   - Make the **Borrower** cell clickable (styled with `.owner-cell`, showing current borrower name or `"— (Assign)"`).
   - Clicking opens the `#owner-dialog` modal with:
     - Input field with `<datalist id="owner-names">` populated from **both** SQLite registered users (`/api/dashboard/users`) and Excel owner names.
     - A quick **"Return to Locker (Available)"** button inside the dialog to clear the borrower in one click when a device is back in the locker.
2. **Inventory Tab (`renderInventory` in `smart_locker/frontend/dashboard.js:325`):**
   - Remove the `if (!d.in_locker)` restriction so clicking the `Location` cell on a locker-registered device also opens `#owner-dialog` and updates SQLite + Excel together.
3. **Admin Overlay (`Registered Users` table in `dashboard.js`):**
   - Show whether a user has a card linked (`Card Enrolled` vs. `Pending Card`) so admins can immediately see which users were created for vacation assignments and haven't tapped their card yet.

### Step 2.4: Enable Owner Editing in the Kiosk Admin Menu (`app.js` & `index.html`)
1. In the Kiosk Admin `Register / Manage Devices` modal (`#overlay-register-device` in `smart_locker/frontend/index.html` and `populateBindList` in `app.js`):
   - Add a **`Change Owner`** button on each registered device row (next to `Change slot` and `Bind/Replace tag`).
   - Clicking **`Change Owner`** opens a step where the admin can pick an existing user from the list, type a colleague's name (with the on-screen keyboard), or tap **`Mark Available in Locker`**.

---

## 3. Verification & Tests

1. **Scenario 1 Test (Already-Registered User):**
   - User A is registered in SQLite with card UID `040000A1`.
   - Admin assigns Device `PM-001` to `"User A"` via `POST /api/dashboard/inventory/owner` (or Kiosk Admin).
   - Verify `device.current_borrower_id == user_a.id` and `device.status == BORROWED` in SQLite.
   - User A taps card `040000A1` at the kiosk $\rightarrow$ verify `PM-001` appears under User A's borrowed devices and tapping `PM-001`'s sticker returns it.
2. **Scenario 2 Test (Vacationing Unregistered User Later Self-Registers):**
   - `"Colleague B"` is on vacation and has NO row in `users`.
   - Admin registers `PM-005` in the locker and assigns owner `"Colleague B"`.
   - Verify a cardless `User` row (`display_name="Colleague B"`, `uid_hmac=None`) is created in SQLite and `PM-005.current_borrower_id == colleague_b.id`.
   - Colleague B returns from vacation, opens `New User? Register Card`, selects/types `"Colleague B"`, and taps their physical card `040000A2`.
   - Verify `colleague_b.uid_hmac` is updated in-place on the same `User.id`, and when Colleague B logs in with `040000A2`, `PM-005` is on their card.
