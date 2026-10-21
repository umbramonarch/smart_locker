# Plan 02: Dynamic Locker Slot Management in Admin UI

**Target:** `config/settings.py`, `smart_locker/services/device_registration.py`, `smart_locker/api/`, `smart_locker/frontend/app.js`, `smart_locker/frontend/style.css`  
**Goal:** Allow admins to dynamically add as many locker slots as needed in the UI instead of being stuck at 13 slots or capped at a hardcoded ceiling.

---

## 1. Root Cause in Current Codebase

1. **Frontend Slot Grid (`smart_locker/frontend/app.js:2423-2465`):**
   - `SLOT_GRID_MIN = 12` and `SLOT_GRID_MAX = 48`.
   - `renderSlotGrid(containerId, selected, onPick)` calculates:
     ```javascript
     const count = Math.min(SLOT_GRID_MAX, Math.max(SLOT_GRID_MIN, maxUsed + 1));
     ```
   - Because the highest occupied slot in the locker is currently `12`, `maxUsed + 1` evaluates to `13`. The UI renders slots `1..13` and provides **no button or input** to add slot 14, 15, 16, etc. until slot 13 is occupied.
2. **Backend Hardcoded Ceiling (`config/settings.py:66`):**
   - `MAX_LOCKER_SLOT: int = 48` is hardcoded (not even read from `.env`).
   - `smart_locker/services/device_registration.py:92-97` (`_validate_slot`) and `smart_locker/api/routes.py:130-143` (`_parse_Slot`) reject any slot `> MAX_LOCKER_SLOT`.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Make Slot Configuration Dynamic in `config/settings.py`
1. Replace the hardcoded `MAX_LOCKER_SLOT: int = 48` in `config/settings.py` with environment-backed helpers:
   - `DEFAULT_VISIBLE_SLOTS: int = _env_int("SMART_LOCKER_MIN_SLOTS", 12)` (minimum initial grid size shown).
   - `MAX_LOCKER_SLOT: int = _env_int("SMART_LOCKER_MAX_LOCKER_SLOT", 500)` (high safety upper bound, configurable via `.env`).
2. Expose `default_visible_slots` and `max_locker_slot` in `GET /api/config`.

### Step 2.2: Add Dynamic `+ Add Slot` Controls to the Kiosk Slot Picker (`smart_locker/frontend/app.js`)
1. Track a session-expandable slot count (`S.customSlotCount`) in `smart_locker/frontend/app.js`.
2. In `renderSlotGrid(containerId, selected, onPick)`:
   - Compute base slot count as:
     ```javascript
     const baseCount = Math.max(
       siteConfig.defaultVisibleSlots || 12,
       maxUsed + 1,
       selected || 0,
       S.customSlotCount || 0
     );
     const count = Math.min(siteConfig.maxLockerSlot || 500, baseCount);
     ```
   - Render all slot tiles `1..count` (showing `Slot N` as free or occupied with the device's PM/name).
   - Append a **`+ Add Slot`** button tile at the end of the slot grid:
     - Clicking **`+ Add Slot`** increments `S.customSlotCount = count + 1`, immediately adds the new slot tile (`count + 1`), auto-selects it, and scrolls it into view.
     - Clicking **`+ Add Slot`** multiple times lets the admin add as many slots as they want (14, 15, 16, 20, etc.) on the spot.

### Step 2.3: Support Slot Editing from the Network Dashboard Admin
1. In `smart_locker/frontend/dashboard.js` (`renderAdminOverlay`), allow clicking or editing the **Slot** number for any registered locker device (calling `POST /api/admin/devices/{device_id}/slot` or `/api/dashboard/devices/{device_id}/slot`) so an admin can also assign any slot number `>= 1` from a PC browser.

---

## 3. Verification & Tests

1. **Unit & API Tests (`tests/test_device_registration.py`):**
   - Verify registering a device or moving a device to slot `15`, `50`, or `100` succeeds and updates SQLite `devices.locker_slot` and Excel `Location` (`Locker #50`).
   - Verify duplicate slot assignment still raises `SlotTaken` (`409 Conflict`).
2. **Frontend Behavior Check:**
   - Open `Admin -> Register / Manage Devices -> Add from Excel` or `Change slot`.
   - Confirm the `+ Add Slot` button appears at the end of the slot grid, adds new slots on every click, and auto-selects the newly added slot.
