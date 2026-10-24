# Changelog

Keep user-facing bullets. Internal refactors stay out unless they change how someone operates the device or app.

## [Unreleased]

Work on `main` after the `v0.2.0` tag. Merging to `main` is not a release; the next ship gets a `vX.Y.Z` tag.

### Added

- Automatic **offline Raspberry Pi clock synchronization** from Dashboard browsers (`smart_locker/services/time_sync.py`, `POST /api/system/time-sync`, `smart_locker/frontend/dashboard.js`, `deploy/install/sudoers-smart-locker` — Plan 10): opening `/dashboard` on any PC or phone (and every 15 minutes or on tab focus) posts the client's UTC epoch milliseconds to `/api/system/time-sync` (validated within `2025-01-01..2100-01-01`). When the clock has drifted beyond `±5 s`, the backend updates the Pi's OS clock via passwordless `sudo -n /usr/bin/date -u -s @<epoch>` (restricted in `/etc/sudoers.d/smart-locker` to `/usr/bin/date -u -s @[0-9]*` via `apply-sudoers.sh`) or falls back to an in-memory offset on non-root/dev hosts, immediately updating calibration due-date math (`calibration_info` / `calibration_snapshot`), `TransactionLog` / sync / write-back timestamps, and re-fetching dashboard and kiosk device tables (`device_updated` SSE) while keeping `GET /api/health` `uptime_seconds` monotonic.
- Two-step **Return → Borrow** NFC tag flow and **PM Number + live search filter** in Dashboard Admin **Transaction History** (Plan 09): tapping a colleague's borrowed device tag while logged in now returns the device on the first tap (`RETURNED` slot overlay with `"Tap device tag again to borrow under your name · or tap anywhere to continue"`, crediting the original borrower on `TransactionLog` with `performed_by` recording the returning colleague) and borrows it under the logged-in user on the second tap, replacing the one-step `#overlay-handover` modal. `GET /api/dashboard/transactions` now includes `pm_number` (falling back to `device_pm_snapshot` when a device was later deleted) and accepts `?limit=` (`1..1000`, default `500`), while the Dashboard Admin **Transaction History** table adds a **PM Number** column (`#col-tx-asset-label`, honoring `SMART_LOCKER_ASSET_LABEL`) and a live search box (`#admin-tx-search`) with a row counter (`#admin-tx-count`).
- Permanent **device deletion** from Kiosk Admin and Dashboard Admin (`DELETE`/`POST /api/admin/devices/{device_id}/delete`, `DELETE`/`POST /api/dashboard/devices/{device_id}/delete`): the Register Device manage list and the dashboard Locker/Admin tables now offer a **Delete** control that removes the locker row from SQLite, immediately freeing its slot and NFC tag for reuse (a PM can be re-registered from the catalog right away). Borrow/return audit history survives via `TransactionLog.device_pm_snapshot` / `device_name_snapshot` (`device_id` nullable with `ON DELETE SET NULL`, migrated transactionally by `scripts/migrate_db.py`; a currently borrowed unit logs a synthetic return with `removed from locker database while borrowed by <name>` and `performed_by_id`, freeing the borrower's loan count), an armed sticker-bind window aimed at the deleted device is cancelled with a `tag_bind_failed` SSE, the Excel **Location** cell is cleared when available or preserves the borrower's name when deleted while on loan (persisted next to `last_sync.json` for retry when the share is down), and `device_updated` SSE (`deleted: true`) closes a kiosk detail overlay viewing the unit.
- Permanent **user deletion and duplicate/placeholder cleanup** (`DELETE /api/dashboard/users/{user_id}`, `POST /api/dashboard/users/{user_id}/delete`) and **user reactivation** (`POST /api/dashboard/users/{user_id}/reactivate`): Dashboard Admin now lists all users (`Card Enrolled`, `Pending Card`, and `Inactive` badges) with **Rename**, **Role**, **Bind card**, **Deactivate** / **Reactivate**, and **Delete** controls. Deleting a user either merges their active loans and transaction history into an active duplicate-name or explicitly specified user (`reassign_to_user_id`), or automatically returns their borrowed devices to the locker (`Available`) and preserves audit history via `TransactionLog.user_name_snapshot` (`user_id` nullable with `ON DELETE SET NULL`, migrated transactionally by `scripts/migrate_db.py`). Also added `ix_transaction_logs_timestamp` and `selectinload` eager loading on Excel exports (`smart_locker/sync/excel_sync.py`).
- SQLite-first **owner / borrower editing** for locker-registered devices and **cardless ("Pending Card") user support**: admins can assign, transfer, or clear the borrower of any locker device from the Dashboard (**Inventory** tab, **Locker** tab, and 5-tap Admin overlay via `POST /api/dashboard/owner`) and from the Kiosk Admin **Register Device** modal (`POST /api/admin/devices/{device_id}/owner`), with a one-click **Return to Locker (Available)** / **Mark Available in Locker** action. Assigning a device to a colleague who has not yet registered their NFC card creates a cardless `User` row (`uid_hmac` / `encrypted_card_uid` nullable, migrated transactionally by `scripts/migrate_db.py`) that is claimed in-place when they later self-register at the kiosk or bind a card from the Dashboard. `GET /api/dashboard/users` now reports `has_card` and `borrowed_count` with an inline **Bind card** action, `GET /api/dashboard/inventory` overlays live SQLite borrower locations for locker items, and `device_updated` SSE events keep connected kiosk screens in sync.
- Unified full-screen **slot confirmation overlay** after both borrow and return: every successful NFC sticker tap or on-screen confirm opens `#overlay-slot` with a **BORROWED** / **RETURNED** badge, the device name, a PM badge, **Take from slot N** / **Put in slot N** instructions, and — on borrow — any calibration warning banner, auto-dismissing after 4 s (tap anywhere to continue). The touch grid and borrowed counter update optimistically, `device_action` SSE carries the full overlay payload (`device_id`, `device_name`, `pm_number`, `locker_slot`, plus calibration fields on borrow), and `POST /api/devices/{id}/return` now mirrors the borrow payload.
- Calibration due-date warnings and badges: before the due date, the kiosk card and dashboard cells show a due-soon badge (`SMART_LOCKER_CALIBRATION_WARN_DAYS`, default 14); on the due date and after, borrow and transfer proceed with a calibration warning (`calibration_warning` and `calibration_state` in API/SSE payloads and `TransactionLog.notes`), while return always works. Device feeds carry `calibration_state`, `calibration_days_left`, and `calibration_warning`.
- Locker slots are shared: several devices may sit in the same slot, and an occupied slot stays selectable on the Register Device / change-slot pickers. Existing databases keep their rows — `scripts/migrate_db.py` rebuilds the old unique slot index as non-unique.
- On-screen keyboard on the kiosk for text fields (register search, admin name, bind search). `keyboard.js`; kiosk inputs use `inputmode="none"`.
- Admin **Stop system** closes Chromium then stops `smart-locker` via sudoers (`systemctl stop`), leaving the Pi powered on. `/api/admin/exit-kiosk` is kept as an alias for cached pages.
- Idempotent local development bootstrap CLI (`python -m scripts.bootstrap_dev` and `--check`) that provisions `.env` keys, SQLite schema, sample locker devices, and preset fake-reader NFC cards/tags in a single command.
- Expanded `GET /api/config` public configuration endpoint with `max_borrows` (`SMART_LOCKER_MAX_BORROWS`), `default_visible_slots` (`SMART_LOCKER_MIN_SLOTS`), and `max_locker_slot` (`SMART_LOCKER_MAX_LOCKER_SLOT`), plus the configurable device-tag bind TTL `pending_bind_ttl_seconds` (`SMART_LOCKER_PENDING_BIND_TTL`) and the configurable session inactivity timeout `session_timeout_seconds` (`SMART_LOCKER_SESSION_TIMEOUT`).
- Strict `mypy` type checking across `smart_locker`, `config`, and `scripts`, plus AST-based layered architecture and SQL-boundary verification (`tests/test_architecture.py`).
- Dynamic locker slot management: the slot grid grows on demand up to `SMART_LOCKER_MAX_LOCKER_SLOT` (default raised to `500`). The kiosk gets a **+ Add Slot** button, a direct `Slot #` jump control, a live slot-occupant preview, automatic first-free-slot preselection, and incremental slot-grid DOM updates that preserve scroll position instead of full re-renders.
- Network dashboard slot editing: `POST /api/dashboard/devices/{device_id}/slot` and `POST /api/dashboard/slot` are reachable from both the 5-tap Admin overlay and the Locker tab, with a `#slot-dialog` showing a live occupant hint and a 1-click **Next free** slot picker.
- Raised the default per-user concurrent borrow limit (`SMART_LOCKER_MAX_BORROWS` / `MAX_BORROWS` / `max_borrows()`) from `5` to `15`, wired the kiosk UI (`S.maxBorrows`) and demo mode to `/api/config`, and added detail-overlay pre-flight limit feedback. Existing installs: change `SMART_LOCKER_MAX_BORROWS=5` to `15` in `.env` (`update.sh` preserves `.env`), then restart `smart-locker`.
- Enriched `auth_success` and `device_action` SSE payloads with live `borrowed_count` and `max_borrows` metadata so the kiosk main-menu borrow counter updates immediately without waiting for a full catalog fetch.
- Added eager-loading (`selectinload(Device.current_borrower)`) on `DeviceRepository` feed queries to eliminate N+1 borrower lookups at higher borrow limits, plus a composite SQLite index `ix_devices_status_borrower` on `devices (status, current_borrower_id)`.

### Fixed

- Clock sync no longer treats the in-memory offset as permanent: while the offset is standing in for a failed `sudo date` (sudoers drop-in not applied yet, or a transient 3 s timeout), every later dashboard poll retries the OS clock and clears the offset as soon as `sudo -n /usr/bin/date` succeeds — so applying `apply-sudoers.sh` on a running Pi heals the kernel clock (kiosk Chromium clock, log timestamps, `fake-hwclock`) without a service restart. A failed retry keeps the offset and still reports `synced: false`, so hosts without sudo do not broadcast a repeated `device_updated` SSE nudge every 15 minutes.
- `POST /api/system/time-sync` is now bounded as well as public, without ratcheting the clock: a non-loopback caller cannot rewind below the app's **audit floor** — the newest transaction stamped at or before the appliance clock, snapshotted before the last accepted forward LAN jump or read live when no jump is outstanding (403; 503 only when an unreadable floor is actually needed, forward syncs never fail on a database problem). Rows stamped later than the clock are leftovers from an earlier bad push and are ignored everywhere the floor is read, and the snapshot is retired only by a genuine correction — one that lands back at the clock the Pi would show had it never been jumped — so a partial rewind (2099 → 2098) cannot expose rows stamped in that still-future window. A bad forward push (a phone set to 2099, or an office PC a few minutes fast) is therefore undone by the next truthful dashboard poll, and again after every repeat push from a tab left open, instead of pinning the clock in the future. Real pre-push history stays protected, a refused sync leaves the clock untouched and is reported in the browser console and the header label's tooltip (validation details flattened instead of `[object Object]`), and the guard decision plus the applied jump are serialized so a concurrent correction cannot drop the snapshot mid-request. Recorded in `docs/adr/0008-dashboard-auth-model.md`.
- Borrow/return/transfer now re-read the device row under the state lock: a dashboard owner edit or device deletion that commits while a tap waits on the lock is honored (correct `RETURN` attribution), and a concurrently deleted device is reported as not found instead of failing the flush — at the service layer and at the tap layer: the re-read uses a non-expiring `populate_existing` lookup and the tap router snapshots the payload scalars before the service call, so the tap still broadcasts a failed `device_action` SSE event instead of raising `ObjectDeletedError` and dropping the tap.
- A direct Location write (`write_location_value`, e.g. a dashboard owner edit on a non-locker PM) now discards any queued deleted-device clear for that PM while still holding the writer lock, so a scheduled write-back that was waiting on the lock cannot replay the stale clear over the newly set owner.
- Operator and architecture docs (`GUIDE.md`, `README.md`, ADR 0003, `PROJECT-NOTES.md`) now describe the two-step Return → Borrow NFC flow, the `?limit=` (1..1000, default 500) and `pm_number` parameters of `GET /api/dashboard/transactions`, and the Dashboard Admin Transaction History **PM Number** column + live search filter, replacing the removed one-step handover prompt wording.
- Enforced `minimum=1` floor clamping on `SMART_LOCKER_MAX_BORROWS`, `SMART_LOCKER_SESSION_TIMEOUT`, `SMART_LOCKER_MIN_SLOTS`, `SMART_LOCKER_MAX_LOCKER_SLOT`, and `SMART_LOCKER_PENDING_BIND_TTL` so zero or negative environment values cannot disable sessions or loans.
- `GET /api/health` now resolves `BASE_DIR` at call time when reading `logs/update-status.json`, matching `GET /api/admin/update-status`.

### Changed

- Devices with calibration due today or overdue can now be borrowed and transferred with a prominent calibration warning (`calibration_warning` and `calibration_state` in API/SSE payloads and `TransactionLog.notes`) instead of being blocked.
- Split the monolithic API router into focused domain route modules (`smart_locker/api/kiosk_routes.py`, `admin_routes.py`, `dashboard_routes.py`, `system_routes.py`, `schemas.py`, `deps.py`) and extracted pure identifier/date helpers into `smart_locker/domain/` (`identifiers.py`, `dates.py`) while preserving `smart_locker.api.routes` and `smart_locker.sync.source_import` re-exports.
- Centralized runtime configuration getters in `config/settings.py` that read `os.environ` at call time across `LockerService`, `SessionManager`, `PendingTagBind`, slot-request schemas, and `GET /api/config`; on the appliance, `os.environ` is populated once at import by `load_dotenv()`, so edits to `.env` still require a `smart-locker` service restart to take effect.

- The CIFS source workbook is polled every 5 minutes by default (`SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES`); local files continue to use the watcher. Automatic path-based Excel exports are removed; admin Excel downloads remain in-memory snapshots.
- Dashboard is fully public: the `SMART_LOCKER_DASHBOARD_ADMIN_SECRET` / `X-Smart-Locker-Admin` header is removed. Every `/api/dashboard/*` endpoint (catalog GETs, owner POST, bind/unbind, user rename, users/transactions/owners GETs) answers without a secret; bind/unbind keep their reader-conflict and kiosk-session checks. A 5-tap clock gesture (8 s window) opens the overlay; each user row has a **Rename** action (`POST /api/dashboard/users/{id}/name`, name only) plus a role `select` + **Save** per row (`POST /api/dashboard/users/{id}/role`, `admin`/`user`; last active admin demotion is 409, and an actual change ends that user's active kiosk session). A per-row **Remove** soft-disables a user (`POST /api/dashboard/users/{id}/remove` — keeps rows/history; 409 on last active admin or outstanding borrowed units). Renames update kiosk borrower labels and the borrowed unit's Excel Location on the next write-back.

- Dashboard share launcher now writes only `dashboard.url`; the generated `dashboard.html` redirect is removed because the Windows shortcut is enough to open the live page.
- Pi **Software Update** is only `python -m scripts.copy_update` → gitignored `locker-updates/` on a USB stick (or already at `$APP_DIR/locker-updates`). `update.sh` copies USB `locker-updates` into `$APP_DIR/locker-updates`, then stop / backup / rsync-preserve / pip / migrate / health / rollback. Missing wheels are warned at copy time; pip failure on the Pi rolls back. The signed `pack_release` tarball + HMAC sidecar and CIFS `SMART_LOCKER_UPDATE_DIR` drop are removed.

## [0.2.0] — 2026-08-28

Second tagged appliance ship (`v0.2.0`). NFC stickers, Location write-back, dashboard tabs, and house bootstrap (changelog, ADRs, MIT, pytest CI).

### Added

- NFC stickers on locker devices use the same ACR1252U as work cards: tap a work card, then tap the sticker (or pick on screen) to borrow or return.
- Idle tap of a **borrowed** sticker returns it without a work card and shows the slot overlay. Available stickers do not borrow from idle.
- Register Device in the hidden admin panel: PM number + free slot + NFC. Catalog comes from Excel; Sync never inserts locker rows. Tagged rows say **Replace tag**.
- After borrow/return, Register Device, and each source import, the Pi writes **only** the Location column by PM (`Locker` when in, borrower name when out).
- Dashboard tabs: **Inventory** (live Excel), **Locker** (SQLite, Tagged / No tag), **Display** (what the kiosk shows). Share launcher writes `dashboard.html` and `dashboard.url` when configured.
- Locker availability overlay with PM numbers on kiosk cards.
- Admin **Exit kiosk** (closes Chromium, service stays) and **Shut down** (`systemctl poweroff` via sudoers).
- Signed `pack_release` tarball + HMAC sidecar for Pi updates from the locker share.
- MIT license (`LICENSE`).
- Keep a Changelog, architecture decision records (ADRs 0001–0009), and git Issue/MR templates.
- CI CI runs `python -m pytest tests/ -v` on Python 3.11 and 3.13 via `requirements.txt`.

### Fixed

- Excel re-import no longer wipes locker occupancy or tag bindings from missing catalog fields.
- Register User no longer leaves a leftover admin session; the next work-card tap logs in.
- Kiosk session and NFC stay on loopback; LAN browsers use the dashboard, not the Riverdi session.

### Changed

- Dashboard owner edit is for **non-locker** PMs on Inventory only. The Pi owns Location for locker devices.
- Dashboard mutations and gated users/transactions/owners GETs need `SMART_LOCKER_DASHBOARD_ADMIN_SECRET` (header `X-Smart-Locker-Admin`); 401 if unset (fail closed). The 5-tap clock overlay is a UI reveal, not authorization.
- Source Excel import runs on a schedule (last-sync persisted). Re-import never overwrites locker slot, image, description, tag binding, status, or current borrower.
- Person names in Excel Location replace the self-register list; names that leave Location are removed.
- `devices.barcode` is unused leftover and is no longer imported or shown.
- Offline Pi kit hardened for Raspberry Pi OS trixie (Python 3.13 / cp313 wheelhouse, pcscd polkit, no-apt install).
- README and PROJECT-NOTES.md record the house playbook, language pack, status, and license. GUIDE.md stays the operator guide.

## [0.1.0] — 2026-08-20

First tagged appliance ship (`v0.1.0`). Tap an NFC work card, then borrow or return equipment on the kiosk.

### Added

- Offline Raspberry Pi 4 kiosk: FastAPI + Chromium, ACR1252U work-card tap, touch UI for borrow/return.
- SQLite on the Pi SD card; device catalog Excel on the locker CIFS share.
- AES-256-GCM storage of card UIDs and HMAC-SHA256 lookup. UIDs are never written to logs.
- Hidden admin panel (tap the idle clock 5× within 3 s): Sync, Register User, Export Excel, End Session.
- Self-registration from an approved-name list.
- Offline install from USB (wheelhouse + `.deb`s), systemd service, CIFS mount, Chromium kiosk.
- Network dashboard at `/dashboard` for catalog visibility.
