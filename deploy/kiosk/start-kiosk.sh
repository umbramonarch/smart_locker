#!/usr/bin/env bash
#
# File: start-kiosk.sh
# Description: Launch the Smart Locker UI fullscreen in Chromium (kiosk mode).
#              Waits for the backend on http://localhost:8000, disables screen
#              blanking, hides the cursor, suppresses the GNOME keyring so no
#              "Unlock Login Keyring" password dialog can ever cover the touch
#              screen, then runs Chromium fullscreen.
# Project: smart_locker/deploy
# Notes: Started from the kiosk user's graphical session by the XDG autostart
#        entry (kiosk/smart-locker-kiosk.desktop). Auto-detects the Chromium
#        binary (chromium vs chromium-browser) so it works on both current
#        (Bookworm) and older (Bullseye/Buster) Raspberry Pi OS.
#        Must stay LF (.gitattributes / .editorconfig): a stray CRLF breaks bash
#        on the Pi with "/usr/bin/env bash\r: no such file or directory".
#        The keyring suppression below is also the self-heal path for a Pi that
#        was updated in place (Software Update) and has already booted to the
#        desktop with gnome-keyring running.
set -euo pipefail

URL="http://localhost:8000"

# 1. Find the Chromium binary.
CHROME=""
for candidate in chromium chromium-browser chromium-browser-stable; do
  if command -v "$candidate" >/dev/null 2>&1; then
    CHROME="$candidate"
    break
  fi
done
if [ -z "$CHROME" ]; then
  echo "start-kiosk: no Chromium binary found (tried chromium, chromium-browser)." >&2
  echo "             install it with: sudo apt install -y chromium" >&2
  exit 1
fi

# 2. Disable screen blanking / power management (X11). Harmless if xset is absent.
if command -v xset >/dev/null 2>&1; then
  xset s off || true
  xset s noblank || true
  xset -dpms || true
fi

# 3. Hide the mouse cursor when idle (optional; skipped if unclutter is not installed).
if command -v unclutter >/dev/null 2>&1; then
  unclutter -idle 0.5 -root &
fi

# 4. Wait (up to ~60s) for the backend to be ready before opening the browser.
echo "start-kiosk: waiting for $URL ..."
for _ in $(seq 1 60); do
  if curl -sf -o /dev/null "$URL"; then
    echo "start-kiosk: backend is up."
    break
  fi
  sleep 1
done

# 5. Suppress the GNOME keyring before Chromium starts.
#    The Pi auto-logs into the desktop without a password, so PAM never unlocks
#    the default login keyring. Whatever then reaches D-Bus for
#    org.freedesktop.secrets (Chromium's password store, and anything else using
#    libsecret) gets a modal "Unlock Login Keyring" password prompt drawn on top
#    of the kiosk UI — unanswerable with no keyboard, and it blocks the screen.
#
#    5a. Blank the keyring control-socket variables so nothing finds a running
#        gnome-keyring-daemon through them (Chromium falls back to an unencrypted
#        local store inside its own profile instead).
unset GNOME_KEYRING_CONTROL GNOME_KEYRING_PID
export GNOME_KEYRING_CONTROL=""

#    5b. Delete any keyring file an earlier boot already created (login.keyring,
#        user.keyring, ... plus the `default` pointer). Chromium keeps its own
#        store in the kiosk profile, so there is nothing of value to lose.
rm -f "$HOME/.local/share/keyrings/"*.keyring "$HOME/.local/share/keyrings/default" 2>/dev/null || true

#    5c. Keep the keyring components out of the NEXT login as well, via
#        user-level XDG autostart overrides. install.sh writes the same files at
#        provision time; doing it here means an appliance updated in place via
#        Software Update self-heals on the next reboot without a reinstall.
AUTOSTART_DIR="$HOME/.config/autostart"
mkdir -p "$AUTOSTART_DIR" 2>/dev/null || true
for _keyring_desktop in gnome-keyring-pkcs11.desktop gnome-keyring-secrets.desktop gnome-keyring-ssh.desktop; do
  _keyring_short="${_keyring_desktop#gnome-keyring-}"
  _keyring_short="${_keyring_short%.desktop}"
  {
    cat > "$AUTOSTART_DIR/$_keyring_desktop" <<EOF
[Desktop Entry]
Type=Application
Name=GNOME Keyring: $_keyring_short
Hidden=true
X-GNOME-Autostart-enabled=false
EOF
  } 2>/dev/null || true
done

# 6. Launch Chromium in kiosk mode. A dedicated profile keeps it clean across reboots.
PROFILE_DIR="${HOME}/.config/smart-locker-kiosk"
mkdir -p "$PROFILE_DIR"

# Force the lite UI on the appliance. The Pi 4 GPU (VideoCore VI) cannot hold a
# smooth frame rate with the full blur/backdrop-filter effects regardless of RAM,
# and the in-page auto-detector only trips on <=4 GB devices — so an 8 GB Pi 4
# would otherwise run the heavy UI. ?lite persists per-profile via localStorage.
# --password-store=basic + --use-mock-keychain + --disable-encryption keep
# Chromium's own credential storage local and unencrypted, so it never asks the
# (locked, never-unlocked) login keyring for anything at startup.
exec "$CHROME" \
  --kiosk \
  --user-data-dir="$PROFILE_DIR" \
  --password-store=basic \
  --use-mock-keychain \
  --disable-encryption \
  --noerrdialogs \
  --disable-infobars \
  --disable-session-crashed-bubble \
  --disable-features=TranslateUI \
  --disable-pinch \
  --overscroll-history-navigation=0 \
  --check-for-update-interval=31536000 \
  --no-first-run \
  "${URL}/?lite"
