from datetime import date, datetime, timezone
import json
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import event, func
from sqlalchemy.orm import Session

from app import notifications
from app.database import get_db
from app.models.models import (
    HREmployee,
    POLineItem,
    ProdAuditLog,
    ProdCouplerStockTx,
    ProdDispatch,
    ProdEmployeeAssignment,
    ProdEntry,
    ProdMachine,
    ProdMachineDailyActivity,
    ProdMachineDowntime,
    ProdPacking,
    ProdPlan,
    ProdProductSize,
    ProdQualityInspection,
    ProdRawMaterialBatch,
    ProdRawMaterialIssue,
    ProdRejection,
    ProdSetting,
    ProdShift,
    ProdStageStock,
    ProdStageStockLedger,
    ProdUserPermission,
    PurchaseOrder,
    StorePurchaseItem,
    SystemLog,
    User,
)
from app.utils.auth import application_role, get_current_user, require_super_admin

router = APIRouter(prefix="/api/production", tags=["Production Management"])

DEFAULT_SETTINGS = {
    "product_categories": ["Standard Coupler", "Non Standard Coupler"],
    "machine_categories": ["Rod Cutting Machine", "Drilling Machine", "CNC Machine", "Punching Machine"],
    "operator_names": [],
    "operator_names_micropile": [],
    "operator_names_dcp": [],
    "rejection_reasons": [
        "Size Not OK",
        "Thread Defect",
        "Drilling Defect",
        "Surface Defect",
        "Dimension Mismatch",
        "Burr / Crack",
        "Tool Breakage",
        "Other",
    ],
    "packing_types": ["Corrugated Box", "Gunny Bag", "Wooden Crate", "Pallet"],
    "unit_settings": {"raw_material_units": ["KG", "NOS"], "production_unit": "NOS"},
    "approval_rules": {
        "require_approval_for_lock": True,
        "allow_rework_return": True,
        "auto_lock_on_approve": True,
    },
}

STAGE_ORDER = [
    "cutting_pending",
    "drilling_pending",
    "cnc_pending",
    "quality_pending",
    "punching_pending",
    "packing_pending",
    "finished_goods",
    "rejected_stock",
    "wastage_stock",
]


def _actor_name(user: User) -> str:
    return getattr(user, "name", None) or getattr(user, "email", None) or f"User#{user.id}"


_PROD_ENTITY_LABELS = {
    "ProdSetting": "Settings",
    "ProdProductSize": "Product Size",
    "ProdMachine": "Machine",
    "ProdMachineDowntime": "Machine Downtime",
    "ProdMachineDailyActivity": "Machine Activity",
    "ProdShift": "Shift",
    "ProdEmployeeAssignment": "Employee Assignment",
    "ProdPlan": "Production Plan",
    "ProdRawMaterialBatch": "Raw Material Batch",
    "ProdRawMaterialIssue": "Raw Material Issue",
    "ProdEntry": "Production Entry",
    "ProdQualityInspection": "Quality Inspection",
    "ProdRejection": "Rejection / Rework",
    "ProdPacking": "Packing",
    "ProdDispatch": "Dispatch",
    "ProdStageStock": "Stage / FG Stock",
}


def _format_prod_log(entity_type: str, entity_id: Optional[int], action: str, actor: str, new_values: Optional[dict] = None, reason: Optional[str] = None) -> tuple[str, str]:
    label = _PROD_ENTITY_LABELS.get(entity_type, entity_type.replace("Prod", ""))
    act_nice = action.replace("_", " ").title()
    nice_action = f"{label} {act_nice}"
    parts = [f"{nice_action} by {actor}."]
    if entity_id is not None:
        parts.append(f"Ref #{entity_id}.")
    if reason:
        parts.append(f"Reason: {reason}")
    elif isinstance(new_values, dict):
        preview = []
        for k in ("machine_name", "size_label", "shift_name", "product_name", "batch_no", "challan_no", "invoice_no", "status", "quantity", "qty", "qty_pcs", "output_qty", "operator_name"):
            if new_values.get(k) not in (None, ""):
                preview.append(f"{k.replace('_', ' ')}: {new_values[k]}")
            if len(preview) >= 3:
                break
        if preview:
            parts.append(" | ".join(preview))
    return nice_action[:200], " ".join(parts)


@event.listens_for(Session, "after_commit")
def _broadcast_prod_system_logs(session: Session) -> None:
    pending = session.info.pop("_prod_sys_logs", None)
    if not pending:
        return
    for entry in pending:
        try:
            notifications.broadcast(entry)
        except Exception:
            pass


@event.listens_for(Session, "after_rollback")
def _clear_prod_system_logs(session: Session) -> None:
    session.info.pop("_prod_sys_logs", None)


def _log_audit(
    db: Session,
    entity_type: str,
    entity_id: Optional[int],
    action: str,
    user: User,
    old_values: Optional[dict] = None,
    new_values: Optional[dict] = None,
    reason: Optional[str] = None,
) -> None:
    actor = _actor_name(user)
    db.add(
        ProdAuditLog(
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            old_values_json=json.dumps(old_values, default=str) if old_values is not None else None,
            new_values_json=json.dumps(new_values, default=str) if new_values is not None else None,
            reason=reason,
            performed_by=actor,
        )
    )
    try:
        nice_action, details = _format_prod_log(entity_type, entity_id, action, actor, new_values=new_values, reason=reason)
        entity_name = None
        if isinstance(new_values, dict):
            entity_name = new_values.get("machine_name") or new_values.get("size_label") or new_values.get("shift_name") or new_values.get("batch_no") or new_values.get("name")
        sys_log = SystemLog(
            action=nice_action,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_name=str(entity_name)[:300] if entity_name else _PROD_ENTITY_LABELS.get(entity_type, entity_type),
            details=details,
            user=actor,
            workspace="Production",
            status="Success",
        )
        db.add(sys_log)
        db.flush()
        db.info.setdefault("_prod_sys_logs", []).append(
            SimpleNamespace(
                id=sys_log.id,
                action=sys_log.action,
                entity_type=sys_log.entity_type,
                entity_id=sys_log.entity_id,
                entity_name=sys_log.entity_name,
                details=sys_log.details,
                changed_fields=sys_log.changed_fields,
                status=sys_log.status,
                user=sys_log.user,
                workspace="Production",
                created_at=sys_log.created_at or datetime.now(timezone.utc),
            )
        )
    except Exception:
        pass


def _ensure_defaults(db: Session) -> None:
    # Seed default Day & Night shifts if empty
    if db.query(ProdShift).count() == 0:
        db.add(
            ProdShift(
                shift_name="Day Shift",
                start_time="08:00",
                end_time="20:00",
                is_active=True,
                created_by="System",
            )
        )
        db.add(
            ProdShift(
                shift_name="Night Shift",
                start_time="20:00",
                end_time="08:00",
                is_active=True,
                created_by="System",
            )
        )
        db.commit()

    # Seed default settings if empty
    if db.query(ProdSetting).count() == 0:
        for k, v in DEFAULT_SETTINGS.items():
            db.add(ProdSetting(setting_key=k, setting_value=json.dumps(v), updated_by="System"))
        db.commit()


def _get_settings_dict(db: Session) -> dict:
    _ensure_defaults(db)
    rows = db.query(ProdSetting).all()
    result = dict(DEFAULT_SETTINGS)
    for r in rows:
        try:
            result[r.setting_key] = json.loads(r.setting_value or "{}")
        except Exception:
            pass
    return result


def get_prod_permissions(user: User, db: Session) -> dict:
    if getattr(user, "is_super_admin", False) or application_role(user, db, "production") == "admin":
        return {
            "prod_role": "admin",
            "can_manage_machines": True,
            "can_manage_settings": True,
            "can_manage_shifts": True,
            "can_assign_employees": True,
            "can_create_plan": True,
            "can_enter_production": True,
            "can_quality_inspect": True,
            "can_packing": True,
            "can_approve_entries": True,
            "can_correct_entries": True,
            "can_view_reports": True,
        }
    perm = db.query(ProdUserPermission).filter(ProdUserPermission.user_id == user.id).first()
    if perm:
        return {
            "prod_role": perm.prod_role,
            "can_manage_machines": bool(perm.can_manage_machines),
            "can_manage_settings": bool(perm.can_manage_settings),
            "can_manage_shifts": bool(perm.can_manage_shifts),
            "can_assign_employees": bool(perm.can_assign_employees),
            "can_create_plan": bool(perm.can_create_plan),
            "can_enter_production": bool(perm.can_enter_production),
            "can_quality_inspect": bool(perm.can_quality_inspect),
            "can_packing": bool(perm.can_packing),
            "can_approve_entries": bool(perm.can_approve_entries),
            "can_correct_entries": bool(perm.can_correct_entries),
            "can_view_reports": bool(perm.can_view_reports),
        }
    # Default read/operator level for standard user
    return {
        "prod_role": "machine_operator",
        "can_manage_machines": False,
        "can_manage_settings": False,
        "can_manage_shifts": False,
        "can_assign_employees": False,
        "can_create_plan": False,
        "can_enter_production": True,
        "can_quality_inspect": False,
        "can_packing": False,
        "can_approve_entries": False,
        "can_correct_entries": False,
        "can_view_reports": True,
    }


def _require_perm(user: User, db: Session, perm_key: str, detail: str = "Permission denied.") -> dict:
    perms = get_prod_permissions(user, db)
    if not perms.get(perm_key):
        raise HTTPException(status_code=403, detail=detail)
    return perms


def _get_or_create_stage_stock(db: Session, product_size_id: int, coupler_size: str, stage: str) -> ProdStageStock:
    row = (
        db.query(ProdStageStock)
        .filter(ProdStageStock.product_size_id == product_size_id, ProdStageStock.stage == stage)
        .first()
    )
    if not row:
        row = ProdStageStock(
            product_size_id=product_size_id,
            coupler_size=coupler_size,
            stage=stage,
            opening_qty=0.0,
            received_qty=0.0,
            processed_qty=0.0,
            accepted_qty=0.0,
            rejected_qty=0.0,
            closing_qty=0.0,
            pending_qty=0.0,
        )
        db.add(row)
        db.flush()
    return row


def _adjust_stage_stock(
    db: Session,
    product_size_id: int,
    coupler_size: str,
    stage: str,
    user: User,
    tx_type: str,
    received_delta: float = 0.0,
    processed_delta: float = 0.0,
    accepted_delta: float = 0.0,
    rejected_delta: float = 0.0,
    pending_delta: float = 0.0,
    reference_type: Optional[str] = None,
    reference_id: Optional[int] = None,
    machine_id: Optional[int] = None,
    plan_id: Optional[int] = None,
    remarks: Optional[str] = None,
) -> ProdStageStock:
    row = _get_or_create_stage_stock(db, product_size_id, coupler_size, stage)
    new_pending = round(float(row.pending_qty or 0) + pending_delta, 4)
    if new_pending < -1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Insufficient pending stock at '{stage}' for size '{coupler_size}'. Available: {row.pending_qty}, required: {abs(pending_delta)}.",
        )
    row.received_qty = max(0.0, round(float(row.received_qty or 0) + received_delta, 4))
    row.processed_qty = max(0.0, round(float(row.processed_qty or 0) + processed_delta, 4))
    row.accepted_qty = max(0.0, round(float(row.accepted_qty or 0) + accepted_delta, 4))
    row.rejected_qty = max(0.0, round(float(row.rejected_qty or 0) + rejected_delta, 4))
    row.pending_qty = max(0.0, new_pending)
    row.closing_qty = row.pending_qty

    if pending_delta != 0 or received_delta != 0:
        db.add(
            ProdStageStockLedger(
                product_size_id=product_size_id,
                coupler_size=coupler_size,
                stage=stage,
                tx_type=tx_type,
                qty_change=pending_delta if pending_delta != 0 else received_delta,
                balance_after=row.pending_qty,
                reference_type=reference_type,
                reference_id=reference_id,
                machine_id=machine_id,
                plan_id=plan_id,
                remarks=remarks,
                created_by=_actor_name(user),
            )
        )
    return row


def _next_seq(db: Session, model_cls, col_attr, prefix: str) -> str:
    year = date.today().year
    like_prefix = f"{prefix}-{year}-"
    count = db.query(model_cls).filter(col_attr.like(f"{like_prefix}%")).count()
    return f"{like_prefix}{count + 1:04d}"


def _parse_hhmm_minutes(t1: str, t2: str) -> float:
    try:
        h1, m1 = [int(x) for x in t1.strip().split(":")[:2]]
        h2, m2 = [int(x) for x in t2.strip().split(":")[:2]]
        mins1 = h1 * 60 + m1
        mins2 = h2 * 60 + m2
        if mins2 < mins1:
            mins2 += 24 * 60
        return float(mins2 - mins1)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# SCHEMAS
# ---------------------------------------------------------------------------

class ProductSizePayload(BaseModel):
    unit: str = "coupler"
    product_name: str = "Rebar Coupler"
    product_category: str = "Standard Coupler"
    coupler_size: str
    required_rod_diameter: str = ""
    cutting_length: str = ""
    drilling_specs: Optional[str] = None
    cnc_specs: Optional[str] = None
    punching_specs: Optional[str] = None
    description: Optional[str] = None
    is_active: bool = True


class MachinePayload(BaseModel):
    machine_name: str
    machine_code: str
    machine_type: str
    capacity: Optional[str] = None
    location: Optional[str] = None
    installation_date: Optional[date] = None
    status: str = "Running"
    maintenance_details: Optional[str] = None
    description: Optional[str] = None
    daily_working_hours: float = 8.0
    is_active: bool = True


class ShiftPayload(BaseModel):
    shift_name: str
    start_time: str = "08:00"
    end_time: str = "20:00"
    incharge_employee_id: Optional[int] = None
    is_active: bool = True


class MachineDailyActivityPayload(BaseModel):
    machine_id: int
    activity_date: date
    shift: str = "Day Shift"
    start_time: Optional[str] = None
    stop_time: Optional[str] = None
    operator_name: str
    running_hours: float = 0.0
    breaktime_hours: float = 0.0
    production_qty: float = 0.0
    production_unit: str = "Nos"
    machine_status: str = "Running"
    downtime_reason: Optional[str] = None
    maintenance_details: Optional[str] = None
    remarks: Optional[str] = None


class AssignmentPayload(BaseModel):
    employee_id: int
    machine_id: int
    shift_id: int
    role_type: str = "Operator"
    assigned_date: Optional[date] = None


class PlanPayload(BaseModel):
    production_type: str = "stock"
    po_id: Optional[int] = None
    po_line_item_id: Optional[int] = None
    customer_name: Optional[str] = None
    po_number: Optional[str] = None
    product_name: str = "Rebar Coupler"
    product_size_id: int
    target_quantity: float
    delivery_date: Optional[date] = None
    start_date: Optional[date] = None
    priority: str = "Normal"
    status: str = "Planned"
    remarks: Optional[str] = None


class RawMaterialBatchPayload(BaseModel):
    store_item_id: Optional[int] = None
    material_name: str
    material_grade: Optional[str] = None
    rod_diameter: str
    rod_length: Optional[str] = None
    batch_number: str
    received_date: date
    total_rods_nos: float
    total_weight_kg: float = 0.0
    remarks: Optional[str] = None


class RawMaterialIssuePayload(BaseModel):
    batch_id: int
    plan_id: Optional[int] = None
    machine_id: Optional[int] = None
    shift_id: Optional[int] = None
    issue_date: date
    issued_rods_nos: float
    issued_weight_kg: float
    remarks: Optional[str] = None


class ProductionEntryPayload(BaseModel):
    stage: str  # cutting, drilling, cnc, punching
    production_date: date
    shift_id: int
    machine_id: int
    plan_id: Optional[int] = None
    production_type: str = "stock"
    product_size_id: int
    batch_id: Optional[int] = None
    batch_number: Optional[str] = None
    rods_issued_nos: float = 0.0
    rod_weight_kg: float = 0.0
    wastage_kg: float = 0.0
    processed_qty: float
    accepted_qty: float
    rejected_qty: float = 0.0
    rejection_reason: Optional[str] = None
    operator_id: Optional[int] = None
    operator_name: Optional[str] = None
    helper_id: Optional[int] = None
    incharge_id: Optional[int] = None
    incharge_name: Optional[str] = None
    remarks: Optional[str] = None


class EntryCorrectionPayload(BaseModel):
    processed_qty: float
    accepted_qty: float
    rejected_qty: float = 0.0
    wastage_kg: float = 0.0
    production_date: Optional[date] = None
    shift_id: Optional[int] = None
    product_size_id: Optional[int] = None
    operator_name: Optional[str] = None
    incharge_name: Optional[str] = None
    rejection_reason: Optional[str] = None
    remarks: Optional[str] = None
    reason: Optional[str] = "Edited via Production Entry form"


class QualityInspectionPayload(BaseModel):
    inspection_date: date
    shift_id: int
    machine_id: Optional[int] = None
    plan_id: Optional[int] = None
    product_size_id: int
    received_qty: float
    accepted_qty: float
    rejected_qty: float = 0.0
    defect_type: Optional[str] = None
    actual_size: Optional[str] = None
    required_size: Optional[str] = None
    inspector_id: Optional[int] = None
    inspector_name: Optional[str] = None
    remarks: Optional[str] = None


class ReworkActionPayload(BaseModel):
    rework_status: str  # Approved for Rework, Rework Completed, Scrap
    target_stage: Optional[str] = None
    remarks: Optional[str] = None


class PackingPayload(BaseModel):
    packing_date: date
    plan_id: Optional[int] = None
    production_type: str = "stock"
    product_name: str = "Rebar Coupler"
    product_size_id: int
    packed_qty: float
    rejected_qty: float = 0.0
    box_quantity: int = 0
    pieces_per_box: int = 0
    packing_type: str = "Corrugated Box"
    employee_id: Optional[int] = None
    employee_name: Optional[str] = None
    batch_number: Optional[str] = None
    remarks: Optional[str] = None


class DowntimePayload(BaseModel):
    machine_id: int
    downtime_date: date
    shift_id: Optional[int] = None
    start_time: str
    end_time: str
    breakdown_reason: str
    maintenance_work: Optional[str] = None
    responsible_person: Optional[str] = None
    remarks: Optional[str] = None


class UserPermPayload(BaseModel):
    prod_role: str = "machine_operator"
    can_manage_machines: bool = False
    can_manage_settings: bool = False
    can_manage_shifts: bool = False
    can_assign_employees: bool = False
    can_create_plan: bool = False
    can_enter_production: bool = True
    can_quality_inspect: bool = False
    can_packing: bool = False
    can_approve_entries: bool = False
    can_correct_entries: bool = False
    can_view_reports: bool = True


# ---------------------------------------------------------------------------
# PERMISSIONS & SETTINGS
# ---------------------------------------------------------------------------

@router.get("/permissions/me")
def my_prod_permissions(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _ensure_defaults(db)
    return get_prod_permissions(user, db)


@router.get("/permissions")
def list_prod_permissions(user: User = Depends(require_super_admin), db: Session = Depends(get_db)):
    users = db.query(User).filter(User.is_active.is_(True)).order_by(User.name).all()
    perms_by_uid = {p.user_id: p for p in db.query(ProdUserPermission).all()}
    out = []
    for u in users:
        p = perms_by_uid.get(u.id)
        out.append({
            "user_id": u.id,
            "name": u.name,
            "email": u.email,
            "is_super_admin": bool(u.is_super_admin),
            **(get_prod_permissions(u, db) if (u.is_super_admin or p) else {
                "prod_role": "machine_operator",
                "can_manage_machines": False,
                "can_manage_settings": False,
                "can_manage_shifts": False,
                "can_assign_employees": False,
                "can_create_plan": False,
                "can_enter_production": True,
                "can_quality_inspect": False,
                "can_packing": False,
                "can_approve_entries": False,
                "can_correct_entries": False,
                "can_view_reports": True,
            }),
        })
    return out


@router.put("/permissions/{user_id}")
def update_user_prod_permissions(
    user_id: int,
    payload: UserPermPayload,
    actor: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    row = db.query(ProdUserPermission).filter(ProdUserPermission.user_id == user_id).first()
    if not row:
        row = ProdUserPermission(user_id=user_id)
        db.add(row)
    for k, v in payload.model_dump().items():
        setattr(row, k, v)
    row.updated_by = _actor_name(actor)
    _log_audit(db, "ProdUserPermission", user_id, "UPDATE", actor, new_values=payload.model_dump())
    db.commit()
    return {"ok": True, **get_prod_permissions(u, db)}


@router.get("/settings")
def get_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _get_settings_dict(db)


@router.put("/settings")
def update_settings(payload: dict[str, Any], user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_settings", "Admin/Settings permission required.")
    for k, v in payload.items():
        row = db.query(ProdSetting).filter(ProdSetting.setting_key == k).first()
        if not row:
            row = ProdSetting(setting_key=k, setting_value=json.dumps(v), updated_by=_actor_name(user))
            db.add(row)
        else:
            row.setting_value = json.dumps(v)
            row.updated_by = _actor_name(user)
    _log_audit(db, "ProdSetting", None, "UPDATE", user, new_values=payload)
    db.commit()
    return _get_settings_dict(db)


VALID_PROD_UNITS = {"coupler", "micropile", "dcp"}


def _normalize_unit(unit: Optional[str]) -> str:
    u = str(unit or "coupler").strip().lower()
    if u in ("micropipe", "micro_pipe", "micro-pipe", "micro_pile", "micro-pile"):
        u = "micropile"
    if u not in VALID_PROD_UNITS:
        return "coupler"
    return u


def _operator_setting_key(unit: str) -> str:
    if unit == "micropile":
        return "operator_names_micropile"
    if unit == "dcp":
        return "operator_names_dcp"
    return "operator_names"


@router.put("/operator-names")
def save_operator_names(payload: dict[str, Any], user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    names = payload.get("operator_names")
    if not isinstance(names, list):
        raise HTTPException(status_code=422, detail="operator_names must be a list.")
    unit = _normalize_unit(payload.get("unit"))
    setting_key = _operator_setting_key(unit)
    cleaned = []
    seen = set()
    for n in names:
        s = str(n or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            cleaned.append(s)
    row = db.query(ProdSetting).filter(ProdSetting.setting_key == setting_key).first()
    if not row:
        row = ProdSetting(setting_key=setting_key, setting_value=json.dumps(cleaned), updated_by=_actor_name(user))
        db.add(row)
    else:
        row.setting_value = json.dumps(cleaned)
        row.updated_by = _actor_name(user)
    _log_audit(db, "ProdSetting", None, "UPDATE_OPERATORS", user, new_values={"unit": unit, setting_key: cleaned})
    db.commit()
    return {"ok": True, "unit": unit, "operator_names": cleaned}


# ---------------------------------------------------------------------------
# PRODUCT SIZES
# ---------------------------------------------------------------------------

class CategoryRenamePayload(BaseModel):
    old_name: str
    new_name: str


@router.put("/machine-categories/rename")
def rename_machine_category(payload: CategoryRenamePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_machines", "Admin permission required to manage machine categories.")
    old_name = payload.old_name.strip()
    new_name = payload.new_name.strip()
    if not old_name or not new_name:
        raise HTTPException(status_code=422, detail="Category name is required.")
    settings_dict = _get_settings_dict(db)
    cats = list(settings_dict.get("machine_categories") or [])
    if old_name.lower() != new_name.lower() and any(c.lower() == new_name.lower() for c in cats):
        raise HTTPException(status_code=409, detail=f"Category '{new_name}' already exists.")
    updated_cats = [new_name if c.lower() == old_name.lower() else c for c in cats]
    if not any(c.lower() == new_name.lower() for c in updated_cats):
        updated_cats.append(new_name)
    row = db.query(ProdSetting).filter(ProdSetting.setting_key == "machine_categories").first()
    if not row:
        row = ProdSetting(setting_key="machine_categories", setting_value=json.dumps(updated_cats), updated_by=_actor_name(user))
        db.add(row)
    else:
        row.setting_value = json.dumps(updated_cats)
        row.updated_by = _actor_name(user)
    db.query(ProdMachine).filter(ProdMachine.machine_type == old_name).update({"machine_type": new_name, "updated_by": _actor_name(user)})
    _log_audit(db, "ProdSetting", None, "RENAME_CATEGORY", user, old_values={"name": old_name}, new_values={"name": new_name})
    db.commit()
    return {"ok": True, "machine_categories": updated_cats}


@router.delete("/machine-categories")
def delete_machine_category(name: str = Query(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_machines", "Admin permission required to manage machine categories.")
    target = name.strip()
    if not target:
        raise HTTPException(status_code=422, detail="Category name is required.")
    used_count = db.query(ProdMachine).filter(ProdMachine.machine_type == target).count()
    if used_count > 0:
        raise HTTPException(status_code=409, detail=f"Cannot delete '{target}' because {used_count} machine(s) are assigned to it.")
    settings_dict = _get_settings_dict(db)
    cats = [c for c in (settings_dict.get("machine_categories") or []) if c.lower() != target.lower()]
    if not cats:
        raise HTTPException(status_code=400, detail="At least one machine category must remain.")
    row = db.query(ProdSetting).filter(ProdSetting.setting_key == "machine_categories").first()
    if not row:
        row = ProdSetting(setting_key="machine_categories", setting_value=json.dumps(cats), updated_by=_actor_name(user))
        db.add(row)
    else:
        row.setting_value = json.dumps(cats)
        row.updated_by = _actor_name(user)
    _log_audit(db, "ProdSetting", None, "DELETE_CATEGORY", user, old_values={"name": target})
    db.commit()
    return {"ok": True, "machine_categories": cats}


@router.get("/sizes")
def list_sizes(
    active_only: bool = False,
    unit: Optional[str] = "coupler",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(ProdProductSize)
    norm_unit = _normalize_unit(unit)
    q = q.filter(ProdProductSize.unit == norm_unit)
    if active_only:
        q = q.filter(ProdProductSize.is_active.is_(True))
    return [
        {
            "id": s.id,
            "unit": s.unit,
            "product_name": s.product_name,
            "product_category": s.product_category,
            "coupler_size": s.coupler_size,
            "required_rod_diameter": s.required_rod_diameter,
            "cutting_length": s.cutting_length,
            "drilling_specs": s.drilling_specs,
            "cnc_specs": s.cnc_specs,
            "punching_specs": s.punching_specs,
            "description": s.description,
            "is_active": s.is_active,
            "created_by": s.created_by,
            "updated_by": s.updated_by,
        }
        for s in q.order_by(ProdProductSize.coupler_size).all()
    ]


@router.post("/sizes")
def create_size(payload: ProductSizePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_settings", "Permission required to manage product sizes.")
    size_clean = payload.coupler_size.strip()
    if not size_clean:
        raise HTTPException(status_code=422, detail="Size is required.")
    norm_unit = _normalize_unit(payload.unit)
    if (
        db.query(ProdProductSize)
        .filter(
            ProdProductSize.unit == norm_unit,
            func.lower(ProdProductSize.coupler_size) == size_clean.lower(),
        )
        .first()
    ):
        raise HTTPException(status_code=409, detail=f"Size '{size_clean}' already exists for {norm_unit}.")
    data = payload.model_dump()
    data["unit"] = norm_unit
    data["coupler_size"] = size_clean
    obj = ProdProductSize(**data, created_by=_actor_name(user), updated_by=_actor_name(user))
    db.add(obj)
    db.flush()
    _log_audit(db, "ProdProductSize", obj.id, "CREATE", user, new_values=data)
    db.commit()
    return {"id": obj.id, "unit": obj.unit, "coupler_size": obj.coupler_size}


@router.put("/sizes/{size_id}")
def update_size(size_id: int, payload: ProductSizePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_settings", "Permission required to manage product sizes.")
    obj = db.get(ProdProductSize, size_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Product size not found.")
    norm_unit = _normalize_unit(payload.unit or obj.unit)
    size_clean = payload.coupler_size.strip()
    if not size_clean:
        raise HTTPException(status_code=422, detail="Size is required.")
    dup = (
        db.query(ProdProductSize)
        .filter(
            ProdProductSize.unit == norm_unit,
            func.lower(ProdProductSize.coupler_size) == size_clean.lower(),
            ProdProductSize.id != size_id,
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail=f"Size '{size_clean}' already exists for {norm_unit}.")
    old = {"unit": obj.unit, "coupler_size": obj.coupler_size, "cutting_length": obj.cutting_length, "is_active": obj.is_active}
    data = payload.model_dump()
    data["unit"] = norm_unit
    data["coupler_size"] = size_clean
    for k, v in data.items():
        setattr(obj, k, v)
    obj.updated_by = _actor_name(user)
    _log_audit(db, "ProdProductSize", obj.id, "UPDATE", user, old_values=old, new_values=data)
    db.commit()
    return {"ok": True, "id": obj.id, "unit": obj.unit}


# ---------------------------------------------------------------------------
# MACHINES & DOWNTIME
# ---------------------------------------------------------------------------

@router.get("/machines")
def list_machines(
    machine_type: Optional[str] = None,
    active_only: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(ProdMachine)
    if machine_type:
        q = q.filter(ProdMachine.machine_type == machine_type)
    if active_only:
        q = q.filter(ProdMachine.is_active.is_(True))
    machines = q.order_by(ProdMachine.machine_type, ProdMachine.machine_name).all()
    today = date.today()
    downtimes_today = (
        db.query(ProdMachineDowntime.machine_id, func.sum(ProdMachineDowntime.total_downtime_minutes))
        .filter(ProdMachineDowntime.downtime_date == today)
        .group_by(ProdMachineDowntime.machine_id)
        .all()
    )
    dt_map = {m_id: float(mins or 0) for m_id, mins in downtimes_today}
    act_rows = (
        db.query(ProdMachineDailyActivity)
        .order_by(ProdMachineDailyActivity.id.asc())
        .all()
    )
    act_today_map: dict[int, dict[str, Any]] = {}
    act_total_map: dict[int, dict[str, Any]] = {}
    bd_map: dict[int, dict[str, Any]] = {}
    for a in act_rows:
        tot_bucket = act_total_map.setdefault(a.machine_id, {"running_hours": 0.0, "breaktime_hours": 0.0, "production_qty": 0.0, "production_unit": a.production_unit or "Nos"})
        tot_bucket["running_hours"] += float(a.running_hours or 0.0)
        tot_bucket["breaktime_hours"] += float(a.breaktime_hours or 0.0)
        tot_bucket["production_qty"] += float(a.production_qty or 0.0)
        if a.production_unit:
            tot_bucket["production_unit"] = a.production_unit
        if a.machine_status == "Breakdown":
            bd_bucket = bd_map.setdefault(a.machine_id, {"hours": 0.0, "count": 0, "latest_time": None})
            bd_bucket["hours"] += float(a.breaktime_hours or 0.0)
            bd_bucket["count"] += 1
            if a.start_time:
                bd_bucket["latest_time"] = f"{a.start_time} - {a.stop_time or 'Ongoing'}"
        if a.activity_date == today:
            t_bucket = act_today_map.setdefault(a.machine_id, {"running_hours": 0.0, "breaktime_hours": 0.0, "production_qty": 0.0, "production_unit": a.production_unit or "Nos"})
            t_bucket["running_hours"] += float(a.running_hours or 0.0)
            t_bucket["breaktime_hours"] += float(a.breaktime_hours or 0.0)
            t_bucket["production_qty"] += float(a.production_qty or 0.0)
            if a.production_unit:
                t_bucket["production_unit"] = a.production_unit
    return [
        {
            "id": m.id,
            "machine_name": m.machine_name,
            "machine_code": m.machine_code,
            "machine_type": m.machine_type,
            "capacity": m.capacity,
            "location": m.location,
            "installation_date": str(m.installation_date) if m.installation_date else None,
            "status": m.status,
            "maintenance_details": m.maintenance_details,
            "description": m.description,
            "daily_working_hours": m.daily_working_hours,
            "today_downtime_minutes": dt_map.get(m.id, 0.0),
            "today_running_hours": round(act_today_map.get(m.id, {}).get("running_hours", 0.0), 2),
            "today_breaktime_hours": round(act_today_map.get(m.id, {}).get("breaktime_hours", 0.0), 2),
            "today_production_qty": round(act_today_map.get(m.id, {}).get("production_qty", 0.0), 2),
            "today_production_unit": act_today_map.get(m.id, {}).get("production_unit", "Nos"),
            "total_running_hours": round(act_total_map.get(m.id, {}).get("running_hours", 0.0), 2),
            "total_breaktime_hours": round(act_total_map.get(m.id, {}).get("breaktime_hours", 0.0), 2),
            "total_production_qty": round(act_total_map.get(m.id, {}).get("production_qty", 0.0), 2),
            "total_production_unit": act_total_map.get(m.id, {}).get("production_unit", "Nos"),
            "total_breakdown_hours": round(bd_map.get(m.id, {}).get("hours", 0.0), 2),
            "breakdown_count": bd_map.get(m.id, {}).get("count", 0),
            "latest_breakdown_time": bd_map.get(m.id, {}).get("latest_time"),
            "is_active": m.is_active,
        }
        for m in machines
    ]


@router.post("/machines")
def create_machine(payload: MachinePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_machines", "Admin permission required to manage machines.")
    code = payload.machine_code.strip()
    if db.query(ProdMachine).filter(func.lower(ProdMachine.machine_code) == code.lower()).first():
        raise HTTPException(status_code=409, detail=f"Machine code '{code}' already exists.")
    obj = ProdMachine(**payload.model_dump(), created_by=_actor_name(user), updated_by=_actor_name(user))
    obj.machine_code = code
    db.add(obj)
    db.flush()
    _log_audit(db, "ProdMachine", obj.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": obj.id, "machine_name": obj.machine_name}


@router.put("/machines/{machine_id}")
def update_machine(machine_id: int, payload: MachinePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_machines", "Admin permission required to manage machines.")
    obj = db.get(ProdMachine, machine_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Machine not found.")
    old = {"machine_name": obj.machine_name, "status": obj.status, "is_active": obj.is_active}
    for k, v in payload.model_dump().items():
        setattr(obj, k, v)
    obj.updated_by = _actor_name(user)
    _log_audit(db, "ProdMachine", obj.id, "UPDATE", user, old_values=old, new_values=payload.model_dump())
    db.commit()
    return {"ok": True, "id": obj.id}


@router.delete("/machines/{machine_id}")
def delete_machine(machine_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_machines", "Admin permission required to delete machines.")
    obj = db.get(ProdMachine, machine_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Machine not found.")

    has_refs = (
        db.query(ProdEntry).filter(ProdEntry.machine_id == machine_id).first()
        or db.query(ProdQualityInspection).filter(ProdQualityInspection.machine_id == machine_id).first()
        or db.query(ProdMachineDowntime).filter(ProdMachineDowntime.machine_id == machine_id).first()
        or db.query(ProdMachineDailyActivity).filter(ProdMachineDailyActivity.machine_id == machine_id).first()
        or db.query(ProdEmployeeAssignment).filter(ProdEmployeeAssignment.machine_id == machine_id).first()
        or db.query(ProdRawMaterialIssue).filter(ProdRawMaterialIssue.machine_id == machine_id).first()
    )
    if has_refs:
        obj.is_active = False
        obj.status = "Inactive"
        obj.updated_by = _actor_name(user)
        _log_audit(db, "ProdMachine", obj.id, "DEACTIVATE", user, old_values={"machine_name": obj.machine_name})
        db.commit()
        return {"ok": True, "deactivated": True, "message": f"'{obj.machine_name}' has linked records, so it was marked Inactive."}

    _log_audit(db, "ProdMachine", obj.id, "DELETE", user, old_values={"machine_name": obj.machine_name, "machine_code": obj.machine_code})
    db.delete(obj)
    db.commit()
    return {"ok": True, "deactivated": False, "message": f"'{obj.machine_name}' deleted."}


@router.get("/downtime")
def list_downtime(machine_id: Optional[int] = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(ProdMachineDowntime)
    if machine_id:
        q = q.filter(ProdMachineDowntime.machine_id == machine_id)
    rows = q.order_by(ProdMachineDowntime.downtime_date.desc(), ProdMachineDowntime.id.desc()).limit(200).all()
    return [
        {
            "id": d.id,
            "machine_id": d.machine_id,
            "machine_name": d.machine_name,
            "downtime_date": str(d.downtime_date),
            "shift_id": d.shift_id,
            "shift_name": d.shift_name,
            "start_time": d.start_time,
            "end_time": d.end_time,
            "total_downtime_minutes": d.total_downtime_minutes,
            "breakdown_reason": d.breakdown_reason,
            "maintenance_work": d.maintenance_work,
            "responsible_person": d.responsible_person,
            "remarks": d.remarks,
            "created_by": d.created_by,
        }
        for d in rows
    ]


@router.post("/downtime")
def create_downtime(payload: DowntimePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.get(ProdMachine, payload.machine_id)
    if not m:
        raise HTTPException(status_code=404, detail="Machine not found.")
    sh = db.get(ProdShift, payload.shift_id) if payload.shift_id else None
    mins = _parse_hhmm_minutes(payload.start_time, payload.end_time)
    if mins <= 0:
        raise HTTPException(status_code=422, detail="End time must be after start time.")
    obj = ProdMachineDowntime(
        machine_id=m.id,
        machine_name=m.machine_name,
        downtime_date=payload.downtime_date,
        shift_id=sh.id if sh else None,
        shift_name=sh.shift_name if sh else None,
        start_time=payload.start_time,
        end_time=payload.end_time,
        total_downtime_minutes=mins,
        breakdown_reason=payload.breakdown_reason,
        maintenance_work=payload.maintenance_work,
        responsible_person=payload.responsible_person,
        remarks=payload.remarks,
        created_by=_actor_name(user),
    )
    db.add(obj)
    db.flush()
    _log_audit(db, "ProdMachineDowntime", obj.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": obj.id, "total_downtime_minutes": mins}


# ---------------------------------------------------------------------------
# MACHINE DAILY ACTIVITY & PERFORMANCE HISTORY
# ---------------------------------------------------------------------------

def _serialize_machine_activity(a: ProdMachineDailyActivity, machine: Optional[ProdMachine] = None) -> dict:
    return {
        "id": a.id,
        "machine_id": a.machine_id,
        "machine_name": machine.machine_name if machine else "",
        "machine_code": machine.machine_code if machine else "",
        "machine_type": machine.machine_type if machine else "",
        "activity_date": str(a.activity_date),
        "shift": a.shift,
        "start_time": a.start_time or "",
        "stop_time": a.stop_time or "",
        "operator_name": a.operator_name,
        "running_hours": float(a.running_hours or 0.0),
        "breaktime_hours": float(a.breaktime_hours or 0.0),
        "production_qty": float(a.production_qty or 0.0),
        "production_unit": a.production_unit or "Nos",
        "machine_status": a.machine_status,
        "downtime_reason": a.downtime_reason or "",
        "maintenance_details": a.maintenance_details or "",
        "remarks": a.remarks or "",
        "created_by": a.created_by,
        "created_at": str(a.created_at) if a.created_at else None,
        "updated_by": a.updated_by,
        "updated_at": str(a.updated_at) if a.updated_at else None,
    }


@router.get("/machine-activities")
def list_machine_activities(
    machine_id: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    shift: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    mach = db.get(ProdMachine, machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")

    q = db.query(ProdMachineDailyActivity).filter(ProdMachineDailyActivity.machine_id == machine_id)
    if date_from:
        q = q.filter(ProdMachineDailyActivity.activity_date >= date_from)
    if date_to:
        q = q.filter(ProdMachineDailyActivity.activity_date <= date_to)
    if shift:
        q = q.filter(ProdMachineDailyActivity.shift == shift)
    if status:
        q = q.filter(ProdMachineDailyActivity.machine_status == status)

    rows = q.order_by(ProdMachineDailyActivity.activity_date.desc(), ProdMachineDailyActivity.id.desc()).all()

    total_running_hours = round(sum(float(r.running_hours or 0.0) for r in rows), 2)
    total_downtime_hours = round(sum(float(r.breaktime_hours or 0.0) for r in rows), 2)
    total_production = round(sum(float(r.production_qty or 0.0) for r in rows), 2)
    working_days = len({r.activity_date for r in rows if float(r.running_hours or 0.0) > 0})
    unit_counts: dict[str, int] = {}
    for r in rows:
        u = r.production_unit or "Nos"
        unit_counts[u] = unit_counts.get(u, 0) + 1
    primary_unit = max(unit_counts, key=unit_counts.get) if unit_counts else "Nos"

    return {
        "machine": {
            "id": mach.id,
            "machine_name": mach.machine_name,
            "machine_code": mach.machine_code,
            "machine_type": mach.machine_type,
            "capacity": mach.capacity,
            "location": mach.location,
            "status": mach.status,
            "daily_working_hours": mach.daily_working_hours,
            "is_active": mach.is_active,
        },
        "summary": {
            "total_running_hours": total_running_hours,
            "total_downtime_hours": total_downtime_hours,
            "total_production": total_production,
            "production_unit": primary_unit,
            "total_working_days": working_days,
            "total_records": len(rows),
        },
        "activities": [_serialize_machine_activity(r, mach) for r in rows],
    }


def _validate_activity_payload(payload: MachineDailyActivityPayload) -> None:
    if not (payload.operator_name or "").strip():
        raise HTTPException(status_code=422, detail="Operator name is required.")
    if payload.running_hours < 0 or payload.breaktime_hours < 0 or payload.production_qty < 0:
        raise HTTPException(status_code=422, detail="Hours and production quantity cannot be negative.")
    if payload.shift not in ("Day Shift", "Night Shift"):
        raise HTTPException(status_code=422, detail="Shift must be Day Shift or Night Shift.")
    if payload.production_unit not in ("Nos", "Kg", "Mtr"):
        raise HTTPException(status_code=422, detail="Production Unit must be Nos, Kg, or Mtr.")
    if payload.machine_status not in ("Running", "Idle", "Maintenance", "Breakdown"):
        raise HTTPException(status_code=422, detail="Invalid machine status.")


def _sync_machine_latest_status(db: Session, mach: ProdMachine) -> None:
    latest = (
        db.query(ProdMachineDailyActivity)
        .filter(ProdMachineDailyActivity.machine_id == mach.id)
        .order_by(ProdMachineDailyActivity.activity_date.desc(), ProdMachineDailyActivity.id.desc())
        .first()
    )
    if latest and latest.machine_status:
        mach.status = latest.machine_status


@router.post("/machine-activities")
def create_machine_activity(payload: MachineDailyActivityPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mach = db.get(ProdMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")
    _validate_activity_payload(payload)

    obj = ProdMachineDailyActivity(
        machine_id=mach.id,
        activity_date=payload.activity_date,
        shift=payload.shift,
        start_time=(payload.start_time or "").strip() or None,
        stop_time=(payload.stop_time or "").strip() or None,
        operator_name=payload.operator_name.strip(),
        running_hours=float(payload.running_hours),
        breaktime_hours=float(payload.breaktime_hours),
        production_qty=float(payload.production_qty),
        production_unit=payload.production_unit,
        machine_status=payload.machine_status,
        downtime_reason=(payload.downtime_reason or "").strip() or None,
        maintenance_details=(payload.maintenance_details or "").strip() or None,
        remarks=(payload.remarks or "").strip() or None,
        created_by=_actor_name(user),
        updated_by=_actor_name(user),
    )
    db.add(obj)
    db.flush()
    _sync_machine_latest_status(db, mach)
    _log_audit(db, "ProdMachineDailyActivity", obj.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return _serialize_machine_activity(obj, mach)


@router.put("/machine-activities/{activity_id}")
def update_machine_activity(activity_id: int, payload: MachineDailyActivityPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(ProdMachineDailyActivity, activity_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Daily activity record not found.")
    mach = db.get(ProdMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")
    _validate_activity_payload(payload)

    old = {"activity_date": str(obj.activity_date), "shift": obj.shift, "running_hours": obj.running_hours, "production_qty": obj.production_qty}
    obj.machine_id = mach.id
    obj.activity_date = payload.activity_date
    obj.shift = payload.shift
    obj.start_time = (payload.start_time or "").strip() or None
    obj.stop_time = (payload.stop_time or "").strip() or None
    obj.operator_name = payload.operator_name.strip()
    obj.running_hours = float(payload.running_hours)
    obj.breaktime_hours = float(payload.breaktime_hours)
    obj.production_qty = float(payload.production_qty)
    obj.production_unit = payload.production_unit
    obj.machine_status = payload.machine_status
    obj.downtime_reason = (payload.downtime_reason or "").strip() or None
    obj.maintenance_details = (payload.maintenance_details or "").strip() or None
    obj.remarks = (payload.remarks or "").strip() or None
    obj.updated_by = _actor_name(user)
    db.flush()
    _sync_machine_latest_status(db, mach)
    _log_audit(db, "ProdMachineDailyActivity", obj.id, "UPDATE", user, old_values=old, new_values=payload.model_dump())
    db.commit()
    return _serialize_machine_activity(obj, mach)


@router.delete("/machine-activities/{activity_id}")
def delete_machine_activity(activity_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(ProdMachineDailyActivity, activity_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Daily activity record not found.")
    mach = db.get(ProdMachine, obj.machine_id)
    _log_audit(db, "ProdMachineDailyActivity", obj.id, "DELETE", user, old_values={"machine_id": obj.machine_id, "activity_date": str(obj.activity_date), "production_qty": obj.production_qty})
    db.delete(obj)
    db.flush()
    if mach:
        _sync_machine_latest_status(db, mach)
    db.commit()
    return {"ok": True, "message": "Daily activity record deleted."}


# ---------------------------------------------------------------------------
# SHIFTS & EMPLOYEE ASSIGNMENTS (Reuses HR Employees!)
# ---------------------------------------------------------------------------

@router.get("/hr-employees")
def list_hr_employees_for_production(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    emps = db.query(HREmployee).filter(HREmployee.is_active.is_(True)).order_by(HREmployee.name).all()
    return [
        {
            "id": e.id,
            "employee_code": e.employee_code,
            "name": e.name,
            "designation": e.designation or "",
            "hr_department": e.hr_department,
        }
        for e in emps
    ]


@router.get("/shifts")
def list_shifts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _ensure_defaults(db)
    shifts = db.query(ProdShift).order_by(ProdShift.id).all()
    return [
        {
            "id": s.id,
            "shift_name": s.shift_name,
            "start_time": s.start_time,
            "end_time": s.end_time,
            "incharge_employee_id": s.incharge_employee_id,
            "incharge_name": s.incharge_name,
            "is_active": s.is_active,
            "is_closed": s.is_closed,
            "last_closed_date": str(s.last_closed_date) if s.last_closed_date else None,
            "closed_by": s.closed_by,
        }
        for s in shifts
    ]


@router.put("/shifts/{shift_id}")
def update_shift(shift_id: int, payload: ShiftPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_shifts", "Permission required to manage shifts.")
    sh = db.get(ProdShift, shift_id)
    if not sh:
        raise HTTPException(status_code=404, detail="Shift not found.")
    incharge = db.get(HREmployee, payload.incharge_employee_id) if payload.incharge_employee_id else None
    sh.shift_name = payload.shift_name.strip()
    sh.start_time = payload.start_time
    sh.end_time = payload.end_time
    sh.incharge_employee_id = incharge.id if incharge else None
    sh.incharge_name = incharge.name if incharge else None
    sh.is_active = payload.is_active
    sh.updated_by = _actor_name(user)
    _log_audit(db, "ProdShift", sh.id, "UPDATE", user, new_values=payload.model_dump())
    db.commit()
    return {"ok": True}


@router.post("/shifts/{shift_id}/close")
def toggle_close_shift(shift_id: int, reopen: bool = False, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_manage_shifts", "Permission required to close/reopen shifts.")
    sh = db.get(ProdShift, shift_id)
    if not sh:
        raise HTTPException(status_code=404, detail="Shift not found.")
    sh.is_closed = not reopen
    if not reopen:
        sh.last_closed_date = date.today()
        sh.closed_by = _actor_name(user)
        sh.closed_at = datetime.utcnow()
    _log_audit(db, "ProdShift", sh.id, "CLOSE_SHIFT" if not reopen else "REOPEN_SHIFT", user)
    db.commit()
    return {"ok": True, "is_closed": sh.is_closed}


@router.get("/assignments")
def list_assignments(
    shift_id: Optional[int] = None,
    machine_id: Optional[int] = None,
    active_only: bool = True,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(ProdEmployeeAssignment)
    if active_only:
        q = q.filter(ProdEmployeeAssignment.is_active.is_(True))
    if shift_id:
        q = q.filter(ProdEmployeeAssignment.shift_id == shift_id)
    if machine_id:
        q = q.filter(ProdEmployeeAssignment.machine_id == machine_id)
    rows = q.order_by(ProdEmployeeAssignment.shift_id, ProdEmployeeAssignment.machine_name).all()
    return [
        {
            "id": a.id,
            "employee_id": a.employee_id,
            "employee_name": a.employee_name,
            "employee_code": a.employee_code,
            "designation": a.designation,
            "machine_id": a.machine_id,
            "machine_name": a.machine_name,
            "shift_id": a.shift_id,
            "shift_name": a.shift_name,
            "role_type": a.role_type,
            "assigned_date": str(a.assigned_date),
            "is_active": a.is_active,
        }
        for a in rows
    ]


@router.post("/assignments")
def create_assignment(payload: AssignmentPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_assign_employees", "Permission required to assign employees.")
    emp = db.get(HREmployee, payload.employee_id)
    if not emp or not emp.is_active:
        raise HTTPException(status_code=404, detail="Active HR employee not found.")
    mach = db.get(ProdMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")
    sh = db.get(ProdShift, payload.shift_id)
    if not sh:
        raise HTTPException(status_code=404, detail="Shift not found.")

    # Rule: Same employee cannot be active Operator on multiple machines in the same shift
    if payload.role_type == "Operator":
        conflict = (
            db.query(ProdEmployeeAssignment)
            .filter(
                ProdEmployeeAssignment.employee_id == emp.id,
                ProdEmployeeAssignment.shift_id == sh.id,
                ProdEmployeeAssignment.role_type == "Operator",
                ProdEmployeeAssignment.is_active.is_(True),
                ProdEmployeeAssignment.machine_id != mach.id,
            )
            .first()
        )
        if conflict:
            raise HTTPException(
                status_code=422,
                detail=f"{emp.name} is already assigned as active Operator on {conflict.machine_name} in {sh.shift_name}.",
            )

    dup = (
        db.query(ProdEmployeeAssignment)
        .filter(
            ProdEmployeeAssignment.employee_id == emp.id,
            ProdEmployeeAssignment.machine_id == mach.id,
            ProdEmployeeAssignment.shift_id == sh.id,
            ProdEmployeeAssignment.is_active.is_(True),
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail="Employee is already assigned to this machine and shift.")

    obj = ProdEmployeeAssignment(
        employee_id=emp.id,
        employee_name=emp.name,
        employee_code=emp.employee_code,
        designation=emp.designation or "",
        machine_id=mach.id,
        machine_name=mach.machine_name,
        shift_id=sh.id,
        shift_name=sh.shift_name,
        role_type=payload.role_type,
        assigned_date=payload.assigned_date or date.today(),
        is_active=True,
        created_by=_actor_name(user),
    )
    db.add(obj)
    db.flush()
    _log_audit(db, "ProdEmployeeAssignment", obj.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": obj.id}


@router.delete("/assignments/{assignment_id}")
def deactivate_assignment(assignment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_assign_employees", "Permission required to unassign employees.")
    obj = db.get(ProdEmployeeAssignment, assignment_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Assignment not found.")
    obj.is_active = False
    obj.updated_by = _actor_name(user)
    _log_audit(db, "ProdEmployeeAssignment", obj.id, "DEACTIVATE", user)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# MARKETING CUSTOMER ORDERS & STORE RAW MATERIALS LOOKUP
# ---------------------------------------------------------------------------

@router.get("/customer-orders")
def list_customer_orders_for_production(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    pos = (
        db.query(PurchaseOrder)
        .filter(PurchaseOrder.is_deleted.is_(False), PurchaseOrder.short_closed.is_(False))
        .order_by(PurchaseOrder.id.desc())
        .limit(200)
        .all()
    )
    out = []
    for po in pos:
        lines = po.line_items or []
        if lines:
            for ln in lines:
                pending = max(0.0, float(ln.quantity or 0) - float(ln.delivered_quantity or 0))
                out.append({
                    "po_id": po.id,
                    "po_line_item_id": ln.id,
                    "po_number": po.po_number,
                    "customer_name": po.client_name,
                    "product_name": ln.item,
                    "quantity": float(ln.quantity or 0),
                    "pending_quantity": pending,
                    "uom": ln.uom,
                    "delivery_date": str(po.validity_date.date()) if po.validity_date else None,
                })
        else:
            pending = max(0.0, float(po.total_quantity or 0) - float(po.delivered_quantity or 0))
            out.append({
                "po_id": po.id,
                "po_line_item_id": None,
                "po_number": po.po_number,
                "customer_name": po.client_name,
                "product_name": po.item or "Rebar Coupler",
                "quantity": float(po.total_quantity or 0),
                "pending_quantity": pending,
                "uom": po.uom,
                "delivery_date": str(po.validity_date.date()) if po.validity_date else None,
            })
    return out


@router.get("/store-raw-materials")
def list_store_raw_materials(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    items = db.query(StorePurchaseItem).order_by(StorePurchaseItem.name).all()
    return [
        {
            "id": it.id,
            "name": it.name,
            "stock_item": it.stock_item or it.name,
            "quantity": float(it.quantity or 0),
            "uom": it.uom,
            "location": it.location,
        }
        for it in items
    ]


# ---------------------------------------------------------------------------
# PRODUCTION PLANS
# ---------------------------------------------------------------------------

@router.get("/plans")
def list_plans(
    production_type: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(ProdPlan)
    if production_type:
        q = q.filter(ProdPlan.production_type == production_type)
    if status:
        q = q.filter(ProdPlan.status == status)
    plans = q.order_by(ProdPlan.id.desc()).all()
    return [
        {
            "id": p.id,
            "plan_number": p.plan_number,
            "production_type": p.production_type,
            "po_id": p.po_id,
            "po_line_item_id": p.po_line_item_id,
            "customer_name": p.customer_name,
            "po_number": p.po_number,
            "product_name": p.product_name,
            "product_size_id": p.product_size_id,
            "coupler_size": p.coupler_size,
            "target_quantity": p.target_quantity,
            "produced_quantity": p.produced_quantity,
            "packed_quantity": p.packed_quantity,
            "pending_quantity": max(0.0, float(p.target_quantity or 0) - float(p.packed_quantity or 0)),
            "delivery_date": str(p.delivery_date) if p.delivery_date else None,
            "start_date": str(p.start_date) if p.start_date else None,
            "priority": p.priority,
            "status": p.status,
            "remarks": p.remarks,
            "created_by": p.created_by,
        }
        for p in plans
    ]


@router.post("/plans")
def create_plan(payload: PlanPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_create_plan", "Permission required to create production plans.")
    if payload.target_quantity <= 0:
        raise HTTPException(status_code=422, detail="Target quantity must be greater than 0.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz or not sz.is_active:
        raise HTTPException(status_code=404, detail="Active product size not found.")
    if payload.production_type == "customer_order" and not payload.po_id:
        raise HTTPException(status_code=422, detail="Customer Order is required for Customer Order Based Production.")

    customer_name = payload.customer_name
    po_number = payload.po_number
    if payload.po_id:
        po = db.get(PurchaseOrder, payload.po_id)
        if not po:
            raise HTTPException(status_code=404, detail="Customer PO not found.")
        customer_name = po.client_name
        po_number = po.po_number

    plan_no = _next_seq(db, ProdPlan, ProdPlan.plan_number, "PP")
    obj = ProdPlan(
        plan_number=plan_no,
        production_type=payload.production_type,
        po_id=payload.po_id,
        po_line_item_id=payload.po_line_item_id,
        customer_name=customer_name,
        po_number=po_number,
        product_name=payload.product_name or sz.product_name,
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        target_quantity=payload.target_quantity,
        delivery_date=payload.delivery_date,
        start_date=payload.start_date or date.today(),
        priority=payload.priority,
        status=payload.status,
        remarks=payload.remarks,
        created_by=_actor_name(user),
        updated_by=_actor_name(user),
    )
    db.add(obj)
    db.flush()
    _log_audit(db, "ProdPlan", obj.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": obj.id, "plan_number": obj.plan_number}


@router.patch("/plans/{plan_id}/status")
def update_plan_status(plan_id: int, status: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_create_plan", "Permission required to update production plan.")
    p = db.get(ProdPlan, plan_id)
    if not p:
        raise HTTPException(status_code=404, detail="Plan not found.")
    old = {"status": p.status}
    p.status = status
    p.updated_by = _actor_name(user)
    _log_audit(db, "ProdPlan", p.id, "UPDATE", user, old_values=old, new_values={"status": status})
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# RAW MATERIAL MANAGEMENT (KG & NOS)
# ---------------------------------------------------------------------------

@router.get("/raw-materials")
def list_raw_materials(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    batches = db.query(ProdRawMaterialBatch).order_by(ProdRawMaterialBatch.received_date.desc(), ProdRawMaterialBatch.id.desc()).all()
    issues = db.query(ProdRawMaterialIssue).order_by(ProdRawMaterialIssue.id.desc()).limit(200).all()
    batch_map = {b.id: b for b in batches}
    machines_map = {m.id: m.machine_name for m in db.query(ProdMachine).all()}
    shifts_map = {s.id: s.shift_name for s in db.query(ProdShift).all()}
    return {
        "batches": [
            {
                "id": b.id,
                "store_item_id": b.store_item_id,
                "material_name": b.material_name,
                "material_grade": b.material_grade,
                "rod_diameter": b.rod_diameter,
                "rod_length": b.rod_length,
                "batch_number": b.batch_number,
                "received_date": str(b.received_date),
                "total_rods_nos": b.total_rods_nos,
                "total_weight_kg": b.total_weight_kg,
                "issued_rods_nos": b.issued_rods_nos,
                "issued_weight_kg": b.issued_weight_kg,
                "consumed_rods_nos": b.consumed_rods_nos,
                "consumed_weight_kg": b.consumed_weight_kg,
                "wastage_kg": b.wastage_kg,
                "available_rods_nos": b.available_rods_nos,
                "available_weight_kg": b.available_weight_kg,
                "status": b.status,
                "remarks": b.remarks,
            }
            for b in batches
        ],
        "issues": [
            {
                "id": iss.id,
                "batch_id": iss.batch_id,
                "batch_number": batch_map[iss.batch_id].batch_number if iss.batch_id in batch_map else None,
                "material_name": batch_map[iss.batch_id].material_name if iss.batch_id in batch_map else None,
                "rod_diameter": batch_map[iss.batch_id].rod_diameter if iss.batch_id in batch_map else None,
                "plan_id": iss.plan_id,
                "machine_id": iss.machine_id,
                "machine_name": machines_map.get(iss.machine_id) if iss.machine_id else None,
                "shift_id": iss.shift_id,
                "shift_name": shifts_map.get(iss.shift_id) if iss.shift_id else None,
                "issue_date": str(iss.issue_date),
                "issued_rods_nos": iss.issued_rods_nos,
                "issued_weight_kg": iss.issued_weight_kg,
                "consumed_rods_nos": iss.consumed_rods_nos,
                "consumed_weight_kg": iss.consumed_weight_kg,
                "wastage_kg": iss.wastage_kg,
                "issued_by": iss.issued_by,
                "remarks": iss.remarks,
            }
            for iss in issues
        ],
    }


@router.post("/raw-materials")
def create_raw_material_batch(payload: RawMaterialBatchPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.total_rods_nos <= 0 or payload.total_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Total rods (Nos) must be positive and weight (KG) cannot be negative.")
    bno = payload.batch_number.strip()
    if db.query(ProdRawMaterialBatch).filter(func.lower(ProdRawMaterialBatch.batch_number) == bno.lower()).first():
        raise HTTPException(status_code=409, detail=f"Batch number '{bno}' already exists.")
    obj = ProdRawMaterialBatch(
        store_item_id=payload.store_item_id,
        material_name=payload.material_name.strip(),
        material_grade=payload.material_grade,
        rod_diameter=payload.rod_diameter.strip(),
        rod_length=payload.rod_length,
        batch_number=bno,
        received_date=payload.received_date,
        total_rods_nos=payload.total_rods_nos,
        total_weight_kg=payload.total_weight_kg,
        available_rods_nos=payload.total_rods_nos,
        available_weight_kg=payload.total_weight_kg,
        status="Available",
        remarks=payload.remarks,
        created_by=_actor_name(user),
        updated_by=_actor_name(user),
    )
    db.add(obj)
    db.flush()
    _log_audit(db, "ProdRawMaterialBatch", obj.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": obj.id, "batch_number": obj.batch_number}


@router.delete("/raw-materials/{batch_id}")
def delete_raw_material_batch(batch_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    batch = db.get(ProdRawMaterialBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Raw material batch not found.")

    old_vals = {
        "batch_number": batch.batch_number,
        "material_name": batch.material_name,
        "total_rods_nos": batch.total_rods_nos,
        "total_weight_kg": batch.total_weight_kg,
    }
    db.query(ProdEntry).filter(ProdEntry.batch_id == batch_id).update({ProdEntry.batch_id: None}, synchronize_session=False)
    db.query(ProdRawMaterialIssue).filter(ProdRawMaterialIssue.batch_id == batch_id).delete(synchronize_session=False)
    db.delete(batch)
    _log_audit(db, "ProdRawMaterialBatch", batch_id, "DELETE", user, old_values=old_vals)
    db.commit()
    return {"message": f"Raw material batch '{old_vals['batch_number']}' deleted."}


@router.post("/raw-materials/issue")
def issue_raw_material(payload: RawMaterialIssuePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    batch = db.get(ProdRawMaterialBatch, payload.batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Raw material batch not found.")
    if payload.issued_rods_nos <= 0 or payload.issued_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Issue rods (Nos) must be positive and weight (KG) cannot be negative.")
    if payload.issued_rods_nos > float(batch.available_rods_nos or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Cannot issue {payload.issued_rods_nos} Nos; only {batch.available_rods_nos} Nos available.")
    if payload.issued_weight_kg > 0 and payload.issued_weight_kg > float(batch.available_weight_kg or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Cannot issue {payload.issued_weight_kg} KG; only {batch.available_weight_kg} KG available.")

    batch.issued_rods_nos = round(float(batch.issued_rods_nos or 0) + payload.issued_rods_nos, 4)
    batch.issued_weight_kg = round(float(batch.issued_weight_kg or 0) + payload.issued_weight_kg, 4)
    batch.available_rods_nos = max(0.0, round(float(batch.available_rods_nos or 0) - payload.issued_rods_nos, 4))
    batch.available_weight_kg = max(0.0, round(float(batch.available_weight_kg or 0) - payload.issued_weight_kg, 4))
    batch.status = "Complete" if batch.available_rods_nos <= 0 else "Partially Issued"
    batch.updated_by = _actor_name(user)

    iss = ProdRawMaterialIssue(
        batch_id=batch.id,
        plan_id=payload.plan_id,
        machine_id=payload.machine_id,
        shift_id=payload.shift_id,
        issue_date=payload.issue_date,
        issued_rods_nos=payload.issued_rods_nos,
        issued_weight_kg=payload.issued_weight_kg,
        issued_by=_actor_name(user),
        remarks=payload.remarks,
    )
    db.add(iss)
    db.flush()
    _log_audit(db, "ProdRawMaterialIssue", iss.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": iss.id, "available_rods_nos": batch.available_rods_nos, "available_weight_kg": batch.available_weight_kg}


@router.put("/raw-materials/issue/{issue_id}")
def update_raw_material_issue(
    issue_id: int,
    payload: RawMaterialIssuePayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    iss = db.get(ProdRawMaterialIssue, issue_id)
    if not iss:
        raise HTTPException(status_code=404, detail="Raw material issue record not found.")

    if payload.issued_rods_nos <= 0 or payload.issued_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Issue rods (Nos) must be positive and weight (KG) cannot be negative.")

    old_batch = db.get(ProdRawMaterialBatch, iss.batch_id)
    if not old_batch:
        raise HTTPException(status_code=404, detail="Original raw material batch not found.")

    new_batch = db.get(ProdRawMaterialBatch, payload.batch_id) if payload.batch_id != iss.batch_id else old_batch
    if not new_batch:
        raise HTTPException(status_code=404, detail="Selected raw material batch not found.")

    old_values = {
        "batch_id": iss.batch_id,
        "plan_id": iss.plan_id,
        "machine_id": iss.machine_id,
        "shift_id": iss.shift_id,
        "issue_date": str(iss.issue_date),
        "issued_rods_nos": iss.issued_rods_nos,
        "issued_weight_kg": iss.issued_weight_kg,
        "remarks": iss.remarks,
    }

    old_rods = float(iss.issued_rods_nos or 0)
    old_weight = float(iss.issued_weight_kg or 0)

    # Validate availability before modifying batch balances
    if new_batch.id == old_batch.id:
        eff_avail_rods = float(old_batch.available_rods_nos or 0) + old_rods
        eff_avail_weight = float(old_batch.available_weight_kg or 0) + old_weight
    else:
        eff_avail_rods = float(new_batch.available_rods_nos or 0)
        eff_avail_weight = float(new_batch.available_weight_kg or 0)

    if payload.issued_rods_nos > eff_avail_rods + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot issue {payload.issued_rods_nos} Nos; only {round(eff_avail_rods, 4)} Nos available.",
        )
    if payload.issued_weight_kg > 0 and payload.issued_weight_kg > eff_avail_weight + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot issue {payload.issued_weight_kg} KG; only {round(eff_avail_weight, 4)} KG available.",
        )

    # Reverse old issue from old_batch
    old_batch.issued_rods_nos = max(0.0, round(float(old_batch.issued_rods_nos or 0) - old_rods, 4))
    old_batch.issued_weight_kg = max(0.0, round(float(old_batch.issued_weight_kg or 0) - old_weight, 4))
    old_batch.available_rods_nos = round(float(old_batch.available_rods_nos or 0) + old_rods, 4)
    old_batch.available_weight_kg = round(float(old_batch.available_weight_kg or 0) + old_weight, 4)

    # Apply new issue to new_batch
    new_batch.issued_rods_nos = round(float(new_batch.issued_rods_nos or 0) + payload.issued_rods_nos, 4)
    new_batch.issued_weight_kg = round(float(new_batch.issued_weight_kg or 0) + payload.issued_weight_kg, 4)
    new_batch.available_rods_nos = max(0.0, round(float(new_batch.available_rods_nos or 0) - payload.issued_rods_nos, 4))
    new_batch.available_weight_kg = max(0.0, round(float(new_batch.available_weight_kg or 0) - payload.issued_weight_kg, 4))

    for b in ({old_batch, new_batch}):
        if b.available_rods_nos <= 0:
            b.status = "Complete"
        elif b.issued_rods_nos <= 0:
            b.status = "Available"
        else:
            b.status = "Partially Issued"
        b.updated_by = _actor_name(user)

    iss.batch_id = new_batch.id
    iss.plan_id = payload.plan_id
    iss.machine_id = payload.machine_id
    iss.shift_id = payload.shift_id
    iss.issue_date = payload.issue_date
    iss.issued_rods_nos = payload.issued_rods_nos
    iss.issued_weight_kg = payload.issued_weight_kg
    iss.remarks = payload.remarks

    db.flush()
    _log_audit(db, "ProdRawMaterialIssue", iss.id, "UPDATE", user, old_values=old_values, new_values=payload.model_dump())
    db.commit()
    return {
        "id": iss.id,
        "available_rods_nos": new_batch.available_rods_nos,
        "available_weight_kg": new_batch.available_weight_kg,
    }


@router.delete("/raw-materials/issue/{issue_id}")
def delete_raw_material_issue(
    issue_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    iss = db.get(ProdRawMaterialIssue, issue_id)
    if not iss:
        raise HTTPException(status_code=404, detail="Raw material issue record not found.")

    batch = db.get(ProdRawMaterialBatch, iss.batch_id)
    old_values = {
        "batch_id": iss.batch_id,
        "issue_date": str(iss.issue_date),
        "issued_rods_nos": iss.issued_rods_nos,
        "issued_weight_kg": iss.issued_weight_kg,
    }
    if batch:
        batch.issued_rods_nos = max(0.0, round(float(batch.issued_rods_nos or 0) - float(iss.issued_rods_nos or 0), 4))
        batch.issued_weight_kg = max(0.0, round(float(batch.issued_weight_kg or 0) - float(iss.issued_weight_kg or 0), 4))
        batch.available_rods_nos = round(float(batch.total_rods_nos or 0) - batch.issued_rods_nos, 4)
        batch.available_weight_kg = round(float(batch.total_weight_kg or 0) - batch.issued_weight_kg, 4)
        batch.status = "Complete" if batch.available_rods_nos <= 0 else ("Available" if batch.issued_rods_nos <= 0 else "Partially Issued")
        batch.updated_by = _actor_name(user)

    db.delete(iss)
    _log_audit(db, "ProdRawMaterialIssue", issue_id, "DELETE", user, old_values=old_values)
    db.commit()
    return {"message": "Issued raw material record deleted and stock restored."}


# ---------------------------------------------------------------------------
# STAGE PENDING STOCK & LEDGER
# ---------------------------------------------------------------------------

@router.get("/stage-stock")
def get_stage_stock(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(ProdStageStock).order_by(ProdStageStock.coupler_size, ProdStageStock.stage).all()
    return [
        {
            "id": r.id,
            "product_size_id": r.product_size_id,
            "coupler_size": r.coupler_size,
            "stage": r.stage,
            "opening_qty": r.opening_qty,
            "received_qty": r.received_qty,
            "processed_qty": r.processed_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "closing_qty": r.closing_qty,
            "pending_qty": r.pending_qty,
        }
        for r in rows
    ]


@router.get("/stage-stock/ledger")
def get_stage_stock_ledger(
    stage: Optional[str] = None,
    product_size_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(ProdStageStockLedger)
    if stage:
        q = q.filter(ProdStageStockLedger.stage == stage)
    if product_size_id:
        q = q.filter(ProdStageStockLedger.product_size_id == product_size_id)
    rows = q.order_by(ProdStageStockLedger.id.desc()).limit(250).all()
    return [
        {
            "id": r.id,
            "coupler_size": r.coupler_size,
            "stage": r.stage,
            "tx_type": r.tx_type,
            "qty_change": r.qty_change,
            "balance_after": r.balance_after,
            "reference_type": r.reference_type,
            "reference_id": r.reference_id,
            "remarks": r.remarks,
            "created_by": r.created_by,
            "created_at": str(r.created_at) if r.created_at else None,
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# PRODUCTION ENTRIES (Cutting, Drilling, CNC, Punching)
# ---------------------------------------------------------------------------

STAGE_TO_PREV_PENDING = {
    "cutting": None,
    "drilling": "drilling_pending",
    "cnc": "cnc_pending",
    "punching": "punching_pending",
}

STAGE_TO_NEXT_PENDING = {
    "cutting": "drilling_pending",
    "drilling": "cnc_pending",
    "cnc": "punching_pending",
    "punching": "finished_goods",
}


@router.get("/entries")
def list_entries(
    stage: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    machine_id: Optional[int] = None,
    shift_id: Optional[int] = None,
    product_size_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(ProdEntry)
    if stage:
        q = q.filter(ProdEntry.stage == stage)
    if date_from:
        q = q.filter(ProdEntry.production_date >= date_from)
    if date_to:
        q = q.filter(ProdEntry.production_date <= date_to)
    if machine_id:
        q = q.filter(ProdEntry.machine_id == machine_id)
    if shift_id:
        q = q.filter(ProdEntry.shift_id == shift_id)
    if product_size_id:
        q = q.filter(ProdEntry.product_size_id == product_size_id)
    rows = q.order_by(ProdEntry.production_date.desc(), ProdEntry.id.desc()).limit(300).all()
    machine_ids = {e.machine_id for e in rows if e.machine_id}
    machine_code_map = (
        {m.id: m.machine_code or "" for m in db.query(ProdMachine.id, ProdMachine.machine_code).filter(ProdMachine.id.in_(machine_ids)).all()}
        if machine_ids
        else {}
    )
    return [
        {
            "id": e.id,
            "entry_number": e.entry_number,
            "stage": e.stage,
            "production_date": str(e.production_date),
            "shift_id": e.shift_id,
            "shift_name": e.shift_name,
            "machine_id": e.machine_id,
            "machine_name": e.machine_name,
            "machine_code": machine_code_map.get(e.machine_id, ""),
            "plan_id": e.plan_id,
            "production_type": e.production_type,
            "po_number": e.po_number,
            "customer_name": e.customer_name,
            "product_size_id": e.product_size_id,
            "coupler_size": e.coupler_size,
            "batch_id": e.batch_id,
            "batch_number": e.batch_number,
            "rod_diameter": e.rod_diameter,
            "cutting_length": e.cutting_length,
            "rods_issued_nos": e.rods_issued_nos,
            "rod_weight_kg": e.rod_weight_kg,
            "wastage_kg": e.wastage_kg,
            "prev_pending_qty": e.prev_pending_qty,
            "processed_qty": e.processed_qty,
            "accepted_qty": e.accepted_qty,
            "rejected_qty": e.rejected_qty,
            "rejection_reason": e.rejection_reason,
            "operator_id": e.operator_id,
            "operator_name": e.operator_name,
            "helper_id": e.helper_id,
            "helper_name": e.helper_name,
            "incharge_id": e.incharge_id,
            "incharge_name": e.incharge_name,
            "remarks": e.remarks,
            "status": e.status,
            "is_locked": e.is_locked,
            "approved_by": e.approved_by,
            "created_by": e.created_by,
            "created_at": str(e.created_at) if e.created_at else None,
            "updated_by": e.updated_by,
        }
        for e in rows
    ]


@router.post("/entries")
def create_production_entry(payload: ProductionEntryPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_enter_production", "Permission required to enter production.")
    stage = payload.stage.strip().lower()
    if stage not in STAGE_TO_NEXT_PENDING:
        raise HTTPException(status_code=422, detail="Stage must be cutting, drilling, cnc, or punching.")
    if payload.processed_qty <= 0 or payload.accepted_qty < 0 or payload.rejected_qty < 0 or payload.wastage_kg < 0:
        raise HTTPException(status_code=422, detail="Quantities cannot be negative and processed quantity must be > 0.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.processed_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted Qty + Rejected Qty must equal Processed Qty.")
    if payload.rejected_qty > 0 and not (payload.rejection_reason or "").strip():
        raise HTTPException(status_code=422, detail="Rejection reason is mandatory when Rejected Qty > 0.")

    sh = db.get(ProdShift, payload.shift_id)
    if not sh or not sh.is_active:
        raise HTTPException(status_code=404, detail="Active shift not found.")
    mach = db.get(ProdMachine, payload.machine_id)
    if not mach or not mach.is_active:
        raise HTTPException(status_code=404, detail="Active machine not found.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz or not sz.is_active:
        raise HTTPException(status_code=404, detail="Active product size not found.")

    plan = db.get(ProdPlan, payload.plan_id) if payload.plan_id else None
    if plan and plan.product_size_id != sz.id:
        raise HTTPException(status_code=422, detail=f"Selected size '{sz.coupler_size}' does not match Production Plan size '{plan.coupler_size}'.")

    # Prevent duplicate submission for same stage/date/shift/machine/size/plan
    dup = (
        db.query(ProdEntry)
        .filter(
            ProdEntry.stage == stage,
            ProdEntry.production_date == payload.production_date,
            ProdEntry.shift_id == sh.id,
            ProdEntry.machine_id == mach.id,
            ProdEntry.product_size_id == sz.id,
            ProdEntry.plan_id == (plan.id if plan else None),
            ProdEntry.processed_qty == payload.processed_qty,
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail=f"Duplicate production entry detected ({dup.entry_number}).")

    # Resolve employees
    op = db.get(HREmployee, payload.operator_id) if payload.operator_id else None
    hlp = db.get(HREmployee, payload.helper_id) if payload.helper_id else None
    inc = db.get(HREmployee, payload.incharge_id) if payload.incharge_id else None

    # Validate previous stage pending quantity
    prev_stage = STAGE_TO_PREV_PENDING[stage]
    prev_pending = 0.0
    if prev_stage:
        prev_row = _get_or_create_stage_stock(db, sz.id, sz.coupler_size, prev_stage)
        prev_pending = float(prev_row.pending_qty or 0)
        if payload.processed_qty > prev_pending + 1e-6:
            raise HTTPException(
                status_code=422,
                detail=f"Cannot process {payload.processed_qty} pcs; only {prev_pending} pcs pending at {prev_stage}.",
            )

    # Raw material batch handling for cutting
    batch = None
    if stage == "cutting" and payload.batch_id:
        batch = db.get(ProdRawMaterialBatch, payload.batch_id)
        if not batch:
            raise HTTPException(status_code=404, detail="Raw material batch not found.")
        if payload.rods_issued_nos > float(batch.available_rods_nos or 0) + 1e-6:
            raise HTTPException(status_code=422, detail=f"Insufficient rods in batch {batch.batch_number}. Available: {batch.available_rods_nos} Nos.")
        if payload.rod_weight_kg > float(batch.available_weight_kg or 0) + 1e-6:
            raise HTTPException(status_code=422, detail=f"Insufficient weight in batch {batch.batch_number}. Available: {batch.available_weight_kg} KG.")
        batch.consumed_rods_nos = round(float(batch.consumed_rods_nos or 0) + payload.rods_issued_nos, 4)
        batch.consumed_weight_kg = round(float(batch.consumed_weight_kg or 0) + payload.rod_weight_kg, 4)
        batch.wastage_kg = round(float(batch.wastage_kg or 0) + payload.wastage_kg, 4)
        batch.available_rods_nos = max(0.0, round(float(batch.available_rods_nos or 0) - payload.rods_issued_nos, 4))
        batch.available_weight_kg = max(0.0, round(float(batch.available_weight_kg or 0) - payload.rod_weight_kg, 4))
        batch.status = "Complete" if batch.available_rods_nos <= 0 else "Partially Issued"

    entry_no = _next_seq(db, ProdEntry, ProdEntry.entry_number, stage[:3].upper())
    entry = ProdEntry(
        entry_number=entry_no,
        stage=stage,
        production_date=payload.production_date,
        shift_id=sh.id,
        shift_name=sh.shift_name,
        machine_id=mach.id,
        machine_name=mach.machine_name,
        plan_id=plan.id if plan else None,
        production_type=plan.production_type if plan else payload.production_type,
        po_id=plan.po_id if plan else None,
        po_number=plan.po_number if plan else None,
        customer_name=plan.customer_name if plan else None,
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        batch_id=batch.id if batch else None,
        batch_number=batch.batch_number if batch else ((payload.batch_number or "").strip() or None),
        rod_diameter=batch.rod_diameter if batch else sz.required_rod_diameter,
        cutting_length=sz.cutting_length,
        rods_issued_nos=payload.rods_issued_nos,
        rod_weight_kg=payload.rod_weight_kg,
        wastage_kg=payload.wastage_kg,
        prev_pending_qty=prev_pending,
        processed_qty=payload.processed_qty,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        rejection_reason=payload.rejection_reason,
        operator_id=op.id if op else None,
        operator_name=(payload.operator_name or "").strip() or (op.name if op else None),
        helper_id=hlp.id if hlp else None,
        helper_name=hlp.name if hlp else None,
        incharge_id=inc.id if inc else None,
        incharge_name=(payload.incharge_name or "").strip() or (inc.name if inc else sh.incharge_name),
        remarks=payload.remarks,
        status="Saved",
        is_locked=False,
        created_by=_actor_name(user),
        updated_by=_actor_name(user),
    )
    db.add(entry)
    db.flush()

    # Deduct previous pending stock
    if prev_stage:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, prev_stage, user, "TRANSFER",
            processed_delta=payload.processed_qty,
            accepted_delta=payload.accepted_qty,
            rejected_delta=payload.rejected_qty,
            pending_delta=-payload.processed_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            machine_id=mach.id, plan_id=plan.id if plan else None,
            remarks=f"Processed by {entry_no}",
        )

    # Transfer accepted quantity to next pending stage
    next_stage = STAGE_TO_NEXT_PENDING[stage]
    if payload.accepted_qty > 0:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, next_stage, user, "IN",
            received_delta=payload.accepted_qty,
            pending_delta=payload.accepted_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            machine_id=mach.id, plan_id=plan.id if plan else None,
            remarks=f"Transferred from {stage} ({entry_no})",
        )

    # Record rejections separately
    if payload.rejected_qty > 0:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, "rejected_stock", user, "REJECT",
            received_delta=payload.rejected_qty,
            rejected_delta=payload.rejected_qty,
            pending_delta=payload.rejected_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            machine_id=mach.id, plan_id=plan.id if plan else None,
            remarks=payload.rejection_reason,
        )
        db.add(
            ProdRejection(
                rejection_date=payload.production_date,
                stage=stage,
                source_entry_id=entry.id,
                machine_id=mach.id,
                machine_name=mach.machine_name,
                product_size_id=sz.id,
                coupler_size=sz.coupler_size,
                batch_number=batch.batch_number if batch else None,
                rejected_qty=payload.rejected_qty,
                defect_reason=payload.rejection_reason or "Defect",
                employee_id=op.id if op else None,
                employee_name=op.name if op else None,
                shift_name=sh.shift_name,
                remarks=payload.remarks,
                rework_status="Pending",
                created_by=_actor_name(user),
            )
        )

    if payload.wastage_kg > 0:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, "wastage_stock", user, "WASTAGE",
            received_delta=payload.wastage_kg,
            pending_delta=payload.wastage_kg,
            reference_type="ProdEntry", reference_id=entry.id,
            machine_id=mach.id, plan_id=plan.id if plan else None,
            remarks=f"Cutting wastage from {entry_no}",
        )

    if plan and stage == "cutting":
        plan.produced_quantity = round(float(plan.produced_quantity or 0) + payload.accepted_qty, 4)
        if plan.status == "Planned":
            plan.status = "In Progress"

    # Sync CNC & Punching entries with Coupler Stock Management (Semi Finished & Final Finished)
    if stage == "cnc" and payload.accepted_qty > 0:
        db.add(
            ProdCouplerStockTx(
                tx_date=payload.production_date,
                tx_type="CNC_PRODUCTION",
                product_size_id=sz.id,
                coupler_size=sz.coupler_size,
                quantity=payload.accepted_qty,
                unit="Nos",
                machine_id=mach.id,
                machine_name=mach.machine_name,
                remarks=(payload.remarks or "").strip() or None,
                created_by=_actor_name(user),
            )
        )
    elif stage == "punching":
        if payload.rejected_qty > 0:
            _adjust_stage_stock(
                db, sz.id, sz.coupler_size, "punching_pending", user, "IN",
                received_delta=payload.rejected_qty,
                pending_delta=payload.rejected_qty,
                reference_type="ProdEntry", reference_id=entry.id,
                machine_id=mach.id, plan_id=plan.id if plan else None,
                remarks=f"Rejected / Returned from Punching ({entry_no})",
            )
        db.add(
            ProdCouplerStockTx(
                tx_date=payload.production_date,
                tx_type="PUNCHING_TRANSFER",
                product_size_id=sz.id,
                coupler_size=sz.coupler_size,
                quantity=payload.accepted_qty,
                issue_qty=payload.processed_qty,
                final_qty=payload.accepted_qty,
                rejected_qty=payload.rejected_qty,
                unit="Nos",
                machine_id=mach.id,
                machine_name=mach.machine_name,
                remarks=(payload.remarks or "").strip() or None,
                created_by=_actor_name(user),
            )
        )

    _log_audit(db, "ProdEntry", entry.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": entry.id, "entry_number": entry.entry_number}


@router.post("/entries/{entry_id}/approve")
def approve_production_entry(entry_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_approve_entries", "Approval permission required.")
    entry = db.get(ProdEntry, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Production entry not found.")
    if entry.is_locked:
        raise HTTPException(status_code=400, detail="Entry is already approved and locked.")
    entry.status = "Locked"
    entry.is_locked = True
    entry.approved_by = _actor_name(user)
    entry.approved_at = datetime.utcnow()
    _log_audit(db, "ProdEntry", entry.id, "APPROVE", user)
    db.commit()
    return {"ok": True}


@router.put("/entries/{entry_id}/correct")
def correct_production_entry(entry_id: int, payload: EntryCorrectionPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_correct_entries", "Authorized correction permission required.")
    entry = db.get(ProdEntry, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Production entry not found.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.processed_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted + Rejected must equal Processed Qty.")
    reason_text = (payload.reason or "").strip() or "Edited via Production Entry form"

    old_vals = {
        "production_date": str(entry.production_date),
        "shift_id": entry.shift_id,
        "product_size_id": entry.product_size_id,
        "coupler_size": entry.coupler_size,
        "processed_qty": entry.processed_qty,
        "accepted_qty": entry.accepted_qty,
        "rejected_qty": entry.rejected_qty,
        "wastage_kg": entry.wastage_kg,
        "operator_name": entry.operator_name,
        "incharge_name": entry.incharge_name,
    }
    old_proc = float(entry.processed_qty or 0)
    old_acc = float(entry.accepted_qty or 0)
    old_rej = float(entry.rejected_qty or 0)
    old_size_id = entry.product_size_id
    old_size_name = entry.coupler_size
    old_date = entry.production_date

    new_size_id = payload.product_size_id or old_size_id
    new_size_name = old_size_name
    if new_size_id != old_size_id:
        sz = db.get(ProdProductSize, new_size_id)
        if not sz:
            raise HTTPException(status_code=404, detail="Selected product size not found.")
        new_size_name = sz.coupler_size

    prev_stage = STAGE_TO_PREV_PENDING[entry.stage]
    next_stage = STAGE_TO_NEXT_PENDING[entry.stage]

    if new_size_id != old_size_id:
        if next_stage and old_acc > 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, next_stage, user, "CORRECTION",
                received_delta=-old_acc, pending_delta=-old_acc,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if entry.stage == "punching" and old_rej > 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, "punching_pending", user, "CORRECTION",
                received_delta=-old_rej, pending_delta=-old_rej,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if prev_stage and old_proc > 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, prev_stage, user, "CORRECTION",
                processed_delta=-old_proc, accepted_delta=-old_acc, rejected_delta=-old_rej, pending_delta=old_proc,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if old_rej > 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, "rejected_stock", user, "CORRECTION",
                received_delta=-old_rej, rejected_delta=-old_rej, pending_delta=-old_rej,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )

        if prev_stage and payload.processed_qty > 0:
            _adjust_stage_stock(
                db, new_size_id, new_size_name, prev_stage, user, "CORRECTION",
                processed_delta=payload.processed_qty, accepted_delta=payload.accepted_qty,
                rejected_delta=payload.rejected_qty, pending_delta=-payload.processed_qty,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if next_stage and payload.accepted_qty > 0:
            _adjust_stage_stock(
                db, new_size_id, new_size_name, next_stage, user, "CORRECTION",
                received_delta=payload.accepted_qty, pending_delta=payload.accepted_qty,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if payload.rejected_qty > 0:
            _adjust_stage_stock(
                db, new_size_id, new_size_name, "rejected_stock", user, "CORRECTION",
                received_delta=payload.rejected_qty, rejected_delta=payload.rejected_qty, pending_delta=payload.rejected_qty,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
            if entry.stage == "punching":
                _adjust_stage_stock(
                    db, new_size_id, new_size_name, "punching_pending", user, "CORRECTION",
                    received_delta=payload.rejected_qty, pending_delta=payload.rejected_qty,
                    reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
                )
    else:
        diff_proc = payload.processed_qty - old_proc
        diff_acc = payload.accepted_qty - old_acc
        diff_rej = payload.rejected_qty - old_rej
        if prev_stage and diff_proc != 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, prev_stage, user, "CORRECTION",
                processed_delta=diff_proc, pending_delta=-diff_proc,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if diff_acc != 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, next_stage, user, "CORRECTION",
                received_delta=diff_acc, pending_delta=diff_acc,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
        if diff_rej != 0:
            _adjust_stage_stock(
                db, old_size_id, old_size_name, "rejected_stock", user, "CORRECTION",
                received_delta=diff_rej, rejected_delta=diff_rej, pending_delta=diff_rej,
                reference_type="ProdEntry", reference_id=entry.id, remarks=reason_text,
            )
            if entry.stage == "punching":
                _adjust_stage_stock(
                    db, old_size_id, old_size_name, "punching_pending", user, "CORRECTION",
                    received_delta=diff_rej, pending_delta=diff_rej,
                    reference_type="ProdEntry", reference_id=entry.id, remarks=f"Rejected qty correction ({reason_text})",
                )

    if entry.stage in ("cnc", "punching"):
        tx_type = "CNC_PRODUCTION" if entry.stage == "cnc" else "PUNCHING_TRANSFER"
        linked_tx = (
            db.query(ProdCouplerStockTx)
            .filter(
                ProdCouplerStockTx.tx_type == tx_type,
                ProdCouplerStockTx.product_size_id == old_size_id,
                ProdCouplerStockTx.tx_date == old_date,
                ProdCouplerStockTx.machine_id == entry.machine_id,
            )
            .order_by(ProdCouplerStockTx.id.desc())
            .first()
        )
        if linked_tx:
            linked_tx.product_size_id = new_size_id
            linked_tx.coupler_size = new_size_name
            if payload.production_date:
                linked_tx.tx_date = payload.production_date
            if entry.stage == "cnc":
                linked_tx.quantity = payload.accepted_qty
            else:
                linked_tx.issue_qty = payload.processed_qty
                linked_tx.final_qty = payload.accepted_qty
                linked_tx.rejected_qty = payload.rejected_qty
                linked_tx.quantity = payload.accepted_qty

    if payload.production_date:
        entry.production_date = payload.production_date
    if payload.shift_id:
        sh = db.get(ProdShift, payload.shift_id)
        if sh:
            entry.shift_id = sh.id
            entry.shift_name = sh.shift_name
    entry.product_size_id = new_size_id
    entry.coupler_size = new_size_name
    if payload.operator_name is not None:
        entry.operator_name = payload.operator_name.strip() or None
    if payload.incharge_name is not None:
        entry.incharge_name = payload.incharge_name.strip() or None
    entry.processed_qty = payload.processed_qty
    entry.accepted_qty = payload.accepted_qty
    entry.rejected_qty = payload.rejected_qty
    entry.wastage_kg = payload.wastage_kg
    entry.rejection_reason = payload.rejection_reason or entry.rejection_reason
    entry.remarks = payload.remarks or entry.remarks
    entry.updated_by = _actor_name(user)

    _log_audit(db, "ProdEntry", entry.id, "CORRECTION", user, old_values=old_vals, new_values=payload.model_dump(), reason=reason_text)
    db.commit()
    return {"ok": True}


@router.delete("/entries/{entry_id}")
def delete_production_entry(entry_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_correct_entries", "Authorized delete permission required.")
    entry = db.get(ProdEntry, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Production entry not found.")

    proc_qty = float(entry.processed_qty or 0)
    acc_qty = float(entry.accepted_qty or 0)
    rej_qty = float(entry.rejected_qty or 0)
    wast_kg = float(entry.wastage_kg or 0)

    next_stage = STAGE_TO_NEXT_PENDING.get(entry.stage)
    if next_stage and acc_qty > 0:
        _adjust_stage_stock(
            db, entry.product_size_id, entry.coupler_size, next_stage, user, "DELETE",
            received_delta=-acc_qty, pending_delta=-acc_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            remarks=f"Deleted production entry {entry.entry_number}",
        )

    if entry.stage == "punching" and rej_qty > 0:
        _adjust_stage_stock(
            db, entry.product_size_id, entry.coupler_size, "punching_pending", user, "DELETE",
            received_delta=-rej_qty, pending_delta=-rej_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            remarks=f"Deleted punching return ({entry.entry_number})",
        )

    prev_stage = STAGE_TO_PREV_PENDING.get(entry.stage)
    if prev_stage and proc_qty > 0:
        _adjust_stage_stock(
            db, entry.product_size_id, entry.coupler_size, prev_stage, user, "DELETE",
            processed_delta=-proc_qty,
            accepted_delta=-acc_qty,
            rejected_delta=-rej_qty,
            pending_delta=proc_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            remarks=f"Restored from deleted entry {entry.entry_number}",
        )

    if rej_qty > 0:
        _adjust_stage_stock(
            db, entry.product_size_id, entry.coupler_size, "rejected_stock", user, "DELETE",
            received_delta=-rej_qty, rejected_delta=-rej_qty, pending_delta=-rej_qty,
            reference_type="ProdEntry", reference_id=entry.id,
            remarks=f"Deleted production entry {entry.entry_number}",
        )
        db.query(ProdRejection).filter(ProdRejection.source_entry_id == entry.id).delete(synchronize_session=False)

    if wast_kg > 0:
        _adjust_stage_stock(
            db, entry.product_size_id, entry.coupler_size, "wastage_stock", user, "DELETE",
            received_delta=-wast_kg, pending_delta=-wast_kg,
            reference_type="ProdEntry", reference_id=entry.id,
            remarks=f"Deleted wastage from {entry.entry_number}",
        )

    if entry.plan_id and entry.stage == "cutting" and acc_qty > 0:
        plan = db.get(ProdPlan, entry.plan_id)
        if plan:
            plan.produced_quantity = max(0.0, round(float(plan.produced_quantity or 0) - acc_qty, 4))

    if entry.batch_id and entry.stage == "cutting":
        batch = db.get(ProdRawMaterialBatch, entry.batch_id)
        if batch:
            rods = float(entry.rods_issued_nos or 0)
            wt = float(entry.rod_weight_kg or 0)
            batch.consumed_rods_nos = max(0.0, round(float(batch.consumed_rods_nos or 0) - rods, 4))
            batch.consumed_weight_kg = max(0.0, round(float(batch.consumed_weight_kg or 0) - wt, 4))
            batch.wastage_kg = max(0.0, round(float(batch.wastage_kg or 0) - wast_kg, 4))
            batch.available_rods_nos = round(float(batch.available_rods_nos or 0) + rods, 4)
            batch.available_weight_kg = round(float(batch.available_weight_kg or 0) + wt, 4)
            batch.status = "Available" if batch.consumed_rods_nos <= 0 else "Partially Issued"

    if entry.stage in ("cnc", "punching"):
        tx_type = "CNC_PRODUCTION" if entry.stage == "cnc" else "PUNCHING_TRANSFER"
        linked_tx = (
            db.query(ProdCouplerStockTx)
            .filter(
                ProdCouplerStockTx.tx_type == tx_type,
                ProdCouplerStockTx.product_size_id == entry.product_size_id,
                ProdCouplerStockTx.tx_date == entry.production_date,
                ProdCouplerStockTx.machine_id == entry.machine_id,
                ProdCouplerStockTx.quantity == acc_qty,
            )
            .order_by(ProdCouplerStockTx.id.desc())
            .first()
        )
        if linked_tx:
            db.delete(linked_tx)

    old_vals = {
        "entry_number": entry.entry_number,
        "stage": entry.stage,
        "coupler_size": entry.coupler_size,
        "processed_qty": proc_qty,
        "accepted_qty": acc_qty,
        "rejected_qty": rej_qty,
    }
    _log_audit(db, "ProdEntry", entry.id, "DELETE", user, old_values=old_vals)
    db.delete(entry)
    db.commit()
    return {"ok": True, "message": f"Entry {entry.entry_number} deleted and stock updated."}


# ---------------------------------------------------------------------------
# QUALITY INSPECTION (Mandatory Gate between CNC & Punching)
# ---------------------------------------------------------------------------

@router.get("/quality-inspections")
def list_quality_inspections(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(ProdQualityInspection).order_by(ProdQualityInspection.inspection_date.desc(), ProdQualityInspection.id.desc()).limit(250).all()
    return [
        {
            "id": q.id,
            "inspection_number": q.inspection_number,
            "inspection_date": str(q.inspection_date),
            "shift_id": q.shift_id,
            "shift_name": q.shift_name,
            "machine_id": q.machine_id,
            "machine_name": q.machine_name,
            "plan_id": q.plan_id,
            "product_size_id": q.product_size_id,
            "coupler_size": q.coupler_size,
            "received_qty": q.received_qty,
            "accepted_qty": q.accepted_qty,
            "rejected_qty": q.rejected_qty,
            "defect_type": q.defect_type,
            "actual_size": q.actual_size,
            "required_size": q.required_size,
            "inspector_id": q.inspector_id,
            "inspector_name": q.inspector_name,
            "remarks": q.remarks,
            "status": q.status,
            "is_locked": q.is_locked,
            "created_by": q.created_by,
        }
        for q in rows
    ]


@router.post("/quality-inspections")
def create_quality_inspection(payload: QualityInspectionPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_quality_inspect", "Quality Inspector permission required.")
    if payload.received_qty <= 0 or payload.accepted_qty < 0 or payload.rejected_qty < 0:
        raise HTTPException(status_code=422, detail="Quantities must be non-negative and Received Qty > 0.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.received_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted Qty + Rejected Qty must equal Received Qty.")
    if payload.rejected_qty > 0 and not (payload.defect_type or "").strip():
        raise HTTPException(status_code=422, detail="Defect type / rejection reason is mandatory when Rejected Qty > 0.")

    sh = db.get(ProdShift, payload.shift_id)
    if not sh:
        raise HTTPException(status_code=404, detail="Shift not found.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")
    mach = db.get(ProdMachine, payload.machine_id) if payload.machine_id else None
    insp = db.get(HREmployee, payload.inspector_id) if payload.inspector_id else None

    _adjust_stage_stock(
        db, sz.id, sz.coupler_size, "quality_pending", user, "TRANSFER",
        processed_delta=payload.received_qty,
        accepted_delta=payload.accepted_qty,
        rejected_delta=payload.rejected_qty,
        pending_delta=-payload.received_qty,
        reference_type="ProdQualityInspection",
        machine_id=mach.id if mach else None,
        plan_id=payload.plan_id,
        remarks="Quality inspection completed",
    )

    insp_no = _next_seq(db, ProdQualityInspection, ProdQualityInspection.inspection_number, "QI")
    qi = ProdQualityInspection(
        inspection_number=insp_no,
        inspection_date=payload.inspection_date,
        shift_id=sh.id,
        shift_name=sh.shift_name,
        machine_id=mach.id if mach else None,
        machine_name=mach.machine_name if mach else None,
        plan_id=payload.plan_id,
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        received_qty=payload.received_qty,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        defect_type=payload.defect_type,
        actual_size=payload.actual_size,
        required_size=payload.required_size or sz.coupler_size,
        inspector_id=insp.id if insp else None,
        inspector_name=(payload.inspector_name or "").strip() or (insp.name if insp else _actor_name(user)),
        remarks=payload.remarks,
        status="Saved",
        created_by=_actor_name(user),
        updated_by=_actor_name(user),
    )
    db.add(qi)
    db.flush()

    if payload.accepted_qty > 0:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, "punching_pending", user, "IN",
            received_delta=payload.accepted_qty,
            pending_delta=payload.accepted_qty,
            reference_type="ProdQualityInspection", reference_id=qi.id,
            plan_id=payload.plan_id,
            remarks=f"Approved in {insp_no}",
        )

    if payload.rejected_qty > 0:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, "rejected_stock", user, "REJECT",
            received_delta=payload.rejected_qty,
            rejected_delta=payload.rejected_qty,
            pending_delta=payload.rejected_qty,
            reference_type="ProdQualityInspection", reference_id=qi.id,
            plan_id=payload.plan_id,
            remarks=payload.defect_type,
        )
        db.add(
            ProdRejection(
                rejection_date=payload.inspection_date,
                stage="quality_inspection",
                source_entry_id=qi.id,
                machine_id=mach.id if mach else None,
                machine_name=mach.machine_name if mach else None,
                product_size_id=sz.id,
                coupler_size=sz.coupler_size,
                rejected_qty=payload.rejected_qty,
                defect_reason=payload.defect_type or "Quality Defect",
                employee_id=insp.id if insp else None,
                employee_name=insp.name if insp else _actor_name(user),
                shift_name=sh.shift_name,
                remarks=payload.remarks,
                rework_status="Pending",
                created_by=_actor_name(user),
            )
        )

    _log_audit(db, "ProdQualityInspection", qi.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": qi.id, "inspection_number": qi.inspection_number}


# ---------------------------------------------------------------------------
# REJECTION MANAGEMENT & REWORK
# ---------------------------------------------------------------------------

@router.get("/rejections")
def list_rejections(rework_status: Optional[str] = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(ProdRejection)
    if rework_status:
        q = q.filter(ProdRejection.rework_status == rework_status)
    rows = q.order_by(ProdRejection.rejection_date.desc(), ProdRejection.id.desc()).limit(250).all()
    return [
        {
            "id": r.id,
            "rejection_date": str(r.rejection_date),
            "stage": r.stage,
            "machine_name": r.machine_name,
            "product_size_id": r.product_size_id,
            "coupler_size": r.coupler_size,
            "batch_number": r.batch_number,
            "rejected_qty": r.rejected_qty,
            "defect_reason": r.defect_reason,
            "employee_name": r.employee_name,
            "shift_name": r.shift_name,
            "remarks": r.remarks,
            "rework_status": r.rework_status,
            "rework_approved_by": r.rework_approved_by,
        }
        for r in rows
    ]


@router.post("/rejections/{rejection_id}/rework")
def update_rejection_rework(rejection_id: int, payload: ReworkActionPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_approve_entries", "Authorized approval required for rework/scrap decisions.")
    rej = db.get(ProdRejection, rejection_id)
    if not rej:
        raise HTTPException(status_code=404, detail="Rejection record not found.")
    old_status = rej.rework_status
    if old_status in ("Rework Completed", "Scrap"):
        raise HTTPException(status_code=400, detail=f"Rejection is already finalized as '{old_status}'.")

    rej.rework_status = payload.rework_status
    rej.rework_approved_by = _actor_name(user)
    rej.rework_approved_at = datetime.utcnow()
    if payload.remarks:
        rej.remarks = payload.remarks
    rej.updated_by = _actor_name(user)

    if payload.rework_status == "Rework Completed":
        target = payload.target_stage or "quality_pending"
        _adjust_stage_stock(
            db, rej.product_size_id, rej.coupler_size, "rejected_stock", user, "REWORK",
            pending_delta=-float(rej.rejected_qty or 0),
            reference_type="ProdRejection", reference_id=rej.id, remarks=f"Reworked to {target}",
        )
        _adjust_stage_stock(
            db, rej.product_size_id, rej.coupler_size, target, user, "REWORK",
            received_delta=float(rej.rejected_qty or 0),
            pending_delta=float(rej.rejected_qty or 0),
            reference_type="ProdRejection", reference_id=rej.id, remarks="Returned after approved rework",
        )
        rework_qty = float(rej.rejected_qty or 0)
        if rej.source_entry_id and rework_qty > 0:
            if rej.stage in ("cutting", "drilling", "cnc", "punching"):
                src_entry = db.get(ProdEntry, rej.source_entry_id)
                if src_entry:
                    src_entry.accepted_qty = round(float(src_entry.accepted_qty or 0) + rework_qty, 4)
                    src_entry.rejected_qty = max(0.0, round(float(src_entry.rejected_qty or 0) - rework_qty, 4))
                    src_entry.updated_by = _actor_name(user)
            elif rej.stage == "quality_inspection":
                src_qi = db.get(ProdQualityInspection, rej.source_entry_id)
                if src_qi:
                    src_qi.accepted_qty = round(float(src_qi.accepted_qty or 0) + rework_qty, 4)
                    src_qi.rejected_qty = max(0.0, round(float(src_qi.rejected_qty or 0) - rework_qty, 4))
                    src_qi.updated_by = _actor_name(user)
            elif rej.stage == "packing":
                src_pkg = db.get(ProdPacking, rej.source_entry_id)
                if src_pkg:
                    src_pkg.packed_qty = round(float(src_pkg.packed_qty or 0) + rework_qty, 4)
                    src_pkg.rejected_qty = max(0.0, round(float(src_pkg.rejected_qty or 0) - rework_qty, 4))
                    src_pkg.updated_by = _actor_name(user)
    elif payload.rework_status == "Scrap":
        _adjust_stage_stock(
            db, rej.product_size_id, rej.coupler_size, "rejected_stock", user, "OUT",
            pending_delta=-float(rej.rejected_qty or 0),
            reference_type="ProdRejection", reference_id=rej.id, remarks="Moved to Scrap",
        )

    _log_audit(db, "ProdRejection", rej.id, "REWORK", user, old_values={"rework_status": old_status}, new_values=payload.model_dump())
    db.commit()
    return {"ok": True, "rework_status": rej.rework_status}


# ---------------------------------------------------------------------------
# FINAL PACKING & FINISHED GOODS
# ---------------------------------------------------------------------------

@router.get("/packing")
def list_packing(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(ProdPacking).order_by(ProdPacking.packing_date.desc(), ProdPacking.id.desc()).limit(250).all()
    return [
        {
            "id": p.id,
            "packing_number": p.packing_number,
            "packing_date": str(p.packing_date),
            "plan_id": p.plan_id,
            "production_type": p.production_type,
            "po_number": p.po_number,
            "customer_name": p.customer_name,
            "product_name": p.product_name,
            "product_size_id": p.product_size_id,
            "coupler_size": p.coupler_size,
            "available_qty": p.available_qty,
            "packed_qty": p.packed_qty,
            "rejected_qty": p.rejected_qty,
            "box_quantity": p.box_quantity,
            "pieces_per_box": p.pieces_per_box,
            "packing_type": p.packing_type,
            "employee_name": p.employee_name,
            "batch_number": p.batch_number,
            "remarks": p.remarks,
            "status": p.status,
            "created_by": p.created_by,
        }
        for p in rows
    ]


@router.post("/packing")
def create_packing(payload: PackingPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_perm(user, db, "can_packing", "Packing permission required.")
    if payload.packed_qty <= 0 or payload.rejected_qty < 0:
        raise HTTPException(status_code=422, detail="Packed Qty must be > 0 and Rejected Qty >= 0.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")
    plan = db.get(ProdPlan, payload.plan_id) if payload.plan_id else None
    emp = db.get(HREmployee, payload.employee_id) if payload.employee_id else None

    total_consumed = payload.packed_qty + payload.rejected_qty
    pack_row = _get_or_create_stage_stock(db, sz.id, sz.coupler_size, "packing_pending")
    avail = float(pack_row.pending_qty or 0)
    if total_consumed > avail + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Total Packed + Rejected ({total_consumed}) exceeds available Packing Pending Qty ({avail}).",
        )

    _adjust_stage_stock(
        db, sz.id, sz.coupler_size, "packing_pending", user, "TRANSFER",
        processed_delta=total_consumed,
        accepted_delta=payload.packed_qty,
        rejected_delta=payload.rejected_qty,
        pending_delta=-total_consumed,
        reference_type="ProdPacking", plan_id=plan.id if plan else None,
        remarks="Packed to Finished Goods",
    )

    pno = _next_seq(db, ProdPacking, ProdPacking.packing_number, "PKG")
    pk = ProdPacking(
        packing_number=pno,
        packing_date=payload.packing_date,
        plan_id=plan.id if plan else None,
        production_type=plan.production_type if plan else payload.production_type,
        po_id=plan.po_id if plan else None,
        po_number=plan.po_number if plan else None,
        customer_name=plan.customer_name if plan else None,
        product_name=payload.product_name or sz.product_name,
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        available_qty=avail,
        packed_qty=payload.packed_qty,
        rejected_qty=payload.rejected_qty,
        box_quantity=payload.box_quantity,
        pieces_per_box=payload.pieces_per_box,
        packing_type=payload.packing_type,
        employee_id=emp.id if emp else None,
        employee_name=(payload.employee_name or "").strip() or (emp.name if emp else _actor_name(user)),
        batch_number=payload.batch_number,
        remarks=payload.remarks,
        status="Saved",
        created_by=_actor_name(user),
        updated_by=_actor_name(user),
    )
    db.add(pk)
    db.flush()

    _adjust_stage_stock(
        db, sz.id, sz.coupler_size, "finished_goods", user, "IN",
        received_delta=payload.packed_qty,
        pending_delta=payload.packed_qty,
        reference_type="ProdPacking", reference_id=pk.id,
        plan_id=plan.id if plan else None,
        remarks=f"Finished Goods from {pno} ({pk.production_type})",
    )

    if plan:
        plan.packed_quantity = round(float(plan.packed_quantity or 0) + payload.packed_qty, 4)
        if plan.packed_quantity >= float(plan.target_quantity or 0):
            plan.status = "Completed"
        elif plan.status == "Planned":
            plan.status = "In Progress"

    if payload.rejected_qty > 0:
        _adjust_stage_stock(
            db, sz.id, sz.coupler_size, "rejected_stock", user, "REJECT",
            received_delta=payload.rejected_qty,
            rejected_delta=payload.rejected_qty,
            pending_delta=payload.rejected_qty,
            reference_type="ProdPacking", reference_id=pk.id,
            remarks="Packing rejection",
        )
        db.add(
            ProdRejection(
                rejection_date=payload.packing_date,
                stage="packing",
                source_entry_id=pk.id,
                product_size_id=sz.id,
                coupler_size=sz.coupler_size,
                batch_number=payload.batch_number,
                rejected_qty=payload.rejected_qty,
                defect_reason="Packing Defect",
                employee_id=emp.id if emp else None,
                employee_name=emp.name if emp else _actor_name(user),
                remarks=payload.remarks,
                rework_status="Pending",
                created_by=_actor_name(user),
            )
        )

    _log_audit(db, "ProdPacking", pk.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": pk.id, "packing_number": pk.packing_number}


# ---------------------------------------------------------------------------
# FINAL DISPATCH (COUPER)
# ---------------------------------------------------------------------------

class CouplerDispatchPayload(BaseModel):
    dispatch_date: date
    customer_name: str
    customer_po_number: Optional[str] = None
    product_name: str = "Rebar Coupler"
    product_size_id: int
    dispatch_qty: float
    vehicle_number: Optional[str] = None
    transporter_name: Optional[str] = None
    challan_number: Optional[str] = None
    remarks: Optional[str] = None


@router.get("/dispatches")
def list_coupler_dispatches(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(ProdDispatch).order_by(ProdDispatch.dispatch_date.desc(), ProdDispatch.id.desc()).limit(250).all()
    return [
        {
            "id": r.id,
            "dispatch_date": str(r.dispatch_date),
            "customer_name": r.customer_name,
            "customer_po_number": r.customer_po_number,
            "product_name": r.product_name,
            "product_size_id": r.product_size_id,
            "coupler_size": r.coupler_size,
            "dispatch_qty": r.dispatch_qty,
            "pending_qty": r.pending_qty,
            "vehicle_number": r.vehicle_number,
            "transporter_name": r.transporter_name,
            "challan_number": r.challan_number,
            "remarks": r.remarks,
            "created_by": r.created_by,
        }
        for r in rows
    ]


@router.post("/dispatches")
def create_coupler_dispatch(payload: CouplerDispatchPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.dispatch_qty <= 0:
        raise HTTPException(status_code=422, detail="Dispatch quantity must be positive.")
    if not (payload.customer_name or "").strip():
        raise HTTPException(status_code=422, detail="Customer name is required.")

    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")

    fg_row = _get_or_create_stage_stock(db, sz.id, sz.coupler_size, "finished_goods")
    avail = float(fg_row.pending_qty or 0)
    if payload.dispatch_qty > avail + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Only packed finished goods can be dispatched. Available stock for {sz.coupler_size}: {avail} Nos.",
        )

    remaining = max(0.0, round(avail - payload.dispatch_qty, 4))
    disp = ProdDispatch(
        dispatch_date=payload.dispatch_date,
        customer_name=payload.customer_name.strip(),
        customer_po_number=(payload.customer_po_number or "").strip() or None,
        product_name=(payload.product_name or "").strip() or sz.product_name or "Rebar Coupler",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        dispatch_qty=payload.dispatch_qty,
        pending_qty=remaining,
        vehicle_number=(payload.vehicle_number or "").strip() or None,
        transporter_name=(payload.transporter_name or "").strip() or None,
        challan_number=(payload.challan_number or "").strip() or None,
        remarks=(payload.remarks or "").strip() or None,
        created_by=_actor_name(user),
    )
    db.add(disp)
    db.flush()

    _adjust_stage_stock(
        db, sz.id, sz.coupler_size, "finished_goods", user, "OUT",
        processed_delta=payload.dispatch_qty,
        pending_delta=-payload.dispatch_qty,
        reference_type="ProdDispatch",
        reference_id=disp.id,
        remarks=f"Dispatched to {disp.customer_name}" + (f" (Challan: {disp.challan_number})" if disp.challan_number else ""),
    )

    _log_audit(db, "ProdDispatch", disp.id, "CREATE", user, new_values=payload.model_dump())
    db.commit()
    return {"id": disp.id, "remaining_finished_goods": remaining}


class CouplerOpeningFGPayload(BaseModel):
    product_size_id: int
    quantity: float
    stock_date: Optional[date] = None
    remarks: Optional[str] = None


@router.get("/finished-goods-summary")
def coupler_finished_goods_summary(
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Coupler-only item-wise summary: auto-fetches all active sizes with Opening, Newly Packed, Total Packed, Dispatched, and Balance."""
    import re

    sizes = (
        db.query(ProdProductSize)
        .filter(ProdProductSize.is_active.is_(True))
        .order_by(ProdProductSize.coupler_size.asc(), ProdProductSize.id.asc())
        .all()
    )
    all_sizes_map = {s.id: s for s in db.query(ProdProductSize).all()}

    fg_rows = (
        db.query(ProdStageStock)
        .filter(ProdStageStock.stage == "finished_goods")
        .all()
    )
    fg_by_size = {r.product_size_id: r for r in fg_rows}

    dispatches = db.query(ProdDispatch).all()
    disp_by_size: dict[int, float] = {}
    for d in dispatches:
        if from_date and d.dispatch_date and d.dispatch_date < from_date:
            continue
        if to_date and d.dispatch_date and d.dispatch_date > to_date:
            continue
        disp_by_size[d.product_size_id] = round(disp_by_size.get(d.product_size_id, 0.0) + float(d.dispatch_qty or 0), 4)

    all_ledger = (
        db.query(ProdStageStockLedger)
        .filter(ProdStageStockLedger.stage == "finished_goods")
        .all()
    )

    if from_date or to_date:
        pack_dates = {p.id: p.packing_date for p in db.query(ProdPacking).all() if p.packing_date}
        disp_dates = {d.id: d.dispatch_date for d in dispatches if d.dispatch_date}

        def _led_date(led: ProdStageStockLedger) -> date:
            if led.remarks:
                m = re.match(r"^\[(\d{4}-\d{2}-\d{2})\]", led.remarks.strip())
                if m:
                    try:
                        return date.fromisoformat(m.group(1))
                    except ValueError:
                        pass
            if led.reference_type == "Packing" and led.reference_id in pack_dates:
                return pack_dates[led.reference_id]
            if led.reference_type == "Dispatch" and led.reference_id in disp_dates:
                return disp_dates[led.reference_id]
            return led.created_at.date() if led.created_at else date.today()

        opening_by_size: dict[int, float] = {}
        newly_by_size: dict[int, float] = {}
        for led in all_ledger:
            sid = led.product_size_id
            qty = float(led.qty_change or 0)
            ld = _led_date(led)
            if led.reference_type == "OpeningStock":
                if to_date and ld > to_date:
                    continue
                opening_by_size[sid] = round(opening_by_size.get(sid, 0.0) + qty, 4)
            elif led.reference_type == "Dispatch" or qty < 0:
                if from_date and ld < from_date:
                    opening_by_size[sid] = round(opening_by_size.get(sid, 0.0) + qty, 4)
            else:
                if from_date and ld < from_date:
                    opening_by_size[sid] = round(opening_by_size.get(sid, 0.0) + qty, 4)
                elif not to_date or ld <= to_date:
                    newly_by_size[sid] = round(newly_by_size.get(sid, 0.0) + qty, 4)
    else:
        opening_by_size = {}
        for led in all_ledger:
            if led.reference_type == "OpeningStock":
                opening_by_size[led.product_size_id] = round(
                    opening_by_size.get(led.product_size_id, 0.0) + float(led.qty_change or 0), 4
                )

    size_ids: list[int] = [s.id for s in sizes]
    for r in fg_rows:
        if r.product_size_id not in size_ids:
            size_ids.append(r.product_size_id)
    for sid in disp_by_size:
        if sid not in size_ids:
            size_ids.append(sid)

    result = []
    for sid in size_ids:
        sz = all_sizes_map.get(sid)
        r = fg_by_size.get(sid)
        if from_date or to_date:
            opening = round(max(0.0, opening_by_size.get(sid, 0.0)), 2)
            newly_packed = round(max(0.0, newly_by_size.get(sid, 0.0)), 2)
            total_packed = round(opening + newly_packed, 2)
            dispatched = round(disp_by_size.get(sid, 0.0), 2)
            balance = round(max(0.0, total_packed - dispatched), 2)
        else:
            dispatched = round(max(float(r.processed_qty or 0) if r else 0.0, disp_by_size.get(sid, 0.0)), 2)
            balance = round(float(r.pending_qty or 0), 2) if r else 0.0
            total_packed = round(max(float(r.received_qty or 0) if r else 0.0, dispatched + balance), 2)
            opening = round(max(0.0, opening_by_size.get(sid, 0.0)), 2)
            newly_packed = round(max(0.0, total_packed - opening), 2)
        result.append({
            "product_size_id": sid,
            "coupler_size": (r.coupler_size if r else None) or (sz.coupler_size if sz else f"Size #{sid}"),
            "product_category": sz.product_category if sz else "Standard Coupler",
            "opening_qty": opening,
            "newly_packed_qty": newly_packed,
            "total_packed_qty": total_packed,
            "dispatched_qty": dispatched,
            "balance_qty": balance,
        })
    return result


@router.post("/finished-goods/opening-stock")
def add_coupler_opening_fg(
    payload: CouplerOpeningFGPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.quantity <= 0:
        raise HTTPException(status_code=422, detail="Opening stock quantity must be positive.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")

    today = date.today()
    eff_date = payload.stock_date or today
    is_prev_month = (eff_date.year, eff_date.month) < (today.year, today.month)
    ref_type = "OpeningStock" if is_prev_month else "ManualPacked"
    bucket_label = "Opening Stock" if is_prev_month else "Newly Packed"
    base_remark = (payload.remarks or "").strip() or bucket_label

    fg_row = _adjust_stage_stock(
        db,
        sz.id,
        sz.coupler_size,
        "finished_goods",
        user,
        "IN",
        received_delta=payload.quantity,
        pending_delta=payload.quantity,
        reference_type=ref_type,
        remarks=f"[{eff_date.isoformat()}] {base_remark}",
    )
    _log_audit(db, "ProdStageStock", fg_row.id, "OPENING_FG", user, new_values=payload.model_dump())
    db.commit()
    return {"product_size_id": sz.id, "coupler_size": sz.coupler_size, "bucket": bucket_label, "balance_qty": fg_row.pending_qty}


@router.put("/finished-goods/opening-stock")
def update_coupler_opening_fg(
    payload: CouplerOpeningFGPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.quantity < 0:
        raise HTTPException(status_code=422, detail="Opening stock quantity cannot be negative.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")

    opening_rows = (
        db.query(ProdStageStockLedger)
        .filter(
            ProdStageStockLedger.product_size_id == sz.id,
            ProdStageStockLedger.stage == "finished_goods",
            ProdStageStockLedger.reference_type == "OpeningStock",
        )
        .all()
    )
    current_opening = 0.0
    for led in opening_rows:
        current_opening += float(led.qty_change or 0)
    current_opening = round(max(0.0, current_opening), 4)
    delta = round(float(payload.quantity) - current_opening, 4)

    fg_row = _get_or_create_stage_stock(db, sz.id, sz.coupler_size, "finished_goods")
    if float(fg_row.pending_qty or 0) + delta < -1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot reduce opening stock below dispatched quantity (current balance: {fg_row.pending_qty} Nos).",
        )

    if abs(delta) > 1e-6:
        fg_row = _adjust_stage_stock(
            db,
            sz.id,
            sz.coupler_size,
            "finished_goods",
            user,
            "IN" if delta > 0 else "OUT",
            received_delta=delta,
            pending_delta=delta,
            reference_type="OpeningStock",
            remarks=(payload.remarks or "").strip() or f"Opening stock edited ({current_opening:g} -> {payload.quantity:g})",
        )
        _log_audit(
            db,
            "ProdStageStock",
            fg_row.id,
            "EDIT_OPENING_FG",
            user,
            old_values={"opening_qty": current_opening},
            new_values=payload.model_dump(),
        )
        db.commit()
    return {"product_size_id": sz.id, "coupler_size": sz.coupler_size, "opening_qty": payload.quantity, "balance_qty": fg_row.pending_qty}


# ---------------------------------------------------------------------------
# AUDIT LOGS & LIVE DASHBOARD
# ---------------------------------------------------------------------------

@router.get("/audit-logs")
def list_audit_logs(entity_type: Optional[str] = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(ProdAuditLog)
    if entity_type:
        q = q.filter(ProdAuditLog.entity_type == entity_type)
    rows = q.order_by(ProdAuditLog.id.desc()).limit(250).all()
    return [
        {
            "id": r.id,
            "entity_type": r.entity_type,
            "entity_id": r.entity_id,
            "action": r.action,
            "old_values_json": r.old_values_json,
            "new_values_json": r.new_values_json,
            "reason": r.reason,
            "performed_by": r.performed_by,
            "performed_at": str(r.performed_at),
        }
        for r in rows
    ]


@router.get("/dashboard")
def production_dashboard(
    target_date: Optional[date] = None,
    mode: str = "day",
    month: Optional[int] = Query(default=None, ge=1, le=12),
    year: Optional[int] = Query(default=None, ge=2000, le=2100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from calendar import monthrange

    _ensure_defaults(db)
    today = date.today()
    m_norm = (mode or "day").strip().lower()
    if m_norm == "year":
        y = year or (target_date.year if target_date else today.year)
        start_d, end_d = date(y, 1, 1), date(y, 12, 31)
    elif m_norm == "month":
        y = year or (target_date.year if target_date else today.year)
        m = month or (target_date.month if target_date else today.month)
        start_d, end_d = date(y, m, 1), date(y, m, monthrange(y, m)[1])
    else:
        m_norm = "day"
        d = target_date or today
        start_d, end_d = d, d

    today_entries = (
        db.query(ProdEntry)
        .filter(ProdEntry.production_date >= start_d, ProdEntry.production_date <= end_d)
        .all()
    )
    today_qi = (
        db.query(ProdQualityInspection)
        .filter(ProdQualityInspection.inspection_date >= start_d, ProdQualityInspection.inspection_date <= end_d)
        .all()
    )
    today_pack = (
        db.query(ProdPacking)
        .filter(ProdPacking.packing_date >= start_d, ProdPacking.packing_date <= end_d)
        .all()
    )

    cutting_qty = sum(float(e.accepted_qty or 0) for e in today_entries if e.stage == "cutting")
    drilling_qty = sum(float(e.accepted_qty or 0) for e in today_entries if e.stage == "drilling")
    cnc_qty = sum(float(e.accepted_qty or 0) for e in today_entries if e.stage == "cnc")
    punching_qty = sum(float(e.accepted_qty or 0) for e in today_entries if e.stage == "punching")
    qi_accepted = sum(float(q.accepted_qty or 0) for q in today_qi)
    packed_qty = sum(float(p.packed_qty or 0) for p in today_pack)
    rejected_qty = (
        sum(float(e.rejected_qty or 0) for e in today_entries)
        + sum(float(q.rejected_qty or 0) for q in today_qi)
        + sum(float(p.rejected_qty or 0) for p in today_pack)
    )
    todays_total = cutting_qty + drilling_qty + cnc_qty + punching_qty

    machines = db.query(ProdMachine).filter(ProdMachine.is_active.is_(True)).all()
    active_machines = sum(1 for m in machines if m.status == "Running")
    idle_machines = sum(1 for m in machines if m.status == "Idle")
    breakdown_machines = sum(1 for m in machines if m.status in ("Breakdown", "Under Maintenance"))

    stage_rows = db.query(ProdStageStock).all()
    pending_stages = {"drilling_pending", "cnc_pending", "quality_pending", "punching_pending", "packing_pending"}
    total_pending = sum(float(s.pending_qty or 0) for s in stage_rows if s.stage in pending_stages)

    # Machine-wise live status
    assignments = db.query(ProdEmployeeAssignment).filter(ProdEmployeeAssignment.is_active.is_(True), ProdEmployeeAssignment.role_type == "Operator").all()
    op_by_machine = {a.machine_id: a for a in assignments}
    prod_by_machine = {}
    shift_by_machine = {}
    for e in today_entries:
        prod_by_machine[e.machine_id] = prod_by_machine.get(e.machine_id, 0.0) + float(e.accepted_qty or 0)
        shift_by_machine[e.machine_id] = e.shift_name

    machine_live_status = [
        {
            "machine_id": m.id,
            "machine_name": m.machine_name,
            "machine_type": m.machine_type,
            "shift": shift_by_machine.get(m.id) or (op_by_machine[m.id].shift_name if m.id in op_by_machine else "—"),
            "operator": op_by_machine[m.id].employee_name if m.id in op_by_machine else "Unassigned",
            "status": m.status,
            "todays_production": prod_by_machine.get(m.id, 0.0),
        }
        for m in machines
    ]

    # Shift-wise production
    day_prod = sum(float(e.accepted_qty or 0) for e in today_entries if "day" in (e.shift_name or "").lower())
    night_prod = sum(float(e.accepted_qty or 0) for e in today_entries if "night" in (e.shift_name or "").lower())

    # Size-wise & Order-wise from plans
    plans = db.query(ProdPlan).all()
    size_agg: dict[str, dict] = {}
    for p in plans:
        b = size_agg.setdefault(p.coupler_size, {"coupler_size": p.coupler_size, "target_qty": 0.0, "produced_qty": 0.0, "pending_qty": 0.0})
        b["target_qty"] += float(p.target_quantity or 0)
        b["produced_qty"] += float(p.packed_quantity or 0)
        b["pending_qty"] += max(0.0, float(p.target_quantity or 0) - float(p.packed_quantity or 0))

    order_wise = [
        {
            "plan_number": p.plan_number,
            "customer_name": p.customer_name,
            "po_number": p.po_number,
            "coupler_size": p.coupler_size,
            "required_qty": p.target_quantity,
            "produced_qty": p.packed_quantity,
            "pending_qty": max(0.0, float(p.target_quantity or 0) - float(p.packed_quantity or 0)),
            "status": p.status,
        }
        for p in plans
        if p.production_type == "customer_order"
    ]

    # Stage stock summary across all categories
    raw_avail_nos = sum(float(b.available_rods_nos or 0) for b in db.query(ProdRawMaterialBatch).all())
    stage_totals: dict[str, float] = {s: 0.0 for s in STAGE_ORDER}
    for s in stage_rows:
        stage_totals[s.stage] = stage_totals.get(s.stage, 0.0) + float(s.pending_qty or 0)

    return {
        "mode": m_norm,
        "date": str(start_d),
        "start_date": str(start_d),
        "end_date": str(end_d),
        "cards": {
            "todays_total_production": todays_total,
            "cutting_production": cutting_qty,
            "drilling_production": drilling_qty,
            "cnc_production": cnc_qty,
            "quality_accepted_qty": qi_accepted,
            "rejected_qty": rejected_qty,
            "punching_production": punching_qty,
            "packed_qty": packed_qty,
            "total_pending_production": total_pending,
            "active_machines": active_machines,
            "idle_machines": idle_machines,
            "breakdown_machines": breakdown_machines,
        },
        "machine_live_status": machine_live_status,
        "shift_wise_production": {"day_shift": day_prod, "night_shift": night_prod},
        "size_wise_production": list(size_agg.values()),
        "order_wise_production": order_wise,
        "stock_categories": {
            "raw_material_available_nos": raw_avail_nos,
            **stage_totals,
        },
    }
