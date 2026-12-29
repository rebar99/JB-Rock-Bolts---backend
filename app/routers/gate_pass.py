from datetime import date, datetime, timedelta, timezone
import io
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import (
    GatePass,
    GatePassApprovalConfig,
    GatePassAuditLog,
    GatePassItem,
    GatePassReturn,
    User,
)
from app.utils.auth import application_role, get_current_user, is_super_admin_user, require_super_admin

router = APIRouter(prefix="/api/gate-passes", tags=["Gate Pass Management"])

IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def _today_ist() -> date:
    return datetime.now(IST).date()


def _actor_name(user: User) -> str:
    return getattr(user, "name", None) or getattr(user, "email", None) or f"User#{user.id}"


def _notify_gp_user(user_id: Optional[int], title: str, message: str, gate_pass_id: Optional[int] = None) -> None:
    if not user_id:
        return
    try:
        from app import notifications
        notifications.notify_gate_pass_user(int(user_id), title, message, gate_pass_id=gate_pass_id)
    except Exception:
        pass


def _is_admin(user: User, db: Session) -> bool:
    if is_super_admin_user(user):
        return True
    if getattr(user, "is_admin", False) or getattr(user, "role", None) == "admin":
        return True
    return application_role(user, db, "store_purchase") == "admin"


def _effective_status(gp: GatePass) -> str:
    if gp.gate_pass_type == "Returnable":
        if (gp.pending_qty or 0) <= 0 and gp.status in ("Returned / Closed", "Closed"):
            return "Returned / Closed"
        if (gp.pending_qty or 0) > 0 and gp.expected_return_date and gp.expected_return_date < _today_ist():
            return "Overdue"
    return gp.status


def _get_or_create_config(db: Session) -> GatePassApprovalConfig:
    cfg = db.query(GatePassApprovalConfig).order_by(GatePassApprovalConfig.id.asc()).first()
    if not cfg:
        cfg = GatePassApprovalConfig(number_prefix="GP", next_sequence_override=None)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def _generate_gate_pass_no(db: Session, cfg: Optional[GatePassApprovalConfig] = None) -> str:
    cfg = cfg or _get_or_create_config(db)

    if cfg.next_sequence_override and cfg.next_sequence_override > 0:
        seq = int(cfg.next_sequence_override)
        while db.query(GatePass).filter(GatePass.gate_pass_no == f"{seq:02d}").first():
            seq += 1
        cfg.next_sequence_override = seq + 1
        return f"{seq:02d}"

    existing = db.query(GatePass.gate_pass_no).all()
    max_seq = 0
    for (num,) in existing:
        try:
            tail = str(num).split("-")[-1]
            max_seq = max(max_seq, int(tail))
        except Exception:
            continue
    return f"{max_seq + 1:02d}"


def _log_audit(
    db: Session,
    gate_pass_id: int,
    action: str,
    user: User,
    summary: Optional[str] = None,
    old_values: Optional[dict] = None,
    new_values: Optional[dict] = None,
    reason: Optional[str] = None,
) -> None:
    db.add(
        GatePassAuditLog(
            gate_pass_id=gate_pass_id,
            action=action,
            summary=summary,
            old_values_json=json.dumps(old_values, default=str) if old_values is not None else None,
            new_values_json=json.dumps(new_values, default=str) if new_values is not None else None,
            reason=reason,
            performed_by=_actor_name(user),
            created_at=_now_ist(),
        )
    )


def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _serialize_item(item: GatePassItem) -> dict:
    return {
        "id": item.id,
        "s_no": item.s_no,
        "material_description": item.material_description,
        "quantity": float(item.quantity or 0),
        "unit": item.unit,
        "approx_value": float(item.approx_value or 0),
        "remarks": item.remarks or "",
    }


def _serialize_return(ret: GatePassReturn) -> dict:
    return {
        "id": ret.id,
        "return_date": str(ret.return_date) if ret.return_date else None,
        "returned_qty": float(ret.returned_qty or 0),
        "pending_after_return": float(ret.pending_after_return or 0),
        "material_received_by": ret.material_received_by or "",
        "remarks": ret.remarks or "",
        "created_by_name": ret.created_by_name or "",
        "created_at": _fmt_dt(ret.created_at),
    }


def _serialize_audit(log: GatePassAuditLog) -> dict:
    return {
        "id": log.id,
        "action": log.action,
        "summary": log.summary or "",
        "reason": log.reason or "",
        "performed_by": log.performed_by or "",
        "created_at": _fmt_dt(log.created_at),
    }


def _serialize_gate_pass(gp: GatePass, db: Session, include_details: bool = False) -> dict:
    items = (
        db.query(GatePassItem)
        .filter(GatePassItem.gate_pass_id == gp.id)
        .order_by(GatePassItem.s_no.asc(), GatePassItem.id.asc())
        .all()
    )
    material_summary = ", ".join(
        i.material_description.strip() for i in items if (i.material_description or "").strip()
    )
    eff_status = _effective_status(gp)
    prepared_sig = gp.prepared_by_signature or ""
    if not prepared_sig and gp.created_by_id:
        cfg = db.query(GatePassApprovalConfig).order_by(GatePassApprovalConfig.id.asc()).first()
        if cfg:
            if cfg.prepared_by_1_user_id == gp.created_by_id and cfg.prepared_by_1_signature:
                prepared_sig = cfg.prepared_by_1_signature
            elif cfg.prepared_by_2_user_id == gp.created_by_id and cfg.prepared_by_2_signature:
                prepared_sig = cfg.prepared_by_2_signature
    out = {
        "id": gp.id,
        "gate_pass_no": gp.gate_pass_no,
        "gate_pass_date": str(gp.gate_pass_date) if gp.gate_pass_date else None,
        "company_name": gp.company_name,
        "gate_pass_type": gp.gate_pass_type,
        "party_company_name": gp.party_company_name or "",
        "party_gstin": gp.party_gstin or "",
        "reason_for_sending": gp.reason_for_sending or "",
        "purchase_ref_no": gp.purchase_ref_no or "",
        "reference_date": str(gp.reference_date) if gp.reference_date else None,
        "vehicle_no": gp.vehicle_no or "",
        "contact_number": gp.contact_number or "",
        "material_received_by": gp.material_received_by or "",
        "prepared_by_signature": prepared_sig,
        "exit_through": gp.exit_through,
        "courier_company_name": gp.courier_company_name or "",
        "awb_tracking_no": gp.awb_tracking_no or "",
        "parcel_dispatch_date": str(gp.parcel_dispatch_date) if gp.parcel_dispatch_date else None,
        "expected_return_date": str(gp.expected_return_date) if gp.expected_return_date else None,
        "return_within_days": gp.return_within_days,
        "return_remarks": gp.return_remarks or "",
        "actual_return_date": str(gp.actual_return_date) if gp.actual_return_date else None,
        "dispatch_date": str(gp.dispatch_date) if gp.dispatch_date else None,
        "dispatch_remarks": gp.dispatch_remarks or "",
        "closed_at": _fmt_dt(gp.closed_at),
        "closed_by": gp.closed_by or "",
        "total_qty": float(gp.total_qty or 0),
        "total_returned_qty": float(gp.total_returned_qty or 0),
        "pending_qty": float(gp.pending_qty or 0),
        "status": eff_status,
        "stored_status": gp.status,
        "is_locked": bool(gp.is_locked),
        "approval_status": gp.approval_status or "Pending",
        "store_manager_user_id": gp.store_manager_user_id,
        "store_manager_name": gp.store_manager_name or "",
        "store_manager_status": gp.store_manager_status or "Pending",
        "store_manager_approved_at": _fmt_dt(gp.store_manager_approved_at),
        "store_manager_signature": gp.store_manager_signature or "",
        "authorized_user_id": gp.authorized_user_id,
        "authorized_name": gp.authorized_name or "",
        "authorized_status": gp.authorized_status or "Pending",
        "authorized_approved_at": _fmt_dt(gp.authorized_approved_at),
        "authorized_signature": gp.authorized_signature or "",
        "material_summary": material_summary,
        "item_count": len(items),
        "created_by_id": gp.created_by_id,
        "created_by_name": gp.created_by_name or "",
        "updated_by_name": gp.updated_by_name or "",
        "created_at": _fmt_dt(gp.created_at),
        "updated_at": _fmt_dt(gp.updated_at),
    }
    if include_details:
        returns = (
            db.query(GatePassReturn)
            .filter(GatePassReturn.gate_pass_id == gp.id)
            .order_by(GatePassReturn.return_date.desc(), GatePassReturn.id.desc())
            .all()
        )
        audits = (
            db.query(GatePassAuditLog)
            .filter(GatePassAuditLog.gate_pass_id == gp.id)
            .order_by(GatePassAuditLog.id.desc())
            .all()
        )
        out["items"] = [_serialize_item(i) for i in items]
        out["returns"] = [_serialize_return(r) for r in returns]
        out["audit_logs"] = [_serialize_audit(a) for a in audits]
    return out


# ---------------------------------------------------------------------------
# SCHEMAS
# ---------------------------------------------------------------------------

class GatePassItemPayload(BaseModel):
    s_no: Optional[int] = None
    material_description: str
    quantity: float
    unit: str = "Nos"
    approx_value: float = 0.0
    remarks: Optional[str] = None


class GatePassPayload(BaseModel):
    gate_pass_no: Optional[str] = None  # Only Super Admin can override
    gate_pass_date: date
    company_name: str
    gate_pass_type: str  # Returnable | Non-Returnable
    party_company_name: Optional[str] = None
    party_gstin: Optional[str] = None
    reason_for_sending: Optional[str] = None
    purchase_ref_no: Optional[str] = None
    reference_date: Optional[date] = None
    vehicle_no: Optional[str] = None
    contact_number: Optional[str] = None
    material_received_by: Optional[str] = None
    prepared_by_signature: Optional[str] = None
    exit_through: str = "Hand Carry"
    courier_company_name: Optional[str] = None
    awb_tracking_no: Optional[str] = None
    parcel_dispatch_date: Optional[date] = None
    expected_return_date: Optional[date] = None
    return_within_days: Optional[int] = None
    return_remarks: Optional[str] = None
    items: list[GatePassItemPayload] = []
    correction_reason: Optional[str] = None


class GatePassReturnPayload(BaseModel):
    return_date: date
    returned_qty: float
    material_received_by: Optional[str] = None
    remarks: Optional[str] = None


class GatePassDispatchClosePayload(BaseModel):
    dispatch_date: date
    courier_company_name: Optional[str] = None
    awb_tracking_no: Optional[str] = None
    parcel_dispatch_date: Optional[date] = None
    dispatch_remarks: Optional[str] = None


class GatePassConfigPayload(BaseModel):
    number_prefix: str = "GP"
    next_sequence_override: Optional[int] = None
    prepared_by_1_user_id: Optional[int] = None
    prepared_by_1_signature: Optional[str] = None
    prepared_by_2_user_id: Optional[int] = None
    prepared_by_2_signature: Optional[str] = None
    store_manager_user_id: Optional[int] = None
    store_manager_signature: Optional[str] = None
    authorized_user_id: Optional[int] = None
    authorized_signature: Optional[str] = None


class GatePassApprovalActionPayload(BaseModel):
    role: str  # store_manager | authorized
    decision: str = "Approved"  # Approved | Rejected
    signature: Optional[str] = None
    remarks: Optional[str] = None


# ---------------------------------------------------------------------------
# CONFIG & USERS (Super Admin controls numbering & separate approval roles)
# ---------------------------------------------------------------------------

@router.get("/users")
def list_users_for_gate_pass(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(User).filter(User.is_active.is_(True)).order_by(User.name.asc()).all()
    return [
        {"id": u.id, "name": u.name, "email": u.email, "is_super_admin": bool(u.is_super_admin)}
        for u in rows
    ]


@router.get("/config")
def get_gate_pass_config(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    cfg = _get_or_create_config(db)
    existing = db.query(GatePass.gate_pass_no).all()
    max_seq = 0
    for (num,) in existing:
        try:
            max_seq = max(max_seq, int(str(num).split("-")[-1]))
        except Exception:
            continue
    next_seq = cfg.next_sequence_override if cfg.next_sequence_override else max_seq + 1
    return {
        "number_prefix": (cfg.number_prefix or "").strip().upper(),
        "next_sequence_override": cfg.next_sequence_override,
        "next_gate_pass_no": f"{int(next_seq):02d}",
        "prepared_by_1_user_id": cfg.prepared_by_1_user_id,
        "prepared_by_1_name": cfg.prepared_by_1_name or "",
        "prepared_by_1_signature": cfg.prepared_by_1_signature or "",
        "prepared_by_2_user_id": cfg.prepared_by_2_user_id,
        "prepared_by_2_name": cfg.prepared_by_2_name or "",
        "prepared_by_2_signature": cfg.prepared_by_2_signature or "",
        "store_manager_user_id": cfg.store_manager_user_id,
        "store_manager_name": cfg.store_manager_name or "",
        "store_manager_signature": cfg.store_manager_signature or "",
        "authorized_user_id": cfg.authorized_user_id,
        "authorized_name": cfg.authorized_name or "",
        "authorized_signature": cfg.authorized_signature or "",
        "updated_by_name": cfg.updated_by_name or "",
        "updated_at": _fmt_dt(cfg.updated_at),
    }


@router.put("/config")
def update_gate_pass_config(
    payload: GatePassConfigPayload,
    user: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    cfg = _get_or_create_config(db)
    prefix = (payload.number_prefix or "GP").strip().upper()
    if not prefix:
        raise HTTPException(status_code=422, detail="Number prefix is required.")
    pb1_user = db.get(User, payload.prepared_by_1_user_id) if payload.prepared_by_1_user_id else None
    pb2_user = db.get(User, payload.prepared_by_2_user_id) if payload.prepared_by_2_user_id else None
    sm_user = db.get(User, payload.store_manager_user_id) if payload.store_manager_user_id else None
    auth_user = db.get(User, payload.authorized_user_id) if payload.authorized_user_id else None

    cfg.number_prefix = prefix
    cfg.next_sequence_override = payload.next_sequence_override if (payload.next_sequence_override and payload.next_sequence_override > 0) else None
    cfg.prepared_by_1_user_id = pb1_user.id if pb1_user else None
    cfg.prepared_by_1_name = _actor_name(pb1_user) if pb1_user else None
    cfg.prepared_by_1_signature = (payload.prepared_by_1_signature or "").strip() or None
    cfg.prepared_by_2_user_id = pb2_user.id if pb2_user else None
    cfg.prepared_by_2_name = _actor_name(pb2_user) if pb2_user else None
    cfg.prepared_by_2_signature = (payload.prepared_by_2_signature or "").strip() or None
    cfg.store_manager_user_id = sm_user.id if sm_user else None
    cfg.store_manager_name = _actor_name(sm_user) if sm_user else None
    cfg.store_manager_signature = (payload.store_manager_signature or "").strip() or None
    cfg.authorized_user_id = auth_user.id if auth_user else None
    cfg.authorized_name = _actor_name(auth_user) if auth_user else None
    cfg.authorized_signature = (payload.authorized_signature or "").strip() or None
    cfg.updated_by_name = _actor_name(user)
    cfg.updated_at = _now_ist()
    db.commit()
    return {"ok": True, **get_gate_pass_config(user, db)}


# ---------------------------------------------------------------------------
# SUMMARY & LISTING
# ---------------------------------------------------------------------------

def _is_visible_to_user(gp: GatePass, user: User, cfg: GatePassApprovalConfig) -> bool:
    """Hide unapproved (Step 1 pending) Gate Passes from Step 2 (Authorized Signatory)."""
    sm_uid = gp.store_manager_user_id or cfg.store_manager_user_id
    auth_uid = gp.authorized_user_id or cfg.authorized_user_id
    is_creator = gp.created_by_id is not None and int(gp.created_by_id) == int(user.id)
    is_sm = sm_uid is not None and int(sm_uid) == int(user.id)
    is_auth = auth_uid is not None and int(auth_uid) == int(user.id)
    is_sa = is_super_admin_user(user)
    if is_auth and not is_sm and not is_creator and not is_sa:
        return gp.store_manager_status == "Approved"
    return True


@router.get("/summary")
def gate_pass_summary(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    cfg = _get_or_create_config(db)
    rows = [gp for gp in db.query(GatePass).all() if _is_visible_to_user(gp, user, cfg)]
    today = _today_ist()
    counts = {
        "total": len(rows),
        "returnable": 0,
        "non_returnable": 0,
        "return_pending": 0,
        "partially_returned": 0,
        "overdue": 0,
        "closed": 0,
    }
    for gp in rows:
        if gp.gate_pass_type == "Returnable":
            counts["returnable"] += 1
        else:
            counts["non_returnable"] += 1

        eff = _effective_status(gp)
        if eff == "Overdue":
            counts["overdue"] += 1
            counts["return_pending"] += 1
        elif eff == "Partially Returned":
            counts["partially_returned"] += 1
            counts["return_pending"] += 1
        elif eff in ("Issued / Return Pending",):
            counts["return_pending"] += 1
        elif eff in ("Returned / Closed", "Closed"):
            counts["closed"] += 1
    return counts


@router.get("")
def list_gate_passes(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    gate_pass_no: Optional[str] = None,
    company_name: Optional[str] = None,
    gate_pass_type: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(GatePass)
    if date_from:
        q = q.filter(GatePass.gate_pass_date >= date_from)
    if date_to:
        q = q.filter(GatePass.gate_pass_date <= date_to)
    if gate_pass_no:
        q = q.filter(GatePass.gate_pass_no.ilike(f"%{gate_pass_no.strip()}%"))
    if company_name:
        q = q.filter(GatePass.company_name.ilike(f"%{company_name.strip()}%"))
    if gate_pass_type:
        q = q.filter(GatePass.gate_pass_type == gate_pass_type)

    cfg = _get_or_create_config(db)
    rows = [gp for gp in q.order_by(GatePass.gate_pass_date.desc(), GatePass.id.desc()).all() if _is_visible_to_user(gp, user, cfg)]
    out = []
    s = (search or "").strip().lower()
    for gp in rows:
        data = _serialize_gate_pass(gp, db, include_details=False)
        if status:
            if status == "Closed" and data["status"] not in ("Closed", "Returned / Closed"):
                continue
            elif status == "Return Pending" and data["status"] not in ("Issued / Return Pending", "Partially Returned", "Overdue"):
                continue
            elif status not in ("Closed", "Return Pending") and data["status"] != status:
                continue
        if s:
            hay = " ".join([
                data["gate_pass_no"] or "",
                data["company_name"] or "",
                data["party_company_name"] or "",
                data["material_summary"] or "",
                data["vehicle_no"] or "",
                data["awb_tracking_no"] or "",
                data["created_by_name"] or "",
            ]).lower()
            if s not in hay:
                continue
        out.append(data)
    return out


# ---------------------------------------------------------------------------
# REPORTS & EXCEL EXPORT
# ---------------------------------------------------------------------------

def _get_report_rows(report_type: str, db: Session, date_from: Optional[str] = None, date_to: Optional[str] = None) -> tuple[str, list[dict]]:
    q = db.query(GatePass)
    if date_from:
        q = q.filter(GatePass.gate_pass_date >= date_from)
    if date_to:
        q = q.filter(GatePass.gate_pass_date <= date_to)
    rows = q.order_by(GatePass.gate_pass_date.desc(), GatePass.id.desc()).all()
    serialized = [_serialize_gate_pass(gp, db, include_details=False) for gp in rows]

    rt = (report_type or "").strip().lower()
    if rt == "all":
        return "All Gate Pass Report", serialized
    if rt == "returnable":
        return "Returnable Gate Pass Report", [r for r in serialized if r["gate_pass_type"] == "Returnable"]
    if rt == "non_returnable":
        return "Non-Returnable Gate Pass Report", [r for r in serialized if r["gate_pass_type"] == "Non-Returnable"]
    if rt == "pending_return":
        return "Pending Material Return Report", [
            r for r in serialized
            if r["gate_pass_type"] == "Returnable" and r["pending_qty"] > 0 and r["status"] in ("Issued / Return Pending", "Partially Returned", "Overdue")
        ]
    if rt == "overdue":
        return "Overdue Gate Pass Report", [r for r in serialized if r["status"] == "Overdue"]
    if rt == "closed":
        return "Closed Gate Pass Report", [r for r in serialized if r["status"] in ("Closed", "Returned / Closed")]
    raise HTTPException(status_code=404, detail=f"Unknown report type: {report_type}")


@router.get("/reports/{report_type}")
def gate_pass_report(
    report_type: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    title, rows = _get_report_rows(report_type, db, date_from, date_to)
    return {
        "title": title,
        "report_type": report_type,
        "count": len(rows),
        "total_qty": round(sum(r["total_qty"] for r in rows), 2),
        "total_returned_qty": round(sum(r["total_returned_qty"] for r in rows), 2),
        "total_pending_qty": round(sum(r["pending_qty"] for r in rows), 2),
        "rows": rows,
    }


@router.get("/reports/{report_type}/export-excel")
def export_gate_pass_report_excel(
    report_type: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    title, rows = _get_report_rows(report_type, db, date_from, date_to)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Gate Pass Report"

    ws.append(["Re-bar Couplers India Private Ltd."])
    ws.append([title])
    ws.append([f"Generated On (IST): {_now_ist().strftime('%d-%m-%Y %H:%M:%S')}"])
    ws.append([])

    ws["A1"].font = Font(size=14, bold=True)
    ws["A2"].font = Font(size=12, bold=True)

    headers = [
        "Gate Pass No.",
        "Date",
        "Company Name",
        "Type",
        "Material Description",
        "Total Qty",
        "Returned Qty",
        "Pending Qty",
        "Exit Through",
        "Expected Return Date",
        "Actual Return Date",
        "Status",
        "Approval Status",
    ]
    ws.append(headers)
    header_row = ws.max_row
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=header_row, column=col_idx)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        c.alignment = Alignment(horizontal="center", vertical="center")

    for r in rows:
        ws.append([
            r["gate_pass_no"],
            r["gate_pass_date"],
            r["company_name"],
            r["gate_pass_type"],
            r["material_summary"],
            r["total_qty"],
            r["total_returned_qty"],
            r["pending_qty"],
            r["exit_through"],
            r["expected_return_date"] or "",
            r["actual_return_date"] or "",
            r["status"],
            r["approval_status"],
        ])

    for col in ws.columns:
        max_len = 12
        col_letter = col[0].column_letter
        for cell in col:
            if cell.value is not None:
                max_len = max(max_len, min(48, len(str(cell.value)) + 2))
        ws.column_dimensions[col_letter].width = max_len

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"gate_pass_{report_type}_{_today_ist().isoformat()}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# CRUD, RETURNS, DISPATCH CLOSE & SEPARATE APPROVALS
# ---------------------------------------------------------------------------

@router.get("/my-pending-approvals")
def my_pending_gate_pass_approvals(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    cfg = _get_or_create_config(db)
    rows = (
        db.query(GatePass)
        .filter(GatePass.approval_status == "Pending")
        .order_by(GatePass.gate_pass_date.desc(), GatePass.id.desc())
        .all()
    )
    out = []
    for gp in rows:
        sm_uid = gp.store_manager_user_id or cfg.store_manager_user_id
        auth_uid = gp.authorized_user_id or cfg.authorized_user_id
        if gp.store_manager_status == "Pending":
            if sm_uid and int(sm_uid) == int(user.id):
                d = _serialize_gate_pass(gp, db, include_details=False)
                d["action_role"] = "store_manager"
                d["action_label"] = "Store Manager Approval"
                out.append(d)
        elif gp.store_manager_status == "Approved" and gp.authorized_status == "Pending":
            if auth_uid and int(auth_uid) == int(user.id):
                d = _serialize_gate_pass(gp, db, include_details=False)
                d["action_role"] = "authorized"
                d["action_label"] = "Authorized Signatory Approval"
                out.append(d)
    return out


@router.get("/{gate_pass_id}")
def get_gate_pass_detail(gate_pass_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    gp = db.get(GatePass, gate_pass_id)
    if not gp:
        raise HTTPException(status_code=404, detail="Gate Pass not found.")
    cfg = _get_or_create_config(db)
    if not _is_visible_to_user(gp, user, cfg):
        raise HTTPException(status_code=403, detail="This Gate Pass is awaiting Store Manager approval first.")
    return _serialize_gate_pass(gp, db, include_details=True)


@router.post("")
def create_gate_pass(payload: GatePassPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    gp_type = payload.gate_pass_type.strip()
    if gp_type not in ("Returnable", "Non-Returnable"):
        raise HTTPException(status_code=422, detail="Gate Pass Type must be Returnable or Non-Returnable.")
    if not payload.company_name.strip():
        raise HTTPException(status_code=422, detail="Company Name is required.")
    if not payload.items or not any((i.material_description or "").strip() and i.quantity > 0 for i in payload.items):
        raise HTTPException(status_code=422, detail="At least one material item with quantity > 0 is required.")

    cfg = _get_or_create_config(db)
    if payload.gate_pass_no and payload.gate_pass_no.strip():
        if not is_super_admin_user(user):
            raise HTTPException(status_code=403, detail="Only Super Admin can manually override Gate Pass No.")
        gp_no = payload.gate_pass_no.strip().upper()
        if db.query(GatePass).filter(GatePass.gate_pass_no == gp_no).first():
            raise HTTPException(status_code=409, detail=f"Gate Pass No. '{gp_no}' already exists.")
    else:
        gp_no = _generate_gate_pass_no(db, cfg)

    valid_items = [i for i in payload.items if (i.material_description or "").strip() and float(i.quantity or 0) > 0]
    total_qty = round(sum(float(i.quantity) for i in valid_items), 4)

    expected_date = payload.expected_return_date if gp_type == "Returnable" else None
    return_days = payload.return_within_days if gp_type == "Returnable" else None
    if gp_type == "Returnable" and expected_date and not return_days:
        return_days = max(0, (expected_date - payload.gate_pass_date).days)
    elif gp_type == "Returnable" and return_days is not None and not expected_date:
        expected_date = payload.gate_pass_date + timedelta(days=int(return_days))

    # Auto-pick Prepare By signature for the logged-in user (from 2 configured persons)
    auto_prepared_sig = (payload.prepared_by_signature or "").strip() or None
    if not auto_prepared_sig:
        if cfg.prepared_by_1_user_id and cfg.prepared_by_1_user_id == user.id and cfg.prepared_by_1_signature:
            auto_prepared_sig = cfg.prepared_by_1_signature
        elif cfg.prepared_by_2_user_id and cfg.prepared_by_2_user_id == user.id and cfg.prepared_by_2_signature:
            auto_prepared_sig = cfg.prepared_by_2_signature

    now_ist = _now_ist()
    gp = GatePass(
        gate_pass_no=gp_no,
        gate_pass_date=payload.gate_pass_date,
        company_name=payload.company_name.strip(),
        gate_pass_type=gp_type,
        party_company_name=(payload.party_company_name or payload.company_name).strip(),
        party_gstin=(payload.party_gstin or "").strip() or None,
        reason_for_sending=(payload.reason_for_sending or "").strip() or None,
        purchase_ref_no=(payload.purchase_ref_no or "").strip() or None,
        reference_date=payload.reference_date,
        vehicle_no=(payload.vehicle_no or "").strip() or None,
        contact_number=(payload.contact_number or "").strip() or None,
        material_received_by=(payload.material_received_by or "").strip() or None,
        prepared_by_signature=auto_prepared_sig,
        exit_through=payload.exit_through or "Hand Carry",
        courier_company_name=(payload.courier_company_name or "").strip() or None,
        awb_tracking_no=(payload.awb_tracking_no or "").strip() or None,
        parcel_dispatch_date=payload.parcel_dispatch_date,
        expected_return_date=expected_date,
        return_within_days=return_days,
        return_remarks=(payload.return_remarks or "").strip() or None if gp_type == "Returnable" else None,
        total_qty=total_qty,
        total_returned_qty=0.0,
        pending_qty=total_qty if gp_type == "Returnable" else 0.0,
        status="Issued / Return Pending" if gp_type == "Returnable" else "Issued",
        is_locked=False,
        approval_status="Pending",
        store_manager_user_id=cfg.store_manager_user_id,
        store_manager_name=cfg.store_manager_name,
        store_manager_status="Pending",
        authorized_user_id=cfg.authorized_user_id,
        authorized_name=cfg.authorized_name,
        authorized_status="Pending",
        created_by_id=user.id,
        created_by_name=_actor_name(user),
        updated_by_name=_actor_name(user),
        created_at=now_ist,
        updated_at=now_ist,
    )
    db.add(gp)
    db.flush()

    for idx, item in enumerate(valid_items, start=1):
        db.add(
            GatePassItem(
                gate_pass_id=gp.id,
                s_no=idx,
                material_description=item.material_description.strip(),
                quantity=float(item.quantity),
                unit=(item.unit or "Nos").strip(),
                approx_value=float(item.approx_value or 0),
                remarks=(item.remarks or "").strip() or None,
            )
        )

    _log_audit(
        db,
        gp.id,
        "CREATE",
        user,
        summary=f"Created {gp_type} Gate Pass {gp_no} with {len(valid_items)} item(s), total qty {total_qty}.",
    )
    db.commit()
    # Notify Store Manager first (sequential workflow: Store Manager -> Authorized Signatory)
    if gp.store_manager_user_id and gp.store_manager_user_id != user.id:
        _notify_gp_user(
            gp.store_manager_user_id,
            f"Gate Pass #{gp.gate_pass_no} — Approval Required",
            f"{gp.gate_pass_type} Gate Pass for {gp.company_name} (Qty: {gp.total_qty}) is awaiting Store Manager approval.",
            gp.id,
        )
    elif gp.store_manager_user_id:
        _notify_gp_user(
            gp.store_manager_user_id,
            f"Gate Pass #{gp.gate_pass_no} — Store Manager Approval Pending",
            f"{gp.gate_pass_type} Gate Pass for {gp.company_name} is ready for Store Manager approval.",
            gp.id,
        )
    return _serialize_gate_pass(gp, db, include_details=True)


@router.put("/{gate_pass_id}")
def update_gate_pass(
    gate_pass_id: int,
    payload: GatePassPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    gp = db.get(GatePass, gate_pass_id)
    if not gp:
        raise HTTPException(status_code=404, detail="Gate Pass not found.")

    is_admin = _is_admin(user, db)
    if gp.is_locked or gp.status in ("Closed", "Returned / Closed"):
        if not is_admin:
            raise HTTPException(status_code=403, detail="Closed Gate Pass is read-only. Only Admin can make corrections.")
        if not (payload.correction_reason or "").strip():
            raise HTTPException(status_code=422, detail="Correction reason is required when editing a closed Gate Pass.")

    # Only Super Admin can change gate_pass_no
    if payload.gate_pass_no and payload.gate_pass_no.strip().upper() != gp.gate_pass_no:
        if not is_super_admin_user(user):
            raise HTTPException(status_code=403, detail="Only Super Admin can change Gate Pass No.")
        new_no = payload.gate_pass_no.strip().upper()
        dup = db.query(GatePass).filter(GatePass.gate_pass_no == new_no, GatePass.id != gp.id).first()
        if dup:
            raise HTTPException(status_code=409, detail=f"Gate Pass No. '{new_no}' already exists.")
        gp.gate_pass_no = new_no

    gp_type = payload.gate_pass_type.strip()
    if gp_type not in ("Returnable", "Non-Returnable"):
        raise HTTPException(status_code=422, detail="Invalid Gate Pass Type.")

    valid_items = [i for i in payload.items if (i.material_description or "").strip() and float(i.quantity or 0) > 0]
    if not valid_items:
        raise HTTPException(status_code=422, detail="At least one material item with quantity > 0 is required.")
    new_total_qty = round(sum(float(i.quantity) for i in valid_items), 4)
    if gp_type == "Returnable" and new_total_qty < float(gp.total_returned_qty or 0) - 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Total quantity ({new_total_qty}) cannot be less than already returned quantity ({gp.total_returned_qty}).",
        )

    old_snap = {
        "gate_pass_no": gp.gate_pass_no,
        "company_name": gp.company_name,
        "total_qty": gp.total_qty,
        "status": gp.status,
    }

    gp.gate_pass_date = payload.gate_pass_date
    gp.company_name = payload.company_name.strip()
    gp.gate_pass_type = gp_type
    gp.party_company_name = (payload.party_company_name or payload.company_name).strip()
    gp.party_gstin = (payload.party_gstin or "").strip() or None
    gp.reason_for_sending = (payload.reason_for_sending or "").strip() or None
    gp.purchase_ref_no = (payload.purchase_ref_no or "").strip() or None
    gp.reference_date = payload.reference_date
    gp.vehicle_no = (payload.vehicle_no or "").strip() or None
    gp.contact_number = (payload.contact_number or "").strip() or None
    gp.material_received_by = (payload.material_received_by or "").strip() or None
    if payload.prepared_by_signature is not None:
        gp.prepared_by_signature = (payload.prepared_by_signature or "").strip() or None
    gp.exit_through = payload.exit_through or "Hand Carry"
    gp.courier_company_name = (payload.courier_company_name or "").strip() or None
    gp.awb_tracking_no = (payload.awb_tracking_no or "").strip() or None
    gp.parcel_dispatch_date = payload.parcel_dispatch_date

    if gp_type == "Returnable":
        gp.expected_return_date = payload.expected_return_date
        gp.return_within_days = payload.return_within_days
        gp.return_remarks = (payload.return_remarks or "").strip() or None
        gp.pending_qty = max(0.0, round(new_total_qty - float(gp.total_returned_qty or 0), 4))
    else:
        gp.expected_return_date = None
        gp.return_within_days = None
        gp.return_remarks = None
        gp.pending_qty = 0.0

    gp.total_qty = new_total_qty
    gp.updated_by_name = _actor_name(user)
    gp.updated_at = _now_ist()

    db.query(GatePassItem).filter(GatePassItem.gate_pass_id == gp.id).delete()
    for idx, item in enumerate(valid_items, start=1):
        db.add(
            GatePassItem(
                gate_pass_id=gp.id,
                s_no=idx,
                material_description=item.material_description.strip(),
                quantity=float(item.quantity),
                unit=(item.unit or "Nos").strip(),
                approx_value=float(item.approx_value or 0),
                remarks=(item.remarks or "").strip() or None,
            )
        )

    _log_audit(
        db,
        gp.id,
        "ADMIN_CORRECTION" if gp.is_locked else "UPDATE",
        user,
        summary=f"Updated Gate Pass {gp.gate_pass_no}. Total qty: {new_total_qty}.",
        old_values=old_snap,
        new_values={"company_name": gp.company_name, "total_qty": gp.total_qty, "status": gp.status},
        reason=(payload.correction_reason or "").strip() or None,
    )
    db.commit()
    return _serialize_gate_pass(gp, db, include_details=True)


@router.post("/{gate_pass_id}/returns")
def receive_material_back(
    gate_pass_id: int,
    payload: GatePassReturnPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    gp = db.get(GatePass, gate_pass_id)
    if not gp:
        raise HTTPException(status_code=404, detail="Gate Pass not found.")
    if gp.gate_pass_type != "Returnable":
        raise HTTPException(status_code=422, detail="Material return is only allowed for Returnable Gate Passes.")
    if gp.pending_qty <= 0 or gp.status in ("Returned / Closed", "Closed"):
        raise HTTPException(status_code=422, detail="This Gate Pass is already fully returned and closed.")

    ret_qty = round(float(payload.returned_qty or 0), 4)
    if ret_qty <= 0:
        raise HTTPException(status_code=422, detail="Returned Quantity must be greater than 0.")
    if ret_qty > float(gp.pending_qty or 0) + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Returned Quantity ({ret_qty}) cannot exceed remaining pending quantity ({gp.pending_qty}).",
        )

    new_returned = round(float(gp.total_returned_qty or 0) + ret_qty, 4)
    new_pending = max(0.0, round(float(gp.total_qty or 0) - new_returned, 4))

    db.add(
        GatePassReturn(
            gate_pass_id=gp.id,
            return_date=payload.return_date,
            returned_qty=ret_qty,
            pending_after_return=new_pending,
            material_received_by=(payload.material_received_by or "").strip() or None,
            remarks=(payload.remarks or "").strip() or None,
            created_by_id=user.id,
            created_by_name=_actor_name(user),
            created_at=_now_ist(),
        )
    )

    gp.total_returned_qty = new_returned
    gp.pending_qty = new_pending
    gp.actual_return_date = payload.return_date
    gp.updated_by_name = _actor_name(user)
    gp.updated_at = _now_ist()

    if new_pending <= 1e-6:
        gp.pending_qty = 0.0
        gp.status = "Returned / Closed"
        gp.is_locked = True
        gp.closed_at = _now_ist()
        gp.closed_by = _actor_name(user)
    else:
        gp.status = "Partially Returned"

    _log_audit(
        db,
        gp.id,
        "RETURN_RECEIVED",
        user,
        summary=f"Received {ret_qty} back on {payload.return_date}. Pending: {gp.pending_qty}. Status: {gp.status}.",
        reason=(payload.remarks or "").strip() or None,
    )
    db.commit()
    return _serialize_gate_pass(gp, db, include_details=True)


@router.post("/{gate_pass_id}/dispatch-close")
def mark_dispatched_and_close(
    gate_pass_id: int,
    payload: GatePassDispatchClosePayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    gp = db.get(GatePass, gate_pass_id)
    if not gp:
        raise HTTPException(status_code=404, detail="Gate Pass not found.")
    if gp.gate_pass_type != "Non-Returnable":
        raise HTTPException(status_code=422, detail="Use 'Receive Material Back' for Returnable Gate Passes.")
    if gp.status == "Closed" and gp.is_locked:
        raise HTTPException(status_code=422, detail="Gate Pass is already closed.")

    now_ist = _now_ist()
    gp.dispatch_date = payload.dispatch_date
    if payload.courier_company_name is not None:
        gp.courier_company_name = (payload.courier_company_name or "").strip() or None
    if payload.awb_tracking_no is not None:
        gp.awb_tracking_no = (payload.awb_tracking_no or "").strip() or None
    if payload.parcel_dispatch_date is not None:
        gp.parcel_dispatch_date = payload.parcel_dispatch_date
    gp.dispatch_remarks = (payload.dispatch_remarks or "").strip() or None
    gp.status = "Closed"
    gp.is_locked = True
    gp.closed_at = now_ist
    gp.closed_by = _actor_name(user)
    gp.updated_by_name = _actor_name(user)
    gp.updated_at = now_ist

    _log_audit(
        db,
        gp.id,
        "DISPATCH_CLOSE",
        user,
        summary=f"Marked dispatched & closed on {payload.dispatch_date} by {_actor_name(user)}.",
        reason=(payload.dispatch_remarks or "").strip() or None,
    )
    db.commit()
    return _serialize_gate_pass(gp, db, include_details=True)


@router.post("/{gate_pass_id}/approve")
def approve_gate_pass(
    gate_pass_id: int,
    payload: GatePassApprovalActionPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    gp = db.get(GatePass, gate_pass_id)
    if not gp:
        raise HTTPException(status_code=404, detail="Gate Pass not found.")

    role = payload.role.strip().lower()
    decision = payload.decision.strip()
    if decision not in ("Approved", "Rejected"):
        raise HTTPException(status_code=422, detail="Decision must be Approved or Rejected.")

    is_sa = is_super_admin_user(user)
    cfg = _get_or_create_config(db)
    now_ist = _now_ist()

    sm_uid = gp.store_manager_user_id or cfg.store_manager_user_id
    auth_uid = gp.authorized_user_id or cfg.authorized_user_id

    if role == "store_manager":
        if sm_uid and int(sm_uid) != int(user.id):
            raise HTTPException(status_code=403, detail="Only the assigned Store Manager can approve this step.")
        if not sm_uid and not is_sa:
            raise HTTPException(status_code=403, detail="Store Manager approver is not assigned.")
        gp.store_manager_user_id = sm_uid
        gp.store_manager_status = decision
        gp.store_manager_name = _actor_name(user)
        gp.store_manager_approved_at = now_ist
        if decision == "Approved":
            gp.store_manager_signature = (payload.signature or "").strip() or cfg.store_manager_signature or gp.store_manager_signature
        else:
            gp.store_manager_signature = None
    elif role == "authorized":
        # Sequential rule: Store Manager MUST approve FIRST before Authorized Signatory!
        if gp.store_manager_status != "Approved":
            raise HTTPException(
                status_code=422,
                detail="Store Manager approval is required first before Authorized Signatory can approve.",
            )
        if auth_uid and int(auth_uid) != int(user.id):
            raise HTTPException(status_code=403, detail="Only the assigned Authorized Signatory can approve this step.")
        if not auth_uid and not is_sa:
            raise HTTPException(status_code=403, detail="Authorized Signatory approver is not assigned.")
        gp.authorized_user_id = auth_uid
        gp.authorized_status = decision
        gp.authorized_name = _actor_name(user)
        gp.authorized_approved_at = now_ist
        if decision == "Approved":
            gp.authorized_signature = (payload.signature or "").strip() or cfg.authorized_signature or gp.authorized_signature
        else:
            gp.authorized_signature = None
    else:
        raise HTTPException(status_code=422, detail="Role must be store_manager or authorized.")

    if gp.store_manager_status == "Rejected" or gp.authorized_status == "Rejected":
        gp.approval_status = "Rejected"
    elif gp.store_manager_status == "Approved" and gp.authorized_status == "Approved":
        gp.approval_status = "Approved"
    else:
        gp.approval_status = "Pending"

    gp.updated_by_name = _actor_name(user)
    gp.updated_at = now_ist

    label = "Store Manager" if role == "store_manager" else "Authorized Signatory"
    _log_audit(
        db,
        gp.id,
        f"APPROVAL_{role.upper()}",
        user,
        summary=f"{label} marked as {decision}. Overall approval: {gp.approval_status}.",
        reason=(payload.remarks or "").strip() or None,
    )
    db.commit()

    # Send notifications for the next step / completion
    if role == "store_manager" and decision == "Approved":
        if auth_uid:
            _notify_gp_user(
                auth_uid,
                f"Gate Pass #{gp.gate_pass_no} — Awaiting Authorized Signatory Approval",
                f"Store Manager approved Gate Pass #{gp.gate_pass_no} ({gp.company_name}). Please review and approve.",
                gp.id,
            )
    elif decision == "Rejected":
        if gp.created_by_id and gp.created_by_id != user.id:
            _notify_gp_user(
                gp.created_by_id,
                f"Gate Pass #{gp.gate_pass_no} — Rejected",
                f"{label} rejected Gate Pass #{gp.gate_pass_no}.",
                gp.id,
            )
    elif role == "authorized" and decision == "Approved":
        if gp.created_by_id and gp.created_by_id != user.id:
            _notify_gp_user(
                gp.created_by_id,
                f"Gate Pass #{gp.gate_pass_no} — Fully Approved",
                f"Gate Pass #{gp.gate_pass_no} is now fully approved and ready to print.",
                gp.id,
            )
    return _serialize_gate_pass(gp, db, include_details=True)
