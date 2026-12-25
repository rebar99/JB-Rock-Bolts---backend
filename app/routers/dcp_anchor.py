import json
from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import (
    DCPAuditLog,
    DCPDispatch,
    DCPMachine,
    DCPMachineDailyActivity,
    DCPMachineMaintenance,
    DCPRawMaterial,
    DCPRawMaterialIssue,
    DCPSettings,
    DCPShift,
    DCPShiftAssignment,
    DCPStageEntry,
    DCPStageStock,
    HREmployee,
    User,
)
from app.routers.upload_helpers import make_excel_response
from app.routers.machine_activity_helpers import (
    SharedCategoryRenamePayload,
    SharedMachineDailyActivityPayload,
    compute_machine_activity_aggregates,
    get_setting_categories,
    list_shared_machine_activities,
    save_setting_categories,
    serialize_shared_activity,
    sync_shared_machine_latest_status,
    validate_shared_activity_payload,
)
from app.utils.auth import get_current_user

DEFAULT_DCP_CATEGORIES = [
    {"value": "cutting", "label": "Cutting Machine"},
    {"value": "chemical_washing", "label": "Chemical Washing Tank / Machine"},
    {"value": "zinc_coating", "label": "Zinc Coating Machine / Line"},
    {"value": "first_oven", "label": "First Oven"},
    {"value": "green_epoxy", "label": "Green Epoxy Coating Machine"},
    {"value": "second_oven", "label": "Second Oven"},
    {"value": "pipe_filling", "label": "Corrugated Pipe Filling Machine"},
    {"value": "cement_grouting", "label": "Cement Grouting Machine"},
    {"value": "packing", "label": "Packing Equipment"},
]

router = APIRouter(prefix="/api/production/dcp", tags=["DCP Anchor Production"])

MACHINE_CATEGORIES = [
    "cutting",
    "chemical_washing",
    "zinc_coating",
    "first_oven",
    "green_epoxy",
    "second_oven",
    "pipe_filling",
    "cement_grouting",
    "packing",
]

STAGES_ORDER = [
    "cutting",
    "chemical_washing",
    "zinc_coating",
    "first_oven",
    "green_epoxy",
    "second_oven",
    "pipe_filling",
    "cement_grouting",
    "packing",
]

NEXT_STAGE = {
    "cutting": "chemical_washing",
    "chemical_washing": "zinc_coating",
    "zinc_coating": "first_oven",
    "first_oven": "green_epoxy",
    "green_epoxy": "second_oven",
    "second_oven": "pipe_filling",
    "pipe_filling": "cement_grouting",
    "cement_grouting": "packing",
    "packing": "finished_goods",
}

DEFAULT_SETTINGS = {
    "first_oven_temp": "200",
    "first_oven_duration": "30 min",
    "second_oven_temp": "220",
    "second_oven_duration": "45 min",
}


def _actor(user: User) -> str:
    return getattr(user, "name", None) or getattr(user, "email", None) or f"User#{user.id}"


def _audit(db: Session, entity_type: str, entity_id: Optional[int], action: str, user: User, details: Optional[dict] = None) -> None:
    db.add(
        DCPAuditLog(
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            details_json=json.dumps(details, default=str) if details is not None else None,
            performed_by=_actor(user),
        )
    )


def _ensure_shifts(db: Session) -> None:
    if db.query(DCPShift).count() == 0:
        db.add(DCPShift(shift_name="Day Shift", start_time="08:00", end_time="20:00", is_active=True))
        db.add(DCPShift(shift_name="Night Shift", start_time="20:00", end_time="08:00", is_active=True))
        db.commit()


def _get_or_create_stock(db: Session, product_size: str, batch_number: str, stage: str) -> DCPStageStock:
    sz = (product_size or "").strip()
    bn = (batch_number or "").strip()
    row = (
        db.query(DCPStageStock)
        .filter(
            func.lower(DCPStageStock.product_size) == sz.lower(),
            func.lower(DCPStageStock.batch_number) == bn.lower(),
            DCPStageStock.stage == stage,
        )
        .first()
    )
    if not row:
        row = DCPStageStock(
            product_size=sz,
            batch_number=bn,
            stage=stage,
            received_qty=0,
            processed_qty=0,
            accepted_qty=0,
            rejected_qty=0,
            pending_qty=0,
        )
        db.add(row)
        db.flush()
    return row


def _resolve_emp(db: Session, emp_id: Optional[int], fallback_name: Optional[str] = None) -> tuple[Optional[int], Optional[str]]:
    if emp_id:
        emp = db.get(HREmployee, emp_id)
        if emp:
            return emp.id, emp.name
    return None, fallback_name


# ---------------------------------------------------------------------------
# SCHEMAS
# ---------------------------------------------------------------------------

class DCPMachinePayload(BaseModel):
    machine_name: str
    machine_code: str
    category: str
    capacity: Optional[str] = None
    location: Optional[str] = None
    installation_date: Optional[date] = None
    status: str = "Running"
    maintenance_details: Optional[str] = None
    is_active: bool = True


class DCPMaintenancePayload(BaseModel):
    machine_id: int
    maintenance_date: date
    issue_description: str
    action_taken: Optional[str] = None
    downtime_minutes: float = 0
    status: str = "Completed"
    performed_by: Optional[str] = None
    remarks: Optional[str] = None


class DCPShiftPayload(BaseModel):
    shift_name: str
    start_time: str = "08:00"
    end_time: str = "20:00"
    is_active: bool = True


class DCPAssignmentPayload(BaseModel):
    machine_id: int
    shift_id: int
    employee_id: int
    role: str = "Operator"
    assigned_date: date


class DCPRawMaterialPayload(BaseModel):
    material_name: str
    material_type: Optional[str] = None
    material_grade: Optional[str] = None
    material_diameter: str
    material_length: str = "6 mtr"
    material_thickness: Optional[str] = None
    received_qty_nos: float
    total_weight_kg: float = 0
    supplier_name: Optional[str] = None
    received_date: date
    batch_number: str
    remarks: Optional[str] = None


class DCPStageEntryPayload(BaseModel):
    stage: str
    production_date: date
    shift_id: int
    machine_id: Optional[int] = None
    raw_material_id: Optional[int] = None
    product_size: str
    batch_number: str = ""
    processed_qty: float
    accepted_qty: float
    rejected_qty: float = 0
    wastage_kg: float = 0
    chemical_consumption: float = 0
    zinc_consumption_kg: float = 0
    epoxy_consumption_kg: float = 0
    cement_consumption_kg: float = 0
    extra: dict[str, Any] = {}
    operator_id: Optional[int] = None
    operator_name: Optional[str] = None
    incharge_id: Optional[int] = None
    incharge_name: Optional[str] = None
    incharge_id: Optional[int] = None
    remarks: Optional[str] = None


class DCPSettingsPayload(BaseModel):
    values: dict[str, Any]


# ---------------------------------------------------------------------------
# HR EMPLOYEES & ADMIN SETTINGS
# ---------------------------------------------------------------------------

@router.get("/hr-employees")
def list_hr_employees(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    emps = db.query(HREmployee).filter(HREmployee.is_active == True).order_by(HREmployee.name.asc()).all()
    return [
        {"id": e.id, "emp_code": getattr(e, "emp_code", ""), "name": e.name, "designation": getattr(e, "designation", "")}
        for e in emps
    ]


@router.get("/settings")
def get_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(DCPSettings).all()
    out = dict(DEFAULT_SETTINGS)
    for r in rows:
        try:
            out[r.key] = json.loads(r.value_json)
        except Exception:
            out[r.key] = r.value_json
    return out


@router.put("/settings")
def save_settings(payload: DCPSettingsPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    for k, v in (payload.values or {}).items():
        row = db.query(DCPSettings).filter(DCPSettings.key == k).first()
        vj = json.dumps(v)
        if row:
            row.value_json = vj
            row.updated_by = _actor(user)
        else:
            db.add(DCPSettings(key=k, value_json=vj, updated_by=_actor(user)))
    _audit(db, "DCPSettings", None, "UPDATE", user, payload.values)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# MACHINES & MAINTENANCE
# ---------------------------------------------------------------------------

@router.get("/machines")
def list_machines(
    category: Optional[str] = Query(default=None),
    active_only: bool = Query(default=False),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = db.query(DCPMachine)
    if category:
        q = q.filter(DCPMachine.category == category)
    if active_only:
        q = q.filter(DCPMachine.is_active == True)
    rows = q.order_by(DCPMachine.category.asc(), DCPMachine.machine_name.asc()).all()
    act_total_map, bd_map = compute_machine_activity_aggregates(db, DCPMachineDailyActivity)
    return [
        {
            "id": m.id,
            "machine_name": m.machine_name,
            "machine_code": m.machine_code,
            "category": m.category,
            "capacity": m.capacity,
            "location": m.location,
            "installation_date": str(m.installation_date) if m.installation_date else None,
            "status": m.status,
            "maintenance_details": m.maintenance_details,
            "is_active": m.is_active,
            "total_running_hours": round(act_total_map.get(m.id, {}).get("running_hours", 0.0), 2),
            "total_breaktime_hours": round(act_total_map.get(m.id, {}).get("breaktime_hours", 0.0), 2),
            "total_production_qty": round(act_total_map.get(m.id, {}).get("production_qty", 0.0), 2),
            "total_production_unit": act_total_map.get(m.id, {}).get("production_unit", "Nos"),
            "total_breakdown_hours": round(bd_map.get(m.id, {}).get("hours", 0.0), 2),
            "breakdown_count": bd_map.get(m.id, {}).get("count", 0),
            "latest_breakdown_time": bd_map.get(m.id, {}).get("latest_time"),
        }
        for m in rows
    ]


@router.post("/machines")
def create_machine(payload: DCPMachinePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    code = payload.machine_code.strip()
    if db.query(DCPMachine).filter(func.lower(DCPMachine.machine_code) == code.lower()).first():
        raise HTTPException(status_code=409, detail=f"Machine code '{code}' already exists.")
    cat = (payload.category or "").strip()
    if not cat:
        raise HTTPException(status_code=422, detail="Invalid machine category.")
    obj = DCPMachine(
        machine_name=payload.machine_name.strip(),
        machine_code=code,
        category=cat,
        capacity=payload.capacity,
        location=payload.location,
        installation_date=payload.installation_date,
        status=payload.status,
        maintenance_details=payload.maintenance_details,
        is_active=payload.is_active,
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(obj)
    db.flush()
    _audit(db, "DCPMachine", obj.id, "CREATE", user, payload.model_dump())
    db.commit()
    return {"id": obj.id}


@router.put("/machines/{machine_id}")
def update_machine(machine_id: int, payload: DCPMachinePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPMachine, machine_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Machine not found.")
    code = payload.machine_code.strip()
    dup = db.query(DCPMachine).filter(func.lower(DCPMachine.machine_code) == code.lower(), DCPMachine.id != machine_id).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Machine code '{code}' already exists.")
    obj.machine_name = payload.machine_name.strip()
    obj.machine_code = code
    obj.category = (payload.category or obj.category).strip()
    obj.capacity = payload.capacity
    obj.location = payload.location
    obj.installation_date = payload.installation_date
    obj.status = payload.status
    obj.maintenance_details = payload.maintenance_details
    obj.is_active = payload.is_active
    obj.updated_by = _actor(user)
    _audit(db, "DCPMachine", obj.id, "UPDATE", user, payload.model_dump())
    db.commit()
    return {"id": obj.id}


@router.delete("/machines/{machine_id}")
def delete_machine(machine_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPMachine, machine_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Machine not found.")
    has_refs = (
        db.query(DCPStageEntry).filter(DCPStageEntry.machine_id == machine_id).first()
        or db.query(DCPMachineMaintenance).filter(DCPMachineMaintenance.machine_id == machine_id).first()
        or db.query(DCPMachineDailyActivity).filter(DCPMachineDailyActivity.machine_id == machine_id).first()
    )
    if has_refs:
        obj.is_active = False
        obj.status = "Inactive"
        obj.updated_by = _actor(user)
        _audit(db, "DCPMachine", obj.id, "DEACTIVATE", user, {"machine_name": obj.machine_name})
        db.commit()
        return {"ok": True, "deactivated": True, "message": f"'{obj.machine_name}' has linked records, so it was marked Inactive."}
    _audit(db, "DCPMachine", obj.id, "DELETE", user, {"machine_name": obj.machine_name, "machine_code": obj.machine_code})
    db.delete(obj)
    db.commit()
    return {"ok": True, "deactivated": False, "message": f"'{obj.machine_name}' deleted."}


@router.get("/machine-categories")
def list_dcp_categories(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return get_setting_categories(db, "dcp_machine_categories", DEFAULT_DCP_CATEGORIES)


@router.post("/machine-categories")
def add_dcp_category(payload: dict[str, str], user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    label = (payload.get("label") or "").strip()
    if not label:
        raise HTTPException(status_code=422, detail="Category name is required.")
    cats = get_setting_categories(db, "dcp_machine_categories", DEFAULT_DCP_CATEGORIES)
    if any(c["label"].lower() == label.lower() for c in cats):
        raise HTTPException(status_code=409, detail=f"Category '{label}' already exists.")
    value = label.lower().replace(" ", "_").replace("/", "_")
    if any(c["value"] == value for c in cats):
        value = f"{value}_{len(cats) + 1}"
    cats.append({"value": value, "label": label})
    save_setting_categories(db, "dcp_machine_categories", cats, _actor(user))
    db.commit()
    return {"ok": True, "categories": cats}


@router.put("/machine-categories/rename")
def rename_dcp_category(payload: SharedCategoryRenamePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    old_name = payload.old_name.strip()
    new_name = payload.new_name.strip()
    if not old_name or not new_name:
        raise HTTPException(status_code=422, detail="Category name is required.")
    cats = get_setting_categories(db, "dcp_machine_categories", DEFAULT_DCP_CATEGORIES)
    if any(c["label"].lower() == new_name.lower() and c["value"] != old_name and c["label"].lower() != old_name.lower() for c in cats):
        raise HTTPException(status_code=409, detail=f"Category '{new_name}' already exists.")
    for c in cats:
        if c["value"] == old_name or c["label"].lower() == old_name.lower():
            c["label"] = new_name
    save_setting_categories(db, "dcp_machine_categories", cats, _actor(user))
    db.commit()
    return {"ok": True, "categories": cats}


@router.delete("/machine-categories")
def delete_dcp_category(value: str = Query(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    target = value.strip()
    used_count = db.query(DCPMachine).filter(DCPMachine.category == target).count()
    if used_count > 0:
        raise HTTPException(status_code=409, detail=f"Cannot delete category because {used_count} machine(s) are assigned to it.")
    cats = [c for c in get_setting_categories(db, "dcp_machine_categories", DEFAULT_DCP_CATEGORIES) if c["value"] != target]
    if not cats:
        raise HTTPException(status_code=400, detail="At least one machine category must remain.")
    save_setting_categories(db, "dcp_machine_categories", cats, _actor(user))
    db.commit()
    return {"ok": True, "categories": cats}


@router.get("/machine-activities")
def list_dcp_machine_activities(
    machine_id: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    shift: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = list_shared_machine_activities(db, DCPMachine, DCPMachineDailyActivity, machine_id, date_from, date_to, shift, status, category_attr="category")
    cat_map = {c["value"]: c["label"] for c in get_setting_categories(db, "dcp_machine_categories", DEFAULT_DCP_CATEGORIES)}
    res["machine"]["machine_type"] = cat_map.get(res["machine"]["machine_type"], res["machine"]["machine_type"])
    for a in res["activities"]:
        a["machine_type"] = cat_map.get(a["machine_type"], a["machine_type"])
    return res


@router.post("/machine-activities")
def create_dcp_machine_activity(payload: SharedMachineDailyActivityPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mach = db.get(DCPMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")
    validate_shared_activity_payload(payload)
    obj = DCPMachineDailyActivity(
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
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(obj)
    db.flush()
    sync_shared_machine_latest_status(db, mach, DCPMachineDailyActivity)
    _audit(db, "DCPMachineDailyActivity", obj.id, "CREATE", user, payload.model_dump())
    db.commit()
    return serialize_shared_activity(obj, mach, category_attr="category")


@router.put("/machine-activities/{activity_id}")
def update_dcp_machine_activity(activity_id: int, payload: SharedMachineDailyActivityPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPMachineDailyActivity, activity_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Daily activity record not found.")
    mach = db.get(DCPMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")
    validate_shared_activity_payload(payload)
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
    obj.updated_by = _actor(user)
    db.flush()
    sync_shared_machine_latest_status(db, mach, DCPMachineDailyActivity)
    _audit(db, "DCPMachineDailyActivity", obj.id, "UPDATE", user, payload.model_dump())
    db.commit()
    return serialize_shared_activity(obj, mach, category_attr="category")


@router.delete("/machine-activities/{activity_id}")
def delete_dcp_machine_activity(activity_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPMachineDailyActivity, activity_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Daily activity record not found.")
    mach = db.get(DCPMachine, obj.machine_id)
    _audit(db, "DCPMachineDailyActivity", obj.id, "DELETE", user, {"machine_id": obj.machine_id, "activity_date": str(obj.activity_date)})
    db.delete(obj)
    db.flush()
    if mach:
        sync_shared_machine_latest_status(db, mach, DCPMachineDailyActivity)
    db.commit()
    return {"ok": True, "message": "Daily activity record deleted."}


@router.get("/machines/maintenance")
def list_maintenance(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(DCPMachineMaintenance).order_by(DCPMachineMaintenance.maintenance_date.desc(), DCPMachineMaintenance.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "machine_id": r.machine_id,
            "machine_name": r.machine_name,
            "maintenance_date": str(r.maintenance_date),
            "issue_description": r.issue_description,
            "action_taken": r.action_taken,
            "downtime_minutes": r.downtime_minutes,
            "status": r.status,
            "performed_by": r.performed_by,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/machines/maintenance")
def create_maintenance(payload: DCPMaintenancePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.get(DCPMachine, payload.machine_id)
    if not m:
        raise HTTPException(status_code=404, detail="Machine not found.")
    obj = DCPMachineMaintenance(
        machine_id=m.id,
        machine_name=m.machine_name,
        maintenance_date=payload.maintenance_date,
        issue_description=payload.issue_description.strip(),
        action_taken=payload.action_taken,
        downtime_minutes=payload.downtime_minutes,
        status=payload.status,
        performed_by=payload.performed_by,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(obj)
    db.flush()
    _audit(db, "DCPMachineMaintenance", obj.id, "CREATE", user, payload.model_dump())
    db.commit()
    return {"id": obj.id}


# ---------------------------------------------------------------------------
# SHIFTS & ASSIGNMENTS
# ---------------------------------------------------------------------------

@router.get("/shifts")
def list_shifts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _ensure_shifts(db)
    rows = db.query(DCPShift).order_by(DCPShift.id.asc()).all()
    return [
        {"id": s.id, "shift_name": s.shift_name, "start_time": s.start_time, "end_time": s.end_time, "is_active": s.is_active}
        for s in rows
    ]


@router.put("/shifts/{shift_id}")
def update_shift(shift_id: int, payload: DCPShiftPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPShift, shift_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Shift not found.")
    obj.shift_name = payload.shift_name.strip()
    obj.start_time = payload.start_time
    obj.end_time = payload.end_time
    obj.is_active = payload.is_active
    db.commit()
    return {"id": obj.id}


@router.get("/assignments")
def list_assignments(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(DCPShiftAssignment).filter(DCPShiftAssignment.is_active == True).order_by(DCPShiftAssignment.id.desc()).all()
    m_map = {m.id: m.machine_name for m in db.query(DCPMachine).all()}
    s_map = {s.id: s.shift_name for s in db.query(DCPShift).all()}
    return [
        {
            "id": a.id,
            "machine_id": a.machine_id,
            "machine_name": m_map.get(a.machine_id, "—"),
            "shift_id": a.shift_id,
            "shift_name": s_map.get(a.shift_id, "—"),
            "employee_id": a.employee_id,
            "employee_name": a.employee_name,
            "role": a.role,
            "assigned_date": str(a.assigned_date),
        }
        for a in rows
    ]


@router.post("/assignments")
def create_assignment(payload: DCPAssignmentPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.get(DCPMachine, payload.machine_id)
    s = db.get(DCPShift, payload.shift_id)
    emp = db.get(HREmployee, payload.employee_id)
    if not m or not s or not emp:
        raise HTTPException(status_code=404, detail="Machine, shift, or HR employee not found.")
    obj = DCPShiftAssignment(
        machine_id=m.id,
        shift_id=s.id,
        employee_id=emp.id,
        employee_name=emp.name,
        role=payload.role,
        assigned_date=payload.assigned_date,
        is_active=True,
        created_by=_actor(user),
    )
    db.add(obj)
    db.commit()
    return {"id": obj.id}


@router.delete("/assignments/{assignment_id}")
def delete_assignment(assignment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPShiftAssignment, assignment_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Assignment not found.")
    obj.is_active = False
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# RAW MATERIAL MANAGEMENT
# ---------------------------------------------------------------------------

@router.get("/raw-materials")
def list_raw_materials(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(DCPRawMaterial).order_by(DCPRawMaterial.received_date.desc(), DCPRawMaterial.id.desc()).all()
    return [
        {
            "id": r.id,
            "material_name": r.material_name,
            "material_type": r.material_type,
            "material_grade": r.material_grade,
            "material_diameter": r.material_diameter,
            "material_length": r.material_length,
            "material_thickness": r.material_thickness,
            "received_qty_nos": r.received_qty_nos,
            "total_weight_kg": r.total_weight_kg,
            "issued_qty_nos": r.issued_qty_nos,
            "issued_weight_kg": r.issued_weight_kg,
            "available_qty_nos": r.available_qty_nos,
            "available_weight_kg": r.available_weight_kg,
            "supplier_name": r.supplier_name,
            "received_date": str(r.received_date),
            "batch_number": r.batch_number,
            "status": r.status,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/raw-materials")
def create_raw_material(payload: DCPRawMaterialPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.received_qty_nos <= 0 or payload.total_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Received quantity must be positive and weight cannot be negative.")
    bno = payload.batch_number.strip()
    if db.query(DCPRawMaterial).filter(func.lower(DCPRawMaterial.batch_number) == bno.lower()).first():
        raise HTTPException(status_code=409, detail=f"Batch number '{bno}' already exists.")
    obj = DCPRawMaterial(
        material_name=payload.material_name.strip(),
        material_type=payload.material_type,
        material_grade=payload.material_grade,
        material_diameter=payload.material_diameter.strip(),
        material_length=(payload.material_length or "").strip(),
        material_thickness=payload.material_thickness,
        received_qty_nos=payload.received_qty_nos,
        total_weight_kg=payload.total_weight_kg,
        available_qty_nos=payload.received_qty_nos,
        available_weight_kg=payload.total_weight_kg,
        supplier_name=payload.supplier_name,
        received_date=payload.received_date,
        batch_number=bno,
        status="Available",
        remarks=payload.remarks,
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(obj)
    db.flush()
    _audit(db, "DCPRawMaterial", obj.id, "CREATE", user, payload.model_dump())
    db.commit()
    return {"id": obj.id}


@router.put("/raw-materials/{rm_id}")
def update_raw_material(rm_id: int, payload: DCPRawMaterialPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(DCPRawMaterial, rm_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Raw material record not found.")
    if payload.received_qty_nos < float(obj.issued_qty_nos or 0):
        raise HTTPException(status_code=422, detail="Received quantity cannot be less than issued quantity.")
    obj.material_name = payload.material_name.strip()
    obj.material_type = payload.material_type
    obj.material_grade = payload.material_grade
    obj.material_diameter = payload.material_diameter.strip()
    obj.material_length = (payload.material_length or "").strip()
    obj.material_thickness = payload.material_thickness
    obj.received_qty_nos = payload.received_qty_nos
    obj.total_weight_kg = payload.total_weight_kg
    obj.available_qty_nos = max(0.0, round(payload.received_qty_nos - float(obj.issued_qty_nos or 0), 4))
    obj.available_weight_kg = max(0.0, round(payload.total_weight_kg - float(obj.issued_weight_kg or 0), 4))
    obj.supplier_name = payload.supplier_name
    obj.received_date = payload.received_date
    obj.remarks = payload.remarks
    obj.status = "Complete" if obj.available_qty_nos <= 0 else ("Available" if obj.issued_qty_nos <= 0 else "Partially Issued")
    obj.updated_by = _actor(user)
    _audit(db, "DCPRawMaterial", obj.id, "UPDATE", user, payload.model_dump())
    db.commit()
    return {"id": obj.id}


class DCPRawMaterialIssuePayload(BaseModel):
    raw_material_id: int
    machine_id: Optional[int] = None
    shift_id: Optional[int] = None
    issue_date: date
    issued_qty_nos: float
    issued_weight_kg: float = 0.0
    remarks: Optional[str] = None


@router.get("/raw-materials/issues")
def list_raw_material_issues(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    issues = db.query(DCPRawMaterialIssue).order_by(DCPRawMaterialIssue.issue_date.desc(), DCPRawMaterialIssue.id.desc()).all()
    batches = {b.id: b for b in db.query(DCPRawMaterial).all()}
    machines = {m.id: m.machine_name for m in db.query(DCPMachine).all()}
    shifts = {s.id: s.shift_name for s in db.query(DCPShift).all()}
    return [
        {
            "id": iss.id,
            "raw_material_id": iss.raw_material_id,
            "batch_number": batches[iss.raw_material_id].batch_number if iss.raw_material_id in batches else None,
            "material_name": batches[iss.raw_material_id].material_name if iss.raw_material_id in batches else None,
            "material_diameter": batches[iss.raw_material_id].material_diameter if iss.raw_material_id in batches else None,
            "machine_id": iss.machine_id,
            "machine_name": machines.get(iss.machine_id) if iss.machine_id else None,
            "shift_id": iss.shift_id,
            "shift_name": shifts.get(iss.shift_id) if iss.shift_id else None,
            "issue_date": str(iss.issue_date),
            "issued_qty_nos": iss.issued_qty_nos,
            "issued_weight_kg": iss.issued_weight_kg,
            "issued_by": iss.issued_by,
            "remarks": iss.remarks,
        }
        for iss in issues
    ]


@router.post("/raw-materials/issue")
def issue_raw_material(payload: DCPRawMaterialIssuePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    batch = db.get(DCPRawMaterial, payload.raw_material_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Raw material batch not found.")
    if payload.issued_qty_nos <= 0 or payload.issued_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Issue Qty (Nos) must be positive and weight (KG) cannot be negative.")
    if payload.issued_qty_nos > float(batch.available_qty_nos or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Cannot issue {payload.issued_qty_nos} Nos; only {batch.available_qty_nos} Nos available.")
    if payload.issued_weight_kg > 0 and payload.issued_weight_kg > float(batch.available_weight_kg or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Cannot issue {payload.issued_weight_kg} KG; only {batch.available_weight_kg} KG available.")

    batch.issued_qty_nos = round(float(batch.issued_qty_nos or 0) + payload.issued_qty_nos, 4)
    batch.issued_weight_kg = round(float(batch.issued_weight_kg or 0) + payload.issued_weight_kg, 4)
    batch.available_qty_nos = max(0.0, round(float(batch.available_qty_nos or 0) - payload.issued_qty_nos, 4))
    batch.available_weight_kg = max(0.0, round(float(batch.available_weight_kg or 0) - payload.issued_weight_kg, 4))
    batch.status = "Complete" if batch.available_qty_nos <= 0 else "Partially Issued"
    batch.updated_by = _actor(user)

    iss = DCPRawMaterialIssue(
        raw_material_id=batch.id,
        machine_id=payload.machine_id,
        shift_id=payload.shift_id,
        issue_date=payload.issue_date,
        issued_qty_nos=payload.issued_qty_nos,
        issued_weight_kg=payload.issued_weight_kg,
        issued_by=_actor(user),
        remarks=payload.remarks,
    )
    db.add(iss)
    db.flush()
    _audit(db, "DCPRawMaterialIssue", iss.id, "CREATE", user, payload.model_dump())
    db.commit()
    return {"id": iss.id, "available_qty_nos": batch.available_qty_nos, "available_weight_kg": batch.available_weight_kg}


@router.put("/raw-materials/issue/{issue_id}")
def update_raw_material_issue(issue_id: int, payload: DCPRawMaterialIssuePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    iss = db.get(DCPRawMaterialIssue, issue_id)
    if not iss:
        raise HTTPException(status_code=404, detail="Issued raw material record not found.")
    if payload.issued_qty_nos <= 0 or payload.issued_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Issue Qty (Nos) must be positive and weight (KG) cannot be negative.")

    old_batch = db.get(DCPRawMaterial, iss.raw_material_id)
    if old_batch:
        old_batch.issued_qty_nos = max(0.0, round(float(old_batch.issued_qty_nos or 0) - float(iss.issued_qty_nos or 0), 4))
        old_batch.issued_weight_kg = max(0.0, round(float(old_batch.issued_weight_kg or 0) - float(iss.issued_weight_kg or 0), 4))
        old_batch.available_qty_nos = round(float(old_batch.received_qty_nos or 0) - old_batch.issued_qty_nos, 4)
        old_batch.available_weight_kg = round(float(old_batch.total_weight_kg or 0) - old_batch.issued_weight_kg, 4)
        old_batch.status = "Complete" if old_batch.available_qty_nos <= 0 else ("Available" if old_batch.issued_qty_nos <= 0 else "Partially Issued")

    new_batch = db.get(DCPRawMaterial, payload.raw_material_id) if payload.raw_material_id != iss.raw_material_id else old_batch
    if not new_batch:
        raise HTTPException(status_code=404, detail="Target raw material batch not found.")
    if payload.issued_qty_nos > float(new_batch.available_qty_nos or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Cannot issue {payload.issued_qty_nos} Nos; only {new_batch.available_qty_nos} Nos available.")
    if payload.issued_weight_kg > 0 and payload.issued_weight_kg > float(new_batch.available_weight_kg or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Cannot issue {payload.issued_weight_kg} KG; only {new_batch.available_weight_kg} KG available.")

    new_batch.issued_qty_nos = round(float(new_batch.issued_qty_nos or 0) + payload.issued_qty_nos, 4)
    new_batch.issued_weight_kg = round(float(new_batch.issued_weight_kg or 0) + payload.issued_weight_kg, 4)
    new_batch.available_qty_nos = max(0.0, round(float(new_batch.received_qty_nos or 0) - new_batch.issued_qty_nos, 4))
    new_batch.available_weight_kg = max(0.0, round(float(new_batch.total_weight_kg or 0) - new_batch.issued_weight_kg, 4))
    new_batch.status = "Complete" if new_batch.available_qty_nos <= 0 else "Partially Issued"
    new_batch.updated_by = _actor(user)

    iss.raw_material_id = new_batch.id
    iss.machine_id = payload.machine_id
    iss.shift_id = payload.shift_id
    iss.issue_date = payload.issue_date
    iss.issued_qty_nos = payload.issued_qty_nos
    iss.issued_weight_kg = payload.issued_weight_kg
    iss.remarks = payload.remarks
    _audit(db, "DCPRawMaterialIssue", iss.id, "UPDATE", user, payload.model_dump())
    db.commit()
    return {"id": iss.id}


@router.delete("/raw-materials/issue/{issue_id}")
def delete_raw_material_issue(issue_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    iss = db.get(DCPRawMaterialIssue, issue_id)
    if not iss:
        raise HTTPException(status_code=404, detail="Issued raw material record not found.")

    batch = db.get(DCPRawMaterial, iss.raw_material_id)
    old_values = {
        "raw_material_id": iss.raw_material_id,
        "issue_date": str(iss.issue_date),
        "issued_qty_nos": iss.issued_qty_nos,
        "issued_weight_kg": iss.issued_weight_kg,
    }
    if batch:
        batch.issued_qty_nos = max(0.0, round(float(batch.issued_qty_nos or 0) - float(iss.issued_qty_nos or 0), 4))
        batch.issued_weight_kg = max(0.0, round(float(batch.issued_weight_kg or 0) - float(iss.issued_weight_kg or 0), 4))
        batch.available_qty_nos = round(float(batch.received_qty_nos or 0) - batch.issued_qty_nos, 4)
        batch.available_weight_kg = round(float(batch.total_weight_kg or 0) - batch.issued_weight_kg, 4)
        batch.status = "Complete" if batch.available_qty_nos <= 0 else ("Available" if batch.issued_qty_nos <= 0 else "Partially Issued")
        batch.updated_by = _actor(user)

    db.delete(iss)
    _audit(db, "DCPRawMaterialIssue", issue_id, "DELETE", user, old_values)
    db.commit()
    return {"message": "Issued raw material record deleted and stock restored."}


# ---------------------------------------------------------------------------
# STAGE STOCK & ENTRIES (All 9 manufacturing stages)
# ---------------------------------------------------------------------------

@router.get("/stage-stock")
def list_stage_stock(stage: Optional[str] = Query(default=None), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(DCPStageStock)
    if stage:
        q = q.filter(DCPStageStock.stage == stage)
    rows = q.order_by(DCPStageStock.product_size.asc(), DCPStageStock.stage.asc()).all()
    return [
        {
            "id": r.id,
            "product_size": r.product_size,
            "batch_number": r.batch_number,
            "stage": r.stage,
            "received_qty": r.received_qty,
            "processed_qty": r.processed_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "pending_qty": r.pending_qty,
        }
        for r in rows
    ]


@router.get("/entries")
def list_entries(stage: Optional[str] = Query(default=None), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(DCPStageEntry)
    if stage:
        q = q.filter(DCPStageEntry.stage == stage)
    rows = q.order_by(DCPStageEntry.production_date.desc(), DCPStageEntry.id.desc()).limit(250).all()
    out = []
    for r in rows:
        extra = {}
        if r.extra_json:
            try:
                extra = json.loads(r.extra_json)
            except Exception:
                extra = {}
        out.append({
            "id": r.id,
            "stage": r.stage,
            "production_date": str(r.production_date),
            "shift_id": r.shift_id,
            "shift_name": r.shift_name,
            "machine_id": r.machine_id,
            "machine_name": r.machine_name,
            "product_size": r.product_size,
            "batch_number": r.batch_number,
            "received_qty": r.received_qty,
            "processed_qty": r.processed_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "wastage_kg": r.wastage_kg,
            "chemical_consumption": r.chemical_consumption,
            "zinc_consumption_kg": r.zinc_consumption_kg,
            "epoxy_consumption_kg": r.epoxy_consumption_kg,
            "cement_consumption_kg": r.cement_consumption_kg,
            "extra": extra,
            "operator_name": r.operator_name,
            "incharge_name": r.incharge_name,
            "remarks": r.remarks,
            "created_by": r.created_by,
        })
    return out


@router.post("/entries")
def create_entry(payload: DCPStageEntryPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    st = payload.stage.strip().lower()
    if st not in STAGES_ORDER:
        raise HTTPException(status_code=422, detail=f"Invalid stage '{st}'.")
    shift = db.get(DCPShift, payload.shift_id)
    if not shift:
        raise HTTPException(status_code=404, detail="Shift not found.")
    machine = db.get(DCPMachine, payload.machine_id) if payload.machine_id else None
    if payload.processed_qty <= 0:
        raise HTTPException(status_code=422, detail="Processed quantity must be positive.")
    if payload.accepted_qty < 0 or payload.rejected_qty < 0:
        raise HTTPException(status_code=422, detail="Accepted and rejected quantities cannot be negative.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.processed_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted + Rejected must equal Processed Quantity.")

    size_label = payload.product_size.strip()
    batch_no = (payload.batch_number or "").strip()
    received_before = 0.0

    if st == "cutting":
        if not payload.raw_material_id:
            raise HTTPException(status_code=422, detail="Raw material batch is required for Cutting.")
        rm = db.get(DCPRawMaterial, payload.raw_material_id)
        if not rm:
            raise HTTPException(status_code=404, detail="Raw material batch not found.")
        rm_issued_nos = float((payload.extra or {}).get("raw_material_issued_nos") or 0)
        rm_issued_kg = float((payload.extra or {}).get("raw_material_issued_kg") or 0)
        if rm_issued_nos > 0 and rm_issued_nos > float(rm.available_qty_nos or 0) + 1e-6:
            raise HTTPException(status_code=422, detail=f"Insufficient raw material in batch {rm.batch_number}. Available: {rm.available_qty_nos} Nos.")
        if rm_issued_nos > 0:
            rm.issued_qty_nos = round(float(rm.issued_qty_nos or 0) + rm_issued_nos, 4)
            rm.issued_weight_kg = round(float(rm.issued_weight_kg or 0) + rm_issued_kg, 4)
            rm.available_qty_nos = max(0.0, round(float(rm.available_qty_nos or 0) - rm_issued_nos, 4))
            rm.available_weight_kg = max(0.0, round(float(rm.available_weight_kg or 0) - rm_issued_kg, 4))
            rm.status = "Complete" if rm.available_qty_nos <= 0 else "Partially Issued"
        size_label = size_label or rm.material_diameter
        batch_no = batch_no or rm.batch_number
        received_before = rm_issued_nos
    else:
        cur = _get_or_create_stock(db, size_label, batch_no, st)
        if payload.processed_qty > float(cur.pending_qty or 0) + 1e-6:
            raise HTTPException(
                status_code=422,
                detail=f"Insufficient pending stock for {st} ({size_label} / {batch_no}). Available: {cur.pending_qty}.",
            )
        received_before = float(cur.pending_qty or 0)
        cur.processed_qty = round(float(cur.processed_qty or 0) + payload.processed_qty, 4)
        cur.accepted_qty = round(float(cur.accepted_qty or 0) + payload.accepted_qty, 4)
        cur.rejected_qty = round(float(cur.rejected_qty or 0) + payload.rejected_qty, 4)
        cur.pending_qty = max(0.0, round(received_before - payload.processed_qty, 4))

    op_id, op_name = _resolve_emp(db, payload.operator_id, (payload.operator_name or "").strip() or None)
    inc_id, inc_name = _resolve_emp(db, payload.incharge_id, (payload.incharge_name or "").strip() or None)

    entry = DCPStageEntry(
        stage=st,
        production_date=payload.production_date,
        shift_id=shift.id,
        shift_name=shift.shift_name,
        machine_id=machine.id if machine else None,
        machine_name=machine.machine_name if machine else None,
        raw_material_id=payload.raw_material_id,
        product_size=size_label,
        batch_number=batch_no,
        received_qty=received_before,
        processed_qty=payload.processed_qty,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        wastage_kg=payload.wastage_kg,
        chemical_consumption=payload.chemical_consumption,
        zinc_consumption_kg=payload.zinc_consumption_kg,
        epoxy_consumption_kg=payload.epoxy_consumption_kg,
        cement_consumption_kg=payload.cement_consumption_kg,
        extra_json=json.dumps(payload.extra or {}, default=str),
        operator_id=op_id,
        operator_name=op_name,
        incharge_id=inc_id,
        incharge_name=inc_name,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(entry)
    db.flush()

    # Transfer ONLY accepted quantity to next stage
    nxt_stage = NEXT_STAGE[st]
    if payload.accepted_qty > 0:
        nxt = _get_or_create_stock(db, size_label, batch_no, nxt_stage)
        nxt.received_qty = round(float(nxt.received_qty or 0) + payload.accepted_qty, 4)
        nxt.pending_qty = round(float(nxt.pending_qty or 0) + payload.accepted_qty, 4)
        if nxt_stage == "finished_goods":
            nxt.accepted_qty = round(float(nxt.accepted_qty or 0) + payload.accepted_qty, 4)

    _audit(db, "DCPStageEntry", entry.id, "CREATE", user, {"stage": st, "size": size_label, "batch": batch_no, "accepted": payload.accepted_qty, "rejected": payload.rejected_qty})
    db.commit()
    return {"id": entry.id, "next_stage": nxt_stage}


# ---------------------------------------------------------------------------
# FINAL DISPATCH (DCP ANCHOR)
# ---------------------------------------------------------------------------

class DCPDispatchPayload(BaseModel):
    dispatch_date: date
    customer_name: str
    customer_po_number: Optional[str] = None
    product_name: str = "DCP Anchor"
    product_size: str
    batch_number: str = ""
    dispatch_qty: float
    vehicle_number: Optional[str] = None
    transporter_name: Optional[str] = None
    challan_number: Optional[str] = None
    remarks: Optional[str] = None


@router.get("/dispatches")
def list_dispatches(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(DCPDispatch).order_by(DCPDispatch.dispatch_date.desc(), DCPDispatch.id.desc()).limit(250).all()
    return [
        {
            "id": r.id,
            "dispatch_date": str(r.dispatch_date),
            "customer_name": r.customer_name,
            "customer_po_number": r.customer_po_number,
            "product_name": r.product_name,
            "product_size": r.product_size,
            "batch_number": r.batch_number,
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
def create_dispatch(payload: DCPDispatchPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.dispatch_qty <= 0:
        raise HTTPException(status_code=422, detail="Dispatch quantity must be positive.")
    if not (payload.customer_name or "").strip():
        raise HTTPException(status_code=422, detail="Customer name is required.")

    cur = _get_or_create_stock(db, payload.product_size, payload.batch_number, "finished_goods")
    avail = float(cur.pending_qty or 0)
    if payload.dispatch_qty > avail + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Only packed finished goods can be dispatched. Available stock for {payload.product_size} ({payload.batch_number}): {avail}.",
        )

    remaining = max(0.0, round(avail - payload.dispatch_qty, 4))
    cur.processed_qty = round(float(cur.processed_qty or 0) + payload.dispatch_qty, 4)
    cur.pending_qty = remaining

    obj = DCPDispatch(
        dispatch_date=payload.dispatch_date,
        customer_name=payload.customer_name.strip(),
        customer_po_number=(payload.customer_po_number or "").strip() or None,
        product_name=(payload.product_name or "").strip() or "DCP Anchor",
        product_size=payload.product_size.strip(),
        batch_number=(payload.batch_number or "").strip(),
        dispatch_qty=payload.dispatch_qty,
        pending_qty=remaining,
        vehicle_number=(payload.vehicle_number or "").strip() or None,
        transporter_name=(payload.transporter_name or "").strip() or None,
        challan_number=(payload.challan_number or "").strip() or None,
        remarks=(payload.remarks or "").strip() or None,
        created_by=_actor(user),
    )
    db.add(obj)
    db.flush()
    _audit(db, "DCPDispatch", obj.id, "CREATE", user, payload.model_dump())
    db.commit()
    return {"id": obj.id, "remaining_finished_goods": remaining}


class DCPOpeningFGPayload(BaseModel):
    product_size: str
    batch_number: str = "OPENING"
    quantity: float
    stock_date: Optional[date] = None
    remarks: Optional[str] = None


@router.get("/finished-goods-summary")
def dcp_finished_goods_summary(
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """DCP Anchor-only item-wise summary: Opening, Newly Packed, Total Packed, Dispatched, and Balance."""
    rows = (
        db.query(DCPStageStock)
        .filter(DCPStageStock.stage == "finished_goods")
        .order_by(DCPStageStock.product_size.asc(), DCPStageStock.batch_number.asc())
        .all()
    )
    pack_entries = (
        db.query(DCPStageEntry).filter(DCPStageEntry.stage == "packing").all()
        if (from_date or to_date)
        else []
    )
    disp_entries = db.query(DCPDispatch).all() if (from_date or to_date) else []

    result = []
    for r in rows:
        if from_date or to_date:
            key = (r.product_size, r.batch_number or "")
            all_pack_total = sum(float(p.accepted_qty or 0) for p in pack_entries if (p.product_size, p.batch_number or "") == key)
            base_opening = max(0.0, float(r.received_qty or 0) - all_pack_total)
            before_packed = sum(
                float(p.accepted_qty or 0)
                for p in pack_entries
                if (p.product_size, p.batch_number or "") == key and from_date and p.entry_date and p.entry_date < from_date
            )
            before_disp = sum(
                float(d.dispatch_qty or 0)
                for d in disp_entries
                if (d.product_size, d.batch_number or "") == key and from_date and d.dispatch_date and d.dispatch_date < from_date
            )
            opening = round(max(0.0, base_opening + before_packed - before_disp), 2)
            newly_packed = round(sum(
                float(p.accepted_qty or 0)
                for p in pack_entries
                if (p.product_size, p.batch_number or "") == key
                and (not from_date or (p.entry_date and p.entry_date >= from_date))
                and (not to_date or (p.entry_date and p.entry_date <= to_date))
            ), 2)
            dispatched = round(sum(
                float(d.dispatch_qty or 0)
                for d in disp_entries
                if (d.product_size, d.batch_number or "") == key
                and (not from_date or (d.dispatch_date and d.dispatch_date >= from_date))
                and (not to_date or (d.dispatch_date and d.dispatch_date <= to_date))
            ), 2)
            total_packed = round(opening + newly_packed, 2)
            balance = round(max(0.0, total_packed - dispatched), 2)
        else:
            total_packed = round(float(r.received_qty or 0), 2)
            newly_packed = round(float(r.accepted_qty or 0), 2)
            opening = round(max(0.0, total_packed - newly_packed), 2)
            dispatched = round(float(r.processed_qty or 0), 2)
            balance = round(float(r.pending_qty or 0), 2)
        if total_packed == 0 and dispatched == 0 and balance == 0:
            continue
        result.append({
            "id": r.id,
            "product_size": r.product_size,
            "batch_number": r.batch_number,
            "opening_qty": opening,
            "newly_packed_qty": newly_packed,
            "total_packed_qty": total_packed,
            "dispatched_qty": dispatched,
            "balance_qty": balance,
        })
    return result


@router.post("/finished-goods/opening-stock")
def add_dcp_opening_fg(
    payload: DCPOpeningFGPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.quantity <= 0:
        raise HTTPException(status_code=422, detail="Opening stock quantity must be positive.")
    sz = payload.product_size.strip()
    if not sz:
        raise HTTPException(status_code=422, detail="Product size is required.")
    batch = (payload.batch_number or "").strip() or "OPENING"

    today = date.today()
    eff_date = payload.stock_date or today
    is_prev_month = (eff_date.year, eff_date.month) < (today.year, today.month)

    cur = _get_or_create_stock(db, sz, batch, "finished_goods")
    cur.received_qty = round(float(cur.received_qty or 0) + payload.quantity, 4)
    if not is_prev_month:
        cur.accepted_qty = round(float(cur.accepted_qty or 0) + payload.quantity, 4)
    cur.pending_qty = round(float(cur.pending_qty or 0) + payload.quantity, 4)
    db.flush()
    _audit(db, "DCPStageStock", cur.id, "OPENING_FG", user, payload.model_dump())
    db.commit()
    return {"product_size": sz, "batch_number": batch, "bucket": "Opening Stock" if is_prev_month else "Newly Packed", "balance_qty": cur.pending_qty}


@router.put("/finished-goods/opening-stock")
def update_dcp_opening_fg(
    payload: DCPOpeningFGPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.quantity < 0:
        raise HTTPException(status_code=422, detail="Opening stock quantity cannot be negative.")
    sz = payload.product_size.strip()
    if not sz:
        raise HTTPException(status_code=422, detail="Product size is required.")
    batch = (payload.batch_number or "").strip() or "OPENING"

    cur = _get_or_create_stock(db, sz, batch, "finished_goods")
    newly_packed = round(float(cur.accepted_qty or 0), 4)
    current_opening = round(max(0.0, float(cur.received_qty or 0) - newly_packed), 4)
    delta = round(float(payload.quantity) - current_opening, 4)
    if float(cur.pending_qty or 0) + delta < -1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot reduce opening stock below dispatched quantity (current balance: {cur.pending_qty}).",
        )
    cur.received_qty = round(newly_packed + float(payload.quantity), 4)
    cur.pending_qty = max(0.0, round(float(cur.pending_qty or 0) + delta, 4))
    db.flush()
    _audit(db, "DCPStageStock", cur.id, "EDIT_OPENING_FG", user, payload.model_dump())
    db.commit()
    return {"product_size": sz, "batch_number": batch, "opening_qty": payload.quantity, "balance_qty": cur.pending_qty}


# ---------------------------------------------------------------------------
# DASHBOARD
# ---------------------------------------------------------------------------

@router.get("/dashboard")
def get_dashboard(
    mode: Optional[str] = Query(default=None),
    target_date: Optional[date] = Query(default=None),
    month: Optional[int] = Query(default=None, ge=1, le=12),
    year: Optional[int] = Query(default=None, ge=2000, le=2100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from calendar import monthrange

    _ensure_shifts(db)
    start_d: Optional[date] = None
    end_d: Optional[date] = None
    today = date.today()
    if mode or target_date or month or year:
        m_norm = (mode or "day").strip().lower()
        if m_norm == "year":
            y = year or (target_date.year if target_date else today.year)
            start_d, end_d = date(y, 1, 1), date(y, 12, 31)
        elif m_norm == "month":
            y = year or (target_date.year if target_date else today.year)
            m = month or (target_date.month if target_date else today.month)
            start_d, end_d = date(y, m, 1), date(y, m, monthrange(y, m)[1])
        else:
            d = target_date or today
            start_d, end_d = d, d

    rms = db.query(DCPRawMaterial).all()
    entries_q = db.query(DCPStageEntry)
    if start_d and end_d:
        entries_q = entries_q.filter(
            DCPStageEntry.production_date >= start_d,
            DCPStageEntry.production_date <= end_d,
        )
    entries = entries_q.all()
    stocks = db.query(DCPStageStock).all()
    machines = db.query(DCPMachine).all()

    def _sum_stage(st: str) -> float:
        return round(sum(float(e.accepted_qty or 0) for e in entries if e.stage == st), 2)

    fg_stock = round(sum(float(s.pending_qty or 0) for s in stocks if s.stage == "finished_goods"), 2)
    pending_prod = round(sum(float(s.pending_qty or 0) for s in stocks if s.stage in STAGES_ORDER), 2)
    rejected_total = round(sum(float(e.rejected_qty or 0) for e in entries), 2)

    machine_summary: dict[str, dict[str, Any]] = {}
    shift_summary: dict[str, dict[str, float]] = {}
    for e in entries:
        if e.machine_name:
            mk = f"{e.machine_name}||{e.stage}"
            m_row = machine_summary.setdefault(mk, {"machine": e.machine_name, "stage": e.stage, "accepted": 0.0, "rejected": 0.0})
            m_row["accepted"] += float(e.accepted_qty or 0)
            m_row["rejected"] += float(e.rejected_qty or 0)
        s_row = shift_summary.setdefault(e.shift_name, {"accepted": 0.0, "rejected": 0.0})
        s_row["accepted"] += float(e.accepted_qty or 0)
        s_row["rejected"] += float(e.rejected_qty or 0)

    size_summary: dict[str, dict[str, Any]] = {}
    for s in stocks:
        sr = size_summary.setdefault(s.product_size, {"size": s.product_size, "pending": 0.0, "finished": 0.0})
        if s.stage == "finished_goods":
            sr["finished"] += float(s.pending_qty or 0)
        else:
            sr["pending"] += float(s.pending_qty or 0)

    return {
        "kpis": {
            "total_rm_nos": round(sum(float(r.received_qty_nos or 0) for r in rms), 2),
            "total_rm_kg": round(sum(float(r.total_weight_kg or 0) for r in rms), 2),
            "avail_rm_nos": round(sum(float(r.available_qty_nos or 0) for r in rms), 2),
            "avail_rm_kg": round(sum(float(r.available_weight_kg or 0) for r in rms), 2),
            "cutting": _sum_stage("cutting"),
            "chemical_washing": _sum_stage("chemical_washing"),
            "zinc_coating": _sum_stage("zinc_coating"),
            "first_oven": _sum_stage("first_oven"),
            "green_epoxy": _sum_stage("green_epoxy"),
            "second_oven": _sum_stage("second_oven"),
            "pipe_filling": _sum_stage("pipe_filling"),
            "cement_grouting": _sum_stage("cement_grouting"),
            "packing": _sum_stage("packing"),
            "finished_goods": fg_stock,
            "rejected_qty": rejected_total,
            "pending_production": pending_prod,
            "active_machines": sum(1 for m in machines if m.is_active and m.status in ("Running", "Idle")),
            "breakdown_machines": sum(1 for m in machines if m.status == "Breakdown"),
        },
        "machine_summary": list(machine_summary.values()),
        "shift_summary": [{"shift": k, **v} for k, v in shift_summary.items()],
        "size_summary": list(size_summary.values()),
    }


# ---------------------------------------------------------------------------
# REPORTS (20 Reports + Excel export)
# ---------------------------------------------------------------------------

def _build_report(
    report_type: str,
    db: Session,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    machine_id: Optional[int] = None,
    employee_id: Optional[int] = None,
    shift_id: Optional[int] = None,
    product_size: Optional[str] = None,
    batch_number: Optional[str] = None,
) -> dict[str, Any]:
    rt = report_type.strip().lower()

    def _filter_entries(stage: Optional[str] = None):
        q = db.query(DCPStageEntry)
        if stage: q = q.filter(DCPStageEntry.stage == stage)
        if date_from: q = q.filter(DCPStageEntry.production_date >= date_from)
        if date_to: q = q.filter(DCPStageEntry.production_date <= date_to)
        if machine_id: q = q.filter(DCPStageEntry.machine_id == machine_id)
        if shift_id: q = q.filter(DCPStageEntry.shift_id == shift_id)
        if employee_id: q = q.filter((DCPStageEntry.operator_id == employee_id) | (DCPStageEntry.incharge_id == employee_id))
        if product_size: q = q.filter(DCPStageEntry.product_size.ilike(f"%{product_size.strip()}%"))
        if batch_number: q = q.filter(DCPStageEntry.batch_number.ilike(f"%{batch_number.strip()}%"))
        return q.order_by(DCPStageEntry.production_date.desc(), DCPStageEntry.id.desc()).all()

    if rt == "raw_material":
        q = db.query(DCPRawMaterial)
        if date_from: q = q.filter(DCPRawMaterial.received_date >= date_from)
        if date_to: q = q.filter(DCPRawMaterial.received_date <= date_to)
        if product_size: q = q.filter(DCPRawMaterial.material_diameter.ilike(f"%{product_size.strip()}%"))
        if batch_number: q = q.filter(DCPRawMaterial.batch_number.ilike(f"%{batch_number.strip()}%"))
        rows = q.order_by(DCPRawMaterial.received_date.desc()).all()
        return {
            "title": "DCP Anchor Raw Material Report",
            "columns": ["Date", "Batch", "Material", "Type", "Grade", "Dia", "Length", "Supplier", "Received (Nos)", "Weight (KG)", "Available (Nos)", "Available (KG)", "Status"],
            "rows": [[str(r.received_date), r.batch_number, r.material_name, r.material_type, r.material_grade, r.material_diameter, r.material_length, r.supplier_name, r.received_qty_nos, r.total_weight_kg, r.available_qty_nos, r.available_weight_kg, r.status] for r in rows],
        }

    if rt in STAGES_ORDER:
        rows = _filter_entries(rt)
        return {
            "title": f"DCP Anchor {rt.replace('_', ' ').title()} Report",
            "columns": ["Date", "Shift", "Machine", "Size", "Batch", "Received", "Processed", "Accepted", "Rejected", "Operator", "Incharge", "Remarks"],
            "rows": [[str(r.production_date), r.shift_name, r.machine_name, r.product_size, r.batch_number, r.received_qty, r.processed_qty, r.accepted_qty, r.rejected_qty, r.operator_name, r.incharge_name, r.remarks] for r in rows],
        }

    if rt == "machine":
        summary: dict[tuple[str, str], list[float]] = {}
        for r in _filter_entries():
            k = (r.machine_name or "Unassigned", r.stage)
            summary.setdefault(k, [0.0, 0.0])
            summary[k][0] += float(r.accepted_qty or 0)
            summary[k][1] += float(r.rejected_qty or 0)
        return {"title": "DCP Anchor Machine-wise Production Report", "columns": ["Machine", "Stage", "Accepted", "Rejected"], "rows": [[k[0], k[1], round(v[0], 2), round(v[1], 2)] for k, v in sorted(summary.items())]}

    if rt == "shift":
        summary_s: dict[tuple[str, str], list[float]] = {}
        for r in _filter_entries():
            k = (r.shift_name, r.stage)
            summary_s.setdefault(k, [0.0, 0.0])
            summary_s[k][0] += float(r.accepted_qty or 0)
            summary_s[k][1] += float(r.rejected_qty or 0)
        return {"title": "DCP Anchor Shift-wise Production Report", "columns": ["Shift", "Stage", "Accepted", "Rejected"], "rows": [[k[0], k[1], round(v[0], 2), round(v[1], 2)] for k, v in sorted(summary_s.items())]}

    if rt == "employee":
        summary_e: dict[tuple[str, str], list[float]] = {}
        for r in _filter_entries():
            k = (r.operator_name or "Unassigned", r.stage)
            summary_e.setdefault(k, [0.0, 0.0])
            summary_e[k][0] += float(r.accepted_qty or 0)
            summary_e[k][1] += float(r.rejected_qty or 0)
        return {"title": "DCP Anchor Employee-wise Production Report", "columns": ["Employee", "Stage", "Accepted", "Rejected"], "rows": [[k[0], k[1], round(v[0], 2), round(v[1], 2)] for k, v in sorted(summary_e.items())]}

    if rt == "rejection":
        rows = [r for r in _filter_entries() if float(r.rejected_qty or 0) > 0]
        return {"title": "DCP Anchor Rejection Report", "columns": ["Date", "Stage", "Shift", "Machine", "Size", "Batch", "Rejected Qty", "Operator", "Remarks"], "rows": [[str(r.production_date), r.stage, r.shift_name, r.machine_name, r.product_size, r.batch_number, r.rejected_qty, r.operator_name, r.remarks] for r in rows]}

    cons_map = {
        "chemical_consumption": ("chemical_washing", "chemical_consumption", "Chemical Consumption Report", "Chemical Consumed"),
        "zinc_consumption": ("zinc_coating", "zinc_consumption_kg", "Zinc Consumption Report", "Zinc (KG)"),
        "epoxy_consumption": ("green_epoxy", "epoxy_consumption_kg", "Epoxy Consumption Report", "Epoxy (KG)"),
        "cement_consumption": ("cement_grouting", "cement_consumption_kg", "Cement Consumption Report", "Cement (KG)"),
        "wastage": ("cutting", "wastage_kg", "Wastage Report", "Wastage (KG)"),
    }
    if rt in cons_map:
        st, field, title, col_lbl = cons_map[rt]
        rows = [r for r in _filter_entries(st) if float(getattr(r, field) or 0) > 0]
        return {"title": f"DCP Anchor {title}", "columns": ["Date", "Shift", "Machine", "Size", "Batch", col_lbl, "Operator"], "rows": [[str(r.production_date), r.shift_name, r.machine_name, r.product_size, r.batch_number, getattr(r, field), r.operator_name] for r in rows]}

    if rt == "finished_goods":
        q = db.query(DCPStageStock).filter(DCPStageStock.stage == "finished_goods")
        if product_size: q = q.filter(DCPStageStock.product_size.ilike(f"%{product_size.strip()}%"))
        if batch_number: q = q.filter(DCPStageStock.batch_number.ilike(f"%{batch_number.strip()}%"))
        rows = q.all()
        return {"title": "DCP Anchor Finished Goods Stock Report", "columns": ["Product Size", "Batch Number", "Total Packed", "Available Stock"], "rows": [[r.product_size, r.batch_number, r.accepted_qty, r.pending_qty] for r in rows]}

    raise HTTPException(status_code=404, detail=f"Unknown DCP Anchor report type '{report_type}'.")


@router.get("/reports/{report_type}")
def get_report(
    report_type: str,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    machine_id: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    shift_id: Optional[int] = Query(default=None),
    product_size: Optional[str] = Query(default=None),
    batch_number: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return _build_report(report_type, db, date_from, date_to, machine_id, employee_id, shift_id, product_size, batch_number)


@router.get("/reports/{report_type}/export/excel")
def export_report_excel(
    report_type: str,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    machine_id: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    shift_id: Optional[int] = Query(default=None),
    product_size: Optional[str] = Query(default=None),
    batch_number: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    report = _build_report(report_type, db, date_from, date_to, machine_id, employee_id, shift_id, product_size, batch_number)
    wb = Workbook()
    ws = wb.active
    ws.title = report["title"][:31]
    cols = report["columns"]
    max_col = max(1, len(cols))

    ws.merge_cells(f"A1:{get_column_letter(max_col)}1")
    t_cell = ws.cell(row=1, column=1, value=f"Rebar Couplers India Pvt. Ltd. — {report['title']}")
    t_cell.font = Font(bold=True, size=13, color="0F172A")
    t_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 26

    ws.append(cols)
    hdr_row = ws.max_row
    hdr_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    hdr_font = Font(bold=True, color="FFFFFF", size=10)
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for c_i in range(1, max_col + 1):
        c = ws.cell(row=hdr_row, column=c_i)
        c.fill = hdr_fill
        c.font = hdr_font
        c.border = border
        c.alignment = Alignment(horizontal="center", vertical="center")

    for r in report["rows"]:
        ws.append(r)
        cur = ws.max_row
        for c_i in range(1, max_col + 1):
            ws.cell(row=cur, column=c_i).border = border

    for i in range(1, max_col + 1):
        ws.column_dimensions[get_column_letter(i)].width = 18

    return make_excel_response(wb, f"dcp_anchor_{report_type}_report.xlsx")
