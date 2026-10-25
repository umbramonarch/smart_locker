# Raspberry Pi On-Hardware Validation Checklist

This checklist is the human sign-off on the **real** Pi 4 + ACR1252U + Riverdi display
+ locker share. Pytest on a PC cannot confirm a card tap, GPU smoothness, or CIFS.

Run it once after provisioning. Tick every box; record the result in the sign-off
table at the end.

---

## 1. Pre-flight (before first boot)

- [ ] SD card flashed with 64-bit Raspberry Pi OS **Full** (see `GUIDE.md` Step 0).
- [ ] Offline install kit built and copied over via USB stick if the Pi has no internet:
      `deploy/wheelhouse/*.whl` + `deploy/system-packages/*.deb` present (`GUIDE.md` Step 0b).
- [ ] Repo at `/home/locker/smart_locker`; `sudo bash deploy/install/install.sh` ran clean.
- [ ] `import smartcard` works in the venv (confirms `python3-pyscard` +
      `--system-site-packages` — `GUIDE.md` Section 4.3).
- [ ] `.env` has real `SMART_LOCKER_ENC_KEY` + `SMART_LOCKER_HMAC_KEY` (32-byte each).
- [ ] `SMART_LOCKER_FAKE_READER` is **unset / not `1`** (production uses the real reader).
- [ ] Kiosk boots and runs correctly with the locker share **not yet connected** (Sections 4-5
      of `GUIDE.md` are all reachable with zero network).
- [ ] **Last:** `/etc/smart-locker/cifs-credentials` filled; fstab line points at the real
      `//SERVER/share`; `SMART_LOCKER_SOURCE_EXCEL_PATH` points at the workbook on the
      mounted `/mnt/locker` (`GUIDE.md` Section 6).

## 2. Boot & service

- [ ] `sudo systemctl status smart-locker` → `active (running)`, no crash loop.
- [ ] Kill the process (`sudo systemctl kill smart-locker`) → systemd restarts it (Restart=on-failure).
- [ ] `journalctl -u smart-locker -b` shows a clean startup and the startup source import.
- [ ] After a full reboot, the service comes up headless with no login.

## 3. NFC reader — REAL hardware (QEMU cannot test this)

- [ ] `pcscd` running; `pcsc_scan` (or app log) detects `ACR1252U`.
- [ ] Tap an enrolled **work card** → kiosk authenticates and shows the scan-first main menu.
- [ ] Second **work-card** tap → session ends (logout). A device sticker does not log out.
- [ ] After login, tap an NTAG/sticker bound to a locker device → borrow (or return if already yours); session stays open.
- [ ] Tap an **unenrolled** card → "not registered" screen (no crash). Bound **available** device tag at idle → short "tap your work card first" (not auth-failed, not borrowed). Bound **borrowed** device tag at idle → returned without a work card; large "Put in slot N" overlay; next work-card tap still logs in.
- [ ] Admin **Register User** → enroll a new card → kiosk returns to idle (welcome copy, then idle). That new card's **next** tap logs in (`auth_success`), not logout. An expired 60s register window must not steal the next work-card tap.
- [ ] Unplug the reader mid-session → UI shows "reader disconnected"; replug → recovers.
- [ ] **Security:** `grep -ri <the card's UID> logs/` returns **nothing** — raw UIDs are never logged.

## 4. Kiosk display & performance — REAL GPU (QEMU cannot test this)

- [ ] Chromium launches fullscreen on the Riverdi display; no cursor, no chrome.
- [ ] `<html>` has class `lite` (the launcher forces `?lite`) — confirm via remote DevTools or by the flat UI.
- [ ] Idle screen animation is smooth (no visible stutter) for ≥60 s.
- [ ] After login, main menu is scan-first and shows `0 / 15 borrowed` (on upgraded appliances, confirm `SMART_LOCKER_MAX_BORROWS=15` in `.env`). **Locker** opens the in/out availability overlay; cards and device detail show the **PM number**; screen-pick **Confirm Borrow** still works for untagged units.
- [ ] Locker overlay scroll is smooth; screen transitions do not drop frames.
- [ ] Touch targets respond on the first tap; no ghost/double taps.
- [ ] Focus each kiosk text field (register search, admin name,
      bind search, add-person name) → the on-screen keyboard opens; **Done**
      submits/closes it, and the keyboard closes when an overlay opens on top.
- [ ] If any jank is seen even in lite mode, note it — that is a real-hardware-only finding.

## 5. locker share & source import

- [ ] `mount | grep /mnt/locker` shows the CIFS mount; the workbook is readable.
- [ ] Admin panel → **Sync Source** → preview shows add/update/skip counts → confirm → counts applied.
- [ ] Edit a catalog field (name / manufacturer / model) in the workbook on the share from
      another PC → **Sync Source** (or wait for the 5-minute interval) imports the catalog
      change (check `journalctl` for source import). **Location** on locker PMs
      is not taken from Excel; the Pi writes it back instead.
- [ ] Borrow or return on the kiosk updates **Location** in
      `device-list.xlsx` for that PM (`Locker` when in the locker, borrower name
      when out). Other columns stay. If Excel has the file open, the kiosk still
      works; the cell updates on the next sync or the next successful write.
- [ ] Reboot with the share **unavailable** → boot still completes (nofail), service starts, kiosk loads.
      Admin last-sync line is not "never" if a previous import was recorded.
- [ ] Admin **Export Excel** downloads an in-memory snapshot without writing an export file
      to the share.
- [ ] Software update via `smart_locker_update.zip` (`python -m scripts.package_update` or `python -m scripts.copy_update` on laptop): test applying from a USB stick (`/media/*/*`, `/mnt/usb*`, or unmounted `/dev/sd[a-z][0-9]`) or from `/mnt/locker/smart_locker_update.zip` via the admin **Software Update** button (or SSH `sudo bash deploy/install/update.sh`). Confirm existing `.env` keys are preserved while any new `SMART_LOCKER_*` keys from `.env.example` are appended, `scripts.migrate_db` runs, and re-running on the same or an older `VERSION` is refused without stopping the service. Do not overlay the stick onto `/home/locker/smart_locker` in the file manager.
- [ ] Admin **Register Device**: Add from Excel (PM in the sheet + slot; an occupied slot is fine) creates the locker row and waits for the sticker; unknown PM / share down does not create a row. Existing rows Bind / **Replace tag** / Unbind / Slot still work. **Sync Source** updates catalog only (does not add locker devices).
- [ ] Chromium starts with no keyring/password prompt (`--password-store=basic --use-mock-keychain --disable-encryption`, `GNOME_KEYRING_CONTROL=""`, `~/.config/autostart/gnome-keyring-*.desktop` all `Hidden=true`, and no `~/.local/share/keyrings/*.keyring` — all set by `start-kiosk.sh`, `install.sh`, and `update.sh`).
- [ ] Admin **Stop system** (confirm) closes Chromium, then stops `smart-locker` (`systemctl status smart-locker` → `inactive`, still `enabled`). Dashboard on `:8000` stops answering; the Pi stays powered on. The next boot starts the service and kiosk normally.
- [ ] Admin **Shut down** (confirm) powers the Pi off. After the first update of this feature, if the button errors, SSH `sudo bash deploy/install/apply-sudoers.sh` once.
- [ ] From another PC, open `http://<pi>:8000/dashboard`. **Inventory** lists the full Excel catalog (share down → error on that tab only). Owner click works for non-locker PMs (writes Excel Location), while locker PM rows are read-only on both **Inventory** and **Locker**. **Locker** lists SQLite locker devices (slot, status, borrower, and Tagged / No tag read-only on the main tab). **Display** follows the kiosk screen (idle / main menu / locker / return / admin) and shows the signed-in user. Tap the dashboard clock 5× within 8 s: users (Rename a name; the kiosk borrower label and a borrowed unit's Excel Location follow; Role / Deactivate / Reactivate / Delete), logs (**PM Number** column + live search), and Locker Devices (**Unbind** / **Slot** / **Owner** — updates SQLite borrower/status, mirrors Excel Location, and offers **Return to Locker (Available)** — / **Delete Device**; card and sticker binding happen at the kiosk via **Register User** / **Register Device**). Cursor and scroll work; the page is kiosk colours, not a second kiosk. If `SMART_LOCKER_PUBLIC_URL` and `SMART_LOCKER_DASHBOARD_SHARE_PATH` are set, `dashboard.url` on the share opens the live page.

## 6. Sign-off

| Section | Pass/Fail | Notes |
|---|---|---|
| 1 Pre-flight | | |
| 2 Boot & service | | |
| 3 NFC reader | | |
| 4 Display & perf | | |
| 5 locker share & import | | |

Validated by: _______________  Date: _______________  Pi serial: _______________
