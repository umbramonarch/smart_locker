# Plan 11: Remove Chromium Keyring / Password Prompt in Kiosk Mode

**Target:** `deploy/kiosk/start-kiosk.sh`, `deploy/install/install.sh`  
**Goal:** Eliminate the "Unlock Login Keyring" / password prompt when Chromium starts on boot in Raspberry Pi OS kiosk mode.

---

## 1. Root Cause in Current Codebase

1. **Incomplete Chromium Flags (`deploy/kiosk/start-kiosk.sh:74-86`):**
   - Currently `start-kiosk.sh` passes `--password-store=basic`, which on newer Chromium builds (Raspberry Pi OS Bookworm / Trixie with `gnome-keyring-daemon` and `libsecret`) can still be ignored if `GNOME_KEYRING_CONTROL` or `XDG_CURRENT_DESKTOP` causes Chromium or the desktop session to talk to D-Bus `org.freedesktop.secrets`.
2. **Autostarted Keyring Daemon on Auto-Login Desktop:**
   - Because the Pi boots into an auto-login desktop session (no password typed at login), PAM does not unlock the default login keyring (`~/.local/share/keyrings/login.keyring`), so any process touching `org.freedesktop.secrets` triggers a modal password dialog over the kiosk screen.

---

## 2. Step-by-Step Implementation Plan

### Step 2.1: Harden `deploy/kiosk/start-kiosk.sh`
1. Before launching Chromium in `deploy/kiosk/start-kiosk.sh`:
   - Explicitly unset/blank keyring environment variables so Chromium never attempts D-Bus secret service communication:
     ```bash
     unset GNOME_KEYRING_CONTROL GNOME_KEYRING_PID
     export GNOME_KEYRING_CONTROL=""
     ```
   - Remove any locked keyring files in `~/.local/share/keyrings/` if they exist (`rm -f "$HOME/.local/share/keyrings/"*.keyring 2>/dev/null || true`).
2. Add both `--password-store=basic` and `--use-mock-keychain` to the Chromium command line:
   ```bash
   "$CHROMIUM_BIN" \
     --kiosk \
     --password-store=basic \
     --use-mock-keychain \
     --disable-encryption \
     --noerrdialogs \
     --disable-infobars \
     ...
   ```

### Step 2.2: Disable `gnome-keyring` Autostart During `deploy/install/install.sh`
1. In `deploy/install/install.sh` (Step 6 — Kiosk autostart setup):
   - Create user-level autostart overrides in `/home/$APP_USER/.config/autostart/` for `gnome-keyring-pkcs11.desktop`, `gnome-keyring-secrets.desktop`, and `gnome-keyring-ssh.desktop` with `Hidden=true` so the desktop session never starts the keyring prompt daemon for the kiosk user.

---

## 3. Verification & Tests

1. **Shell Syntax & Line Ending Check:**
   - Verify `deploy/kiosk/start-kiosk.sh` and `deploy/install/install.sh` retain strict `LF` line endings (`.editorconfig`) and pass `bash -n`.
2. **Pi Kiosk Boot Check:**
   - Reboot the Raspberry Pi (`sudo reboot`) and confirm Chromium launches straight into `http://localhost:8000?lite` with zero keyring or password popups.
