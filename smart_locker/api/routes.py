"""
File: routes.py
Description: Aggregator for the Smart Locker REST API. Mounts the system,
             kiosk, admin, and dashboard routers onto one ``router`` and
             re-exports the names that tests and ``server.py`` import from
             this module.
Project: smart_locker/api
Notes: Handlers live in system_routes.py, kiosk_routes.py, admin_routes.py,
       and dashboard_routes.py; request bodies in schemas.py; shared
       dependencies and session/SSE helpers in deps.py. Route modules never
       build SQL: the dashboard transaction feed calls
       TransactionRepository.get_recent_with_relations, which eager-loads
       selectinload(TransactionLog.user), selectinload(TransactionLog.device),
       and selectinload(TransactionLog.performed_by) so serialization issues no
       per-row lazy loads.
       ``BASE_DIR``, ``_SYSTEMD_RUN``, ``_SYSTEMCTL``, ``stop_system``, and
       ``appliance_shutdown`` are defined here on purpose: admin_routes.py reads
       them from this module at call time, so tests can monkeypatch them here.
"""

import shutil

from fastapi import APIRouter

from config.settings import BASE_DIR
from smart_locker.api import admin_routes, dashboard_routes, kiosk_routes, system_routes
from smart_locker.api.app_context import REGISTRATION_TIMEOUT_SECONDS
from smart_locker.api.deps import (
    _clear_expired_pending,
    _device_payload,
    _end_kiosk_session,
    _is_loopback_request,
    _kiosk_display_snapshot,
    _normalize_kiosk_screen,
    _pending_nfc_conflict,
    _push_sse,
    get_db,
    require_loopback,
    require_session,
)
from smart_locker.api.schemas import (
    DashboardSlotBody,
    KioskDisplayBody,
    OwnerEditBody,
    RegisterDeviceRequest,
    RegisterRequest,
    SetOwnerRequest,
    SetSlotRequest,
    TagActionBody,
    TapRequest,
    TimeSyncRequest,
    UserRegisterBody,
    UserRenameBody,
    UserRoleBody,
)
from smart_locker.services.appliance import shutdown as appliance_shutdown
from smart_locker.services.appliance import stop_system

# systemd-run presence marks a real Pi/systemd host. The admin "Update now"
# button is disabled (clean 503) anywhere this is absent (dev box / Windows).
# Resolved once at import — it cannot change while the process runs.
_SYSTEMD_RUN = shutil.which("systemd-run")

# Same for Stop system: systemctl must exist to stop the service.
_SYSTEMCTL = shutil.which("systemctl")

router = APIRouter()
router.include_router(system_routes.router)
router.include_router(kiosk_routes.router)
router.include_router(admin_routes.router)
router.include_router(dashboard_routes.router)

__all__ = [
    "BASE_DIR",
    "DashboardSlotBody",
    "KioskDisplayBody",
    "OwnerEditBody",
    "REGISTRATION_TIMEOUT_SECONDS",
    "RegisterDeviceRequest",
    "RegisterRequest",
    "SetOwnerRequest",
    "SetSlotRequest",
    "TagActionBody",
    "TapRequest",
    "TimeSyncRequest",
    "UserRegisterBody",
    "UserRenameBody",
    "UserRoleBody",
    "_SYSTEMCTL",
    "_SYSTEMD_RUN",
    "_clear_expired_pending",
    "_device_payload",
    "_end_kiosk_session",
    "_is_loopback_request",
    "_kiosk_display_snapshot",
    "_normalize_kiosk_screen",
    "_pending_nfc_conflict",
    "_push_sse",
    "appliance_shutdown",
    "get_db",
    "require_loopback",
    "require_session",
    "router",
    "stop_system",
]
