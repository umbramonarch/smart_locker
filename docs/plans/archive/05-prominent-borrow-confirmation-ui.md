# Plan 05: Prominent Full-Screen Borrow Confirmation UI on the Kiosk

**Target:** `smart_locker/frontend/index.html`, `smart_locker/frontend/style.css`, `smart_locker/frontend/app.js`, `smart_locker/auth/tap_router.py`, `smart_locker/api/`  
**Goal:** Replace the small bottom toast shown when borrowing a device with a large, high-visibility confirmation overlay showing what was borrowed, its PM/Device ID, its slot number, and any calibration warning.

---

## 1. Root Cause in Current Codebase

1. **Asymmetric Feedback Between Borrow and Return (`smart_locker/frontend/app.js:1296-1300, 3397-3401`):**
   - When a user **returns** a device (via touch or NFC tag), `app.js` calls `showSlotOverlay(data.device_name, data.locker_slot)`, which opens a full-screen card (`#overlay-slot`) with large typography (`clamp(6rem, 16vw, 11rem)`).
   - When a user **borrows** a device (via touch `confirmAction()` or NFC tag `device_action`), `app.js` only calls `showToast(data.message, 'success')`.
2. **Tiny Toast Styling (`smart_locker/frontend/style.css:1368-1389`):**
   - `#toast` is a `0.9rem` pill at the bottom edge of the screen (`bottom: 2.5rem`), which is easy to miss on a kiosk screen when scanning NFC tags quickly.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Enrich Borrow Response & SSE Payload with Full Device Details
1. In `smart_locker/auth/tap_router.py` (`_emit_device_action`) and `POST /api/devices/{device_id}/borrow`:
   - Include in the payload for `action == "borrow"`:
     - `device_id`: `int`
     - `device_name`: `str`
     - `pm_number`: `Optional[str]`
     - `locker_slot`: `Optional[int]`
     - `calibration_state`: `Optional[str]` (`"ok"`, `"due_soon"`, `"due"`, `"overdue"`)
     - `calibration_warning`: `Optional[str]`

### Step 2.2: Upgrade `#overlay-slot` into a Unified Full-Screen Action Overlay (`index.html` & `style.css`)
1. Update `#overlay-slot` in `smart_locker/frontend/index.html` so it supports both **Return** (`RETURNED — Put in slot #N`) and **Borrow** (`BORROWED — Take from slot #N`):
   - **Action Badge (`#slot-action-badge`):** Large pill (`BORROWED` in green / `RETURNED` in cyan).
   - **Device Name (`#slot-return-name`):** Large, bold heading (`clamp(1.8rem, 3.5vw, 2.8rem)`).
   - **Device ID / PM Badge (`#slot-device-pm`):** Clear monospace badge showing the PM / Device ID (e.g., `PM-001`).
   - **Slot Instruction & Number (`#slot-return-put` + `#slot-return-num`):**
     - On Borrow: `"Take from slot"` + big slot number.
     - On Return: `"Put in slot"` + big slot number.
   - **Calibration Warning Banner (`#slot-cal-warning`):**
     - Hidden when calibration is OK.
     - Shown in prominent amber/red when `calibration_warning` is present (e.g., `"Warning: Calibration is overdue by 12 days"`).
   - **Dismiss Hint:** `"Tap anywhere to continue"` (auto-dismisses after 4 seconds or immediately on tap/next NFC scan).

### Step 2.3: Wire Both Touch Borrow and NFC Sticker Borrow to the Overlay (`smart_locker/frontend/app.js`)
1. Add `showBorrowOverlay({ name, pm_number, locker_slot, calibration_warning, calibration_state })` (or generalize `showSlotOverlay(opts)`).
2. In `confirmAction()` (`app.js:1296`):
   - When `S.mode === 'borrow' && result.success`, call `showBorrowOverlay(...)` instead of `showToast(...)`.
3. In SSE `device_action` handler (`app.js:3392`):
   - When `data.success && data.action === 'borrow'`, call `showBorrowOverlay(data)`.
   - When `data.success && data.action === 'return'`, call `showSlotOverlay(data.device_name, data.locker_slot)`.
4. Ensure tapping another NFC device tag while the overlay is visible immediately processes the next tap and updates the overlay with the newly borrowed device so multi-device borrowing stays fast and seamless.

---

## 3. Verification & Tests

1. **API & SSE Payload Tests (`tests/api/`, `tests/test_tap_router.py`):**
   - Verify `device_action` SSE events and `POST /api/devices/{id}/borrow` return `device_name`, `pm_number`, `locker_slot`, `calibration_state`, and `calibration_warning`.
2. **Kiosk UI Verification:**
   - Borrow a device via touch (`Confirm Borrow`) and via NFC sticker tap.
   - Confirm the full-screen Borrow Confirmation overlay appears with the device name, PM number, slot number, and calibration warning (when due/overdue).
