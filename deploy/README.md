# deploy/ — Raspberry Pi appliance provisioning

Everything needed to turn a stock Raspberry Pi 4 (64-bit Raspberry Pi OS) into a
Smart Locker kiosk: a systemd backend service, a Chromium kiosk autostart, the
locker file-share (CIFS) mount, and an offline Python install.

> **Setup walkthrough: [`../GUIDE.md`](../GUIDE.md).**
> This file is the technical index — what each artifact is and the command sequence.

## What's here

| Path | What it is |
|---|---|
| `.env.pi.example` | Environment template for the Pi — copy to the repo root as `.env`. Paths are pre-filled for the share mount. |
| `install/install.sh` | One-shot, idempotent provisioner. Run as root from the repo: `sudo bash deploy/install/install.sh` (`bash <script>` is intentional — exFAT copies strip the +x bit, see `../GUIDE.md` 3c). |
| `install/sudoers-smart-locker` | Sudoers template: restart own service, launch `update.sh`, `systemctl poweroff`, `/usr/bin/date -u -s @[0-9]*` (browser clock sync). |
| `install/apply-sudoers.sh` | Renders the template to `/etc/sudoers.d/smart-locker` after `visudo -cf`. |
| `install/update.sh` | Applies `smart_locker_update.zip` (or legacy `locker-updates/`) from USB, the `/mnt/locker` shared folder, or `$APP_DIR` (extract, backup, code sync, `.env` merge, DB migration, health check, rollback). |
| `install/build-wheelhouse.sh` | Builds the **complete** offline kit in one run: downloads all Python wheels for offline install **and** auto-fetches the `python3-pyscard` `.deb` into `deploy/system-packages/`. Works from an aarch64 host directly, OR from any other machine (e.g. Windows/x86_64) via pip's cross-platform `--platform`/`--python-version`/`--abi` flags — no aarch64 hardware needed to build it. Targets Python 3.13 / cp313 (trixie). |
| `wheelhouse/` | Where those wheels are staged (the `.whl` files are gitignored). |
| `system-packages/` | Holds the `python3-pyscard` `.deb` — `pyscard` has no prebuilt Linux aarch64 wheel on PyPI, so it's installed via `dpkg`/`apt` instead of pip. See `system-packages/README.md`. |
| `systemd/smart-locker.service` | Backend service: starts uvicorn + the NFC listener on boot, restarts on crash. |
| `kiosk/start-kiosk.sh` | Launches Chromium fullscreen at `http://localhost:8000` (auto-detects `chromium`/`chromium-browser`, waits for the backend). Also suppresses the GNOME keyring so no *Unlock Login Keyring* password prompt can cover the kiosk: `GNOME_KEYRING_CONTROL`/`GNOME_KEYRING_PID` unset + `GNOME_KEYRING_CONTROL=""`, locked `~/.local/share/keyrings/*.keyring` deleted, `gnome-keyring-{pkcs11,secrets,ssh}.desktop` `Hidden=true` overrides written, and Chromium started with `--password-store=basic --use-mock-keychain --disable-encryption`. |
| `kiosk/smart-locker-kiosk.desktop` | XDG autostart entry that runs `start-kiosk.sh` on graphical login. |
| `mount/fstab.snippet` | The `/etc/fstab` CIFS line for the locker share (`nofail` + automount so a missing share never blocks boot). Connected **last**, after everything else works — see `../GUIDE.md` Section 6. |
| `mount/cifs-credentials.example` | Template for `/etc/smart-locker/cifs-credentials` (root-only, `chmod 600`). |

## Architecture in one breath

```
Pi boot
  ├─ pcscd.service ............ talks to the ACR1252U NFC reader (PC/SC)
  ├─ /mnt/locker (CIFS) ....... the locker file share, mounted via fstab (lazy automount)
  ├─ smart-locker.service ..... uvicorn backend on :8000 + background NFC listener
  └─ graphical login (auto)
        └─ start-kiosk.sh ..... Chromium --kiosk -> http://localhost:8000 on the touch display
```

The desktop auto-login types no password, so PAM never unlocks `login.keyring` and any
libsecret consumer (Chromium's password store included) would draw a modal **Unlock Login
Keyring** dialog over the kiosk. Both `install.sh` (fresh install, Step 6b) and `update.sh`
(in place, after the health gate, best-effort) write user-level
`~/.config/autostart/gnome-keyring-{pkcs11,secrets,ssh}.desktop` overrides with
`Hidden=true` + `X-GNOME-Autostart-enabled=false` and delete stale
`~/.local/share/keyrings/*.keyring` files; `start-kiosk.sh` repeats both at every login and
passes `--password-store=basic --use-mock-keychain --disable-encryption` to Chromium.

Everything under `/home/<user>` is written, re-moded, and deleted **as that user**
(`sudo -u "$APP_USER" -H …`), never as root, and every destination is skipped when it is a
symlink: the home directory belongs to the service account, so root must never follow a link
planted there (that would turn a `cat >` / `chown` / `rm` into an unprivileged-to-root
escalation). The first in-place update that ships this still runs the **old** `update.sh`
inode, so that Pi is fixed by `start-kiosk.sh` at its next graphical login; `update.sh`
refreshes the same overrides as the service account from the next update onward.

`.env` (repo root) points `SMART_LOCKER_SOURCE_EXCEL_PATH` at `/mnt/locker/...`, so the
device list is **imported from** the share. The SQLite database stays on the Pi's **local**
disk — never on the CIFS share (WAL mode is unreliable there). Admin **Download Excel**
generates a snapshot in memory when requested. `smart_locker_update.zip` may also be staged
on `/mnt/locker` or in the `SMART_LOCKER_SOURCE_EXCEL_PATH` folder (or on a USB drive) for
**Software Update**; because the zip is unsigned and `update.sh` runs as root when an admin
applies an update, write access to **both** `SHARE_DIR` (`/mnt/locker`) and the directory
holding `SMART_LOCKER_SOURCE_EXCEL_PATH` is part of the appliance trust boundary (see
`../docs/adr/0007-offline-pi-wheelhouse.md`).

## First-build command sequence

If the Pi will never have internet access at all, build the offline kit **before** the Pi
ever boots at the deployment site — see `../GUIDE.md` Section 3b/4.1 for the full
walkthrough (SD card partitions aren't readable from Windows, so getting the project onto
the Pi needs a USB stick, not a direct copy):

```bash
# 0. On ANY machine with internet (aarch64 not required — cross-platform download):
deploy/install/build-wheelhouse.sh
#    (auto-downloads the python3-pyscard .deb into deploy/system-packages/ — nothing else to fetch)

# On the Pi, with the repo at e.g. /home/locker/smart_locker:
sudo bash deploy/install/install.sh        # packages (incl. pyscard via apt/.deb), venv, pcscd, service, kiosk

cp deploy/.env.pi.example .env        # then edit .env
venv/bin/python -m scripts.generate_key   # paste keys into .env
venv/bin/python -m scripts.init_db
venv/bin/python -m scripts.enroll_card --name "Your Name" --role admin

sudo systemctl start smart-locker     # then reboot to test kiosk autostart

# LAST — connect the locker share, once the kiosk itself is proven working:
sudo nano /etc/smart-locker/cifs-credentials              # real share login
sudo nano /etc/fstab                  # add the line from deploy/mount/fstab.snippet
sudo mount /mnt/locker && ls /mnt/locker                  # verify the share
venv/bin/python -m scripts.import_devices --file "/mnt/locker/<workbook>.xlsx"
```

## Verifying a running Pi

```bash
systemctl status smart-locker                 # active (running)
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8000/         # 200
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8000/dashboard # 200
mount | grep cifs                             # locker share is mounted
pcsc_scan                                     # the ACR1252U is detected (Ctrl-C to exit)
journalctl -u smart-locker -n 50 --no-pager   # recent backend logs
```
