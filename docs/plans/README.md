# Implementation Plans

Active implementation plans live in `docs/plans/`. Once a plan is shipped and verified on `main`, move it into `docs/plans/archive/` so this root directory stays clean for upcoming work.

## Completed Plans (`docs/plans/archive/`)

| Plan | Title | Status |
|---|---|---|
| [`01-modular-python-architecture-and-test-suite.md`](archive/01-modular-python-architecture-and-test-suite.md) | Modular Python Architecture (`domain/`, `api/*_routes.py`) & Test Suite | Completed |
| [`02-dynamic-locker-slots.md`](archive/02-dynamic-locker-slots.md) | Dynamic Locker Slots (`SMART_LOCKER_MIN_SLOTS`, `SMART_LOCKER_MAX_LOCKER_SLOT`) | Completed |
| [`03-max-borrows-limit-15.md`](archive/03-max-borrows-limit-15.md) | Configurable Max Borrows Limit (`SMART_LOCKER_MAX_BORROWS=15`) | Completed |
| [`04-calibration-warning-instead-of-block.md`](archive/04-calibration-warning-instead-of-block.md) | Calibration Due / Overdue Warnings Instead of Blocking Loans | Completed |
| [`05-prominent-borrow-confirmation-ui.md`](archive/05-prominent-borrow-confirmation-ui.md) | Unified Full-Screen Borrow & Return Slot Confirmation Overlay (`#overlay-slot`) | Completed |
| [`06-sqlite-owner-editing-and-cardless-users.md`](archive/06-sqlite-owner-editing-and-cardless-users.md) | SQLite-First Owner Editing & Cardless ("Pending Card") Users | Completed |
| [`07-permanent-user-deletion-and-cleanup.md`](archive/07-permanent-user-deletion-and-cleanup.md) | Permanent User Deletion, Reactivation & Duplicate Merge | Completed |
| [`08-permanent-device-deletion.md`](archive/08-permanent-device-deletion.md) | Permanent Locker Device Deletion with Snapshot Audit Preservation | Completed |
| [`09-two-step-return-borrow-and-transaction-tracking.md`](archive/09-two-step-return-borrow-and-transaction-tracking.md) | Two-Step Return -> Borrow NFC Flow & Transaction History PM Search | Completed |
| [`10-offline-pi-clock-sync.md`](archive/10-offline-pi-clock-sync.md) | Offline Raspberry Pi Clock Sync from Dashboard Browsers | Completed |
| [`11-kiosk-chromium-keyring-fix.md`](archive/11-kiosk-chromium-keyring-fix.md) | Kiosk Chromium Keyring Dialog Suppression on Autologin | Completed |
| [`12-simplified-zip-update-process.md`](archive/12-simplified-zip-update-process.md) | Single-File `smart_locker_update.zip` Packaging & Pi Update Flow | Completed |
