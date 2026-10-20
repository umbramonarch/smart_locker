# Plan 09: Two-Step Return/Borrow Flow (Remove One-Step Handover) & Transaction History PM Tracking

**Target:** `smart_locker/auth/tap_router.py`, `smart_locker/services/locker_service.py`, `smart_locker/api/`, `smart_locker/frontend/app.js`, `smart_locker/frontend/index.html`, `smart_locker/frontend/dashboard.html`, `smart_locker/frontend/dashboard.js`  
**Goal:** Remove the one-step direct handover prompt so colleagues picking up a borrowed device (e.g., from someone on vacation) always use the clean two-step flow (1. Scan device to return it $\rightarrow$ 2. Scan own card and scan device to borrow it), and display both the Device PM/ID Number and User Name in the Dashboard Admin Transaction History.

---

## 1. Root Cause in Current Codebase

1. **One-Step Handover Complexity (`smart_locker/auth/tap_router.py:309-325`):**
   - Currently, if User B logs in with their work card first and taps a device sticker that is borrowed by User A, `TapRouter._handle_device_tag` calls `locker_service.check_transfer(...)` and emits `handover_requested`, popping up the `#overlay-handover` confirmation modal (`app.js:1387-1465`).
   - In practice, users prefer the straightforward **two-step workflow**:
     1. Return the borrowed device at the locker (either by tapping the device sticker on the idle screen or returning it first).
     2. Tap their own work card and tap the device sticker to borrow it under their name.
2. **Missing Device ID (`pm_number`) in Dashboard Transaction History (`smart_locker/api/routes.py:2069-2104`, `dashboard.html:210-220`, `dashboard.js:641-662`):**
   - `GET /api/dashboard/transactions` returns:
     ```python
     {
         "timestamp": ...,
         "user_name": tx.user.display_name,
         "device_name": tx.device.name,
         "transaction_type": tx.transaction_type.value,
         "performed_by_name": ...,
         "notes": tx.notes,
     }
     ```
   - It **omits `pm_number` (the device ID/number)**. Because multiple devices can share the same model/name (e.g., three units named `"Fluke 87V"` with different PM numbers), admins cannot tell *which specific unit* was returned from the vacationing colleague and borrowed by the new user.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Remove One-Step Handover and Enforce the Two-Step Return $\rightarrow$ Borrow Flow
1. In `smart_locker/auth/tap_router.py` (`_handle_device_tag`, lines 305-326):
   - When a user is logged in and taps a device tag that is currently borrowed by **another user**:
     - Instead of emitting `handover_requested`, automatically perform the **Return** step (or instruct/process the return cleanly via `locker_service.return_unattended(device.id)` / `locker_service.return_device(...)`) so the first tap returns the device from the vacationing colleague and shows the Return confirmation overlay (`RETURNED — Tap device tag again to borrow under your name`), **or** if tapped on the idle screen before logging in, `return_unattended` returns it immediately, and then the user taps their card + taps the device to borrow it.
   - Remove the `handover_requested` SSE event emission from `tap_router.py`.
2. In `smart_locker/frontend/app.js` and `smart_locker/frontend/index.html`:
   - Remove the `handover_requested` SSE listener and hide/remove `#overlay-handover` so users never see the transfer modal.

### Step 2.2: Add `pm_number` (Device ID) and Search Filtering to Dashboard Transaction History
1. In `GET /api/dashboard/transactions` (`smart_locker/api/`):
   - Include `pm_number` (falling back to `tx.device_pm_snapshot` if the device was later deleted) and `device_name` (falling back to `tx.device_name_snapshot`), plus `user_name` (falling back to `tx.user_name_snapshot`):
     ```python
     {
         "id": tx.id,
         "timestamp": tx.timestamp.strftime("%Y-%m-%d %H:%M:%S") if tx.timestamp else None,
         "user_name": tx.user.display_name if tx.user else (tx.user_name_snapshot or "—"),
         "pm_number": tx.device.pm_number if tx.device else (tx.device_pm_snapshot or "—"),
         "device_name": tx.device.name if tx.device else (tx.device_name_snapshot or "—"),
         "transaction_type": tx.transaction_type.value,
         "performed_by_name": tx.performed_by.display_name if tx.performed_by else None,
         "notes": tx.notes,
     }
     ```
   - Increase default transaction history limit from `50` to `200` (configurable via query parameter `?limit=200`).
2. In `smart_locker/frontend/dashboard.html` (`#admin-tx-table`, line 210):
   - Add the **PM Number / Device ID** column (`<th id="col-tx-asset-label">PM Number</th>`) right before `Device`, and add a search input (`#admin-tx-search`) above the Transaction History table so admins can filter logs by PM number, device name, or user name.
3. In `smart_locker/frontend/dashboard.js` (`renderAdminOverlay`, line 641):
   - Render `t.pm_number` in its own column next to `t.device_name` and `t.user_name`, and wire `#admin-tx-search` to filter the table rows live.

---

## 3. Verification & Tests

1. **Vacation Return + Re-Borrow E2E Test (`tests/e2e/test_vacation_return_reborrow.py`):**
   - Device `PM-101` is borrowed by `Vacationing User A`.
   - `User B` walks up to the idle kiosk and taps `PM-101`'s NFC tag $\rightarrow$ `PM-101` is returned (`status == AVAILABLE`), logging a `return` transaction with `user_name = "Vacationing User A"` and `pm_number = "PM-101"`.
   - `User B` taps their work card (logs in) and taps `PM-101`'s NFC tag $\rightarrow$ `PM-101` is borrowed by `User B` (`status == BORROWED`, `current_borrower_id == user_b.id`), logging a `borrow` transaction with `user_name = "User B"` and `pm_number = "PM-101"`.
   - Verify `GET /api/dashboard/transactions` returns both transactions in chronological order with `"pm_number": "PM-101"`, `"device_name"`, and `"user_name"`.
