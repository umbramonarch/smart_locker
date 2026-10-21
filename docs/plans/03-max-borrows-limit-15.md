# Plan 03: Increase Max Borrowed Devices per User to 15 (Configurable)

**Target:** `config/settings.py`, `.env.example`, `deploy/.env.pi.example`, `smart_locker/api/`, `smart_locker/frontend/app.js`, `smart_locker/frontend/index.html`, `tests/`  
**Goal:** Increase the maximum number of devices a single user can borrow simultaneously from 5 to 15, and ensure the UI dynamically reads this limit from backend configuration rather than hardcoding it.

---

## 1. Root Cause in Current Codebase

1. **Backend Default (`config/settings.py:63`):**
   - `MAX_BORROWS: int = _env_int("SMART_LOCKER_MAX_BORROWS", 5)` defaults to `5`.
2. **Environment Templates (`.env.example` & `deploy/.env.pi.example`):**
   - Document `SMART_LOCKER_MAX_BORROWS=5`.
3. **Frontend Hardcoding (`smart_locker/frontend/app.js` & `index.html`):**
   - `smart_locker/frontend/index.html:124` has hardcoded initial text: `<p class="menu-borrow-count" id="menu-borrow-count">0 / 5 borrowed</p>`.
   - `smart_locker/frontend/app.js:732` (`setMenuBorrowCount`) hardcodes:
     ```javascript
     el.textContent = `${n} / 5 borrowed`;
     ```
   - `GET /api/config` (`smart_locker/api/routes.py:390-400`) currently only returns `asset_label` and `calibration_warn_days`, omitting `max_borrows`.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Update Default in `config/settings.py` and `.env` Templates
1. In `config/settings.py`:
   - Change `MAX_BORROWS: int = _env_int("SMART_LOCKER_MAX_BORROWS", 15)` and add a helper `max_borrows() -> int` that reads `SMART_LOCKER_MAX_BORROWS` (default `15`).
2. Update `.env.example` and `deploy/.env.pi.example` to set `SMART_LOCKER_MAX_BORROWS=15`.
3. If a local `.env` has `SMART_LOCKER_MAX_BORROWS=5`, update it to `15`.

### Step 2.2: Expose `max_borrows` in `GET /api/config`
1. In `smart_locker/api/` (`get_config`), include `"max_borrows": MAX_BORROWS` (via `settings.max_borrows()`).

### Step 2.3: Remove Hardcoded `5` in Kiosk Frontend
1. In `smart_locker/frontend/app.js`:
   - Store `maxBorrows: 15` in runtime config state (`S.maxBorrows = 15`), updated by `loadSiteConfig()` from `/api/config`.
   - Update `setMenuBorrowCount(list)` (`app.js:732`) to render:
     ```javascript
     el.textContent = `${n} / ${S.maxBorrows} borrowed`;
     ```
   - In demo mode (`apiBorrow`), enforce `S.maxBorrows` instead of `5`.
2. In `smart_locker/frontend/index.html:124`:
   - Update default placeholder text to `0 / 15 borrowed`.

---

## 3. Verification & Tests

1. **Unit & Service Tests (`tests/test_locker_service.py`):**
   - Verify a user can borrow up to 15 devices consecutively without hitting the limit, and the 16th borrow returns `Borrow limit reached (15 devices max).`
   - Verify overriding `MAX_BORROWS` in tests (e.g., via `monkeypatch`) is respected dynamically.
2. **API Contract Test (`tests/api/`):**
   - Verify `GET /api/config` includes `"max_borrows": 15`.
