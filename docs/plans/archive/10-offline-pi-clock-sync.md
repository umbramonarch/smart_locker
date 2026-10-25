# Plan 10: Offline Raspberry Pi Clock Synchronization (Option 1 — Browser Time Sync)

**Target:** `smart_locker/services/time_sync.py`, `smart_locker/services/calibration.py`, `smart_locker/api/`, `smart_locker/frontend/dashboard.js`, `deploy/install/apply-sudoers.sh`  
**Goal:** Automatically synchronize the offline Raspberry Pi's clock whenever any PC/phone browser opens the network Dashboard (`/dashboard`), eliminating stale dates after power-offs without requiring extra RTC hardware.

---

## 1. Root Cause in Current Codebase

1. **No Battery-Backed Clock on Offline Pi:**
   - The Raspberry Pi runs on an isolated network without internet NTP access and has no battery-backed RTC module.
   - When the Pi is powered off for hours/days and powered back on, `fake-hwclock` restores the old shutdown timestamp.
2. **Impact on Smart Locker Features:**
   - `smart_locker/services/calibration.py:72` uses `date.today()` to calculate `calibration_days_left` and `calibration_state`.
   - `TransactionLog.timestamp` records inaccurate borrow/return timestamps.
   - `smart_locker/frontend/app.js:1992` (`isFreshUpdateStatus`) compares timestamps against browser time.

---

## 2. Step-by-Step Implementation Plan (Option 1: Automatic Browser Time Sync)

### Step 2.1: Create `smart_locker/services/time_sync.py`
Create a dedicated, self-contained time synchronization service:
1. Maintain an in-memory fallback offset (`_time_offset_seconds: float = 0.0`) and helper functions:
   - `now_utc() -> datetime`: Returns `datetime.now(timezone.utc) + timedelta(seconds=_time_offset_seconds)`.
   - `today_local() -> date`: Returns the current local date adjusted by `_time_offset_seconds`.
2. Implement `sync_time_from_client(client_epoch_ms: int) -> dict`:
   - Validate sanity of `client_epoch_ms` (must be `>= 2025-01-01` and `<= 2100-01-01` so a malformed request can never corrupt the clock).
   - Compare client time against current system `time.time()`.
   - If the drift is within `±5 seconds`, do nothing (`{"ok": True, "synced": False, "drift_seconds": drift}`).
   - If the drift exceeds `5 seconds`:
     1. **Attempt OS system clock update (on Raspberry Pi):**
        - Run `sudo -n /usr/bin/date -u -s @<epoch_seconds>` (with a 3-second timeout).
        - If `sudo date` succeeds, reset `_time_offset_seconds = 0.0` because the OS kernel clock itself is now accurate for both Python and Chromium!
     2. **Fallback (on Windows dev machine or if `sudo` is unavailable):**
        - Set `_time_offset_seconds = client_epoch_sec - time.time()` so `now_utc()` and `today_local()` immediately use the accurate client time even without root privileges.

### Step 2.2: Add Sudoers Permission for `/usr/bin/date` on the Pi (`deploy/install/apply-sudoers.sh`)
1. In `deploy/install/apply-sudoers.sh`, grant the `smart-locker` service user passwordless permission to set the system clock via `/usr/bin/date -u -s *` (alongside the existing `update.sh` and `poweroff` rules).

### Step 2.3: Add `POST /api/system/time-sync` Endpoint (`smart_locker/api/`)
1. Accept `{"epoch_ms": int, "iso": Optional[str]}` at `POST /api/system/time-sync`.
2. Call `sync_time_from_client(body.epoch_ms)` and return `{"ok": True, "synced": bool, "server_time": str}`.
3. Update `smart_locker/services/calibration.py` (`calibration_info`) to default `today` to `today_local()` from `time_sync.py` so calibration math always uses the synced date.

### Step 2.4: Trigger Automatic Sync from `dashboard.js`
1. In `smart_locker/frontend/dashboard.js`:
   - On page load (`initDashboard`) and every 15 minutes while `/dashboard` is open, send:
     ```javascript
     fetch('/api/system/time-sync', {
       method: 'POST',
       headers: { 'Content-Type': 'application/json' },
       body: JSON.stringify({ epoch_ms: Date.now() }),
     }).catch(() => {});
     ```
   - Completely automatic—opening the dashboard on any laptop or phone silently corrects the Pi's date and time.

---

## 3. Verification & Tests

1. **Unit & Service Tests (`tests/test_time_sync.py`):**
   - Test `sync_time_from_client()` with a simulated clock drift of +3 days: verify `today_local()` and `calibration_info()` immediately reflect the synced date.
   - Test sanity bounds: verify pre-2025 or post-2100 timestamps are rejected with `422`.
   - Test small drift (`< 5s`): verify no unnecessary `sudo date` call is made.
2. **API Test (`tests/api/test_system_routes.py`):**
   - Verify `POST /api/system/time-sync` returns `200 OK` with `synced: true` when drifted.
