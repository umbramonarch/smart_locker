# Plan 04: Allow Borrowing When Calibration is Due/Overdue (Warning Only)

**Target:** `smart_locker/services/calibration.py`, `smart_locker/services/locker_service.py`, `smart_locker/auth/tap_router.py`, `smart_locker/frontend/app.js`, `tests/`  
**Goal:** Stop blocking users from borrowing devices whose calibration is due today or overdue; allow the borrow and display a clear calibration warning notification instead.

---

## 1. Root Cause in Current Codebase

1. **Calibration Gate (`smart_locker/services/calibration.py:113-128`):**
   - `borrow_block_reason(calibration_due)` returns `"Cannot borrow: calibration is due today."` when `days_left == 0` and `"Cannot borrow: calibration is overdue by N day(s)."` when `days_left < 0`.
2. **Service Hard Block (`smart_locker/services/locker_service.py:138-140`):**
   - Inside `_borrow_device_locked`:
     ```python
     block = borrow_block_reason(device.calibration_due)
     if block:
         return BorrowResult(False, block)
     ```
3. **Frontend Button Disabling (`smart_locker/frontend/app.js:814, 1054, 1241`):**
   - `calBlocked(dev)` returns `true` when `s === 'due' || s === 'overdue'`.
   - `openBorrow()` sorts `calBlocked` cards as non-borrowable, and `openDetail()` disables the `Confirm Borrow` button:
     ```javascript
     if (avail && calBlocked(dev)) {
       btn.textContent = calState(dev) === 'due' ? 'Calibration Due' : 'Calibration Overdue';
       btn.classList.add('disabled');
     }
     ```

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Replace Blocking Logic with Warning Helper in `smart_locker/services/calibration.py`
1. Add `calibration_warning_message(calibration_due: Optional[date], today: Optional[date] = None) -> Optional[str]`:
   - If `state == "overdue"`: returns `"Warning: Calibration is overdue by N day(s) (due YYYY-MM-DD)."`
   - If `state == "due"`: returns `"Warning: Calibration is due today (YYYY-MM-DD)."`
   - If `state == "due_soon"`: returns `"Note: Calibration is due in N day(s) (YYYY-MM-DD)."`
   - Otherwise returns `None`.
2. Keep `calibration_info()` unchanged so `calibration_state` (`"ok"`, `"due_soon"`, `"due"`, `"overdue"`) and `calibration_days_left` continue to be computed and sent to the Kiosk and Dashboard UI for badge coloring.
3. Update `borrow_block_reason()` to return `None` (or deprecate it in favor of `calibration_warning_message()`).

### Step 2.2: Allow Borrowing in `smart_locker/services/locker_service.py` and Include Warning Metadata
1. Extend `BorrowResult` in `smart_locker/services/locker_service.py` to include:
   - `calibration_warning: Optional[str] = None`
   - `calibration_state: Optional[str] = None`
   - `device: Optional[Device] = None`
2. In `_borrow_device_locked()`:
   - Remove the `if block: return BorrowResult(False, block)` rejection.
   - Compute `cal_info = calibration_info(device.calibration_due)` and `cal_warn = calibration_warning_message(device.calibration_due)`.
   - Proceed with borrowing the device, committing the loan in SQLite, logging the `TransactionLog`, and returning `BorrowResult(True, message, device=device, calibration_warning=cal_warn, calibration_state=cal_info["calibration_state"])`.
3. Include `calibration_warning` and `calibration_state` in both:
   - The `POST /api/devices/{device_id}/borrow` JSON response.
   - The SSE `device_action` event payload emitted by `TapRouter` (`smart_locker/auth/tap_router.py`) when a user taps a device's NFC tag.

### Step 2.3: Enable Borrow Button & Show Warning in Kiosk UI (`smart_locker/frontend/app.js`)
1. In `openDetail(dev, mode)` (`smart_locker/frontend/app.js:1241`):
   - Remove the `if (avail && calBlocked(dev))` branch that adds `.disabled` to `#confirm-btn`.
   - When `avail` is true and `calState(dev)` is `'due'` or `'overdue'`, keep `#confirm-btn` **enabled** (`Confirm Borrow (Calibration Warning)` or `Confirm Borrow`) while displaying a prominent amber/red warning callout inside the detail card (`#detail-calibration`).
2. On the Locker grid cards (`buildDeviceCard` in `app.js:850-910`):
   - Keep the visible `CAL DUE` / `OVERDUE` badge on the card so the user sees its calibration status before borrowing, but allow clicking and borrowing it.
3. When the borrow completes (via touch or NFC sticker tap), display the calibration warning prominently on the Borrow Confirmation overlay (detailed in Plan 05).

---

## 3. Verification & Tests

1. **Unit & Service Tests (`tests/test_calibration.py`, `tests/test_locker_service.py`):**
   - Verify borrowing a device with `calibration_due = date.today()` or `date.today() - timedelta(days=10)` succeeds (`result.success is True`), sets `device.status = DeviceStatus.BORROWED`, and populates `result.calibration_warning`.
2. **API & E2E Tests (`tests/api/`, `tests/e2e/`):**
   - Verify both `POST /api/devices/{id}/borrow` and NFC device tag tap borrow an overdue device and emit the warning in the response / SSE payload.
