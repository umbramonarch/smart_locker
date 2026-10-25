#!/usr/bin/env bash
#
# File: update.sh
# Description: Offline software update for the Smart Locker Pi appliance.
#              Discovers smart_locker_update.zip (or legacy locker-updates/)
#              on USB (/media/*/*, /mnt/usb*, unmounted /dev/sd[a-z][0-9]),
#              the mounted SMB/CIFS share (/mnt/locker or dirname of
#              SMART_LOCKER_SOURCE_EXCEL_PATH), or $APP_DIR, then extracts
#              to a clean staging dir, snapshots DB + code, syncs updated
#              code into $APP_DIR, safely merges new SMART_LOCKER_* keys from
#              .env.example into .env, runs scripts.migrate_db as $APP_USER,
#              restarts smart-locker.service, and health-checks /api/health.
# Project: smart_locker/deploy
# Notes: Run on the Pi as: sudo bash deploy/install/update.sh   (the admin-panel
#        "Software Update" button runs exactly this). Use `sudo bash <script>` —
#        copying via exFAT from Windows strips the +x bit and `sudo <path>` then
#        fails with "command not found".
#        Must stay LF (enforced by .gitattributes); CRLF breaks it on the Pi.
#        PRESERVE keeps runtime files (.env, DB, last_sync.json, venv, logs, backups,
#        wheelhouse, deploy/system-packages, device photos) across code sync.
#        After a healthy update it also writes the user-level
#        gnome-keyring-{pkcs11,secrets,ssh}.desktop Hidden=true overrides for the
#        kiosk user and deletes stale keyring files — AS $APP_USER, never as root,
#        because the home directory is user-owned and a planted symlink must not
#        redirect a privileged write.
#        Set SMART_LOCKER_UPDATE_LIB=1 before sourcing this file from tests.
#
set -Eeuo pipefail

# --- Configuration (override via env) ---------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${SMART_LOCKER_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"

# Load the operator's .env so this script honors the same service knobs the
# app uses everywhere else (SMART_LOCKER_KEEP_BACKUPS, SMART_LOCKER_USER,
# SMART_LOCKER_SOURCE_EXCEL_PATH, ...).
# This script runs as root, so .env is read as plain KEY=VALUE data (never
# `source`d/`.`-ed).
if [ -f "$APP_DIR/.env" ]; then
  set -a
  while IFS='=' read -r _env_key _env_val; do
    [[ "$_env_key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    export "$_env_key=$_env_val"
  done < <(grep -vE '^[[:space:]]*(#|$)' "$APP_DIR/.env")
  set +a
fi

# Do not stat APP_DIR for the service account: the application tree is
# root-owned so the passwordless sudoers target is not user-writable.
if [ -z "${SMART_LOCKER_USER:-}" ]; then
  _svc_user="$(systemctl show -p User --value "${SERVICE:-smart-locker}.service" 2>/dev/null || true)"
  if [ -n "$_svc_user" ] && [ "$_svc_user" != "-" ] && [ "$_svc_user" != "root" ]; then
    SMART_LOCKER_USER="$_svc_user"
  elif [ -d "$APP_DIR/logs" ]; then
    _log_user="$(stat -c '%U' "$APP_DIR/logs" 2>/dev/null || true)"
    if [ -n "$_log_user" ] && [ "$_log_user" != "root" ]; then
      SMART_LOCKER_USER="$_log_user"
    fi
  fi
fi
APP_USER="${SMART_LOCKER_USER:-locker}"
export SMART_LOCKER_USER="$APP_USER"
APP_GROUP="$(id -gn "$APP_USER" 2>/dev/null || echo "$APP_USER")"
VENV_DIR="$APP_DIR/venv"
PY="${SMART_LOCKER_PYTHON:-$VENV_DIR/bin/python}"
WHEELHOUSE="$APP_DIR/deploy/wheelhouse"
REQUIREMENTS="$APP_DIR/requirements.txt"
SERVICE="${SMART_LOCKER_SERVICE:-smart-locker}"
HEALTH_URL="${SMART_LOCKER_HEALTH_URL:-http://127.0.0.1:8000/api/health}"
HEALTH_TIMEOUT="${SMART_LOCKER_HEALTH_TIMEOUT:-45}"   # seconds to wait for a healthy boot

# Discovery roots (overridable for tests).
USB_MEDIA_ROOT="${SMART_LOCKER_USB_MEDIA_ROOT:-/media}"
USB_MNT_ROOT="${SMART_LOCKER_USB_MNT_ROOT:-/mnt}"
USB_DEV_GLOB="${SMART_LOCKER_USB_DEV_GLOB:-/dev/sd[a-z][0-9]}"
SHARE_DIR="${SMART_LOCKER_SHARE_DIR:-/mnt/locker}"
UPDATE_ZIP_NAME="smart_locker_update.zip"
LOCAL_ZIP="$APP_DIR/$UPDATE_ZIP_NAME"
LOCAL_UPDATES="$APP_DIR/locker-updates"

DB_PATH="${SMART_LOCKER_DB_PATH:-$APP_DIR/smart_locker.db}"
BACKUP_DIR="$APP_DIR/backups"
STAGING_DIR="$APP_DIR/.update-staging"
LOG_FILE="$APP_DIR/logs/update.log"
STATUS_FILE="$APP_DIR/logs/update-status.json"
VERSION_FILE="$APP_DIR/VERSION"
KEEP_BACKUPS="${SMART_LOCKER_KEEP_BACKUPS:-5}"

# Runtime paths preserved across the code swap (never overwritten by a release).
PRESERVE=(".env" "smart_locker.db" "smart_locker.db-wal" "smart_locker.db-shm"
          "last_sync.json" "pending_cleared_pms.json" "logs" "venv"
          "deploy/wheelhouse" "deploy/system-packages" "backups"
          ".update-staging" ".git" "smart_locker/frontend/images" "VERSION"
          "locker-updates" "smart_locker_update.zip")

# Skip these from an incoming tree even if they were copied onto the stick.
INCOMING_SKIP=(".env" "venv" "logs" "backups" "smart_locker.db" "smart_locker.db-wal"
               "smart_locker.db-shm" "last_sync.json" "pending_cleared_pms.json"
               "deploy/wheelhouse" "deploy/system-packages"
               ".update-staging" ".git" "smart_locker/frontend/images")
PAYLOAD_SKIP=(".env" "venv" "logs" "backups" "smart_locker.db" "smart_locker.db-wal"
              "smart_locker.db-shm" "last_sync.json" "pending_cleared_pms.json"
              ".update-staging" ".git" "locker-updates"
              "smart_locker/frontend/images")

# --- Logging ----------------------------------------------------------------
log() {
  mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
  printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

_status_python() {
  if [ -n "${PY:-}" ] && [ -x "${PY:-}" ]; then
    printf '%s' "$PY"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  else
    command -v python
  fi
}

write_status() {  # write_status <state> <message>
  local state="$1" msg="$2" ver="${NEW_VERSION:-${CUR_VERSION:-unknown}}" src="${SOURCE_PATH:-}" at
  at="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  mkdir -p "$(dirname "$STATUS_FILE")" 2>/dev/null || true
  local pybin
  pybin="$(_status_python)" || pybin=""
  if [ -n "$pybin" ]; then
    "$pybin" - "$STATUS_FILE" "$state" "$msg" "$ver" "$at" "$src" <<'PY' || true
import json, sys
path, state, msg, ver, at, src = sys.argv[1:7]
payload = {"state": state, "message": msg, "version": ver, "at": at}
if src:
    payload["source"] = src
with open(path, "w", encoding="utf-8") as fh:
    fh.write(json.dumps(payload) + "\n")
PY
    return 0
  fi
  printf '{"state":"%s","message":"%s","version":"%s","at":"%s"}\n' \
    "$state" "$msg" "$ver" "$at" > "$STATUS_FILE" || true
}

BACKED_UP=0
CODE_BACKUP=""
DB_BACKUP=""
OLD_VERSION=""
SOURCE_KIND=""
SOURCE_PATH=""

# --- Health check -----------------------------------------------------------
wait_for_health() {  # returns 0 if /api/health reports status:ok within timeout
  local deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if curl -fsS --max-time 4 "$HEALTH_URL" 2>/dev/null | grep -qE '"status" *: *"ok"'; then
      return 0
    fi
    sleep 2
  done
  return 1
}

# --- Consistent DB snapshot (sqlite online-backup; safe with WAL) -----------
backup_db() {
  [ -f "$DB_PATH" ] || { log "No DB at $DB_PATH yet — skipping DB backup."; return 0; }
  DB_BACKUP="$BACKUP_DIR/db-$STAMP.sqlite"
  local pybin
  pybin="$(_status_python)"
  "$pybin" - "$DB_PATH" "$DB_BACKUP" <<'PYEOF'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src); d = sqlite3.connect(dst)
with d:
    s.backup(d)          # online backup API — consistent even with an active WAL
s.close(); d.close()
PYEOF
  log "DB snapshot -> $DB_BACKUP"
}

# --- Rollback (restore the pre-update code + DB, restart on the old version) -
rollback() {
  log "ROLLBACK: restoring previous version."
  sudo systemctl stop "$SERVICE" 2>/dev/null || true
  if [ -n "$CODE_BACKUP" ] && [ -f "$CODE_BACKUP" ]; then
    tar -xzf "$CODE_BACKUP" -C "$APP_DIR"
    chown -R root:root "$APP_DIR" 2>/dev/null || true
    log "Restored code from $CODE_BACKUP"
  fi
  if [ -n "$DB_BACKUP" ] && [ -f "$DB_BACKUP" ]; then
    rm -f "$DB_PATH-wal" "$DB_PATH-shm"
    cp -f "$DB_BACKUP" "$DB_PATH"
    chown "$APP_USER:$APP_GROUP" "$DB_PATH" 2>/dev/null || true
    log "Restored DB from $DB_BACKUP"
  fi
  [ -n "$OLD_VERSION" ] && printf '%s\n' "$OLD_VERSION" > "$VERSION_FILE"
  sudo systemctl start "$SERVICE" 2>/dev/null || true
  if wait_for_health; then
    log "Rollback healthy — running previous version ${OLD_VERSION:-?}."
    write_status "rolled_back" "Update failed; reverted to previous version and recovered."
  else
    log "WARNING: service did not report healthy after rollback — check 'journalctl -u $SERVICE'."
    write_status "rollback_unhealthy" "Update failed and the service is not healthy after rollback — manual check needed."
  fi
}

on_err() {
  local line="$1"
  log "ERROR on line $line."
  if [ "$BACKED_UP" = "1" ]; then
    rollback
  else
    write_status "failed" "Update aborted before any change was applied (line $line)."
  fi
  rm -rf "$STAGING_DIR"
  exit 1
}

# --- Incoming package & tree discovery --------------------------------------
is_repo_tree() {
  local d="${1:-}"
  [ -n "$d" ] && [ -d "$d" ] \
    && [ -f "$d/smart_locker/app.py" ] \
    && [ -f "$d/requirements.txt" ] \
    && [ -f "$d/deploy/install/update.sh" ]
}

# Look for a repo root at dir, dir/smart_locker, dir/locker-updates/..., or a child dir.
find_tree_under() {
  local root="${1:-}" cand
  [ -n "$root" ] && [ -d "$root" ] || return 1
  if is_repo_tree "$root"; then
    printf '%s\n' "$root"
    return 0
  fi
  if is_repo_tree "$root/smart_locker"; then
    printf '%s\n' "$root/smart_locker"
    return 0
  fi
  if [ -d "$root/locker-updates" ]; then
    if is_repo_tree "$root/locker-updates"; then
      printf '%s\n' "$root/locker-updates"
      return 0
    fi
    if is_repo_tree "$root/locker-updates/smart_locker"; then
      printf '%s\n' "$root/locker-updates/smart_locker"
      return 0
    fi
    cand="$(_newest_child_tree "$root/locker-updates" || true)"
    if [ -n "$cand" ]; then
      printf '%s\n' "$cand"
      return 0
    fi
  fi
  cand="$(_newest_child_tree "$root" || true)"
  if [ -n "$cand" ]; then
    printf '%s\n' "$cand"
    return 0
  fi
  return 1
}

_newest_child_tree() {
  local parent="${1:-}" cand best="" best_m=0 m
  [ -n "$parent" ] && [ -d "$parent" ] || return 1
  local _old_nullglob
  _old_nullglob="$(shopt -p nullglob || true)"
  shopt -s nullglob
  for cand in "$parent"/*; do
    [ -d "$cand" ] || continue
    is_repo_tree "$cand" || continue
    m="$(_tree_mtime "$cand")"
    if [ "$m" -ge "$best_m" ]; then
      best_m="$m"
      best="$cand"
    fi
  done
  eval "$_old_nullglob"
  if [ -n "$best" ]; then
    printf '%s\n' "$best"
    return 0
  fi
  return 1
}

_tree_mtime() {
  local d="$1"
  stat -c '%Y' "$d/requirements.txt" 2>/dev/null || echo 0
}

_file_mtime() {
  local f="$1"
  stat -c '%Y' "$f" 2>/dev/null || echo 0
}

# Find smart_locker_update.zip on mounted USB drives (/media/*/*, /media/*, /mnt/usb*).
find_usb_zip() {
  local media_root="${1:-$USB_MEDIA_ROOT}" mnt_root="${2:-$USB_MNT_ROOT}"
  local cand zf best="" best_m=0 m
  local _old_nullglob
  _old_nullglob="$(shopt -p nullglob || true)"
  shopt -s nullglob
  for cand in "$media_root"/*/* "$media_root"/* "$mnt_root"/usb*; do
    [ -d "$cand" ] || continue
    for zf in "$cand/$UPDATE_ZIP_NAME" "$cand/locker-updates/$UPDATE_ZIP_NAME"; do
      [ -f "$zf" ] || continue
      m="$(_file_mtime "$zf")"
      if [ -z "$best" ] || [ "$m" -gt "$best_m" ]; then
        best_m="$m"
        best="$zf"
      fi
    done
  done
  eval "$_old_nullglob"
  if [ -n "$best" ]; then
    printf '%s\n' "$best"
    return 0
  fi
  return 1
}

# Newest USB locker-updates tree under USB_MEDIA_ROOT (/media/*/*, /media/*, /mnt/usb*).
find_usb_tree() {
  local root="${1:-$USB_MEDIA_ROOT}" mnt_root="${2:-$USB_MNT_ROOT}"
  local cand tree best="" best_m=0 m
  local _old_nullglob
  _old_nullglob="$(shopt -p nullglob || true)"
  shopt -s nullglob
  for cand in "$root"/*/* "$root"/* "$mnt_root"/usb*; do
    [ -d "$cand" ] || continue
    tree=""
    if [ -d "$cand/locker-updates" ]; then
      tree="$(find_tree_under "$cand/locker-updates" || true)"
    fi
    if [ -z "$tree" ] && [ "$(basename "$cand")" = "locker-updates" ]; then
      tree="$(find_tree_under "$cand" || true)"
    fi
    [ -n "$tree" ] || continue
    m="$(_tree_mtime "$tree")"
    if [ -z "$best" ] || [ "$m" -gt "$best_m" ]; then
      best_m="$m"
      best="$tree"
    fi
  done
  eval "$_old_nullglob"
  if [ -n "$best" ]; then
    printf '%s\n' "$best"
    return 0
  fi
  return 1
}

# Copy a zip file atomically to $LOCAL_ZIP via a root-owned temporary file in
# $APP_DIR ($APP_DIR is root-owned and sticky, so the service account cannot
# unlink or swap a root-owned temp file there, and `mv -fT` calls rename(2) to
# replace any planted symlink at $LOCAL_ZIP — even a symlink to a directory —
# without following it).
safe_copy_to_local_zip() {
  local src="$1" tmp
  mkdir -p "$APP_DIR"
  tmp="$(mktemp "$APP_DIR/.local-zip.XXXXXX")"
  if ! cp -f "$src" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  chown -h root:root "$tmp" 2>/dev/null || true
  chmod 644 "$tmp" 2>/dev/null || true
  [ -L "$LOCAL_ZIP" ] && rm -f "$LOCAL_ZIP"
  if ! mv -fT "$tmp" "$LOCAL_ZIP"; then
    rm -f "$tmp"
    return 1
  fi
}

# Probe unmounted /dev/sd[a-z][0-9] partitions read-only for smart_locker_update.zip.
# Copies found zip immediately to $LOCAL_ZIP and unmounts the temporary mount point.
probe_unmounted_usb_zip() {
  local dev usb_tmp found_zip=""
  local _old_nullglob
  _old_nullglob="$(shopt -p nullglob || true)"
  shopt -s nullglob
  for dev in $USB_DEV_GLOB; do
    [ -b "$dev" ] || continue
    if command -v findmnt >/dev/null 2>&1 && findmnt -rn -S "$dev" >/dev/null 2>&1; then
      continue
    fi
    usb_tmp="$(mktemp -d)"
    if mount -o ro,nosuid,nodev,noexec "$dev" "$usb_tmp" 2>/dev/null; then
      if [ -f "$usb_tmp/$UPDATE_ZIP_NAME" ] && [ ! -L "$usb_tmp/$UPDATE_ZIP_NAME" ]; then
        safe_copy_to_local_zip "$usb_tmp/$UPDATE_ZIP_NAME"
        found_zip="$LOCAL_ZIP"
      elif [ -f "$usb_tmp/locker-updates/$UPDATE_ZIP_NAME" ] && [ ! -L "$usb_tmp/locker-updates/$UPDATE_ZIP_NAME" ]; then
        safe_copy_to_local_zip "$usb_tmp/locker-updates/$UPDATE_ZIP_NAME"
        found_zip="$LOCAL_ZIP"
      fi
      umount "$usb_tmp" 2>/dev/null || true
    fi
    rmdir "$usb_tmp" 2>/dev/null || true
    if [ -n "$found_zip" ]; then
      eval "$_old_nullglob"
      printf '%s\n' "$found_zip"
      return 0
    fi
  done
  eval "$_old_nullglob"
  return 1
}

# Check mounted SMB/CIFS share (/mnt/locker and dirname of SMART_LOCKER_SOURCE_EXCEL_PATH).
find_share_source() {
  local sdir tree excel_dir=""
  if [ -n "${SMART_LOCKER_SOURCE_EXCEL_PATH:-}" ]; then
    excel_dir="$(dirname "$SMART_LOCKER_SOURCE_EXCEL_PATH")"
  fi
  for sdir in "$SHARE_DIR" "$excel_dir"; do
    [ -n "$sdir" ] && [ -d "$sdir" ] || continue
    if [ -f "$sdir/$UPDATE_ZIP_NAME" ]; then
      printf 'ZIP\t%s\n' "$sdir/$UPDATE_ZIP_NAME"
      return 0
    fi
    if [ -f "$sdir/locker-updates/$UPDATE_ZIP_NAME" ]; then
      printf 'ZIP\t%s\n' "$sdir/locker-updates/$UPDATE_ZIP_NAME"
      return 0
    fi
    if [ -d "$sdir/locker-updates" ]; then
      tree="$(find_tree_under "$sdir/locker-updates" || true)"
      if [ -n "$tree" ]; then
        printf 'TREE\t%s\n' "$tree"
        return 0
      fi
    fi
  done
  return 1
}

# Search order:
#   1. Mounted USB (/media/*/*, /media/*, /mnt/usb*) -> smart_locker_update.zip or locker-updates/
#   2. Unmounted USB partitions (/dev/sd[a-z][0-9]) -> smart_locker_update.zip
#   3. Mounted SMB/CIFS share (/mnt/locker or dirname(SMART_LOCKER_SOURCE_EXCEL_PATH))
#   4. Local $APP_DIR/smart_locker_update.zip or $APP_DIR/locker-updates
# Prints: ZIP<TAB>path or TREE<TAB>path
discover_update_source() {
  local zf tree share_hit
  zf="$(find_usb_zip "$USB_MEDIA_ROOT" "$USB_MNT_ROOT" || true)"
  if [ -n "$zf" ]; then
    printf 'ZIP\t%s\n' "$zf"
    return 0
  fi
  tree="$(find_usb_tree "$USB_MEDIA_ROOT" "$USB_MNT_ROOT" || true)"
  if [ -n "$tree" ]; then
    printf 'TREE\t%s\n' "$tree"
    return 0
  fi
  zf="$(probe_unmounted_usb_zip || true)"
  if [ -n "$zf" ]; then
    printf 'ZIP\t%s\n' "$zf"
    return 0
  fi
  share_hit="$(find_share_source || true)"
  if [ -n "$share_hit" ]; then
    printf '%s\n' "$share_hit"
    return 0
  fi
  if [ -f "$LOCAL_ZIP" ] && [ ! -L "$LOCAL_ZIP" ]; then
    printf 'ZIP\t%s\n' "$LOCAL_ZIP"
    return 0
  fi
  if [ -f "$LOCAL_UPDATES/$UPDATE_ZIP_NAME" ] && [ ! -L "$LOCAL_UPDATES/$UPDATE_ZIP_NAME" ]; then
    printf 'ZIP\t%s\n' "$LOCAL_UPDATES/$UPDATE_ZIP_NAME"
    return 0
  fi
  tree="$(find_tree_under "$LOCAL_UPDATES" || true)"
  if [ -n "$tree" ]; then
    printf 'TREE\t%s\n' "$tree"
    return 0
  fi
  return 1
}

tree_version() {
  local d="${1:-}" ver
  [ -n "$d" ] && [ -d "$d" ] || return 1
  if [ -f "$d/VERSION" ]; then
    ver="$(tr -d '[:space:]' < "$d/VERSION")"
    if [ -n "$ver" ]; then
      printf '%s\n' "$ver"
      return 0
    fi
  fi
  if [ -d "$d/.git" ] && command -v git >/dev/null 2>&1; then
    ver="$(git -C "$d" describe --tags --always 2>/dev/null || true)"
    ver="${ver//\//-}"
    ver="$(printf '%s' "$ver" | tr -s '[:space:]' '-')"
    if [ -n "$ver" ]; then
      printf '%s\n' "$ver"
      return 0
    fi
  fi
  printf 'mtime-%s\n' "$(_tree_mtime "$d")"
}

zip_version() {
  local zf="${1:-}" pybin ver
  [ -n "$zf" ] && [ -f "$zf" ] && [ ! -L "$zf" ] || return 1
  pybin="$(_status_python)"
  ver="$("$pybin" - "$zf" <<'PYEOF' 2>/dev/null || true
import pathlib, sys, zipfile
zp = pathlib.Path(sys.argv[1])
with zipfile.ZipFile(zp, "r") as zf:
    for info in zf.infolist():
        norm = info.filename.replace("\\", "/").strip("/")
        if norm == "VERSION" or (norm.endswith("/VERSION") and norm.count("/") == 1):
            if info.file_size <= 1024:
                with zf.open(info, "r") as fp:
                    txt = fp.read(1024).decode("utf-8", errors="replace").strip()
                if txt:
                    print("".join(txt.split()))
                    raise SystemExit(0)
PYEOF
  )"
  if [ -n "$ver" ]; then
    printf '%s\n' "$ver"
    return 0
  fi
  printf 'mtime-%s\n' "$(_file_mtime "$zf")"
}

# Return 0 if incoming should be refused as older than current.
# Equal versions are not older (caller treats those as up_to_date).
# Hex-only ids (git hashes) are not ordered; only equality is used there.
version_is_older() {
  local incoming="${1:-}" current="${2:-}"
  [ -n "$incoming" ] && [ -n "$current" ] || return 1
  [ "$incoming" = "$current" ] && return 1
  [ "$current" = "0" ] && return 1
  if [[ "$incoming" =~ ^mtime- ]] || [[ "$current" =~ ^mtime- ]]; then
    if [[ "$incoming" =~ ^mtime-([0-9]+)$ ]]; then
      local in_m="${BASH_REMATCH[1]}"
      if [[ "$current" =~ ^mtime-([0-9]+)$ ]]; then
        [ "$in_m" -lt "${BASH_REMATCH[1]}" ]
        return
      fi
    fi
    return 1
  fi
  if [[ "$incoming" =~ ^[0-9a-f]{7,}$ ]] && [[ "$current" =~ ^[0-9a-f]{7,}$ ]]; then
    return 1
  fi
  local first
  first="$(printf '%s\n%s\n' "$incoming" "$current" | sort -V | head -n1)"
  [ "$first" = "$incoming" ]
}

# Enforce same-version (up_to_date -> return 10) and older-version (failed -> return 11) refusal.
check_version_gate() {
  local incoming="${1:-}" current="${2:-}"
  if [ "$incoming" = "$current" ]; then
    log "Already on this version ($current) — nothing to do."
    write_status "up_to_date" "Already running this version ($current)."
    rm -rf "$STAGING_DIR"
    return 10
  fi
  if version_is_older "$incoming" "$current"; then
    log "Incoming version $incoming is older than running $current — refusing."
    write_status "failed" "Incoming version $incoming is older than $current; update refused."
    rm -rf "$STAGING_DIR"
    return 11
  fi
  return 0
}

# Safely extract smart_locker_update.zip into staging_dir (with inline fallback).
extract_zip_to_staging() {
  local zip_file="$1" dest_dir="$2" pybin
  pybin="$(_status_python)"
  PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}" "$pybin" - "$zip_file" "$dest_dir" <<'PYEOF'
import os, pathlib, shutil, stat, sys, zipfile

zip_path = pathlib.Path(sys.argv[1]).resolve()
staging_dir = pathlib.Path(sys.argv[2]).resolve()

try:
    from smart_locker.services.appliance import extract_update_zip
    extract_update_zip(zip_path, staging_dir)
    raise SystemExit(0)
except ImportError:
    pass

MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
SKIP_DIRS = {".git", ".venv", "venv", "logs", "backups", "locker-updates", ".update-staging", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}
SKIP_FILES = {".env", "last_sync.json", "pending_cleared_pms.json", "smart_locker_update.zip"}
SKIP_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".key", ".pyc", ".pyo", ".zip.tmp")

staging_dir.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(zip_path, "r") as zf:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ValueError(f"Update archive has too many entries ({len(infos)} > {MAX_ZIP_ENTRIES})")
    if sum(max(0, i.file_size) for i in infos) > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise ValueError("Update archive uncompressed size exceeds limit")
    extracted_total = 0
    for info in infos:
        raw = info.filename.replace("\\", "/")
        if not raw or raw.endswith("/"):
            continue
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ValueError(f"Symlink forbidden in update zip: {raw}")
        parts = [p for p in raw.split("/") if p and p != "."]
        if not parts or ".." in parts or raw.startswith("/") or ":" in parts[0]:
            raise ValueError(f"Unsafe zip member path: {raw}")
        target = staging_dir.joinpath(*parts).resolve()
        target.relative_to(staging_dir)
        rel = target.relative_to(staging_dir).as_posix()
        if any(p in SKIP_DIRS for p in parts[:-1]) or parts[-1] in SKIP_FILES:
            continue
        if any(parts[-1].lower().endswith(s) for s in SKIP_SUFFIXES):
            continue
        if rel.startswith("smart_locker/frontend/images/") or "/smart_locker/frontend/images/" in f"/{rel}":
            continue
        with zf.open(info, "r") as fp:
            data = fp.read(MAX_ZIP_UNCOMPRESSED_BYTES - extracted_total + 1)
        extracted_total += len(data)
        if extracted_total > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValueError("Update archive uncompressed data exceeds limit")
        if rel in {".env.example", "VERSION", ".python-version"} or rel.startswith("deploy/") or rel.endswith((".sh", ".service", ".desktop")):
            if not rel.endswith((".whl", ".tar.gz", ".deb", ".gz", ".zip")):
                data = data.replace(b"\r\n", b"\n")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if rel.endswith(".sh"):
            target.chmod(0o755)

if not (staging_dir / "smart_locker" / "app.py").is_file():
    dirs = [p for p in staging_dir.iterdir() if p.is_dir()]
    files = [p for p in staging_dir.iterdir() if p.is_file()]
    if len(dirs) == 1 and not files and (dirs[0] / "smart_locker" / "app.py").is_file():
        for item in list(dirs[0].iterdir()):
            shutil.move(str(item), str(staging_dir / item.name))
        dirs[0].rmdir()

if not (staging_dir / "smart_locker" / "app.py").is_file() or not (staging_dir / "requirements.txt").is_file():
    raise ValueError("Invalid update archive: missing smart_locker/app.py or requirements.txt")
PYEOF
}

# Safely append missing SMART_LOCKER_* keys from .env.example into .env without overwriting.
merge_env_file() {
  local env_file="${1:-$APP_DIR/.env}" example_file="${2:-$APP_DIR/.env.example}" pybin
  [ -f "$example_file" ] || return 0
  pybin="$(_status_python)"
  PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}" "$pybin" - "$env_file" "$example_file" <<'PYEOF'
import pathlib, re, sys

env_path = pathlib.Path(sys.argv[1])
example_path = pathlib.Path(sys.argv[2])

try:
    from smart_locker.services.appliance import merge_env_defaults
    added = merge_env_defaults(env_path, example_path)
    if added:
        print("Merged new .env keys:", ", ".join(added))
    raise SystemExit(0)
except ImportError:
    pass

FORBIDDEN = {"SMART_LOCKER_FAKE_READER", "SMART_LOCKER_FAKE_DEFAULT_UID"}
KEY_RE = re.compile(r"^\s*(?:export\s+)?(SMART_LOCKER_[A-Z0-9_]+)\s*=(.*)$")

existing_keys = set()
existing_bytes = b""
if env_path.is_file():
    existing_bytes = env_path.read_bytes()
    for line in existing_bytes.decode("utf-8", errors="replace").splitlines():
        m = KEY_RE.match(line)
        if m:
            existing_keys.add(m.group(1))

to_append = []
seen = set()
for line in example_path.read_text(encoding="utf-8").replace("\r\n", "\n").splitlines():
    s = line.strip()
    if not s or s.startswith("#"):
        continue
    m = KEY_RE.match(line)
    if not m:
        continue
    k, v = m.group(1), m.group(2)
    if k in FORBIDDEN or k in seen:
        continue
    seen.add(k)
    if k not in existing_keys:
        to_append.append(f"{k}={v}")

if to_append:
    prefix = b"\n" if (existing_bytes and not existing_bytes.endswith(b"\n")) else b""
    with env_path.open("ab") as fh:
        fh.write(prefix + ("\n".join(to_append) + "\n").encode("utf-8"))
PYEOF
}

copy_tree_with_skip() {
  local src="${1:-}" dest="${2:-}"
  shift 2
  [ -n "$src" ] && [ -d "$src" ] || return 1
  [ -n "$dest" ] || return 1
  mkdir -p "$dest"
  if command -v rsync >/dev/null 2>&1; then
    local excludes=() p
    for p in "$@"; do
      excludes+=( --exclude="/$p" --exclude="/$p/" )
    done
    excludes+=( --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' )
    rsync -a "${excludes[@]}" "$src"/ "$dest"/
  else
    local pybin
    pybin="$(_status_python)"
    "$pybin" - "$src" "$dest" "$@" <<'PYEOF'
import pathlib, shutil, sys
src = pathlib.Path(sys.argv[1]).resolve()
dst = pathlib.Path(sys.argv[2]).resolve()
skips = set(sys.argv[3:])
for item in src.rglob("*"):
    rel = item.relative_to(src).as_posix()
    if any(rel == s or rel.startswith(s + "/") for s in skips):
        continue
    if item.name.endswith((".db", ".db-wal", ".db-shm")):
        continue
    target = dst / rel
    if item.is_dir():
        target.mkdir(parents=True, exist_ok=True)
    elif item.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
PYEOF
  fi
}

copy_incoming_tree() {
  copy_tree_with_skip "$1" "$2" "${INCOMING_SKIP[@]}"
}

copy_payload_tree() {
  copy_tree_with_skip "$1" "$2" "${PAYLOAD_SKIP[@]}"
}

sync_staged_to_app() {
  local staged="$1" app="$2"
  if command -v rsync >/dev/null 2>&1; then
    local rsync_excludes=() p
    for p in "${PRESERVE[@]}"; do
      rsync_excludes+=( --exclude="/$p" )
    done
    rsync -a --delete "${rsync_excludes[@]}" "$staged"/ "$app"/
  else
    local pybin
    pybin="$(_status_python)"
    "$pybin" - "$staged" "$app" "${PRESERVE[@]}" <<'PYEOF'
import pathlib, shutil, sys
staged = pathlib.Path(sys.argv[1]).resolve()
app = pathlib.Path(sys.argv[2]).resolve()
preserve = set(sys.argv[3:])

def is_preserved(rel_posix: str) -> bool:
    return any(rel_posix == p or rel_posix.startswith(p + "/") for p in preserve)

for existing in sorted(app.rglob("*"), key=lambda p: len(p.parts), reverse=True):
    rel = existing.relative_to(app).as_posix()
    if is_preserved(rel):
        continue
    staged_equiv = staged / rel
    if not staged_equiv.exists():
        if existing.is_file() or existing.is_symlink():
            existing.unlink()
        elif existing.is_dir() and not any(existing.iterdir()):
            existing.rmdir()

for item in staged.rglob("*"):
    rel = item.relative_to(staged).as_posix()
    if is_preserved(rel):
        continue
    target = app / rel
    if item.is_dir():
        target.mkdir(parents=True, exist_ok=True)
    elif item.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
PYEOF
  fi
}

normalize_deploy_scripts() {
  local pybin
  pybin="$(_status_python)"
  "$pybin" - "$APP_DIR" <<'PYEOF'
import pathlib, sys
app = pathlib.Path(sys.argv[1])
targets = list((app / "deploy").rglob("*.sh")) + list((app / "deploy").rglob("*.service")) + list((app / "deploy").rglob("*.desktop"))
for extra in [app / "deploy" / "install" / "sudoers-smart-locker", app / ".env.example"]:
    if extra.is_file():
        targets.append(extra)
for path in targets:
    if path.is_file():
        raw = path.read_bytes()
        if b"\r\n" in raw:
            path.write_bytes(raw.replace(b"\r\n", b"\n"))
PYEOF
  chmod +x "$APP_DIR/deploy/install/"*.sh "$APP_DIR/deploy/kiosk/start-kiosk.sh" 2>/dev/null || true
}

copy_new_wheels_from_incoming() {
  local src="${1:-}"
  local src_wh="$src/deploy/wheelhouse"
  [ -d "$src_wh" ] || return 1
  mkdir -p "$WHEELHOUSE"
  local copied=0 f base
  local _old_nullglob
  _old_nullglob="$(shopt -p nullglob || true)"
  shopt -s nullglob
  for f in "$src_wh"/*.whl; do
    [ -f "$f" ] || continue
    base="$(basename "$f")"
    if [ ! -f "$WHEELHOUSE/$base" ]; then
      cp -f "$f" "$WHEELHOUSE/$base"
      copied=$((copied + 1))
      log "Copied new wheel $base into the Pi wheelhouse."
    fi
  done
  eval "$_old_nullglob"
  [ "$copied" -gt 0 ]
}

# --- Sourced by tests: stop before mutating the live appliance --------------
if [ "${SMART_LOCKER_UPDATE_LIB:-}" = "1" ]; then
  return 0 2>/dev/null || exit 0
fi

mkdir -p "$APP_DIR/logs"
CUR_VERSION="$( [ -f "$VERSION_FILE" ] && tr -d '[:space:]' < "$VERSION_FILE" || echo "0" )"
[ -n "$CUR_VERSION" ] || CUR_VERSION="0"
OLD_VERSION="$CUR_VERSION"

if [ -L "$BACKUP_DIR" ]; then
  log "Refusing to run: $BACKUP_DIR is a symlink."
  write_status "failed" "Refusing to run: backups directory is a symlink."
  exit 2
fi
mkdir -p "$BACKUP_DIR"
trap 'on_err $LINENO' ERR

# ============================================================================
# Preconditions & Discovery
# ============================================================================
STAMP="$(date '+%Y%m%d-%H%M%S')"
if [ ! -x "$PY" ]; then
  log "venv python not found at $PY — run install.sh first."
  write_status "failed" "venv python not found at $PY — run install.sh first."
  exit 2
fi

log "=== Smart Locker update check (current version: $CUR_VERSION) ==="
write_status "checking" "Searching for smart_locker_update.zip (USB, shared folder, local)."

FOUND="$(discover_update_source || true)"
if [ -z "$FOUND" ]; then
  log "No smart_locker_update.zip or locker-updates found on USB, $SHARE_DIR, or $APP_DIR — nothing to do."
  write_status "idle" "No update package found; staying on $CUR_VERSION."
  exit 0
fi
SOURCE_KIND="${FOUND%%$'\t'*}"
SOURCE_PATH="${FOUND#*$'\t'}"
log "Discovered update source: $SOURCE_KIND at $SOURCE_PATH"

# ============================================================================
# Step 1: Extract & Sync Code
# ============================================================================
rm -rf "$STAGING_DIR"
mkdir -p "$STAGING_DIR"

if [ "$SOURCE_KIND" = "ZIP" ]; then
  NEW_VERSION="$(zip_version "$SOURCE_PATH")"
  _vgate_rc=0
  check_version_gate "$NEW_VERSION" "$CUR_VERSION" || _vgate_rc=$?
  if [ "$_vgate_rc" -eq 10 ]; then
    exit 0
  elif [ "$_vgate_rc" -ne 0 ]; then
    exit 1
  fi
  write_status "updating" "Unpacking $UPDATE_ZIP_NAME from $SOURCE_PATH into staging directory."
  extract_zip_to_staging "$SOURCE_PATH" "$STAGING_DIR"
  NEW_VERSION="$(tree_version "$STAGING_DIR")"
  _vgate_rc=0
  check_version_gate "$NEW_VERSION" "$CUR_VERSION" || _vgate_rc=$?
  if [ "$_vgate_rc" -eq 10 ]; then
    exit 0
  elif [ "$_vgate_rc" -ne 0 ]; then
    exit 1
  fi
  if [ "$(cd "$(dirname "$SOURCE_PATH")" && pwd)/$(basename "$SOURCE_PATH")" != "$LOCAL_ZIP" ]; then
    safe_copy_to_local_zip "$SOURCE_PATH"
    SOURCE_PATH="$LOCAL_ZIP"
    log "Copied update zip to $LOCAL_ZIP (USB stick can be unplugged)."
  fi
else
  NEW_VERSION="$(tree_version "$SOURCE_PATH")"
  _vgate_rc=0
  check_version_gate "$NEW_VERSION" "$CUR_VERSION" || _vgate_rc=$?
  if [ "$_vgate_rc" -eq 10 ]; then
    exit 0
  elif [ "$_vgate_rc" -ne 0 ]; then
    exit 1
  fi
  write_status "updating" "Staging $NEW_VERSION from $SOURCE_PATH onto local disk."
  _src_abs="$(cd "$SOURCE_PATH" && pwd)"
  mkdir -p "$LOCAL_UPDATES"
  _local_abs="$(cd "$LOCAL_UPDATES" && pwd)"
  if [ "$_src_abs" != "$_local_abs" ]; then
    rm -rf "$LOCAL_UPDATES"
    copy_payload_tree "$SOURCE_PATH" "$LOCAL_UPDATES"
    SOURCE_PATH="$LOCAL_UPDATES"
  fi
  copy_incoming_tree "$SOURCE_PATH" "$STAGING_DIR"
fi

[ -f "$STAGING_DIR/smart_locker/app.py" ] && [ -f "$STAGING_DIR/requirements.txt" ] || {
  log "Staged update is missing smart_locker/app.py or requirements.txt — aborting."
  write_status "failed" "Update package is invalid."
  rm -rf "$STAGING_DIR"
  exit 1
}

log "Applying update: $CUR_VERSION -> $NEW_VERSION"
write_status "updating" "Applying $NEW_VERSION."

WHEELS_ADDED=0
if copy_new_wheels_from_incoming "$STAGING_DIR"; then
  WHEELS_ADDED=1
elif [ "$SOURCE_KIND" = "TREE" ] && copy_new_wheels_from_incoming "$SOURCE_PATH"; then
  WHEELS_ADDED=1
fi

REQS_CHANGED=0
if [ ! -f "$REQUIREMENTS" ] || ! cmp -s "$STAGING_DIR/requirements.txt" "$REQUIREMENTS"; then
  REQS_CHANGED=1
fi

# Snapshot code + DB before stopping service and swapping files.
CODE_BACKUP="$BACKUP_DIR/code-$STAMP.tar.gz"
TAR_EXCLUDES=()
for p in "${PRESERVE[@]}"; do TAR_EXCLUDES+=( --exclude="./$p" ); done
( cd "$APP_DIR" && tar -czf "$CODE_BACKUP" "${TAR_EXCLUDES[@]}" . )
log "Code snapshot -> $CODE_BACKUP"
backup_db
BACKED_UP=1

log "Stopping $SERVICE for code sync..."
sudo systemctl stop "$SERVICE"

sync_staged_to_app "$STAGING_DIR" "$APP_DIR"
normalize_deploy_scripts
log "Updated application files synced into $APP_DIR."

# Install wheels if new wheels were bundled or requirements.txt changed.
if [ "$WHEELS_ADDED" -eq 1 ] || [ "$REQS_CHANGED" -eq 1 ]; then
  if ls "$WHEELHOUSE"/*.whl >/dev/null 2>&1; then
    log "Installing Python dependencies from $WHEELHOUSE..."
    REQS_FOR_UPDATE="$(mktemp)"
    grep -vi '^pyscard' "$APP_DIR/requirements.txt" > "$REQS_FOR_UPDATE"
    chmod 644 "$REQS_FOR_UPDATE"
    "$VENV_DIR/bin/pip" install --no-index --find-links "$WHEELHOUSE" -r "$REQS_FOR_UPDATE" >>"$LOG_FILE" 2>&1
    rm -f "$REQS_FOR_UPDATE"
  fi
fi

# ============================================================================
# Step 2: Safe .env Merge (never overwrite .env)
# ============================================================================
log "Checking .env for any new SMART_LOCKER_* keys from .env.example..."
merge_env_file "$APP_DIR/.env" "$APP_DIR/.env.example" >>"$LOG_FILE" 2>&1

# Set ownership permissions before running migrate_db as $APP_USER.
chown -R root:root "$APP_DIR" 2>/dev/null || true
chmod -R u=rwX,go=rX "$APP_DIR" 2>/dev/null || true
chmod +x "$APP_DIR/deploy/install/"*.sh "$APP_DIR/deploy/kiosk/start-kiosk.sh" 2>/dev/null || true
chown root:"$APP_GROUP" "$APP_DIR" 2>/dev/null || true
chmod 1775 "$APP_DIR" 2>/dev/null || true
mkdir -p "$APP_DIR/logs" "$APP_DIR/smart_locker/frontend/images" "$APP_DIR/backups"
chown -R "$APP_USER:$APP_GROUP" "$APP_DIR/logs" 2>/dev/null || true
chown -R "$APP_USER:$APP_GROUP" "$APP_DIR/smart_locker/frontend/images" 2>/dev/null || true
chown -R "$APP_USER:$APP_GROUP" "$APP_DIR/backups" 2>/dev/null || true
if [ -f "$APP_DIR/.env" ]; then
  chown root:"$APP_GROUP" "$APP_DIR/.env" 2>/dev/null || true
  chmod 640 "$APP_DIR/.env" 2>/dev/null || true
fi
for f in "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm" "$(dirname "$DB_PATH")/pending_cleared_pms.json" "$APP_DIR/smart_locker.db" "$APP_DIR/smart_locker.db-wal" "$APP_DIR/smart_locker.db-shm" "$APP_DIR/last_sync.json" "$APP_DIR/pending_cleared_pms.json"; do
  if [ -e "$f" ]; then
    chown "$APP_USER:$APP_GROUP" "$f" 2>/dev/null || true
  fi
done

# ============================================================================
# Step 3: Database Migration (scripts.migrate_db)
# ============================================================================
log "Running database migrations as $APP_USER..."
( cd "$APP_DIR" && sudo -u "$APP_USER" "$VENV_DIR/bin/python" -m scripts.migrate_db >>"$LOG_FILE" 2>&1 )

# ============================================================================
# Step 4: Restart Service & Health Gate
# ============================================================================
printf '%s\n' "$NEW_VERSION" > "$VERSION_FILE"
log "Restarting $SERVICE on $NEW_VERSION..."
sudo systemctl restart "$SERVICE"

if wait_for_health; then
  log "=== Update OK: now running $NEW_VERSION (healthy). ==="
  write_status "succeeded" "Updated to $NEW_VERSION and verified healthy."
  trap - ERR
  # Refresh sudoers from the new tree. Failure here must not roll back a healthy update.
  if [ -f "$APP_DIR/deploy/install/apply-sudoers.sh" ]; then
    if bash "$APP_DIR/deploy/install/apply-sudoers.sh"; then
      log "Refreshed /etc/sudoers.d/smart-locker."
    else
      log "WARNING: sudoers refresh failed — Shut down from the admin panel needs: sudo bash deploy/install/apply-sudoers.sh"
    fi
  fi
  # Suppress the GNOME keyring for the kiosk user (best effort — never rolls back
  # a healthy update). Every mutation runs AS $APP_USER (sudo -u ... -H) and
  # skips symlinked destinations.
  if [ -d "/home/$APP_USER" ]; then
    _kr_autostart="/home/$APP_USER/.config/autostart"
    _kr_ready=1
    if [ -L "$_kr_autostart" ]; then
      _kr_ready=0
    elif ! sudo -u "$APP_USER" mkdir -p "$_kr_autostart" 2>/dev/null; then
      _kr_ready=0
    fi
    if [ "$_kr_ready" -eq 1 ]; then
      for _kr_desktop in gnome-keyring-pkcs11.desktop gnome-keyring-secrets.desktop gnome-keyring-ssh.desktop; do
        _kr_short="${_kr_desktop#gnome-keyring-}"
        _kr_short="${_kr_short%.desktop}"
        _kr_override="$_kr_autostart/$_kr_desktop"
        if [ -L "$_kr_override" ]; then
          log "WARNING: $_kr_override is a symlink — refusing to write through it."
          continue
        fi
        sudo -u "$APP_USER" -H sh -c 'umask 022; cat > "$1"' _ "$_kr_override" <<EKR || true
[Desktop Entry]
Type=Application
Name=GNOME Keyring: $_kr_short
Hidden=true
X-GNOME-Autostart-enabled=false
EKR
        sudo -u "$APP_USER" chmod 644 "$_kr_override" 2>/dev/null || true
      done
      sudo -u "$APP_USER" rm -f "/home/$APP_USER/.local/share/keyrings/"*.keyring \
            "/home/$APP_USER/.local/share/keyrings/default" 2>/dev/null || true
      log "GNOME keyring autostart suppressed for $APP_USER (no kiosk password prompt)."
    else
      log "WARNING: cannot write $APP_USER's autostart dir — start-kiosk.sh applies the keyring overrides at the next login."
    fi
  fi
  rm -rf "$STAGING_DIR" "$LOCAL_ZIP"
  # Prune old backups, keep the most recent KEEP_BACKUPS of each kind.
  ls -1t "$BACKUP_DIR"/code-*.tar.gz 2>/dev/null | tail -n +"$((KEEP_BACKUPS+1))" | xargs -r rm -f
  ls -1t "$BACKUP_DIR"/db-*.sqlite   2>/dev/null | tail -n +"$((KEEP_BACKUPS+1))" | xargs -r rm -f
  exit 0
else
  log "New version did NOT become healthy within ${HEALTH_TIMEOUT}s — rolling back."
  rollback
  rm -rf "$STAGING_DIR"
  exit 1
fi
