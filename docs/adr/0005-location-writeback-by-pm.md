# ADR 0005: Pi owns the Excel Location cell by PM

**Architecture Decision Record** — a short note for a choice that is expensive to undo (protocol, pinout, crate vs vendor HAL, flash layout). **Not** a Rust-only file. Most work never needs one; put tiny decisions in the git Issue.

Copy to `docs/adr/NNNN-title.md` in the **project**. Number from `0001`.

Date: 2026-08-28
Status: accepted

## Context

Site colleagues already look at `device-list.xlsx` for who has a unit. After kiosk borrow/return, that Location cell must match SQLite or the spreadsheet lies. Editing Location by hand on locker PMs fights the kiosk.

## Options

1. Humans edit Location in Excel (or on the dashboard) for locker devices; the Pi only reads.
2. The Pi writes **only** the Location column, keyed by PM: available → `SMART_LOCKER_IN_LOCKER_TOKEN` (default `Locker`); borrowed → borrower name. Other columns and sheets stay.
3. Full workbook rewrite on every transaction.

## Decision

We pick **option 2** because SQLite on the Pi is the occupancy source of truth for locker devices. Write-back runs after borrow/return, Register Device, locker owner edits (`POST /api/dashboard/owner` and `POST /api/admin/devices/{id}/owner`), and each source import (`location_writeback.py`). A locked or missing workbook is logged and retried — never a kiosk crash. Dashboard and kiosk admin owner edits for locker PMs update SQLite first (logging borrow/return transactions and creating a cardless user row when needed) and mirror `Location` to Excel; non-locker catalog PMs write directly to Excel. Do not edit `Location` directly in the Excel workbook for locker devices; the Pi overwrites that cell from SQLite.

## Consequences

- Good: one source of truth (SQLite) for locker `Location`, mirrored to Excel; catalog columns survive; share-down does not crash the kiosk or block locker owner edits.
- Cost / follow-up: operators who type directly into `Location` in Excel on a locker PM will lose that edit on the next write-back (use the dashboard or kiosk admin owner edit instead).
- Hardware / recovery if this is firmware: N/A.
