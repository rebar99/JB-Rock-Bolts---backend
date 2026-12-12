import base64
from datetime import date, datetime
from pathlib import Path
import re
import struct
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import (
    StoreReportMonthlyVerification,
    StoreReportSignatory,
    StoreReportVerificationDateAudit,
    StoreReportVerificationDateConfig,
    User,
)
from app.routers.store_purchase import store_user
from app.routers.upload_helpers import read_upload_bytes, save_upload_bytes
from app.utils.auth import is_super_admin_user, require_super_admin

router = APIRouter(prefix="/api/store-purchase", tags=["Store Report Signatures & Verification"])

MONTH_KEY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _validate_month_key(month_key: Optional[str]) -> str:
    if not month_key or not month_key.strip():
        return date.today().strftime("%Y-%m")
    mk = month_key.strip()
    if not MONTH_KEY_RE.match(mk):
        raise HTTPException(status_code=422, detail="Invalid month format. Expected YYYY-MM.")
    return mk


def ensure_default_signatories(db: Session):
    """Ensure the 3 standard signatory roles exist if no signatories are configured yet."""
    if db.query(StoreReportSignatory).count() == 0:
        defaults = [
            StoreReportSignatory(user_id=None, employee_name="", designation="Stores Officer", sequence=1, is_active=True),
            StoreReportSignatory(user_id=None, employee_name="", designation="Factory Manager", sequence=2, is_active=True),
            StoreReportSignatory(user_id=None, employee_name="", designation="D GM", sequence=3, is_active=True),
        ]
        db.add_all(defaults)
        db.commit()


def get_or_create_date_config(db: Session) -> StoreReportVerificationDateConfig:
    cfg = db.query(StoreReportVerificationDateConfig).order_by(StoreReportVerificationDateConfig.id.asc()).first()
    if not cfg:
        cfg = StoreReportVerificationDateConfig(start_day=1, end_day=6)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def resolve_upload_file_path(url: Optional[str]) -> Optional[Path]:
    """Resolve a /uploads/... URL safely to a local file path."""
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip().lstrip("/")
    if not cleaned:
        return None
    # Search common upload roots used by backend
    backend_root = Path(__file__).resolve().parents[2]
    workspace_root = backend_root.parent
    for root in (backend_root, workspace_root):
        candidate = (root / cleaned).resolve()
        if candidate.is_file() and str(candidate).startswith(str(root.resolve())):
            return candidate
    return None


def _get_image_dimensions(img_bytes: bytes) -> tuple[int, int, str]:
    """Extract (width, height, format) from PNG or JPEG bytes without requiring Pillow."""
    # PNG
    if len(img_bytes) >= 24 and img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", img_bytes[16:24])
        return w, h, "png"
    # JPEG
    if len(img_bytes) >= 4 and img_bytes[:2] == b"\xff\xd8":
        i = 2
        length = len(img_bytes)
        while i < length - 9:
            if img_bytes[i] != 0xFF:
                i += 1
                continue
            marker = img_bytes[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", img_bytes[i + 5 : i + 9])
                return w, h, "jpeg"
            if marker in (0xD8, 0xD9):
                i += 2
            else:
                seg_len = struct.unpack(">H", img_bytes[i + 2 : i + 4])[0]
                i += 2 + seg_len
        return 140, 50, "jpeg"
    return 140, 50, "png"


def load_signature_bytes_and_meta(signature_url: Optional[str]) -> Optional[tuple[bytes, int, int, str]]:
    path = resolve_upload_file_path(signature_url)
    if not path:
        return None
    try:
        raw = path.read_bytes()
        w, h, fmt = _get_image_dimensions(raw)
        return raw, w, h, fmt
    except Exception:
        return None


def signature_to_data_uri(signature_url: Optional[str]) -> Optional[str]:
    loaded = load_signature_bytes_and_meta(signature_url)
    if not loaded:
        return None
    raw, _, _, fmt = loaded
    mime = "image/jpeg" if fmt in ("jpg", "jpeg") else "image/png"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _effective_window(sig: StoreReportSignatory, cfg: StoreReportVerificationDateConfig) -> tuple[int, int, bool]:
    if sig.verify_start_day is not None and sig.verify_end_day is not None:
        return sig.verify_start_day, sig.verify_end_day, True
    return cfg.start_day, cfg.end_day, False


def build_verification_status(
    db: Session,
    month_key: str,
    current_user: Optional[User] = None,
    include_inactive: bool = False,
) -> dict:
    """Compute month-wise independent verification status for every configured signatory.

    CRITICAL: signature_url is only populated when THAT signatory's user_id has
    an active verification record for the exact requested month_key.
    """
    mk = _validate_month_key(month_key)
    ensure_default_signatories(db)
    cfg = get_or_create_date_config(db)
    today = date.today()
    today_day = today.day
    is_window_open = cfg.start_day <= today_day <= cfg.end_day

    sig_query = db.query(StoreReportSignatory)
    if not include_inactive:
        sig_query = sig_query.filter(StoreReportSignatory.is_active.is_(True))
    signatories = sig_query.order_by(StoreReportSignatory.sequence.asc(), StoreReportSignatory.id.asc()).all()

    verifications = (
        db.query(StoreReportMonthlyVerification)
        .filter(StoreReportMonthlyVerification.month_key == mk)
        .all()
    )
    verify_by_user = {v.user_id: v for v in verifications}

    sig_payload = []
    current_user_id = current_user.id if current_user else None
    is_current_user_signatory = False
    current_user_verified = False
    user_eff_start, user_eff_end, user_is_custom = cfg.start_day, cfg.end_day, False
    user_window_open = is_window_open

    for sig in signatories:
        v = verify_by_user.get(sig.user_id) if sig.user_id is not None else None
        is_verified = v is not None
        eff_start, eff_end, is_custom = _effective_window(sig, cfg)
        sig_window_open = eff_start <= today_day <= eff_end
        if current_user_id is not None and sig.user_id is not None and sig.user_id == current_user_id and sig.is_active:
            is_current_user_signatory = True
            current_user_verified = is_verified
            user_eff_start, user_eff_end, user_is_custom = eff_start, eff_end, is_custom
            user_window_open = sig_window_open

        sig_payload.append(
            {
                "id": sig.id,
                "user_id": sig.user_id,
                "employee_name": sig.employee_name,
                "designation": sig.designation,
                "sequence": sig.sequence,
                "is_active": sig.is_active,
                "verify_start_day": sig.verify_start_day,
                "verify_end_day": sig.verify_end_day,
                "effective_start_day": eff_start,
                "effective_end_day": eff_end,
                "is_custom_window": is_custom,
                "is_window_open": sig_window_open,
                "is_verified": is_verified,
                "verified_at": v.verified_at.isoformat() if (v and v.verified_at) else None,
                "verified_by_name": v.user_name if v else None,
                # Strict gate: NEVER expose signature_url or data URI unless this user_id verified this month_key
                "signature_url": sig.signature_url if is_verified else None,
                "signature_data_uri": signature_to_data_uri(sig.signature_url) if (is_verified and sig.signature_url) else None,
            }
        )

    can_verify = False
    verify_lock_reason = None
    if current_user is None:
        verify_lock_reason = "Login required to verify."
    elif not is_current_user_signatory:
        verify_lock_reason = "Only configured active signatories can verify this report."
    elif current_user_verified:
        verify_lock_reason = f"You have already verified this report for {mk}."
    elif not user_window_open:
        verify_lock_reason = (
            f"Verification window is closed for your ID. Your verification window is day {user_eff_start} "
            f"to day {user_eff_end} of every month (today is day {today_day})."
        )
    else:
        can_verify = True

    history = [
        {
            "id": v.id,
            "month_key": v.month_key,
            "user_id": v.user_id,
            "user_name": v.user_name,
            "designation": v.designation,
            "verified_at": v.verified_at.isoformat() if v.verified_at else None,
        }
        for v in sorted(verifications, key=lambda x: x.verified_at or datetime.min, reverse=True)
    ]

    return {
        "month_key": mk,
        "date_config": {
            "start_day": cfg.start_day,
            "end_day": cfg.end_day,
            "updated_by_name": cfg.updated_by_name,
            "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
        },
        "today": today.isoformat(),
        "today_day": today_day,
        "is_window_open": user_window_open,
        "effective_window": {
            "start_day": user_eff_start,
            "end_day": user_eff_end,
            "is_custom": user_is_custom,
            "is_window_open": user_window_open,
        },
        "current_user_id": current_user_id,
        "is_current_user_signatory": is_current_user_signatory,
        "current_user_verified": current_user_verified,
        "can_verify": can_verify,
        "verify_lock_reason": verify_lock_reason,
        "signatories": sig_payload,
        "verifications": history,
    }


# ── Pydantic Payloads ──────────────────────────────────────────────────────────

class SignatoryCreatePayload(BaseModel):
    user_id: int
    employee_name: Optional[str] = None
    designation: str = Field(..., min_length=1, max_length=200)
    sequence: int = Field(default=1, ge=1, le=999)
    is_active: bool = True


class SignatoryUpdatePayload(BaseModel):
    user_id: Optional[int] = None
    clear_user: bool = False
    employee_name: Optional[str] = None
    designation: Optional[str] = Field(default=None, min_length=1, max_length=200)
    sequence: Optional[int] = Field(default=None, ge=1, le=999)
    is_active: Optional[bool] = None
    verify_start_day: Optional[int] = Field(default=None, ge=1, le=31)
    verify_end_day: Optional[int] = Field(default=None, ge=1, le=31)
    clear_verify_dates: bool = False


class VerificationDateConfigPayload(BaseModel):
    start_day: int = Field(..., ge=1, le=31)
    end_day: int = Field(..., ge=1, le=31)


class VerifyReportPayload(BaseModel):
    month_key: str


# ── Super Admin: Signatory Configuration Endpoints ─────────────────────────────

@router.get("/reports/group-wise-stock/signatories")
def list_report_signatories(
    _: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    ensure_default_signatories(db)
    rows = (
        db.query(StoreReportSignatory)
        .order_by(StoreReportSignatory.sequence.asc(), StoreReportSignatory.id.asc())
        .all()
    )
    return [
        {
            "id": r.id,
            "user_id": r.user_id,
            "employee_name": r.employee_name,
            "designation": r.designation,
            "signature_url": r.signature_url,
            "signature_data_uri": signature_to_data_uri(r.signature_url) if r.signature_url else None,
            "sequence": r.sequence,
            "is_active": r.is_active,
            "verify_start_day": r.verify_start_day,
            "verify_end_day": r.verify_end_day,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]


@router.post("/reports/group-wise-stock/signatories")
def create_report_signatory(
    payload: SignatoryCreatePayload,
    admin: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    target_user = db.get(User, payload.user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="Selected user not found.")

    existing = (
        db.query(StoreReportSignatory)
        .filter(StoreReportSignatory.user_id == payload.user_id)
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="This User ID is already configured as a signatory.")

    emp_name = (payload.employee_name or "").strip() or (target_user.name or "").strip() or f"User #{target_user.id}"
    row = StoreReportSignatory(
        user_id=payload.user_id,
        employee_name=emp_name,
        designation=payload.designation.strip(),
        sequence=payload.sequence,
        is_active=payload.is_active,
        created_by_id=admin.id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "user_id": row.user_id,
        "employee_name": row.employee_name,
        "designation": row.designation,
        "signature_url": row.signature_url,
        "sequence": row.sequence,
        "is_active": row.is_active,
    }


@router.put("/reports/group-wise-stock/signatories/{sig_id}")
def update_report_signatory(
    sig_id: int,
    payload: SignatoryUpdatePayload,
    admin: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    row = db.get(StoreReportSignatory, sig_id)
    if not row:
        raise HTTPException(status_code=404, detail="Signatory configuration not found.")

    if payload.clear_user:
        row.user_id = None
        row.employee_name = ""
    elif payload.user_id is not None and payload.user_id != row.user_id:
        target_user = db.get(User, payload.user_id)
        if not target_user:
            raise HTTPException(status_code=404, detail="Selected user not found.")
        conflict = (
            db.query(StoreReportSignatory)
            .filter(StoreReportSignatory.user_id == payload.user_id, StoreReportSignatory.id != sig_id)
            .first()
        )
        if conflict:
            raise HTTPException(status_code=409, detail="This User ID is already assigned to another signatory.")
        row.user_id = payload.user_id
        row.employee_name = (target_user.name or "").strip() or f"User #{target_user.id}"

    if payload.employee_name is not None and payload.employee_name.strip():
        row.employee_name = payload.employee_name.strip()
    if payload.designation is not None:
        row.designation = payload.designation.strip()
    if payload.sequence is not None:
        row.sequence = payload.sequence
    if payload.is_active is not None:
        row.is_active = payload.is_active

    cfg = get_or_create_date_config(db)
    old_eff_start, old_eff_end, _ = _effective_window(row, cfg)
    date_changed = False
    if payload.clear_verify_dates:
        if row.verify_start_day is not None or row.verify_end_day is not None:
            row.verify_start_day = None
            row.verify_end_day = None
            date_changed = True
    elif payload.verify_start_day is not None or payload.verify_end_day is not None:
        new_s = payload.verify_start_day if payload.verify_start_day is not None else old_eff_start
        new_e = payload.verify_end_day if payload.verify_end_day is not None else old_eff_end
        if new_s < 1 or new_s > 31 or new_e < 1 or new_e > 31:
            raise HTTPException(status_code=422, detail="Verification days must be between 1 and 31.")
        if new_s > new_e:
            raise HTTPException(status_code=422, detail="Verification Start Date cannot be after End Date.")
        if row.verify_start_day != new_s or row.verify_end_day != new_e:
            row.verify_start_day = new_s
            row.verify_end_day = new_e
            date_changed = True

    if date_changed:
        new_eff_start, new_eff_end, _ = _effective_window(row, cfg)
        label = f"{row.designation} ({row.employee_name})" if row.employee_name else row.designation
        db.add(
            StoreReportVerificationDateAudit(
                admin_user_id=admin.id,
                admin_user_name=admin.name or f"Admin #{admin.id}",
                target_signatory_id=row.id,
                target_label=label,
                old_start_day=old_eff_start,
                old_end_day=old_eff_end,
                new_start_day=new_eff_start,
                new_end_day=new_eff_end,
                changed_at=datetime.now(),
            )
        )

    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "user_id": row.user_id,
        "employee_name": row.employee_name,
        "designation": row.designation,
        "signature_url": row.signature_url,
        "sequence": row.sequence,
        "is_active": row.is_active,
        "verify_start_day": row.verify_start_day,
        "verify_end_day": row.verify_end_day,
    }


@router.post("/reports/group-wise-stock/signatories/{sig_id}/signature")
async def upload_report_signatory_image(
    sig_id: int,
    file: UploadFile = File(...),
    _: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    row = db.get(StoreReportSignatory, sig_id)
    if not row:
        raise HTTPException(status_code=404, detail="Signatory configuration not found.")

    content_bytes = await read_upload_bytes(file)
    file_url = save_upload_bytes(content_bytes, file.filename, "store-report-signatures")
    row.signature_url = file_url
    db.commit()
    db.refresh(row)
    return {"id": row.id, "signature_url": row.signature_url}


@router.delete("/reports/group-wise-stock/signatories/{sig_id}")
def delete_report_signatory(
    sig_id: int,
    _: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    row = db.get(StoreReportSignatory, sig_id)
    if not row:
        raise HTTPException(status_code=404, detail="Signatory configuration not found.")
    # Historical verification records are intentionally preserved
    db.delete(row)
    db.commit()
    return {"deleted": True, "id": sig_id}


# ── Super Admin: Monthly Verification Date Configuration & Audit ───────────────

@router.get("/reports/group-wise-stock/verification-config")
def get_verification_date_config(
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    cfg = get_or_create_date_config(db)
    audit_logs = []
    if is_super_admin_user(user):
        logs = (
            db.query(StoreReportVerificationDateAudit)
            .order_by(StoreReportVerificationDateAudit.changed_at.desc(), StoreReportVerificationDateAudit.id.desc())
            .limit(100)
            .all()
        )
        audit_logs = [
            {
                "id": a.id,
                "admin_user_id": a.admin_user_id,
                "admin_user_name": a.admin_user_name,
                "target_signatory_id": a.target_signatory_id,
                "target_label": a.target_label or "Global Default",
                "old_start_day": a.old_start_day,
                "old_end_day": a.old_end_day,
                "new_start_day": a.new_start_day,
                "new_end_day": a.new_end_day,
                "changed_at": a.changed_at.isoformat() if a.changed_at else None,
            }
            for a in logs
        ]

    return {
        "start_day": cfg.start_day,
        "end_day": cfg.end_day,
        "updated_by_name": cfg.updated_by_name,
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
        "audit_logs": audit_logs,
    }


@router.put("/reports/group-wise-stock/verification-config")
def update_verification_date_config(
    payload: VerificationDateConfigPayload,
    admin: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    if payload.start_day < 1 or payload.start_day > 31 or payload.end_day < 1 or payload.end_day > 31:
        raise HTTPException(status_code=422, detail="Verification days must be between 1 and 31.")
    if payload.start_day > payload.end_day:
        raise HTTPException(status_code=422, detail="Verification Start Date cannot be after End Date.")

    cfg = get_or_create_date_config(db)
    old_start, old_end = cfg.start_day, cfg.end_day

    if old_start != payload.start_day or old_end != payload.end_day:
        cfg.start_day = payload.start_day
        cfg.end_day = payload.end_day
        cfg.updated_by_id = admin.id
        cfg.updated_by_name = admin.name or f"Admin #{admin.id}"
        cfg.updated_at = datetime.now()

        audit = StoreReportVerificationDateAudit(
            admin_user_id=admin.id,
            admin_user_name=admin.name or f"Admin #{admin.id}",
            target_signatory_id=None,
            target_label="Global Default",
            old_start_day=old_start,
            old_end_day=old_end,
            new_start_day=payload.start_day,
            new_end_day=payload.end_day,
            changed_at=datetime.now(),
        )
        db.add(audit)
        db.commit()
        db.refresh(cfg)

    return get_verification_date_config(user=admin, db=db)


# ── Monthly Verification Status & Verify Action ────────────────────────────────

@router.get("/reports/group-wise-stock/verification-status")
def get_verification_status(
    month: Optional[str] = Query(default=None),
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    return build_verification_status(db, month_key=_validate_month_key(month), current_user=user)


@router.post("/reports/group-wise-stock/verify")
def verify_group_wise_stock_month(
    payload: VerifyReportPayload,
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    mk = _validate_month_key(payload.month_key)
    cfg = get_or_create_date_config(db)
    today_day = date.today().day

    sig = (
        db.query(StoreReportSignatory)
        .filter(
            StoreReportSignatory.user_id == user.id,
            StoreReportSignatory.is_active.is_(True),
        )
        .first()
    )
    if not sig:
        raise HTTPException(
            status_code=403,
            detail="You are not configured as an active signatory for the Group Wise Stock Report.",
        )

    eff_start, eff_end, _ = _effective_window(sig, cfg)
    if not (eff_start <= today_day <= eff_end):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Verification is locked for your ID. Your verification window is day {eff_start} "
                f"to day {eff_end} of every month (today is day {today_day})."
            ),
        )

    existing = (
        db.query(StoreReportMonthlyVerification)
        .filter(
            StoreReportMonthlyVerification.month_key == mk,
            StoreReportMonthlyVerification.user_id == user.id,
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"You have already verified the Group Wise Stock Report for {mk}.",
        )

    record = StoreReportMonthlyVerification(
        month_key=mk,
        user_id=user.id,
        user_name=user.name or sig.employee_name,
        designation=sig.designation,
        verified_at=datetime.now(),
    )
    db.add(record)
    db.commit()

    return build_verification_status(db, month_key=mk, current_user=user)


@router.get("/reports/group-wise-stock/verification-history")
def get_verification_history(
    month: Optional[str] = Query(default=None),
    _: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    q = db.query(StoreReportMonthlyVerification)
    if month and month.strip():
        q = q.filter(StoreReportMonthlyVerification.month_key == _validate_month_key(month))
    rows = q.order_by(StoreReportMonthlyVerification.verified_at.desc(), StoreReportMonthlyVerification.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "month_key": r.month_key,
            "user_id": r.user_id,
            "user_name": r.user_name,
            "designation": r.designation,
            "verified_at": r.verified_at.isoformat() if r.verified_at else None,
        }
        for r in rows
    ]
