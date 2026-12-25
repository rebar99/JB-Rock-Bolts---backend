import json
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models.models import (
    StoreWOSequenceConfig,
    StoreWorkOrder,
    StoreWorkOrderActivity,
    StoreWorkOrderApproval,
    StoreWorkOrderLine,
    User,
    WOApprovalLevel,
    WOApprovalLevelApprover,
    WOPreparedBySignature,
)
from app.routers.upload_helpers import save_upload_bytes
from app.utils.auth import (
    application_role,
    get_current_user,
    is_super_admin_user,
    require_application_access,
    require_super_admin,
)

router = APIRouter(prefix="/api/store-purchase", tags=["Store Work Orders"])

def store_user(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return require_application_access(current_user, db, "store_purchase")


def store_admin(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return require_application_access(current_user, db, "store_purchase", admin=True)


class WorkOrderLinePayload(BaseModel):
    description: str
    quantity: float | None = None
    rate: float | None = None
    amount: float = Field(default=0, ge=0)
    gst_rate: float = Field(default=0, ge=0, le=100)


class WorkOrderPayload(BaseModel):
    order_number: str | None = None
    title: str = "HYDRA WORK ORDER"
    company: str = "RE-Bar Couplers India Private Limited"
    wo_date: date | None = None
    vendor_name: str
    vendor_contact: str | None = None
    vendor_address: str | None = None
    vendor_gst: str | None = "N/A"
    quotation_ref: str | None = None
    hydra_capacity: str | None = None
    vehicle_reg_no: str | None = None
    operator_name: str | None = None
    scope: str | None = None
    work_location: str | None = None
    work_start_date: date | None = None
    completion_date: date | None = None
    completion_periods: str | None = None
    payment_terms: str | None = "Monthly"
    gst_rate: float = Field(default=0, ge=0, le=100)
    freight_charges: float = Field(default=0, ge=0)
    terms_conditions: list[str] = Field(default_factory=list)
    items: list[WorkOrderLinePayload] = Field(default_factory=list)


class WOApprovalLevelPayload(BaseModel):
    name: str
    min_amount: float = Field(default=0, ge=0)
    max_amount: float | None = Field(default=None, ge=0)
    approver_ids: list[int] = Field(default_factory=list)
    approval_rule: str = "any"
    is_enabled: bool = True


class WOApprovalActionPayload(BaseModel):
    action: str
    rejection_reason: str | None = None
    remarks: str | None = None


class WOShortClosePayload(BaseModel):
    reason: str


class WOSequenceConfigPayload(BaseModel):
    company: str
    prefix: str = ""
    next_number: int = Field(default=1, ge=1)


class WOSignatureUserAssignPayload(BaseModel):
    user_id: Optional[int] = None


def _can_edit_work_order(wo: StoreWorkOrder, user: User, db: Session) -> bool:
    if application_role(user, db, "store_purchase") == "admin" or is_super_admin_user(user):
        return True
    if not (wo.status or "").startswith("Rejected") and wo.status != "Pending Approval":
        return False
    if wo.created_by_user_id is not None and int(wo.created_by_user_id) == int(user.id):
        return True
    if wo.created_by_user_id is None and wo.created_by and user.name:
        return wo.created_by.strip().lower() == user.name.strip().lower()
    return False


def _matching_wo_levels(amount: float, db: Session) -> list[WOApprovalLevel]:
    levels = (
        db.query(WOApprovalLevel)
        .options(selectinload(WOApprovalLevel.approvers))
        .filter(WOApprovalLevel.is_enabled == True)
        .order_by(WOApprovalLevel.min_amount, WOApprovalLevel.id)
        .all()
    )
    matched = []
    for lv in levels:
        if amount >= (lv.min_amount or 0) and (lv.max_amount is None or amount <= lv.max_amount):
            matched.append(lv)
    return matched


def _assign_wo_approvals(wo: StoreWorkOrder, db: Session) -> None:
    matched = _matching_wo_levels(wo.total_amount or 0, db)
    if not matched:
        wo.status = "Approved"
        return

    wo.status = "Pending Approval"
    level = matched[0]

    # Prefer named 2-stage Checked By -> Approved By if configured
    if level.checked_by_user_id:
        checked_user = db.get(User, level.checked_by_user_id)
        approved_user = db.get(User, level.approved_by_user_id) if level.approved_by_user_id else None
        db.add(
            StoreWorkOrderApproval(
                work_order_id=wo.id,
                level_id=level.id,
                level_name=level.name,
                level_order=1,
                approval_rule="any",
                approver_id=level.checked_by_user_id,
                approver_name=checked_user.name if checked_user else None,
                workflow_role="checked_by",
                signature_url=level.checked_by_signature_url,
                next_approver_id=level.approved_by_user_id,
                next_approver_name=approved_user.name if approved_user else None,
                next_signature_url=level.approved_by_signature_url,
                approval_cycle=wo.approval_cycle,
            )
        )
        return

    # Otherwise use level's approvers list
    approver_ids = [a.user_id for a in level.approvers]
    if not approver_ids:
        wo.status = "Approved"
        return

    users = {u.id: u.name for u in db.query(User).filter(User.id.in_(approver_ids)).all()}
    for uid in approver_ids:
        db.add(
            StoreWorkOrderApproval(
                work_order_id=wo.id,
                level_id=level.id,
                level_name=level.name,
                level_order=1,
                approval_rule=level.approval_rule or "any",
                approver_id=uid,
                approver_name=users.get(uid),
                workflow_role="approver",
                approval_cycle=wo.approval_cycle,
            )
        )


def _valid_wo_sig_url(*candidates):
    from pathlib import Path
    for url in candidates:
        if not url:
            continue
        rel = str(url).replace("/api/", "").lstrip("/")
        if rel.startswith("uploads/") and Path(rel).exists():
            return url
    return None


def _wo_signature_config(wo: StoreWorkOrder, db: Session) -> dict:
    prepared_rows = db.query(WOPreparedBySignature).order_by(WOPreparedBySignature.display_order, WOPreparedBySignature.id).all()
    prepared_by_list = [
        {"id": r.id, "user_id": r.user_id, "user_name": r.user_name, "signature_url": _valid_wo_sig_url(r.signature_url)}
        for r in prepared_rows
    ]
    cycle_rows = [a for a in (wo.approvals or []) if int(a.approval_cycle or 1) == int(wo.approval_cycle or 1)]
    s1 = next((a for a in cycle_rows if a.level_order == 1 or a.workflow_role == "checked_by"), None)
    s2 = next((a for a in cycle_rows if a.level_order == 2 or a.workflow_role == "approved_by"), None)

    level = db.get(WOApprovalLevel, s1.level_id) if (s1 and s1.level_id) else None
    if not level and s2 and s2.level_id:
        level = db.get(WOApprovalLevel, s2.level_id)

    checked_by = None
    if s1:
        checked_by = {
            "user_id": s1.approver_id,
            "user_name": s1.approver_name,
            "signature_url": _valid_wo_sig_url(s1.signature_url, level.checked_by_signature_url if level else None),
            "approved": s1.action == "Approved",
            "action_at": s1.action_at.isoformat() if s1.action_at else None,
        }
    approved_by = None
    if s2:
        approved_by = {
            "user_id": s2.approver_id,
            "user_name": s2.approver_name,
            "signature_url": _valid_wo_sig_url(s2.signature_url, level.approved_by_signature_url if level else None),
            "approved": s2.action == "Approved",
            "action_at": s2.action_at.isoformat() if s2.action_at else None,
        }
    elif s1 and s1.next_approver_id:
        approved_by = {
            "user_id": s1.next_approver_id,
            "user_name": s1.next_approver_name,
            "signature_url": _valid_wo_sig_url(s1.next_signature_url, level.approved_by_signature_url if level else None),
            "approved": False,
            "action_at": None,
        }

    return {
        "prepared_by_list": prepared_by_list,
        "checked_by": checked_by,
        "approved_by": approved_by,
    }


def _serialize_wo(wo: StoreWorkOrder, db: Session) -> dict:
    try:
        terms = json.loads(wo.terms_conditions) if wo.terms_conditions else []
        if not isinstance(terms, list):
            terms = []
    except Exception:
        terms = []

    return {
        "id": wo.id,
        "order_number": wo.order_number,
        "title": wo.title,
        "company": wo.company,
        "wo_date": wo.wo_date.isoformat() if wo.wo_date else None,
        "vendor_name": wo.vendor_name,
        "vendor_contact": wo.vendor_contact,
        "vendor_address": wo.vendor_address,
        "vendor_gst": wo.vendor_gst,
        "quotation_ref": getattr(wo, "quotation_ref", None),
        "hydra_capacity": wo.hydra_capacity,
        "vehicle_reg_no": wo.vehicle_reg_no,
        "operator_name": wo.operator_name,
        "scope": getattr(wo, "scope", None),
        "work_location": wo.work_location,
        "work_start_date": wo.work_start_date.isoformat() if wo.work_start_date else None,
        "completion_date": wo.completion_date.isoformat() if wo.completion_date else None,
        "completion_periods": getattr(wo, "completion_periods", None),
        "payment_terms": wo.payment_terms,
        "basic_amount": wo.basic_amount,
        "gst_rate": wo.gst_rate,
        "gst_amount": wo.gst_amount,
        "freight_charges": getattr(wo, "freight_charges", 0) or 0,
        "total_amount": wo.total_amount,
        "terms_conditions": terms,
        "status": wo.status,
        "approval_cycle": wo.approval_cycle,
        "short_closed": bool(getattr(wo, "short_closed", False)),
        "short_closed_at": wo.short_closed_at.isoformat() if getattr(wo, "short_closed_at", None) else None,
        "short_closed_by": getattr(wo, "short_closed_by", None),
        "short_closed_reason": getattr(wo, "short_closed_reason", None),
        "bill_file_url": getattr(wo, "bill_file_url", None),
        "created_at": wo.created_at.isoformat() if wo.created_at else None,
        "created_by": wo.created_by,
        "created_by_user_id": wo.created_by_user_id,
        "items": [
            {
                "id": line.id,
                "line_number": line.line_number,
                "description": line.description,
                "quantity": line.quantity,
                "rate": line.rate,
                "amount": line.amount,
                "gst_rate": getattr(line, "gst_rate", 0) or 0,
                "gst_amount": getattr(line, "gst_amount", 0) or 0,
                "total_amount": getattr(line, "total_amount", 0) or line.amount,
            }
            for line in (wo.line_items or [])
        ],
        "approval_history": [
            {
                "id": a.id,
                "level_id": a.level_id,
                "level_name": a.level_name,
                "level_order": a.level_order,
                "approval_rule": a.approval_rule,
                "approver_id": a.approver_id,
                "approver_name": a.approver_name,
                "action": a.action,
                "action_at": a.action_at.isoformat() if a.action_at else None,
                "rejection_reason": a.rejection_reason,
                "remarks": a.remarks,
                "workflow_role": a.workflow_role,
                "signature_url": a.signature_url,
                "next_approver_id": a.next_approver_id,
                "next_approver_name": a.next_approver_name,
                "approval_cycle": a.approval_cycle,
            }
            for a in (wo.approvals or [])
        ],
        "activities": [
            {
                "id": act.id,
                "action": act.action,
                "details": act.details,
                "performed_by": act.performed_by,
                "created_at": act.created_at.isoformat() if act.created_at else None,
            }
            for act in (wo.activities or [])
        ],
        "signature_config": _wo_signature_config(wo, db),
    }


def _wo_level_response(level: WOApprovalLevel) -> dict:
    return {
        "id": level.id,
        "name": level.name,
        "min_amount": level.min_amount,
        "max_amount": level.max_amount,
        "approval_rule": level.approval_rule,
        "is_enabled": level.is_enabled,
        "checked_by_user_id": level.checked_by_user_id,
        "checked_by_name": level.checked_by_user.name if level.checked_by_user else None,
        "checked_by_signature_url": level.checked_by_signature_url,
        "approved_by_user_id": level.approved_by_user_id,
        "approved_by_name": level.approved_by_user.name if level.approved_by_user else None,
        "approved_by_signature_url": level.approved_by_signature_url,
        "approvers": [
            {"id": a.user.id, "name": a.user.name, "email": a.user.email}
            for a in (level.approvers or [])
            if a.user
        ],
    }


# ── Sequence Config ──────────────────────────────────────────────────────────

@router.get("/wo-sequence-config")
def get_wo_sequence_configs(_: User = Depends(store_user), db: Session = Depends(get_db)):
    rows = db.query(StoreWOSequenceConfig).order_by(StoreWOSequenceConfig.company).all()
    return [
        {"id": r.id, "company": r.company, "prefix": r.prefix, "next_number": r.next_number}
        for r in rows
    ]


@router.post("/wo-sequence-config")
def save_wo_sequence_config(payload: WOSequenceConfigPayload, user: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    row = db.query(StoreWOSequenceConfig).filter_by(company=payload.company.strip()).first()
    if not row:
        row = StoreWOSequenceConfig(company=payload.company.strip())
        db.add(row)
    row.prefix = payload.prefix.strip()
    row.next_number = payload.next_number
    row.updated_by = user.name
    db.commit()
    db.refresh(row)
    return {"id": row.id, "company": row.company, "prefix": row.prefix, "next_number": row.next_number}


# ── WO Approval Settings (Separate from PO) ──────────────────────────────────

@router.get("/wo-approval-settings")
def get_wo_approval_settings(_: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    levels = (
        db.query(WOApprovalLevel)
        .options(
            selectinload(WOApprovalLevel.approvers).selectinload(WOApprovalLevelApprover.user),
            selectinload(WOApprovalLevel.checked_by_user),
            selectinload(WOApprovalLevel.approved_by_user),
        )
        .order_by(WOApprovalLevel.min_amount, WOApprovalLevel.id)
        .all()
    )
    users = db.query(User).filter(User.is_active == True).order_by(User.name).all()
    return {
        "levels": [_wo_level_response(lv) for lv in levels],
        "users": [{"id": u.id, "name": u.name, "email": u.email} for u in users],
    }


@router.post("/wo-approval-settings/levels")
def create_wo_approval_level(payload: WOApprovalLevelPayload, _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    if payload.approval_rule not in {"any", "all"}:
        raise HTTPException(status_code=422, detail="Approval rule must be 'any' or 'all'.")
    if payload.max_amount is not None and payload.max_amount < payload.min_amount:
        raise HTTPException(status_code=422, detail="Maximum amount must be >= minimum amount.")
    users = db.query(User).filter(User.id.in_(set(payload.approver_ids)), User.is_active == True).all() if payload.approver_ids else []
    if len(users) != len(set(payload.approver_ids)):
        raise HTTPException(status_code=422, detail="Every selected approver must be an active user.")

    level = WOApprovalLevel(
        name=payload.name.strip(),
        min_amount=payload.min_amount,
        max_amount=payload.max_amount,
        approval_rule=payload.approval_rule,
        is_enabled=payload.is_enabled,
    )
    db.add(level)
    db.flush()
    for uid in set(payload.approver_ids):
        db.add(WOApprovalLevelApprover(level_id=level.id, user_id=uid))
    db.commit()
    db.refresh(level)
    return _wo_level_response(level)


@router.put("/wo-approval-settings/levels/{level_id}")
def update_wo_approval_level(level_id: int, payload: WOApprovalLevelPayload, _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    level = db.get(WOApprovalLevel, level_id)
    if not level:
        raise HTTPException(status_code=404, detail="WO approval level not found.")
    if payload.approval_rule not in {"any", "all"}:
        raise HTTPException(status_code=422, detail="Approval rule must be 'any' or 'all'.")
    if payload.max_amount is not None and payload.max_amount < payload.min_amount:
        raise HTTPException(status_code=422, detail="Maximum amount must be >= minimum amount.")

    level.name = payload.name.strip()
    level.min_amount = payload.min_amount
    level.max_amount = payload.max_amount
    level.approval_rule = payload.approval_rule
    level.is_enabled = payload.is_enabled

    db.query(WOApprovalLevelApprover).filter_by(level_id=level.id).delete()
    for uid in set(payload.approver_ids):
        db.add(WOApprovalLevelApprover(level_id=level.id, user_id=uid))
    db.commit()
    db.refresh(level)
    return _wo_level_response(level)


@router.delete("/wo-approval-settings/levels/{level_id}")
def delete_wo_approval_level(level_id: int, _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    level = db.get(WOApprovalLevel, level_id)
    if not level:
        raise HTTPException(status_code=404, detail="WO approval level not found.")
    db.delete(level)
    db.commit()
    return {"ok": True}


# ── WO Signature Config (Separate from PO) ───────────────────────────────────

@router.get("/wo-signature-config")
def get_wo_signature_config(_: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    prepared = db.query(WOPreparedBySignature).order_by(WOPreparedBySignature.display_order, WOPreparedBySignature.id).all()
    levels = (
        db.query(WOApprovalLevel)
        .options(selectinload(WOApprovalLevel.checked_by_user), selectinload(WOApprovalLevel.approved_by_user))
        .order_by(WOApprovalLevel.min_amount, WOApprovalLevel.id)
        .all()
    )
    users = db.query(User).filter(User.is_active == True).order_by(User.name).all()
    return {
        "prepared_by_list": [
            {"id": p.id, "user_id": p.user_id, "user_name": p.user_name, "signature_url": p.signature_url}
            for p in prepared
        ],
        "levels": [_wo_level_response(lv) for lv in levels],
        "users": [{"id": u.id, "name": u.name, "email": u.email} for u in users],
    }


@router.post("/wo-signature-config/prepared-by/add")
def add_wo_prepared_by(payload: WOSignatureUserAssignPayload, current: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    if not payload.user_id:
        raise HTTPException(status_code=422, detail="user_id is required.")
    user = db.get(User, payload.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    existing = db.query(WOPreparedBySignature).filter_by(user_id=user.id).first()
    if existing:
        return {"id": existing.id, "user_id": existing.user_id, "user_name": existing.user_name, "signature_url": existing.signature_url}
    entry = WOPreparedBySignature(user_id=user.id, user_name=user.name, added_by=current.name)
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return {"id": entry.id, "user_id": entry.user_id, "user_name": entry.user_name, "signature_url": entry.signature_url}


@router.delete("/wo-signature-config/prepared-by/{entry_id}")
def delete_wo_prepared_by(entry_id: int, _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    entry = db.get(WOPreparedBySignature, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found.")
    db.delete(entry)
    db.commit()
    return {"ok": True}


@router.post("/wo-signature-config/prepared-by/{entry_id}/signature")
async def upload_wo_prepared_by_sig(entry_id: int, file: UploadFile = File(...), _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    entry = db.get(WOPreparedBySignature, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found.")
    content = await file.read()
    url = save_upload_bytes(content, file.filename or "sig.png", subfolder="wo_signatures")
    entry.signature_url = url
    db.commit()
    return {"signature_url": url}


@router.put("/wo-signature-config/levels/{level_id}/checked-by")
def set_wo_level_checked_by(level_id: int, payload: WOSignatureUserAssignPayload, _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    level = db.get(WOApprovalLevel, level_id)
    if not level:
        raise HTTPException(status_code=404, detail="Level not found.")
    level.checked_by_user_id = payload.user_id
    db.commit()
    return {"ok": True}


@router.put("/wo-signature-config/levels/{level_id}/approved-by")
def set_wo_level_approved_by(level_id: int, payload: WOSignatureUserAssignPayload, _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    level = db.get(WOApprovalLevel, level_id)
    if not level:
        raise HTTPException(status_code=404, detail="Level not found.")
    level.approved_by_user_id = payload.user_id
    db.commit()
    return {"ok": True}


@router.post("/wo-signature-config/levels/{level_id}/signature")
async def upload_wo_level_sig(level_id: int, role: str, file: UploadFile = File(...), _: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    level = db.get(WOApprovalLevel, level_id)
    if not level:
        raise HTTPException(status_code=404, detail="Level not found.")
    content = await file.read()
    url = save_upload_bytes(content, file.filename or "sig.png", subfolder="wo_signatures")
    if role == "checked_by":
        level.checked_by_signature_url = url
    elif role == "approved_by":
        level.approved_by_signature_url = url
    else:
        raise HTTPException(status_code=422, detail="role must be checked_by or approved_by.")
    db.commit()
    return {"signature_url": url}


# ── Work Orders Pending Approvals & Action ───────────────────────────────────

@router.get("/work-orders/pending-approvals")
def wo_pending_approvals(user: User = Depends(store_user), db: Session = Depends(get_db)):
    orders = (
        db.query(StoreWorkOrder)
        .options(
            selectinload(StoreWorkOrder.line_items),
            selectinload(StoreWorkOrder.approvals),
            selectinload(StoreWorkOrder.activities),
        )
        .filter(
            StoreWorkOrder.is_deleted == False,
            StoreWorkOrder.status.in_(["Pending Approval", "Partially Approved"]),
        )
        .order_by(StoreWorkOrder.created_at.desc())
        .all()
    )
    result = []
    for wo in orders:
        stages = {}
        for row in wo.approvals:
            if int(row.approval_cycle or 1) != int(wo.approval_cycle or 1):
                continue
            stages.setdefault(row.level_order, []).append(row)
        for level_order in sorted(stages):
            rows = stages[level_order]
            done = any(r.action == "Approved" for r in rows) if rows[0].approval_rule == "any" else all(r.action == "Approved" for r in rows)
            if not done:
                if any(r.approver_id == user.id and r.action == "Pending" for r in rows):
                    result.append(_serialize_wo(wo, db))
                break
    return result


@router.post("/work-orders/{wo_id}/approval")
def act_on_wo_approval(wo_id: int, payload: WOApprovalActionPayload, user: User = Depends(store_user), db: Session = Depends(get_db)):
    if payload.action not in {"Approved", "Rejected"}:
        raise HTTPException(status_code=422, detail="Action must be Approved or Rejected.")
    if payload.action == "Rejected" and not (payload.rejection_reason or "").strip():
        raise HTTPException(status_code=422, detail="A rejection reason is required.")

    wo = db.get(StoreWorkOrder, wo_id)
    if not wo or wo.is_deleted or wo.status not in {"Pending Approval", "Partially Approved"}:
        raise HTTPException(status_code=409, detail="This Work Order is not awaiting approval.")

    row = (
        db.query(StoreWorkOrderApproval)
        .filter_by(work_order_id=wo_id, approval_cycle=wo.approval_cycle, approver_id=user.id, action="Pending")
        .order_by(StoreWorkOrderApproval.level_order)
        .first()
    )
    if not row:
        raise HTTPException(status_code=403, detail="You are not assigned as an approver for this Work Order.")

    now = datetime.utcnow()
    row.action = payload.action
    row.action_at = now
    row.remarks = (payload.remarks or "").strip() or None

    if payload.action == "Rejected":
        row.rejection_reason = payload.rejection_reason.strip()
        if row.workflow_role == "approved_by":
            wo.status = "Rejected by Approved By"
        elif row.workflow_role == "checked_by":
            wo.status = "Rejected by Checked By"
        else:
            wo.status = "Rejected"
        db.add(StoreWorkOrderActivity(
            work_order_id=wo.id,
            action="Rejected",
            details=f"Rejected by {user.name}: {row.rejection_reason}",
            performed_by=user.name,
        ))
        db.commit()
        return _serialize_wo(wo, db)

    # Approved
    stage_rows = [
        r for r in wo.approvals
        if r.approval_cycle == wo.approval_cycle and r.level_order == row.level_order
    ]
    stage_done = any(r.action == "Approved" for r in stage_rows) if row.approval_rule == "any" else all(r.action == "Approved" for r in stage_rows)

    if stage_done and row.workflow_role == "checked_by" and row.next_approver_id:
        next_user = db.get(User, row.next_approver_id)
        db.add(StoreWorkOrderApproval(
            work_order_id=wo.id,
            level_id=row.level_id,
            level_name=row.level_name,
            level_order=row.level_order + 1,
            approval_rule="any",
            approver_id=row.next_approver_id,
            approver_name=next_user.name if next_user else row.next_approver_name,
            workflow_role="approved_by",
            signature_url=row.next_signature_url,
            approval_cycle=wo.approval_cycle,
        ))
        wo.status = "Partially Approved"
        db.add(StoreWorkOrderActivity(
            work_order_id=wo.id,
            action="Checked",
            details=f"Checked by {user.name}; forwarded to {next_user.name if next_user else row.next_approver_name}",
            performed_by=user.name,
        ))
    elif stage_done:
        wo.status = "Finally Approved"
        db.add(StoreWorkOrderActivity(
            work_order_id=wo.id,
            action="Approved",
            details=f"Finally approved by {user.name}",
            performed_by=user.name,
        ))
    else:
        wo.status = "Partially Approved"
        db.add(StoreWorkOrderActivity(
            work_order_id=wo.id,
            action="Partially Approved",
            details=f"Approved by {user.name}",
            performed_by=user.name,
        ))

    db.commit()
    db.refresh(wo)
    return _serialize_wo(wo, db)


# ── Work Orders CRUD ─────────────────────────────────────────────────────────

@router.get("/work-orders")
def list_work_orders(_: User = Depends(store_user), db: Session = Depends(get_db)):
    orders = (
        db.query(StoreWorkOrder)
        .options(
            selectinload(StoreWorkOrder.line_items),
            selectinload(StoreWorkOrder.approvals),
            selectinload(StoreWorkOrder.activities),
        )
        .filter(StoreWorkOrder.is_deleted == False)
        .order_by(StoreWorkOrder.created_at.desc(), StoreWorkOrder.id.desc())
        .all()
    )
    return [_serialize_wo(wo, db) for wo in orders]


@router.get("/work-orders/{wo_id}")
def get_work_order(wo_id: int, _: User = Depends(store_user), db: Session = Depends(get_db)):
    wo = (
        db.query(StoreWorkOrder)
        .options(
            selectinload(StoreWorkOrder.line_items),
            selectinload(StoreWorkOrder.approvals),
            selectinload(StoreWorkOrder.activities),
        )
        .filter(StoreWorkOrder.id == wo_id, StoreWorkOrder.is_deleted == False)
        .first()
    )
    if not wo:
        raise HTTPException(status_code=404, detail="Work Order not found.")
    return _serialize_wo(wo, db)


@router.post("/work-orders")
def create_work_order(payload: WorkOrderPayload, user: User = Depends(store_admin), db: Session = Depends(get_db)):
    if not payload.vendor_name.strip():
        raise HTTPException(status_code=422, detail="Vendor name is required.")
    if not payload.items:
        raise HTTPException(status_code=422, detail="Add at least one work/rate line.")

    # Auto-generate order_number if blank
    order_number = (payload.order_number or "").strip()
    seq_cfg = db.query(StoreWOSequenceConfig).filter_by(company=payload.company).first()
    if not order_number:
        if seq_cfg:
            order_number = f"{seq_cfg.prefix or ''}{str(seq_cfg.next_number).zfill(2)}"
            seq_cfg.next_number += 1
        else:
            count = db.query(StoreWorkOrder).filter(StoreWorkOrder.company == payload.company).count()
            order_number = str(count + 1).zfill(2)
    elif seq_cfg:
        seq_cfg.next_number += 1

    basic_amount = sum(float(line.amount or 0) for line in payload.items)
    has_line_gst = any(float(getattr(line, "gst_rate", 0) or 0) > 0 for line in payload.items)
    if has_line_gst:
        gst_amount = round(sum(float(line.amount or 0) * float(getattr(line, "gst_rate", 0) or 0) / 100.0 for line in payload.items), 2)
    else:
        gst_amount = round(basic_amount * (float(payload.gst_rate or 0) / 100.0), 2)
    freight_charges = round(float(payload.freight_charges or 0), 2)
    total_amount = round(basic_amount + gst_amount + freight_charges, 2)

    wo = StoreWorkOrder(
        order_number=order_number,
        title=(payload.title or "HYDRA WORK ORDER").strip(),
        company=payload.company.strip(),
        wo_date=payload.wo_date or date.today(),
        vendor_name=payload.vendor_name.strip(),
        vendor_contact=(payload.vendor_contact or "").strip() or None,
        vendor_address=(payload.vendor_address or "").strip() or None,
        vendor_gst=(payload.vendor_gst or "N/A").strip(),
        quotation_ref=(payload.quotation_ref or "").strip() or None,
        hydra_capacity=(payload.hydra_capacity or "").strip() or None,
        vehicle_reg_no=(payload.vehicle_reg_no or "").strip() or None,
        operator_name=(payload.operator_name or "").strip() or None,
        scope=(payload.scope or "").strip() or None,
        work_location=(payload.work_location or "").strip() or None,
        work_start_date=payload.work_start_date,
        completion_date=payload.completion_date,
        completion_periods=(payload.completion_periods or "").strip() or None,
        payment_terms=(payload.payment_terms or "").strip() or None,
        basic_amount=basic_amount,
        gst_rate=payload.gst_rate or 0,
        gst_amount=gst_amount,
        freight_charges=freight_charges,
        total_amount=total_amount,
        terms_conditions=json.dumps(payload.terms_conditions or []),
        created_by=user.name,
        created_by_user_id=user.id,
        approval_cycle=1,
    )
    db.add(wo)
    db.flush()

    for idx, item in enumerate(payload.items, start=1):
        line_amt = float(item.amount or 0)
        line_gst_rate = float(getattr(item, "gst_rate", 0) or 0)
        line_gst_amt = round(line_amt * line_gst_rate / 100.0, 2)
        line_tot_amt = round(line_amt + line_gst_amt, 2)
        db.add(
            StoreWorkOrderLine(
                work_order_id=wo.id,
                line_number=idx,
                description=item.description.strip(),
                quantity=item.quantity,
                rate=item.rate,
                amount=line_amt,
                gst_rate=line_gst_rate,
                gst_amount=line_gst_amt,
                total_amount=line_tot_amt,
            )
        )

    _assign_wo_approvals(wo, db)
    db.add(StoreWorkOrderActivity(
        work_order_id=wo.id,
        action="Created",
        details=f"Work Order {wo.order_number} created",
        performed_by=user.name,
    ))
    db.commit()
    db.refresh(wo)
    return _serialize_wo(wo, db)


@router.put("/work-orders/{wo_id}")
def update_work_order(wo_id: int, payload: WorkOrderPayload, user: User = Depends(store_user), db: Session = Depends(get_db)):
    wo = db.get(StoreWorkOrder, wo_id)
    if not wo or wo.is_deleted:
        raise HTTPException(status_code=404, detail="Work Order not found.")
    if not _can_edit_work_order(wo, user, db):
        raise HTTPException(status_code=403, detail="You do not have permission to edit this Work Order.")
    if wo.status in {"Approved", "Final Approved", "Finally Approved", "Completed"}:
        raise HTTPException(status_code=409, detail="Approved Work Orders cannot be edited.")

    basic_amount = sum(float(line.amount or 0) for line in payload.items)
    has_line_gst = any(float(getattr(line, "gst_rate", 0) or 0) > 0 for line in payload.items)
    if has_line_gst:
        gst_amount = round(sum(float(line.amount or 0) * float(getattr(line, "gst_rate", 0) or 0) / 100.0 for line in payload.items), 2)
    else:
        gst_amount = round(basic_amount * (float(payload.gst_rate or 0) / 100.0), 2)
    freight_charges = round(float(payload.freight_charges or 0), 2)
    total_amount = round(basic_amount + gst_amount + freight_charges, 2)

    if payload.order_number and payload.order_number.strip():
        wo.order_number = payload.order_number.strip()
    wo.title = (payload.title or "HYDRA WORK ORDER").strip()
    wo.company = payload.company.strip()
    wo.wo_date = payload.wo_date or wo.wo_date
    wo.vendor_name = payload.vendor_name.strip()
    wo.vendor_contact = (payload.vendor_contact or "").strip() or None
    wo.vendor_address = (payload.vendor_address or "").strip() or None
    wo.vendor_gst = (payload.vendor_gst or "N/A").strip()
    wo.quotation_ref = (payload.quotation_ref or "").strip() or None
    wo.hydra_capacity = (payload.hydra_capacity or "").strip() or None
    wo.vehicle_reg_no = (payload.vehicle_reg_no or "").strip() or None
    wo.operator_name = (payload.operator_name or "").strip() or None
    wo.scope = (payload.scope or "").strip() or None
    wo.work_location = (payload.work_location or "").strip() or None
    wo.work_start_date = payload.work_start_date
    wo.completion_date = payload.completion_date
    wo.completion_periods = (payload.completion_periods or "").strip() or None
    wo.payment_terms = (payload.payment_terms or "").strip() or None
    wo.basic_amount = basic_amount
    wo.gst_rate = payload.gst_rate or 0
    wo.gst_amount = gst_amount
    wo.freight_charges = freight_charges
    wo.total_amount = total_amount
    wo.terms_conditions = json.dumps(payload.terms_conditions or [])

    db.query(StoreWorkOrderLine).filter_by(work_order_id=wo.id).delete()
    for idx, item in enumerate(payload.items, start=1):
        line_amt = float(item.amount or 0)
        line_gst_rate = float(getattr(item, "gst_rate", 0) or 0)
        line_gst_amt = round(line_amt * line_gst_rate / 100.0, 2)
        line_tot_amt = round(line_amt + line_gst_amt, 2)
        db.add(
            StoreWorkOrderLine(
                work_order_id=wo.id,
                line_number=idx,
                description=item.description.strip(),
                quantity=item.quantity,
                rate=item.rate,
                amount=line_amt,
                gst_rate=line_gst_rate,
                gst_amount=line_gst_amt,
                total_amount=line_tot_amt,
            )
        )

    was_rejected = (wo.status or "").startswith("Rejected")
    if was_rejected:
        wo.approval_cycle = (wo.approval_cycle or 1) + 1
    else:
        db.query(StoreWorkOrderApproval).filter_by(work_order_id=wo.id, approval_cycle=wo.approval_cycle).delete()

    _assign_wo_approvals(wo, db)
    db.add(StoreWorkOrderActivity(
        work_order_id=wo.id,
        action="Resubmitted" if was_rejected else "Updated",
        details=f"Work Order {wo.order_number} {'resubmitted for approval' if was_rejected else 'updated'}",
        performed_by=user.name,
    ))
    db.commit()
    db.refresh(wo)
    return _serialize_wo(wo, db)


@router.delete("/work-orders/{wo_id}")
def delete_work_order(wo_id: int, user: User = Depends(store_user), db: Session = Depends(get_db)):
    wo = db.get(StoreWorkOrder, wo_id)
    if not wo or wo.is_deleted:
        raise HTTPException(status_code=404, detail="Work Order not found.")
    if not _can_edit_work_order(wo, user, db):
        raise HTTPException(status_code=403, detail="You do not have permission to delete this Work Order.")

    now = datetime.utcnow()
    wo.is_deleted = True
    wo.deleted_at = now
    wo.deleted_by = user.name
    wo.permanent_delete_at = now + timedelta(hours=24)
    db.add(StoreWorkOrderActivity(
        work_order_id=wo.id,
        action="Deleted",
        details=f"Work Order {wo.order_number} deleted",
        performed_by=user.name,
    ))
    db.commit()
    return {"ok": True}


@router.post("/work-orders/{wo_id}/short-close")
def short_close_work_order(wo_id: int, payload: WOShortClosePayload, user: User = Depends(store_admin), db: Session = Depends(get_db)):
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Short close reason is required.")
    wo = db.get(StoreWorkOrder, wo_id)
    if not wo or wo.is_deleted:
        raise HTTPException(status_code=404, detail="Work Order not found.")
    if getattr(wo, "short_closed", False) or wo.status == "Short Closed":
        raise HTTPException(status_code=409, detail="Work Order is already Short Closed.")
    if wo.status == "Completed":
        raise HTTPException(status_code=409, detail="Completed Work Order cannot be Short Closed.")

    actor = user.name or user.email or "Admin"
    wo.short_closed = True
    wo.short_closed_at = datetime.utcnow()
    wo.short_closed_by = actor
    wo.short_closed_reason = reason
    wo.status = "Short Closed"
    db.add(StoreWorkOrderActivity(
        work_order_id=wo.id,
        action="Short Closed",
        details=f"Work Order short closed. Reason: {reason}",
        performed_by=actor,
    ))
    db.commit()
    db.refresh(wo)
    return _serialize_wo(wo, db)


@router.post("/work-orders/{wo_id}/bill")
async def upload_work_order_bill(wo_id: int, file: UploadFile = File(...), user: User = Depends(store_admin), db: Session = Depends(get_db)):
    wo = db.get(StoreWorkOrder, wo_id)
    if not wo or wo.is_deleted:
        raise HTTPException(status_code=404, detail="Work Order not found.")
    content = await file.read()
    if len(content) > 200 * 1024:
        raise HTTPException(status_code=413, detail="Bill file size must be 200 KB or less.")
    url = save_upload_bytes(content, file.filename or "bill.pdf", subfolder="wo_bills")
    wo.bill_file_url = url
    actor = user.name or user.email or "Admin"
    db.add(StoreWorkOrderActivity(
        work_order_id=wo.id,
        action="Bill Uploaded",
        details=f"Bill uploaded ({file.filename or 'file'})",
        performed_by=actor,
    ))
    db.commit()
    db.refresh(wo)
    return _serialize_wo(wo, db)


@router.delete("/work-orders/{wo_id}/bill")
def delete_work_order_bill(wo_id: int, user: User = Depends(store_admin), db: Session = Depends(get_db)):
    wo = db.get(StoreWorkOrder, wo_id)
    if not wo or wo.is_deleted:
        raise HTTPException(status_code=404, detail="Work Order not found.")
    wo.bill_file_url = None
    actor = user.name or user.email or "Admin"
    db.add(StoreWorkOrderActivity(
        work_order_id=wo.id,
        action="Bill Deleted",
        details="Uploaded bill deleted",
        performed_by=actor,
    ))
    db.commit()
    db.refresh(wo)
    return _serialize_wo(wo, db)
