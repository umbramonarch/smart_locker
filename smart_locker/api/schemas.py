# =============================================================================
# File: smart_locker/api/schemas.py
# Description: Pydantic request bodies shared by the kiosk, admin, dashboard,
#              and system routers.
# Project: smart_locker
# Notes: API layer. Models only; no I/O. The locker slot ceiling is read from
#        config.settings.max_locker_slot() at validation time so an env change
#        applies without a restart while out-of-range slots still return 422.
# =============================================================================

from pydantic import BaseModel, Field, field_validator

from config.settings import max_locker_slot
from smart_locker.database.models import UserRole


def _check_locker_slot(value: int) -> int:
    """Reject slots above the configured ceiling.

    Args:
        value: Requested slot, already known to be at least 1.

    Returns:
        The unchanged slot.

    Raises:
        ValueError: If the slot exceeds ``max_locker_slot()``.
    """
    ceiling = max_locker_slot()
    if value > ceiling:
        raise ValueError(f"Input should be less than or equal to {ceiling}")
    return value


class TapRequest(BaseModel):
    """Request body for POST /api/dev/tap."""

    uid: str | None = Field(
        default=None,
        description="Hex UID to simulate; falls back to SMART_LOCKER_FAKE_DEFAULT_UID.",
    )


class TimeSyncRequest(BaseModel):
    """Request body for POST /api/system/time-sync (browser clock sync)."""

    epoch_ms: int = Field(
        ...,
        ge=1_735_689_600_000,
        le=4_102_444_800_000,
        description=(
            "Client wall-clock in milliseconds since the Unix epoch "
            "(sanity window 2025-01-01T00:00:00Z .. 2100-01-01T00:00:00Z)."
        ),
    )
    iso: str | None = Field(
        default=None,
        max_length=64,
        description="Optional client ISO-8601 timestamp (diagnostics only).",
    )


class RegisterRequest(BaseModel):
    """Request body for the self-registration endpoint.

    Validates that the display name is between 1 and 100 characters.
    """

    name: str = Field(..., min_length=1, max_length=100)


class RegisterDeviceRequest(BaseModel):
    """Admin Register Device: PM from Excel plus a free locker slot."""

    pm_number: str = Field(..., min_length=1, max_length=50)
    locker_slot: int = Field(..., ge=1)

    @field_validator("locker_slot")
    @classmethod
    def _slot_within_ceiling(cls, value: int) -> int:
        """Enforce the dynamic ``max_locker_slot()`` ceiling."""
        return _check_locker_slot(value)


class SetSlotRequest(BaseModel):
    """Admin change of the physical locker slot on an existing device."""

    locker_slot: int = Field(..., ge=1)

    @field_validator("locker_slot")
    @classmethod
    def _slot_within_ceiling(cls, value: int) -> int:
        """Enforce the dynamic ``max_locker_slot()`` ceiling."""
        return _check_locker_slot(value)


class DashboardSlotBody(BaseModel):
    """Dashboard change of the physical locker slot on one locker PM."""

    pm_number: str = Field(..., min_length=1, max_length=50)
    locker_slot: int = Field(..., ge=1)

    @field_validator("locker_slot")
    @classmethod
    def _slot_within_ceiling(cls, value: int) -> int:
        """Enforce the dynamic ``max_locker_slot()`` ceiling."""
        return _check_locker_slot(value)


class KioskDisplayBody(BaseModel):
    """Kiosk heartbeat of the screen currently shown on the Riverdi."""

    screen: str = Field(..., min_length=1, max_length=64)


class OwnerEditBody(BaseModel):
    """Dashboard owner change for one catalog or locker PM."""

    pm_number: str = Field(..., min_length=1, max_length=50)
    owner: str = Field("", max_length=100)


class SetOwnerRequest(BaseModel):
    """Admin change of the borrower / owner on an existing locker device."""

    owner: str = Field("", max_length=100)


class TagActionBody(BaseModel):
    """Dashboard 5-tap overlay: unbind or arm-bind one locker PM."""

    pm_number: str = Field(..., min_length=1, max_length=50)


class UserRenameBody(BaseModel):
    """Dashboard rename of one registered user — name only, nothing else."""

    model_config = {"extra": "forbid"}

    # Length is enforced after trimming in the service.
    display_name: str


class UserRoleBody(BaseModel):
    """Dashboard role change — the role string is the only updatable field."""

    model_config = {"extra": "forbid"}

    role: UserRole


class UserRegisterBody(BaseModel):
    """Dashboard user add — name only; the card is enrolled by the tap."""

    model_config = {"extra": "forbid"}

    # Length is enforced after trimming in the service.
    display_name: str


class UserDeleteBody(BaseModel):
    """Optional body for permanent user deletion."""

    model_config = {"extra": "forbid"}

    reassign_to_user_id: int | None = None
