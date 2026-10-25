"""
File: test_kiosk_ui.py
Description: Contract tests for the kiosk main-menu admin attribution
             (`smart_locker/frontend/app.js`): a 5-tap Admin session keeps the
             backend admin user whose account records the session's borrows and
             returns, shows `ADMIN` on the menu heading, and renders
             `ADMIN · as <name>` on the user badge so loan attribution stays
             visible on screen.
Project: smart_locker/tests/api
Notes: Run with: python -m pytest tests/api/test_kiosk_ui.py -v
       Frontend is vanilla JS; asserted as text like tests/test_keyboard.py.
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_JS = REPO_ROOT / "smart_locker" / "frontend" / "app.js"


def _js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _fn(js: str, name: str, next_marker: str) -> str:
    return js.split(f"function {name}", 1)[1].split(next_marker, 1)[0]


class TestAdminSessionUser:
    """adminStartSession() preserves the backend admin user for attribution."""

    def test_backend_user_is_kept(self):
        """`S.user` stays `data.user` so `user.name` survives the session start."""
        fn = _fn(_js(), "adminStartSession", "function adminGotoBorrow")
        assert "S.user = data.user;" in fn

    def test_admin_name_not_overwritten(self):
        """The display name is no longer replaced with a generic 'ADMIN'."""
        fn = _fn(_js(), "adminStartSession", "function adminGotoBorrow")
        assert "name: 'ADMIN'" not in fn

    def test_demo_mode_uses_attributable_name(self):
        """Demo mode still supplies a real name for the badge."""
        fn = _fn(_js(), "adminStartSession", "function adminGotoBorrow")
        assert "adminSessionActive = true" in fn
        assert "S.user = { id: 0, name: 'Admin', role: 'admin' };" in fn


class TestMainMenuAdminBadge:
    """fillMainMenu() keeps a generic heading and attributes the badge."""

    def test_menu_heading_stays_generic_admin(self):
        fn = _fn(_js(), "fillMainMenu", "let borrowCountPromise")
        assert "document.getElementById('menu-name').textContent = 'ADMIN';" in fn

    def test_avatar_stays_ad(self):
        fn = _fn(_js(), "fillMainMenu", "let borrowCountPromise")
        assert "document.getElementById('user-avatar').textContent = 'AD';" in fn

    def test_badge_attributes_admin_name(self):
        """Badge reads `ADMIN · as <name>` whenever the name is not 'ADMIN'."""
        fn = _fn(_js(), "fillMainMenu", "let borrowCountPromise")
        assert "`ADMIN · as ${displayName}`" in fn
        assert "displayName.toUpperCase() !== 'ADMIN'" in fn
        assert "document.getElementById('badge-name').textContent =" in fn

    def test_badge_source_is_user_name(self):
        """Attribution comes from the session user's name, not a constant."""
        fn = _fn(_js(), "fillMainMenu", "let borrowCountPromise")
        assert "const displayName = (user && user.name) || 'ADMIN';" in fn
        assert fn.index("adminSessionActive") < fn.index("badge-name")

    def test_non_admin_badge_unchanged(self):
        """Without an admin session the badge shows the user's own name."""
        fn = _fn(_js(), "fillMainMenu", "let borrowCountPromise")
        assert "document.getElementById('badge-name').textContent = displayName;" in fn
        assert "displayName.split(' ')[0].toUpperCase()" in fn
