# ADR 0008: Dashboard auth model (all endpoints public)

**Architecture Decision Record** — a short note for a choice that is expensive to undo (protocol, pinout, crate vs vendor HAL, flash layout). **Not** a Rust-only file. Most work never needs one; put tiny decisions in the git Issue.

Copy to `docs/adr/NNNN-title.md` in the **project**. Number from `0001`.

Date: 2026-09-30 (supersedes the 2026-08-28 fail-closed-secret decision)
Status: accepted

## Context

`/dashboard` is the LAN page for colleagues: live Excel Inventory and SQLite Locker, owner edit, NFC bind/unbind, user rename, and the users/transactions lists. The earlier revision gated mutations and the gated GETs behind `SMART_LOCKER_DASHBOARD_ADMIN_SECRET` (header `X-Smart-Locker-Admin`, 401 if unset). The product decision changed: the dashboard is trusted on the locker LAN — the shared secret should be removed entirely rather than kept as ceremony.

## Options

1. Public dashboard for all GETs and POSTs (LAN trust).
2. Public GET Inventory and Locker catalog; admin header `X-Smart-Locker-Admin` matching `SMART_LOCKER_DASHBOARD_ADMIN_SECRET`; **401 if the secret is unset** (fail closed).
3. Full login (sessions/passwords) for the dashboard.

## Decision

We pick **option 1** per the owner's request: every `/api/dashboard/*` endpoint is public — catalog GETs, owner POST, bind/unbind, device deletion (`DELETE /api/dashboard/devices/{id}` / `POST /api/dashboard/devices/{id}/delete`, which snapshots `device_pm_snapshot` / `device_name_snapshot` on `TransactionLog`, frees the slot and tag, and clears Excel `Location` when available or preserves the borrower's name when borrowed), user rename, and the users/transactions/owners reads. The 5-tap clock gesture (8 s window) opens the users/logs/NFC overlay — it is a reveal, not authorization. User lifecycle mutations are public too: role changes (`POST /api/dashboard/users/{id}/role` accepts `admin`/`user` only and refuses to demote the last active admin, 409), user reactivation (`POST /api/dashboard/users/{id}/reactivate`), and permanent deletion (`DELETE /api/dashboard/users/{id}` / `POST /api/dashboard/users/{id}/delete`), which merges loans and transaction history into an active duplicate-name or explicitly specified user, or returns borrowed devices to the locker while keeping the audit trail via `TransactionLog.user_name_snapshot`.

This does not change the kiosk boundary. Two different things stay protected:

- **Kiosk session / appliance surface.** Session mutations, registration, SSE (`/api/events`), and power/update still require loopback (`require_session` / `require_loopback`) plus the admin role. A LAN browser cannot ride or forge those. The one recorded exception is the clock sync endpoint below.
- **Physical tag operations.** A dashboard bind/unbind *request* is public, but an arm-bind only completes when someone taps the sticker on the locker's own ACR1252U — the NFC window is armed remotely, completed physically. Reader-conflict checks (no arming while a kiosk session or registration is live) still refuse 409.

**Clock sync is the deliberate exception to the loopback appliance boundary.** `POST /api/system/time-sync` is public for the same LAN-trust reason as the rest of the dashboard: the RTC-less, NTP-less Pi has no other clock source, so every browser that opens `/dashboard` posts its epoch milliseconds (sanity-bounded to `2025-01-01..2100-01-01`) and the backend applies them through passwordless `sudo -n /usr/bin/date -u -s @<epoch>` or, when sudo is unavailable, an in-memory fallback offset. It is *bounded*, not authenticated. Forward corrections are the legitimate post-power-off direction (after a power-off the Pi restores a stale, earlier `fake-hwclock` time), so they are always accepted; a rewind is refused with 403 when it would land below the **audit floor** — the newest `TransactionLog.timestamp` that existed just before the last accepted forward LAN jump, or the live newest timestamp when no jump is outstanding (503 when an unreadable floor would be needed).

Recording the *pre-jump* floor is what keeps the bound free of ratcheting. A plain newest-transaction floor would be raised by every row written after a bad push, so a single phone set to 2099 plus one tap would pin the clock into the future with no LAN way back. With the pre-jump snapshot, rows stamped while the clock was jumped never become the floor, the next truthful browser returns 200 and pulls the clock back, and the snapshot is dropped on that backward correction so the guard returns to the live audit trail. Nothing is authenticated: any LAN browser may still push the clock forward within the sanity window, and the Pi follows whichever browser posts first.

Loopback (`require_loopback`) callers are unconstrained by this bound. Note that the kiosk `app.js` never posts to this endpoint — `dashboard.js` is the only caller — so the loopback escape hatch means `curl` from the Pi itself; the out-of-band recovery path for an operator is SSH plus `sudo date -s` (or `curl` on loopback).

## Consequences

- Good: no shared secret to distribute or rotate; the overlay opens directly; a missing env var can no longer fail-closed a legitimate dashboard action; LAN staff can fix names/owners without kiosk access.
- Cost / follow-up: any LAN browser can rename users, change roles, reactivate soft-deactivated rows, or permanently delete user rows (deletion either merges loans and history into an active duplicate or explicit target, or returns borrowed devices to the locker), edit locker and non-locker owners (including reassigning locker loans and creating cardless user rows), move locker slots, and arm tag/card binds — accepted for the appliance's trusted-LAN deployment; containment is the locker LAN itself. Destructive user mutations remain guarded invariants (last active admin 409; reassignment targets must exist and be active).
- Cost / follow-up: any LAN browser can set the appliance clock within the `2025-01-01..2100-01-01` sanity window (`POST /api/system/time-sync`), and the Pi follows the first browser that posts: a phone set to 2099 — or an ordinary office PC a few minutes fast, since the locker LAN has no NTP either — moves the OS clock (`sudo date`, which `fake-hwclock` then persists across reboots) or the fallback offset with it. While that clock is in force, every overdue unit reads `ok`/`due_soon`, borrows record no due/overdue note, and new `TransactionLog` rows are stamped with the jumped time, so the lockstep damage is real but *recoverable*: rows stamped after the jump are excluded from the audit floor, so the next truthful dashboard poll returns 200, rewinds the clock, and keeps the pre-push audit trail ordered. A refused rewind (403) leaves the clock untouched and is now logged in the dashboard console plus the header tooltip. Residuals: the pre-jump snapshot is in-process memory, so a service restart taken while the clock is still jumped falls back to the live audit trail and refuses LAN rewinds again; and if every browser on the LAN agrees with the wrong clock, no poll corrects it. Both end in the same documented recovery — SSH `sudo date -s`, or `curl` on loopback (the kiosk never calls this endpoint). Containment otherwise is the sanity window and the trusted locker LAN itself.
- Hardware / recovery if this is firmware: N/A.
