"""
File: test_dashboard.py
Description: Tests for public Inventory/Locker/Display GETs,
             SQLite-first owner edit (Plan 06) on locker devices with Excel
             mirroring and device_updated SSE, live SQLite overlay on
             Inventory, locker slot edit, dashboard NFC bind/unbind, and
             permanent device deletion (Plan 08) with snapshot-preserved
             transaction history.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_dashboard.py -v
"""
import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

import smart_locker.api.app_context as ctx_module
from config.settings import in_locker_token
from smart_locker.api.app_context import PendingRegistration, PendingTagBind
from smart_locker.api.routes import router
from smart_locker.auth.session_manager import SessionManager
from smart_locker.database.models import (
    DeviceStatus,
    TransactionLog,
    TransactionType,
    UserRole,
)
from smart_locker.database.repositories import (
    DeviceRepository,
    RegistrantRepository,
    TransactionRepository,
    UserRepository,
)
from smart_locker.security.hashing import compute_uid_hmac
from smart_locker.sync.source_import import (
    find_column,
    location_candidates,
    pm_candidates,
    pm_match_key,
)

from tests.api.helpers import catalog_workbook

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "smart_locker" / "frontend"


def _dashboard_js() -> str:
    """Read the dashboard.js source served to the network dashboard."""
    return (FRONTEND_DIR / "dashboard.js").read_text(encoding="utf-8")


def _app_js() -> str:
    """Read the app.js source served to the kiosk."""
    return (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")


def _js_function(src: str, name: str) -> str:
    """Slice one top-level ``function name(...) { ... }`` out of JS source."""
    start = src.index(f"function {name}(")
    return src[start:src.index("\n}\n", start)]


def _location_cell(path, pm_number: str):
    """Read one PM's Location cell back from the catalog workbook on disk.

    Uses the same header auto-detection and PM join key as the Location
    writer, so the row is found however the sheet spells its headers.
    """
    wb = load_workbook(path)
    try:
        ws = wb.active
        headers = [str(c.value).strip() if c.value else "" for c in ws[1]]
        pm_idx = find_column(headers, pm_candidates())
        loc_idx = find_column(headers, location_candidates())
        assert pm_idx is not None, f"No PM column in {path} (headers: {headers})"
        assert loc_idx is not None, (
            f"No Location column in {path} (headers: {headers})"
        )
        want = pm_match_key(pm_number)
        for row_i in range(2, ws.max_row + 1):
            pm = ws.cell(row=row_i, column=pm_idx + 1).value
            if pm_match_key(pm) == want:
                return ws.cell(row=row_i, column=loc_idx + 1).value
        raise AssertionError(f"PM {pm_number} not found in {path}")
    finally:
        wb.close()


class TestDashboardInventoryAndDisplay:
    """Inventory is Excel; Locker is SQLite; Display is a kiosk snapshot."""

    def test_inventory_is_excel_not_sqlite(
        self, client, test_devices, tmp_path, monkeypatch
    ):
        """Inventory includes Excel-only PMs that are not locker rows."""
        path = catalog_workbook(tmp_path, [
            ["PM", "Name", "Manufacturer", "Model", "Serial", "Location", "Calibration due"],
            ["PM-001", "Scope", "Keysight", "DSOX", "SN-1", "Locker", "2026-01-01"],
            ["PM-999", "Van kit", "Fluke", "87V", "SN-9", "Workshop", None],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        resp = client.get("/api/dashboard/inventory")
        assert resp.status_code == 200
        rows = resp.json()
        pms = {r["pm_number"] for r in rows}
        assert "PM-001" in pms
        assert "PM-999" in pms
        van = next(r for r in rows if r["pm_number"] == "PM-999")
        assert van["name"] == "Van kit"
        assert van["location"] == "Workshop"
        assert van["in_locker"] is False
        locker = next(r for r in rows if r["pm_number"] == "PM-001")
        assert locker["in_locker"] is True
        assert "status" not in van
        assert "locker_slot" not in van
        assert "tag_hmac" not in van

    def test_locker_stays_sqlite_only(
        self, client, test_devices, tmp_path, monkeypatch
    ):
        """Locker tab JSON is SQLite devices; Excel-only PMs are absent."""
        path = catalog_workbook(tmp_path, [
            ["PM", "Name", "Location"],
            ["PM-001", "Scope", "Locker"],
            ["PM-999", "Van kit", "Workshop"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        resp = client.get("/api/dashboard/devices")
        assert resp.status_code == 200
        pms = {r["pm_number"] for r in resp.json()}
        assert "PM-001" in pms
        assert "PM-999" not in pms
        row = next(r for r in resp.json() if r["pm_number"] == "PM-001")
        assert "locker_slot" in row
        assert "status" in row

    def test_inventory_share_down_does_not_break_locker(
        self, client, test_devices, tmp_path, monkeypatch
    ):
        """Missing catalog → Inventory errors; Locker still answers."""
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(tmp_path / "missing.xlsx")
        )
        inv = client.get("/api/dashboard/inventory")
        assert inv.status_code == 503
        locker = client.get("/api/dashboard/devices")
        assert locker.status_code == 200
        assert locker.json()

    def test_inventory_unconfigured_is_error(self, client, monkeypatch):
        """Empty SOURCE_EXCEL_PATH is an Inventory error, not an empty catalog."""
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", "")
        resp = client.get("/api/dashboard/inventory")
        assert resp.status_code == 503

    def test_display_idle_has_no_user(self, client, mock_context):
        """Idle kiosk reports Idle occupancy without a person name."""
        mock_context.kiosk_screen = "idle"
        mock_context.admin_overlay_open = False
        resp = client.get("/api/dashboard/display")
        assert resp.status_code == 200
        data = resp.json()
        assert data["screen"] == "idle"
        assert data["label"] == "Idle"
        assert data["occupied"] is False
        assert "user_name" not in data

    def test_display_shows_occupied_not_user_name(
        self, client, mock_context, test_user
    ):
        """Logged-in kiosk reports occupancy, not the borrower/user name."""
        mock_context.session_mgr.start_session(test_user)
        mock_context.kiosk_screen = "main-menu"
        resp = client.get("/api/dashboard/display")
        assert resp.status_code == 200
        data = resp.json()
        assert data["screen"] == "main-menu"
        assert data["label"] == "Main menu"
        assert data["occupied"] is True
        assert "user_name" not in data
        assert "Test User" not in resp.text

    def test_display_from_lan_has_no_person_name(
        self, lan_client, mock_context, test_user
    ):
        """Public Display from LAN stays occupancy-only even with a live session."""
        mock_context.session_mgr.start_session(test_user)
        resp = lan_client.get("/api/dashboard/display")
        assert resp.status_code == 200
        data = resp.json()
        assert data["occupied"] is True
        assert "user_name" not in data

    def test_heartbeat_updates_display(self, client, mock_context):
        """Kiosk POST of a screen id is what Display polls."""
        resp = client.post("/api/kiosk/display", json={"screen": "borrow"})
        assert resp.status_code == 200
        assert mock_context.kiosk_screen == "borrow"
        shown = client.get("/api/dashboard/display").json()
        assert shown["screen"] == "borrow"
        assert shown["label"] == "Locker"

    def test_display_admin_overlay_overrides_heartbeat(self, client, mock_context):
        """Open admin overlay is Admin even if the last heartbeat was idle."""
        mock_context.kiosk_screen = "idle"
        mock_context.admin_overlay_open = True
        data = client.get("/api/dashboard/display").json()
        assert data["screen"] == "admin"
        assert data["label"] == "Admin"

    def test_heartbeat_from_lan_is_403(self, lan_client, mock_context):
        """Display heartbeat is kiosk-loopback only."""
        mock_context.kiosk_screen = "idle"
        resp = lan_client.post("/api/kiosk/display", json={"screen": "borrow"})
        assert resp.status_code == 403
        assert mock_context.kiosk_screen == "idle"

    def test_heartbeat_null_context_is_ok(self, client, monkeypatch):
        """Missing AppContext on POST is 200, not 500."""
        monkeypatch.setattr(ctx_module, "context", None)
        resp = client.post("/api/kiosk/display", json={"screen": "idle"})
        assert resp.status_code == 200
        assert resp.json()["ok"] is True


class TestDashboardOwnerEditApi:
    """POST /api/dashboard/owner is public like every dashboard endpoint."""

    def test_owner_change_needs_no_secret(
        self, client, tmp_path, monkeypatch
    ):
        """Header-free owner write succeeds; stale secret headers are ignored."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-VAN", "Van kit", "Workshop"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-VAN", "owner": "Alex"},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_owner_change_without_session(
        self, client, tmp_path, monkeypatch):
        """A LAN owner write needs no kiosk work-card session."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-VAN", "Van kit", "Workshop"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-VAN", "owner": "Alex"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["locker"] is False

    def test_non_locker_does_not_create_sqlite_row(
        self, client, db_session, tmp_path, monkeypatch):
        """Excel-only PMs stay off the Pi after an Inventory owner edit."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-VAN", "Van kit", "Workshop"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-VAN", "owner": "Alex"},
        )
        assert DeviceRepository.find_by_pm(db_session, "PM-VAN") is None

    def test_locker_pm_assigns_existing_user_in_sqlite_and_excel(
        self, client, test_user, test_devices, tmp_path, monkeypatch, db_session
    ):
        """SQLite-first: a known name borrows the locker row and mirrors to Excel."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        db_session.commit()

        resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "Test User"},
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "pm_number": "PM-001",
            "owner": "Test User",
            "locker": True,
        }
        db_session.expire_all()
        device = DeviceRepository.find_by_pm(db_session, "PM-001")
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == test_user.id

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.user_id, t.device_id, t.notes) for t in logs] == [
            (TransactionType.BORROW, test_user.id, device.id, "assigned via admin"),
        ]

        # The committed SQLite state was mirrored to the catalog Location cell.
        assert _location_cell(path, "PM-001") == "Test User"

    def test_locker_pm_creates_cardless_user_when_name_unknown(
        self, client, test_devices, tmp_path, monkeypatch, db_session
    ):
        """An unknown name gets a cardless 'Pending Card' row that owns the loan."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        db_session.commit()

        resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "Vacation Colleague"},
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "pm_number": "PM-001",
            "owner": "Vacation Colleague",
            "locker": True,
        }
        db_session.expire_all()
        cardless = UserRepository.find_by_display_name(
            db_session, "Vacation Colleague"
        )
        assert cardless is not None
        assert cardless.uid_hmac is None
        assert cardless.encrypted_card_uid is None
        assert cardless.is_active is True

        device = DeviceRepository.find_by_pm(db_session, "PM-001")
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == cardless.id

        users = client.get("/api/dashboard/users").json()
        row = next(u for u in users if u["display_name"] == "Vacation Colleague")
        assert row["has_card"] is False
        assert row["borrowed_count"] == 1

    @pytest.mark.parametrize("clear", ["", "Locker", "Available"])
    def test_locker_pm_reassign_and_return_to_locker(
        self, client, test_user, test_devices, tmp_path, monkeypatch, db_session, clear
    ):
        """Reassigning logs RETURN+BORROW; locker tokens return it to AVAILABLE."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        second = UserRepository.create(
            db_session,
            display_name="Second User",
            uid_hmac="hmac-second",
            encrypted_card_uid="encrypted_second",
        )
        db_session.commit()

        first = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "Test User"},
        )
        assert first.status_code == 200

        reassigned = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "Second User"},
        )
        assert reassigned.status_code == 200
        db_session.expire_all()
        device = DeviceRepository.find_by_pm(db_session, "PM-001")
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == second.id

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.user_id, t.notes) for t in logs] == [
            (TransactionType.BORROW, test_user.id, "assigned via admin"),
            (TransactionType.RETURN, test_user.id, "owner changed via admin"),
            (TransactionType.BORROW, second.id, "assigned via admin"),
        ]

        cleared = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": clear},
        )
        assert cleared.status_code == 200
        assert cleared.json() == {
            "ok": True,
            "pm_number": "PM-001",
            "owner": "",
            "locker": True,
        }
        db_session.expire_all()
        device = DeviceRepository.find_by_pm(db_session, "PM-001")
        assert device.status == DeviceStatus.AVAILABLE
        assert device.current_borrower_id is None

        logs = db_session.execute(select(TransactionLog)).scalars().all()
        assert [(t.transaction_type, t.user_id, t.notes) for t in logs][-1] == (
            TransactionType.RETURN, second.id, "returned to locker via admin",
        )
        assert _location_cell(path, "PM-001") == in_locker_token()

    def test_locker_pm_succeeds_when_excel_unconfigured_and_broadcasts_sse(
        self, client, mock_context, test_user, test_devices, monkeypatch, db_session
    ):
        """SQLite is primary: no workbook still commits, and SSE device_updated fires."""
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", "")
        db_session.commit()
        # The mock context's broadcast must land on the queue like the real one.
        mock_context.broadcast_sse.side_effect = (
            lambda payload: mock_context.sse_queue.put_nowait(dict(payload))
        )

        resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "Test User"},
        )

        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["locker"] is True
        db_session.expire_all()
        device = DeviceRepository.find_by_pm(db_session, "PM-001")
        assert device.status == DeviceStatus.BORROWED
        assert device.current_borrower_id == test_user.id

        events = []
        while not mock_context.sse_queue.empty():
            events.append(mock_context.sse_queue.get_nowait())
        assert events == [{
            "event": "device_updated",
            "device_id": device.id,
            "pm_number": "PM-001",
            "status": "borrowed",
            "owner": "Test User",
        }]

    def test_owners_list_is_public(
        self, client, test_user, db_session):
        """Dropdown names: registered users + registrants."""
        RegistrantRepository.add_names(db_session, {"Bob Field"})
        db_session.commit()
        resp = client.get(
            "/api/dashboard/owners",
        )
        assert resp.status_code == 200
        names = resp.json()["names"]
        assert "Test User" in names
        assert "Bob Field" in names
        assert "in_locker_token" in resp.json()

    def test_users_and_transactions_are_public(self, client):
        """Users and last-500 transactions GETs need no auth."""
        assert client.get("/api/dashboard/users").status_code == 200
        assert client.get("/api/dashboard/transactions").status_code == 200

    def test_users_and_transactions_public(
        self, client, test_user):
        """Public GET returns users without hmac/uid fields, with stable id."""
        users = client.get(
            "/api/dashboard/users",
        )
        assert users.status_code == 200
        row = next(u for u in users.json() if u["display_name"] == "Test User")
        assert row["id"] == test_user.id
        assert "uid_hmac" not in row
        tx = client.get(
            "/api/dashboard/transactions",
        )
        assert tx.status_code == 200
        assert isinstance(tx.json(), list)

    def test_transactions_eager_load_relationships(self):
        """Last-500 transactions must not lazy-load user/device/performed_by (I16)."""
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[2]
            / "smart_locker"
            / "api"
            / "routes.py"
        ).read_text(encoding="utf-8")
        assert "selectinload(TransactionLog.user)" in src
        assert "selectinload(TransactionLog.device)" in src
        assert "selectinload(TransactionLog.performed_by)" in src

    def test_share_down_is_error(self, client, monkeypatch, tmp_path):
        """Missing catalog Excel is 503; does not invent a locker row."""
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(tmp_path / "missing.xlsx")
        )
        resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "Alex"},
        )
        assert resp.status_code == 503

    def test_inventory_overlays_live_sqlite_borrower_for_locker_devices(
        self, client, test_user, test_devices, tmp_path, monkeypatch, db_session
    ):
        """Inventory Location shows the live SQLite borrower, not the stale cell."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        DeviceRepository.borrow(db_session, test_devices[0], test_user.id)
        db_session.commit()

        rows = client.get("/api/dashboard/inventory").json()

        row = next(r for r in rows if r["pm_number"] == "PM-001")
        assert row["location"] == "Test User"
        assert row["in_locker"] is True
        # The overlay is live-only: the workbook itself still says Locker.
        assert _location_cell(path, "PM-001") == "Locker"

    def test_dashboard_js_enables_locker_owner_edit_and_cardless_badges(self):
        """Both tables render editable owner cells; cardless users are badged.

        renderInventory and renderDevices must both route their owner cell
        through ownerCell(...) so locker rows are clickable, the one-click
        return-to-locker control is wired to POST, and the admin overlay
        shows the Pending Card badge plus a card-bind action.
        """
        src = _dashboard_js()
        render_inventory = _js_function(src, "renderInventory")
        render_devices = _js_function(src, "renderDevices")
        overlay = _js_function(src, "renderAdminOverlay")
        open_dialog = _js_function(src, "openOwnerDialog")
        fetch_owners = _js_function(src, "fetchOwners")

        # Inventory Location and Locker borrower cells are both editable.
        assert "ownerCell(d.pm_number, d.location, d.in_locker)" in render_inventory
        assert "ownerCell(d.pm_number, d.borrower_name ?? '', true)" in render_devices

        # The one-click return-to-locker button exists for locker devices…
        assert "owner-return-locker" in open_dialog
        assert "returnBtn.hidden = !lockerDevice" in open_dialog
        assert "fetchOwners(lockerDevice)" in open_dialog
        assert "if (!lockerDevice)" in fetch_owners
        # …and is wired to a blank-owner POST.
        assert "document.getElementById('owner-return-locker')" in src
        assert "returnLockerBtn.addEventListener('click'" in src

        # The admin overlay badges cardless users and offers card binding.
        assert "user-card-badge" in overlay
        assert "Pending Card" in overlay
        assert "data-bind-user-name" in overlay


class TestDashboardSlotEditApi:
    """Public id- and PM-keyed locker slot edits on the dashboard Locker tab."""

    def test_devices_feed_has_id_and_slot_without_sensitive_fields(
        self, client, test_devices
    ):
        """The feed exposes id + locker_slot but never tag_hmac/image_path."""
        resp = client.get("/api/dashboard/devices")
        assert resp.status_code == 200
        rows = {row["pm_number"]: row for row in resp.json()}
        cam = rows["PM-001"]
        assert cam["id"] == test_devices[0].id
        assert cam["locker_slot"] == test_devices[0].locker_slot
        assert "tag_hmac" not in cam
        assert "image_path" not in cam

    @pytest.mark.parametrize("slot", [15, 50, 100, 500])
    def test_set_device_slot_moves_to_high_slots(
        self, client, test_devices, db_session, monkeypatch, slot
    ):
        """Id-keyed slot edits persist to SQLite and reach the devices feed."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        resp = client.post(
            f"/api/dashboard/devices/{test_devices[0].id}/slot",
            json={"locker_slot": slot},
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "id": test_devices[0].id,
            "pm_number": test_devices[0].pm_number,
            "locker_slot": slot,
        }
        db_session.expire_all()
        assert test_devices[0].locker_slot == slot
        listed = client.get("/api/dashboard/devices").json()
        row = next(r for r in listed if r["id"] == test_devices[0].id)
        assert row["locker_slot"] == slot

    def test_set_device_slot_allows_shared_slot(
        self, client, test_devices, db_session
    ):
        """Moving onto an occupied slot is 200 — both rows keep the slot."""
        target = test_devices[1].locker_slot
        resp = client.post(
            f"/api/dashboard/devices/{test_devices[0].id}/slot",
            json={"locker_slot": target},
        )
        assert resp.status_code == 200
        db_session.expire_all()
        assert test_devices[0].locker_slot == target
        assert test_devices[1].locker_slot == target

    def test_set_device_slot_unknown_id_is_404(self, client):
        resp = client.post(
            "/api/dashboard/devices/99999/slot",
            json={"locker_slot": 5},
        )
        assert resp.status_code == 404

    @pytest.mark.parametrize("slot", [0, 501])
    def test_set_device_slot_out_of_range_is_422(
        self, client, test_devices, monkeypatch, slot
    ):
        """0 and 501 (above the default 500 ceiling) are rejected."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        resp = client.post(
            f"/api/dashboard/devices/{test_devices[0].id}/slot",
            json={"locker_slot": slot},
        )
        assert resp.status_code == 422

    def test_set_slot_by_pm_is_case_insensitive_and_moves_device(
        self, client, test_devices, db_session
    ):
        """PM-keyed edit matches case-insensitively and moves to slot 35."""
        resp = client.post(
            "/api/dashboard/slot",
            json={"pm_number": " pm-001 ", "locker_slot": 35},
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "id": test_devices[0].id,
            "pm_number": test_devices[0].pm_number,
            "locker_slot": 35,
        }
        db_session.expire_all()
        assert test_devices[0].locker_slot == 35

    def test_set_slot_by_pm_blank_is_400(self, client):
        """Whitespace-only pm_number is a 400, not a silent match."""
        resp = client.post(
            "/api/dashboard/slot",
            json={"pm_number": "   ", "locker_slot": 35},
        )
        assert resp.status_code == 400

    def test_set_slot_by_pm_unknown_pm_is_404(self, client):
        resp = client.post(
            "/api/dashboard/slot",
            json={"pm_number": "PM-MISSING", "locker_slot": 35},
        )
        assert resp.status_code == 404

    def test_set_slot_by_pm_out_of_range_is_422(
        self, client, test_devices, monkeypatch
    ):
        """Out-of-range locker_slot is rejected before the PM is looked up."""
        monkeypatch.delenv("SMART_LOCKER_MAX_LOCKER_SLOT", raising=False)
        resp = client.post(
            "/api/dashboard/slot",
            json={"pm_number": "PM-001", "locker_slot": 501},
        )
        assert resp.status_code == 422

    def test_dashboard_js_next_free_respects_max_locker_slot(self):
        """firstFreeDashboardSlot stops at maxLockerSlot (null when full) and
        the slot dialog disables Next-free plus hides hints for out-of-range
        input — the UI never offers maxLockerSlot + 1, which the API 422s."""
        src = _dashboard_js()
        first_free = _js_function(src, "firstFreeDashboardSlot")
        open_dialog = _js_function(src, "openSlotDialog")
        hint = _js_function(src, "updateSlotDialogHint")

        assert "while (slot <= maxLockerSlot && used.has(slot))" in first_free
        assert "return slot <= maxLockerSlot ? slot : null;" in first_free

        assert "nextFree.disabled = freeSlot === null" in open_dialog
        assert "'No free slot'" in open_dialog

        assert (
            "if (!Number.isInteger(slotNum) || slotNum < 1 "
            "|| slotNum > maxLockerSlot)" in hint
        )


class TestDashboardTagApi:
    """Public dashboard bind/unbind keep their reader-conflict checks."""

    def test_bind_tag_public_arms(
        self, client, mock_context, test_devices):
        """Header-free bind arms pending_tag_bind without a kiosk session."""
        mock_context.pending_tag_bind = None
        resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 200
        assert resp.json().get("ok") is True
        assert mock_context.pending_tag_bind is not None
        assert mock_context.pending_tag_bind.device_id == test_devices[0].id
        assert mock_context.pending_tag_bind.is_expired is False
        assert mock_context.pending_tag_bind.from_dashboard is True

    def test_dashboard_bind_from_lan_is_public(
        self, lan_client, mock_context, test_devices):
        """Dashboard bind works for LAN staff without any credential."""
        mock_context.pending_tag_bind = None
        resp = lan_client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 200
        assert mock_context.pending_tag_bind is not None
        assert mock_context.pending_tag_bind.from_dashboard is True

    def test_unbind_tag_clears_hmac(
        self, client, test_devices, db_session, hmac_key):
        """Unbind clears tag_hmac; has_tag becomes False."""
        DeviceRepository.bind_tag(
            db_session,
            test_devices[0],
            compute_uid_hmac("AABBCCDD", hmac_key),
        )
        db_session.commit()
        resp = client.post(
            "/api/dashboard/unbind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 200
        assert resp.json().get("ok") is True
        db_session.expire_all()
        assert test_devices[0].tag_hmac is None
        listed = client.get("/api/dashboard/devices").json()
        cam = next(d for d in listed if d["name"] == "Camera")
        assert cam["has_tag"] is False
        assert "tag_hmac" not in cam

    def test_unbind_clears_pending_tag_bind(
        self, client, mock_context, test_devices, db_session, hmac_key):
        """Dashboard unbind cancels an armed bind window."""
        DeviceRepository.bind_tag(
            db_session,
            test_devices[0],
            compute_uid_hmac("AABBCCDD", hmac_key),
        )
        db_session.commit()
        mock_context.pending_tag_bind = PendingTagBind(device_id=test_devices[0].id)
        resp = client.post(
            "/api/dashboard/unbind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 200
        assert mock_context.pending_tag_bind is None

    def test_bind_refused_while_kiosk_session_active(
        self, client, mock_context, test_user, test_devices):
        """Dashboard bind must not arm while someone is logged in at the kiosk."""
        mock_context.session_mgr.start_session(test_user)
        mock_context.pending_tag_bind = None
        resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 409
        assert mock_context.pending_tag_bind is None

    def test_bind_does_not_drop_pending_registration(
        self, client, mock_context, test_devices):
        """Dashboard bind must not clear an in-progress kiosk enroll."""
        mock_context.pending_registration = PendingRegistration("Someone")
        mock_context.pending_tag_bind = None
        resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 409
        assert mock_context.pending_registration is not None
        assert mock_context.pending_registration.display_name == "Someone"
        assert mock_context.pending_tag_bind is None

    def test_second_bind_rejected_while_armed(
        self, client, mock_context, test_devices):
        """Last-writer-wins is refused: a non-expired bind blocks a new arm."""
        mock_context.pending_tag_bind = PendingTagBind(device_id=test_devices[1].id)
        resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": "PM-001"},
        )
        assert resp.status_code == 409
        assert mock_context.pending_tag_bind.device_id == test_devices[1].id

    def test_unknown_pm_is_404(
        self, client, mock_context):
        """Bind/unbind of a PM that is not a locker device is 404."""
        resp = client.post(
            "/api/dashboard/bind-tag",
            json={"pm_number": "PM-MISSING"},
        )
        assert resp.status_code == 404
        resp = client.post(
            "/api/dashboard/unbind-tag",
            json={"pm_number": "PM-MISSING"},
        )
        assert resp.status_code == 404
        assert mock_context.pending_tag_bind is None


class TestDashboardDeviceDeleteApi:
    """Public permanent device deletion on the dashboard (Plan 08)."""

    @pytest.mark.parametrize("verb,suffix", [("delete", ""), ("post", "/delete")])
    def test_both_verbs_delete_device_broadcast_sse_and_404_on_unknown(
        self, client, mock_context, test_devices, db_session, verb, suffix
    ):
        """DELETE and POST /delete remove the SQLite row and broadcast a
        device_updated SSE with deleted: True; unknown ids are 404."""
        mock_context.broadcast_sse.side_effect = (
            lambda payload: mock_context.sse_queue.put_nowait(dict(payload))
        )
        device = test_devices[0]

        resp = client.request(verb, f"/api/dashboard/devices/{device.id}{suffix}")

        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "deleted": True,
            "id": device.id,
            "device_id": device.id,
            "pm_number": "PM-001",
            "name": "Camera",
            "locker_slot": 1,
        }
        db_session.expunge_all()
        assert DeviceRepository.find_by_id(db_session, device.id) is None
        assert DeviceRepository.find_by_pm(db_session, "PM-001") is None

        events = []
        while not mock_context.sse_queue.empty():
            events.append(mock_context.sse_queue.get_nowait())
        assert events == [{
            "event": "device_updated",
            "device_id": device.id,
            "pm_number": "PM-001",
            "status": "deleted",
            "owner": "",
            "deleted": True,
        }]

        assert (
            client.request(verb, "/api/dashboard/devices/99999" + suffix).status_code
            == 404
        )

    def test_delete_works_from_lan_client(
        self, lan_client, test_devices, db_session
    ):
        """A LAN browser can delete without any kiosk session or header."""
        device = test_devices[0]
        resp = lan_client.post(f"/api/dashboard/devices/{device.id}/delete")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["deleted"] is True
        db_session.expunge_all()
        assert DeviceRepository.find_by_id(db_session, device.id) is None

    def test_transactions_keep_device_name_snapshot_after_delete(
        self, client, test_user, test_devices, db_session
    ):
        """History rows survive deletion with device_name from the snapshot."""
        device = test_devices[0]
        TransactionRepository.log_borrow(
            db_session, test_user.id, device.id, notes="lab use"
        )
        TransactionRepository.log_return(db_session, test_user.id, device.id)
        db_session.commit()

        resp = client.post(f"/api/dashboard/devices/{device.id}/delete")
        assert resp.status_code == 200

        rows = client.get("/api/dashboard/transactions").json()
        assert [
            (r["transaction_type"], r["pm_number"], r["device_name"])
            for r in rows
        ] == [
            ("return", "PM-001", "Camera"),
            ("borrow", "PM-001", "Camera"),
        ]
        for row in rows:
            assert set(row) == {
                "timestamp", "user_name", "pm_number", "device_name",
                "transaction_type", "performed_by", "notes",
            }
        assert rows[1]["notes"] == "lab use"

    def test_inventory_marks_pm_not_in_locker_with_cleared_location(
        self, client, test_devices, tmp_path, monkeypatch, db_session
    ):
        """After deletion the Inventory tab shows the PM as not in the locker
        with an empty Location, and the workbook cell itself is cleared."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        db_session.commit()

        before = client.get("/api/dashboard/inventory").json()
        row = next(r for r in before if r["pm_number"] == "PM-001")
        assert row["in_locker"] is True

        resp = client.post(f"/api/dashboard/devices/{test_devices[0].id}/delete")
        assert resp.status_code == 200

        after = client.get("/api/dashboard/inventory").json()
        row = next(r for r in after if r["pm_number"] == "PM-001")
        assert row["in_locker"] is False
        assert row["location"] in (None, "")
        # The catalog workbook's Location cell was cleared too.
        assert (_location_cell(path, "PM-001") or "") == ""

    def test_delete_borrowed_device_preserves_holder_in_excel_and_logs_notes(
        self, client, test_user, test_devices, tmp_path, monkeypatch, db_session
    ):
        """Deleting a BORROWED device keeps the borrower's display name in the
        Excel Location cell (now a non-locker item) and logs a clear note."""
        path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr("config.settings.SOURCE_EXCEL_PATH", str(path))
        device = test_devices[0]
        DeviceRepository.borrow(db_session, device, test_user.id)
        TransactionRepository.log_borrow(db_session, test_user.id, device.id)
        db_session.commit()

        resp = client.post(f"/api/dashboard/devices/{device.id}/delete")
        assert resp.status_code == 200

        after = client.get("/api/dashboard/inventory").json()
        row = next(r for r in after if r["pm_number"] == "PM-001")
        assert row["in_locker"] is False
        assert row["location"] == test_user.display_name
        assert _location_cell(path, "PM-001") == test_user.display_name

        tx_rows = client.get("/api/dashboard/transactions").json()
        assert tx_rows[0]["transaction_type"] == "return"
        assert (
            tx_rows[0]["notes"]
            == f"removed from locker database while borrowed by {test_user.display_name}"
        )

    def test_frontend_wires_delete_with_sse_deleted_guard(self):
        """dashboard.js and app.js wire permanent deletion; the kiosk SSE
        device_updated handler closes a detail overlay for deleted units."""
        dash = _dashboard_js()
        delete_device = _js_function(dash, "deleteDevicePermanently")

        # The dashboard admin table routes its Delete buttons to the helper,
        # which warns when borrowed and POSTs the dashboard delete endpoint.
        assert "data-delete-device-id" in dash
        assert "data-delete-device-borrower" in dash
        assert "deleteDevicePermanently(" in dash
        assert "It is currently borrowed by" in delete_device
        assert "`/api/dashboard/devices/${deviceId}/delete`" in delete_device
        assert "method: 'POST'" in delete_device

        app = _app_js()
        delete_registered = _js_function(app, "deleteRegisteredDevice")

        # The kiosk Register Device list wires its Delete button to the helper,
        # which warns when borrowed and POSTs the admin delete endpoint.
        assert (
            "deleteBtn.addEventListener('click', "
            "() => { deleteRegisteredDevice(dev); });" in app
        )
        assert "It is currently borrowed by" in delete_registered
        assert "`/api/admin/devices/${dev.id}/delete`" in delete_registered

        # The kiosk device_updated SSE guard closes the open detail overlay
        # when the device it is viewing was deleted.
        assert (
            "if (data.deleted && S.selected && S.selected.id === data.device_id)"
            in app
        )
        assert "closeDetail();" in app

    def test_owner_edit_on_deleted_non_locker_pm_discards_pending_cleared_pm(
        self, client, test_devices, tmp_path, monkeypatch, db_session
    ):
        """Setting a new owner on a previously deleted offline PM clears its
        queued _pending_cleared_pms entry so a later write_location does not
        overwrite the new owner."""
        from smart_locker.domain.identifiers import pm_match_key
        from smart_locker.sync import location_writeback as wb_module

        missing_path = tmp_path / "offline-share.xlsx"
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(missing_path)
        )
        with wb_module._scheduled_lock:
            wb_module._pending_cleared_pms.clear()

        resp = client.post(f"/api/dashboard/devices/{test_devices[0].id}/delete")
        assert resp.status_code == 200
        wb_module.flush_scheduled_writeback()
        assert pm_match_key("PM-001") in wb_module._pending_cleared_pms

        # Share comes back online; admin assigns a new owner to the now-non-locker PM.
        online_path = catalog_workbook(tmp_path, [
            ["Equipment", "Name", "Location"],
            ["PM-001", "Camera", "Locker"],
        ])
        monkeypatch.setattr(
            "config.settings.SOURCE_EXCEL_PATH", str(online_path)
        )
        owner_resp = client.post(
            "/api/dashboard/owner",
            json={"pm_number": "PM-001", "owner": "New Non-Locker Owner"},
        )
        assert owner_resp.status_code == 200
        assert pm_match_key("PM-001") not in wb_module._pending_cleared_pms

        # Subsequent scheduled write-back must not overwrite the new owner.
        wb_module.write_location(db_session, online_path)
        assert _location_cell(online_path, "PM-001") == "New Non-Locker Owner"

    def test_frontend_wires_transaction_pm_column_and_search_filter(self):
        """dashboard.html and dashboard.js expose the PM Number column and live
        search filter for the Transaction History table (Plan 09)."""
        from pathlib import Path

        html = (
            Path(__file__).resolve().parents[2]
            / "smart_locker"
            / "frontend"
            / "dashboard.html"
        ).read_text(encoding="utf-8")
        dash = _dashboard_js()

        assert 'id="col-tx-asset-label"' in html
        assert 'id="admin-tx-search"' in html
        assert 'id="admin-tx-count"' in html

        apply_label = _js_function(dash, "applyAssetLabel")
        assert "col-tx-asset-label" in apply_label

        render_tx = _js_function(dash, "renderAdminTransactions")
        assert "t.pm_number" in render_tx
        assert "admin-tx-count" in render_tx


