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
    HREmployee,
    MPCNCEntry,
    MPCuttingEntry,
    MPDispatch,
    MPMachine,
    MPMachineDailyActivity,
    MPMachineMaintenance,
    MPPaintingEntry,
    MPRawMaterial,
    MPRawMaterialIssue,
    MPShift,
    MPShiftAssignment,
    MPStageStock,
    MPThreadingEntry,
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

DEFAULT_MP_CATEGORIES = [
    {"value": "cutting", "label": "Pipe Cutting / Grinder Machine"},
    {"value": "threading", "label": "Threading Machine"},
    {"value": "cnc", "label": "CNC Machine"},
]

router = APIRouter(prefix="/api/production/micropile", tags=["Micropile Production"])


def _actor(user: User) -> str:
    return getattr(user, "name", None) or getattr(user, "email", None) or f"User#{user.id}"


def _ensure_shifts(db: Session) -> None:
    if db.query(MPShift).count() == 0:
        db.add(MPShift(shift_name="Day Shift", start_time="08:00", end_time="20:00", is_active=True))
        db.add(MPShift(shift_name="Night Shift", start_time="20:00", end_time="08:00", is_active=True))
        db.commit()


def _get_or_create_stage_stock(db: Session, pipe_diameter: str, pipe_length: str, stage: str) -> MPStageStock:
    dia = (pipe_diameter or "").strip()
    ln = (pipe_length or "").strip()
    row = (
        db.query(MPStageStock)
        .filter(
            func.lower(MPStageStock.pipe_diameter) == dia.lower(),
            func.lower(MPStageStock.pipe_length) == ln.lower(),
            MPStageStock.stage == stage,
        )
        .first()
    )
    if not row:
        row = MPStageStock(
            pipe_diameter=dia,
            pipe_length=ln,
            stage=stage,
            received_qty=0,
            processed_qty=0,
            accepted_qty=0,
            rejected_qty=0,
            dispatched_qty=0,
            pending_qty=0,
        )
        db.add(row)
        db.flush()
    return row


def _resolve_emp(db: Session, emp_id: Optional[int], fallback_name: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    if emp_id:
        emp = db.get(HREmployee, emp_id)
        if emp:
            return emp.id, emp.name
    return emp_id, fallback_name


# ---------------------------------------------------------------------------
# PYDANTIC SCHEMAS
# ---------------------------------------------------------------------------

class MPMachinePayload(BaseModel):
    machine_name: str
    machine_code: str
    category: str  # cutting, threading, cnc
    capacity: Optional[str] = None
    location: Optional[str] = None
    installation_date: Optional[date] = None
    status: str = "Running"
    maintenance_details: Optional[str] = None
    is_active: bool = True


class MPMaintenancePayload(BaseModel):
    machine_id: int
    maintenance_date: date
    issue_description: str
    action_taken: Optional[str] = None
    downtime_minutes: float = 0
    status: str = "Completed"
    performed_by: Optional[str] = None
    remarks: Optional[str] = None


class MPShiftPayload(BaseModel):
    shift_name: str
    start_time: str = "08:00"
    end_time: str = "20:00"
    is_active: bool = True


class MPAssignmentPayload(BaseModel):
    machine_id: int
    shift_id: int
    employee_id: int
    role: str = "Operator"
    assigned_date: date


class MPRawMaterialPayload(BaseModel):
    material_name: str
    pipe_type: Optional[str] = None
    pipe_diameter: str
    pipe_thickness: Optional[str] = None
    pipe_length: str = "6 mtr"
    received_qty_nos: float
    total_weight_kg: float = 0
    supplier_name: Optional[str] = None
    received_date: date
    batch_number: str
    remarks: Optional[str] = None


class MPCuttingPayload(BaseModel):
    production_date: date
    shift_id: int
    machine_id: int
    raw_material_id: int
    required_cutting_length: str
    total_pipes_issued: float
    total_weight_issued: float = 0
    total_pieces_cut: float
    accepted_qty: float
    rejected_qty: float = 0
    wastage: float = 0
    operator_id: Optional[int] = None
    operator_name: Optional[str] = None
    incharge_id: Optional[int] = None
    incharge_name: Optional[str] = None
    remarks: Optional[str] = None


class MPThreadingPayload(BaseModel):
    production_date: date
    shift_id: int
    machine_id: int
    pipe_diameter: str
    pipe_length: str = ""
    thread_size: Optional[str] = None
    thread_length: Optional[str] = None
    actual_threading_qty: float
    accepted_qty: float
    rejected_qty: float = 0
    rejection_reason: Optional[str] = None
    operator_id: Optional[int] = None
    operator_name: Optional[str] = None
    incharge_id: Optional[int] = None
    incharge_name: Optional[str] = None
    remarks: Optional[str] = None


class MPCNCPayload(BaseModel):
    production_date: date
    shift_id: int
    machine_id: int
    pipe_diameter: str
    pipe_length: str = ""
    actual_processed_qty: float
    accepted_qty: float
    rejected_qty: float = 0
    rejection_reason: Optional[str] = None
    operator_id: Optional[int] = None
    operator_name: Optional[str] = None
    incharge_id: Optional[int] = None
    incharge_name: Optional[str] = None
    remarks: Optional[str] = None


class MPPaintingPayload(BaseModel):
    painting_date: date
    shift_id: int
    pipe_diameter: str
    pipe_length: str = ""
    paint_type: Optional[str] = None
    paint_colour: Optional[str] = None
    actual_painted_qty: float
    accepted_qty: float
    rejected_qty: float = 0
    operator_id: Optional[int] = None
    operator_name: Optional[str] = None
    remarks: Optional[str] = None


class MPDispatchPayload(BaseModel):
    dispatch_date: date
    customer_name: str
    customer_po_number: Optional[str] = None
    product_name: str = "Micropile"
    pipe_diameter: str
    pipe_length: str = ""
    dispatch_qty: float
    vehicle_number: Optional[str] = None
    transporter_name: Optional[str] = None
    challan_number: Optional[str] = None
    remarks: Optional[str] = None


# ---------------------------------------------------------------------------
# HR EMPLOYEES (reused from HR module)
# ---------------------------------------------------------------------------

@router.get("/hr-employees")
def list_hr_employees(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    emps = db.query(HREmployee).filter(HREmployee.is_active == True).order_by(HREmployee.name.asc()).all()
    return [
        {"id": e.id, "emp_code": getattr(e, "emp_code", ""), "name": e.name, "designation": getattr(e, "designation", "")}
        for e in emps
    ]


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
    q = db.query(MPMachine)
    if category:
        q = q.filter(MPMachine.category == category)
    if active_only:
        q = q.filter(MPMachine.is_active == True)
    rows = q.order_by(MPMachine.category.asc(), MPMachine.machine_name.asc()).all()
    act_total_map, bd_map = compute_machine_activity_aggregates(db, MPMachineDailyActivity)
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
def create_machine(payload: MPMachinePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    code = payload.machine_code.strip()
    if db.query(MPMachine).filter(func.lower(MPMachine.machine_code) == code.lower()).first():
        raise HTTPException(status_code=409, detail=f"Machine code '{code}' already exists.")
    cat = (payload.category or "").strip()
    if not cat:
        raise HTTPException(status_code=422, detail="Category is required.")
    obj = MPMachine(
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
    db.commit()
    return {"id": obj.id, "machine_code": obj.machine_code}


@router.put("/machines/{machine_id}")
def update_machine(machine_id: int, payload: MPMachinePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(MPMachine, machine_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Machine not found.")
    code = payload.machine_code.strip()
    dup = db.query(MPMachine).filter(func.lower(MPMachine.machine_code) == code.lower(), MPMachine.id != machine_id).first()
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
    db.commit()
    return {"id": obj.id}


@router.delete("/machines/{machine_id}")
def delete_machine(machine_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(MPMachine, machine_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Machine not found.")
    has_refs = (
        db.query(MPCuttingEntry).filter(MPCuttingEntry.machine_id == machine_id).first()
        or db.query(MPThreadingEntry).filter(MPThreadingEntry.machine_id == machine_id).first()
        or db.query(MPCNCEntry).filter(MPCNCEntry.machine_id == machine_id).first()
        or db.query(MPMachineMaintenance).filter(MPMachineMaintenance.machine_id == machine_id).first()
        or db.query(MPMachineDailyActivity).filter(MPMachineDailyActivity.machine_id == machine_id).first()
    )
    if has_refs:
        obj.is_active = False
        obj.status = "Inactive"
        obj.updated_by = _actor(user)
        db.commit()
        return {"ok": True, "deactivated": True, "message": f"'{obj.machine_name}' has linked records, so it was marked Inactive."}
    db.delete(obj)
    db.commit()
    return {"ok": True, "deactivated": False, "message": f"'{obj.machine_name}' deleted."}


@router.get("/machine-categories")
def list_mp_categories(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return get_setting_categories(db, "mp_machine_categories", DEFAULT_MP_CATEGORIES)


@router.post("/machine-categories")
def add_mp_category(payload: dict[str, str], user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    label = (payload.get("label") or "").strip()
    if not label:
        raise HTTPException(status_code=422, detail="Category name is required.")
    cats = get_setting_categories(db, "mp_machine_categories", DEFAULT_MP_CATEGORIES)
    if any(c["label"].lower() == label.lower() for c in cats):
        raise HTTPException(status_code=409, detail=f"Category '{label}' already exists.")
    value = label.lower().replace(" ", "_").replace("/", "_")
    if any(c["value"] == value for c in cats):
        value = f"{value}_{len(cats) + 1}"
    cats.append({"value": value, "label": label})
    save_setting_categories(db, "mp_machine_categories", cats, _actor(user))
    db.commit()
    return {"ok": True, "categories": cats}


@router.put("/machine-categories/rename")
def rename_mp_category(payload: SharedCategoryRenamePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    old_name = payload.old_name.strip()
    new_name = payload.new_name.strip()
    if not old_name or not new_name:
        raise HTTPException(status_code=422, detail="Category name is required.")
    cats = get_setting_categories(db, "mp_machine_categories", DEFAULT_MP_CATEGORIES)
    if any(c["label"].lower() == new_name.lower() and c["value"] != old_name and c["label"].lower() != old_name.lower() for c in cats):
        raise HTTPException(status_code=409, detail=f"Category '{new_name}' already exists.")
    for c in cats:
        if c["value"] == old_name or c["label"].lower() == old_name.lower():
            c["label"] = new_name
    save_setting_categories(db, "mp_machine_categories", cats, _actor(user))
    db.commit()
    return {"ok": True, "categories": cats}


@router.delete("/machine-categories")
def delete_mp_category(value: str = Query(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    target = value.strip()
    used_count = db.query(MPMachine).filter(MPMachine.category == target).count()
    if used_count > 0:
        raise HTTPException(status_code=409, detail=f"Cannot delete category because {used_count} machine(s) are assigned to it.")
    cats = [c for c in get_setting_categories(db, "mp_machine_categories", DEFAULT_MP_CATEGORIES) if c["value"] != target]
    if not cats:
        raise HTTPException(status_code=400, detail="At least one machine category must remain.")
    save_setting_categories(db, "mp_machine_categories", cats, _actor(user))
    db.commit()
    return {"ok": True, "categories": cats}


@router.get("/machine-activities")
def list_mp_machine_activities(
    machine_id: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    shift: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = list_shared_machine_activities(db, MPMachine, MPMachineDailyActivity, machine_id, date_from, date_to, shift, status, category_attr="category")
    cat_map = {c["value"]: c["label"] for c in get_setting_categories(db, "mp_machine_categories", DEFAULT_MP_CATEGORIES)}
    res["machine"]["machine_type"] = cat_map.get(res["machine"]["machine_type"], res["machine"]["machine_type"])
    for a in res["activities"]:
        a["machine_type"] = cat_map.get(a["machine_type"], a["machine_type"])
    return res


@router.post("/machine-activities")
def create_mp_machine_activity(payload: SharedMachineDailyActivityPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    mach = db.get(MPMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")
    validate_shared_activity_payload(payload)
    obj = MPMachineDailyActivity(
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
    sync_shared_machine_latest_status(db, mach, MPMachineDailyActivity)
    db.commit()
    return serialize_shared_activity(obj, mach, category_attr="category")


@router.put("/machine-activities/{activity_id}")
def update_mp_machine_activity(activity_id: int, payload: SharedMachineDailyActivityPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(MPMachineDailyActivity, activity_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Daily activity record not found.")
    mach = db.get(MPMachine, payload.machine_id)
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
    sync_shared_machine_latest_status(db, mach, MPMachineDailyActivity)
    db.commit()
    return serialize_shared_activity(obj, mach, category_attr="category")


@router.delete("/machine-activities/{activity_id}")
def delete_mp_machine_activity(activity_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(MPMachineDailyActivity, activity_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Daily activity record not found.")
    mach = db.get(MPMachine, obj.machine_id)
    db.delete(obj)
    db.flush()
    if mach:
        sync_shared_machine_latest_status(db, mach, MPMachineDailyActivity)
    db.commit()
    return {"ok": True, "message": "Daily activity record deleted."}


class MPRawMaterialIssuePayload(BaseModel):
    raw_material_id: int
    machine_id: Optional[int] = None
    shift_id: Optional[int] = None
    issue_date: date
    issued_qty_nos: float
    issued_weight_kg: float = 0.0
    remarks: Optional[str] = None


@router.get("/raw-materials/issues")
def list_raw_material_issues(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    issues = db.query(MPRawMaterialIssue).order_by(MPRawMaterialIssue.issue_date.desc(), MPRawMaterialIssue.id.desc()).all()
    batches = {b.id: b for b in db.query(MPRawMaterial).all()}
    machines = {m.id: m.machine_name for m in db.query(MPMachine).all()}
    shifts = {s.id: s.shift_name for s in db.query(MPShift).all()}
    return [
        {
            "id": iss.id,
            "raw_material_id": iss.raw_material_id,
            "batch_number": batches[iss.raw_material_id].batch_number if iss.raw_material_id in batches else None,
            "material_name": batches[iss.raw_material_id].material_name if iss.raw_material_id in batches else None,
            "pipe_diameter": batches[iss.raw_material_id].pipe_diameter if iss.raw_material_id in batches else None,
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
def issue_raw_material(payload: MPRawMaterialIssuePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    batch = db.get(MPRawMaterial, payload.raw_material_id)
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

    iss = MPRawMaterialIssue(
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
    db.commit()
    return {"id": iss.id, "available_qty_nos": batch.available_qty_nos, "available_weight_kg": batch.available_weight_kg}


@router.put("/raw-materials/issue/{issue_id}")
def update_raw_material_issue(issue_id: int, payload: MPRawMaterialIssuePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    iss = db.get(MPRawMaterialIssue, issue_id)
    if not iss:
        raise HTTPException(status_code=404, detail="Issued raw material record not found.")
    if payload.issued_qty_nos <= 0 or payload.issued_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Issue Qty (Nos) must be positive and weight (KG) cannot be negative.")

    old_batch = db.get(MPRawMaterial, iss.raw_material_id)
    if old_batch:
        old_batch.issued_qty_nos = max(0.0, round(float(old_batch.issued_qty_nos or 0) - float(iss.issued_qty_nos or 0), 4))
        old_batch.issued_weight_kg = max(0.0, round(float(old_batch.issued_weight_kg or 0) - float(iss.issued_weight_kg or 0), 4))
        old_batch.available_qty_nos = round(float(old_batch.received_qty_nos or 0) - old_batch.issued_qty_nos, 4)
        old_batch.available_weight_kg = round(float(old_batch.total_weight_kg or 0) - old_batch.issued_weight_kg, 4)
        old_batch.status = "Complete" if old_batch.available_qty_nos <= 0 else ("Available" if old_batch.issued_qty_nos <= 0 else "Partially Issued")

    new_batch = db.get(MPRawMaterial, payload.raw_material_id) if payload.raw_material_id != iss.raw_material_id else old_batch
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
    db.commit()
    return {"id": iss.id}


@router.delete("/raw-materials/issue/{issue_id}")
def delete_raw_material_issue(issue_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    iss = db.get(MPRawMaterialIssue, issue_id)
    if not iss:
        raise HTTPException(status_code=404, detail="Issued raw material record not found.")

    batch = db.get(MPRawMaterial, iss.raw_material_id)
    if batch:
        batch.issued_qty_nos = max(0.0, round(float(batch.issued_qty_nos or 0) - float(iss.issued_qty_nos or 0), 4))
        batch.issued_weight_kg = max(0.0, round(float(batch.issued_weight_kg or 0) - float(iss.issued_weight_kg or 0), 4))
        batch.available_qty_nos = round(float(batch.received_qty_nos or 0) - batch.issued_qty_nos, 4)
        batch.available_weight_kg = round(float(batch.total_weight_kg or 0) - batch.issued_weight_kg, 4)
        batch.status = "Complete" if batch.available_qty_nos <= 0 else ("Available" if batch.issued_qty_nos <= 0 else "Partially Issued")
        batch.updated_by = _actor(user)

    db.delete(iss)
    db.commit()
    return {"message": "Issued raw material record deleted and stock restored."}


@router.get("/machines/maintenance")
def list_maintenance(machine_id: Optional[int] = Query(default=None), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(MPMachineMaintenance)
    if machine_id:
        q = q.filter(MPMachineMaintenance.machine_id == machine_id)
    rows = q.order_by(MPMachineMaintenance.maintenance_date.desc(), MPMachineMaintenance.id.desc()).limit(200).all()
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
def create_maintenance(payload: MPMaintenancePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.get(MPMachine, payload.machine_id)
    if not m:
        raise HTTPException(status_code=404, detail="Machine not found.")
    obj = MPMachineMaintenance(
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
    db.commit()
    return {"id": obj.id}


# ---------------------------------------------------------------------------
# SHIFTS & ASSIGNMENTS
# ---------------------------------------------------------------------------

@router.get("/shifts")
def list_shifts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _ensure_shifts(db)
    rows = db.query(MPShift).order_by(MPShift.id.asc()).all()
    return [
        {"id": s.id, "shift_name": s.shift_name, "start_time": s.start_time, "end_time": s.end_time, "is_active": s.is_active}
        for s in rows
    ]


@router.post("/shifts")
def create_shift(payload: MPShiftPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    name = payload.shift_name.strip()
    if db.query(MPShift).filter(func.lower(MPShift.shift_name) == name.lower()).first():
        raise HTTPException(status_code=409, detail=f"Shift '{name}' already exists.")
    obj = MPShift(shift_name=name, start_time=payload.start_time, end_time=payload.end_time, is_active=payload.is_active)
    db.add(obj)
    db.commit()
    return {"id": obj.id}


@router.put("/shifts/{shift_id}")
def update_shift(shift_id: int, payload: MPShiftPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(MPShift, shift_id)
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
    rows = db.query(MPShiftAssignment).filter(MPShiftAssignment.is_active == True).order_by(MPShiftAssignment.id.desc()).all()
    m_map = {m.id: m.machine_name for m in db.query(MPMachine).all()}
    s_map = {s.id: s.shift_name for s in db.query(MPShift).all()}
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
def create_assignment(payload: MPAssignmentPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    m = db.get(MPMachine, payload.machine_id)
    s = db.get(MPShift, payload.shift_id)
    emp = db.get(HREmployee, payload.employee_id)
    if not m or not s or not emp:
        raise HTTPException(status_code=404, detail="Machine, shift, or HR employee not found.")
    obj = MPShiftAssignment(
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
    obj = db.get(MPShiftAssignment, assignment_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Assignment not found.")
    obj.is_active = False
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# RAW MATERIAL PIPE RECEIVED
# ---------------------------------------------------------------------------

@router.get("/raw-materials")
def list_raw_materials(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MPRawMaterial).order_by(MPRawMaterial.received_date.desc(), MPRawMaterial.id.desc()).all()
    return [
        {
            "id": r.id,
            "material_name": r.material_name,
            "pipe_type": r.pipe_type,
            "pipe_diameter": r.pipe_diameter,
            "pipe_thickness": r.pipe_thickness,
            "pipe_length": r.pipe_length,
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
def create_raw_material(payload: MPRawMaterialPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.received_qty_nos <= 0 or payload.total_weight_kg < 0:
        raise HTTPException(status_code=422, detail="Received quantity must be positive and weight cannot be negative.")
    bno = payload.batch_number.strip()
    if db.query(MPRawMaterial).filter(func.lower(MPRawMaterial.batch_number) == bno.lower()).first():
        raise HTTPException(status_code=409, detail=f"Batch number '{bno}' already exists.")
    obj = MPRawMaterial(
        material_name=payload.material_name.strip(),
        pipe_type=payload.pipe_type,
        pipe_diameter=payload.pipe_diameter.strip(),
        pipe_thickness=payload.pipe_thickness,
        pipe_length=(payload.pipe_length or "").strip(),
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
    db.commit()
    return {"id": obj.id, "batch_number": obj.batch_number}


@router.put("/raw-materials/{rm_id}")
def update_raw_material(rm_id: int, payload: MPRawMaterialPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    obj = db.get(MPRawMaterial, rm_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Raw material record not found.")
    if payload.received_qty_nos < float(obj.issued_qty_nos or 0):
        raise HTTPException(status_code=422, detail="Received quantity cannot be less than already issued quantity.")
    obj.material_name = payload.material_name.strip()
    obj.pipe_type = payload.pipe_type
    obj.pipe_diameter = payload.pipe_diameter.strip()
    obj.pipe_thickness = payload.pipe_thickness
    obj.pipe_length = (payload.pipe_length or "").strip()
    obj.received_qty_nos = payload.received_qty_nos
    obj.total_weight_kg = payload.total_weight_kg
    obj.available_qty_nos = max(0.0, round(payload.received_qty_nos - float(obj.issued_qty_nos or 0), 4))
    obj.available_weight_kg = max(0.0, round(payload.total_weight_kg - float(obj.issued_weight_kg or 0), 4))
    obj.supplier_name = payload.supplier_name
    obj.received_date = payload.received_date
    obj.remarks = payload.remarks
    obj.status = "Complete" if obj.available_qty_nos <= 0 else ("Available" if obj.issued_qty_nos <= 0 else "Partially Issued")
    obj.updated_by = _actor(user)
    db.commit()
    return {"id": obj.id}


# ---------------------------------------------------------------------------
# STAGE STOCK
# ---------------------------------------------------------------------------

@router.get("/stage-stock")
def list_stage_stock(stage: Optional[str] = Query(default=None), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(MPStageStock)
    if stage:
        q = q.filter(MPStageStock.stage == stage)
    rows = q.order_by(MPStageStock.pipe_diameter.asc(), MPStageStock.stage.asc()).all()
    return [
        {
            "id": r.id,
            "pipe_diameter": r.pipe_diameter,
            "pipe_length": r.pipe_length,
            "stage": r.stage,
            "received_qty": r.received_qty,
            "processed_qty": r.processed_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "dispatched_qty": r.dispatched_qty,
            "pending_qty": r.pending_qty,
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# STAGE 1: PIPE CUTTING (GRINDER) -> transfers accepted to Threading
# ---------------------------------------------------------------------------

@router.get("/cutting")
def list_cutting(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MPCuttingEntry).order_by(MPCuttingEntry.production_date.desc(), MPCuttingEntry.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "production_date": str(r.production_date),
            "shift_id": r.shift_id,
            "shift_name": r.shift_name,
            "machine_id": r.machine_id,
            "machine_name": r.machine_name,
            "machine_code": r.machine_code,
            "raw_material_id": r.raw_material_id,
            "batch_number": r.batch_number,
            "pipe_diameter": r.pipe_diameter,
            "pipe_thickness": r.pipe_thickness,
            "pipe_length": r.pipe_length,
            "required_cutting_length": r.required_cutting_length,
            "total_pipes_issued": r.total_pipes_issued,
            "total_weight_issued": r.total_weight_issued,
            "total_pieces_cut": r.total_pieces_cut,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "wastage": r.wastage,
            "operator_name": r.operator_name,
            "incharge_name": r.incharge_name,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/cutting")
def create_cutting(payload: MPCuttingPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rm = db.get(MPRawMaterial, payload.raw_material_id)
    machine = db.get(MPMachine, payload.machine_id)
    shift = db.get(MPShift, payload.shift_id)
    if not rm or not machine or not shift:
        raise HTTPException(status_code=404, detail="Raw material batch, machine, or shift not found.")
    if payload.total_pipes_issued <= 0:
        raise HTTPException(status_code=422, detail="Total pipes issued must be positive.")
    if payload.total_pipes_issued > float(rm.available_qty_nos or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Insufficient raw material in batch {rm.batch_number}. Available: {rm.available_qty_nos} Nos.")
    if payload.total_weight_issued > 0 and payload.total_weight_issued > float(rm.available_weight_kg or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Insufficient weight in batch {rm.batch_number}. Available: {rm.available_weight_kg} KG.")
    if payload.accepted_qty < 0 or payload.rejected_qty < 0:
        raise HTTPException(status_code=422, detail="Accepted and rejected quantities cannot be negative.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.total_pieces_cut) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted + Rejected must equal Total Pieces Cut.")

    op_id, op_name = _resolve_emp(db, payload.operator_id, (payload.operator_name or "").strip() or None)
    inc_id, inc_name = _resolve_emp(db, payload.incharge_id, (payload.incharge_name or "").strip() or None)

    rm.issued_qty_nos = round(float(rm.issued_qty_nos or 0) + payload.total_pipes_issued, 4)
    rm.issued_weight_kg = round(float(rm.issued_weight_kg or 0) + payload.total_weight_issued, 4)
    rm.available_qty_nos = max(0.0, round(float(rm.available_qty_nos or 0) - payload.total_pipes_issued, 4))
    rm.available_weight_kg = max(0.0, round(float(rm.available_weight_kg or 0) - payload.total_weight_issued, 4))
    rm.status = "Complete" if rm.available_qty_nos <= 0 else "Partially Issued"

    entry = MPCuttingEntry(
        production_date=payload.production_date,
        shift_id=shift.id,
        shift_name=shift.shift_name,
        machine_id=machine.id,
        machine_name=machine.machine_name,
        machine_code=machine.machine_code,
        raw_material_id=rm.id,
        batch_number=rm.batch_number,
        pipe_diameter=rm.pipe_diameter,
        pipe_thickness=rm.pipe_thickness,
        pipe_length=payload.required_cutting_length.strip(),
        required_cutting_length=payload.required_cutting_length.strip(),
        total_pipes_issued=payload.total_pipes_issued,
        total_weight_issued=payload.total_weight_issued,
        total_pieces_cut=payload.total_pieces_cut,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        wastage=payload.wastage,
        operator_id=op_id,
        operator_name=op_name,
        incharge_id=inc_id,
        incharge_name=inc_name,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(entry)

    # Transfer ONLY accepted quantity to Threading Pending Stock
    if payload.accepted_qty > 0:
        nxt = _get_or_create_stage_stock(db, rm.pipe_diameter, payload.required_cutting_length.strip(), "threading")
        nxt.received_qty = round(float(nxt.received_qty or 0) + payload.accepted_qty, 4)
        nxt.pending_qty = round(float(nxt.pending_qty or 0) + payload.accepted_qty, 4)

    db.commit()
    return {"id": entry.id}


# ---------------------------------------------------------------------------
# STAGE 2: THREADING -> transfers accepted to CNC
# ---------------------------------------------------------------------------

@router.get("/threading")
def list_threading(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MPThreadingEntry).order_by(MPThreadingEntry.production_date.desc(), MPThreadingEntry.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "production_date": str(r.production_date),
            "shift_id": r.shift_id,
            "shift_name": r.shift_name,
            "machine_id": r.machine_id,
            "machine_name": r.machine_name,
            "pipe_diameter": r.pipe_diameter,
            "pipe_length": r.pipe_length,
            "thread_size": r.thread_size,
            "thread_length": r.thread_length,
            "total_received_qty": r.total_received_qty,
            "actual_threading_qty": r.actual_threading_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "rejection_reason": r.rejection_reason,
            "operator_name": r.operator_name,
            "incharge_name": r.incharge_name,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/threading")
def create_threading(payload: MPThreadingPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    machine = db.get(MPMachine, payload.machine_id)
    shift = db.get(MPShift, payload.shift_id)
    if not machine or not shift:
        raise HTTPException(status_code=404, detail="Machine or shift not found.")
    if payload.actual_threading_qty <= 0:
        raise HTTPException(status_code=422, detail="Actual threading quantity must be positive.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.actual_threading_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted + Rejected must equal Actual Threading Quantity.")

    cur = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "threading")
    if payload.actual_threading_qty > float(cur.pending_qty or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Insufficient Threading pending stock for {payload.pipe_diameter} ({payload.pipe_length}). Pending: {cur.pending_qty}.")

    prev_pending = float(cur.pending_qty or 0)
    cur.processed_qty = round(float(cur.processed_qty or 0) + payload.actual_threading_qty, 4)
    cur.accepted_qty = round(float(cur.accepted_qty or 0) + payload.accepted_qty, 4)
    cur.rejected_qty = round(float(cur.rejected_qty or 0) + payload.rejected_qty, 4)
    cur.pending_qty = max(0.0, round(prev_pending - payload.actual_threading_qty, 4))

    op_id, op_name = _resolve_emp(db, payload.operator_id, (payload.operator_name or "").strip() or None)
    inc_id, inc_name = _resolve_emp(db, payload.incharge_id, (payload.incharge_name or "").strip() or None)

    entry = MPThreadingEntry(
        production_date=payload.production_date,
        shift_id=shift.id,
        shift_name=shift.shift_name,
        machine_id=machine.id,
        machine_name=machine.machine_name,
        pipe_diameter=payload.pipe_diameter.strip(),
        pipe_length=payload.pipe_length.strip(),
        thread_size=payload.thread_size,
        thread_length=payload.thread_length,
        total_received_qty=prev_pending,
        actual_threading_qty=payload.actual_threading_qty,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        rejection_reason=payload.rejection_reason,
        operator_id=op_id,
        operator_name=op_name,
        incharge_id=inc_id,
        incharge_name=inc_name,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(entry)

    # Transfer ONLY accepted quantity to CNC Pending Stock
    if payload.accepted_qty > 0:
        nxt = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "cnc")
        nxt.received_qty = round(float(nxt.received_qty or 0) + payload.accepted_qty, 4)
        nxt.pending_qty = round(float(nxt.pending_qty or 0) + payload.accepted_qty, 4)

    db.commit()
    return {"id": entry.id}


# ---------------------------------------------------------------------------
# STAGE 3: CNC MACHINE -> transfers accepted to Painting
# ---------------------------------------------------------------------------

@router.get("/cnc")
def list_cnc(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MPCNCEntry).order_by(MPCNCEntry.production_date.desc(), MPCNCEntry.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "production_date": str(r.production_date),
            "shift_id": r.shift_id,
            "shift_name": r.shift_name,
            "machine_id": r.machine_id,
            "machine_name": r.machine_name,
            "machine_code": r.machine_code,
            "pipe_size": r.pipe_size,
            "pipe_diameter": r.pipe_diameter,
            "pipe_length": r.pipe_length,
            "total_pending_qty": r.total_pending_qty,
            "actual_processed_qty": r.actual_processed_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "rejection_reason": r.rejection_reason,
            "operator_name": r.operator_name,
            "incharge_name": r.incharge_name,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/cnc")
def create_cnc(payload: MPCNCPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    machine = db.get(MPMachine, payload.machine_id)
    shift = db.get(MPShift, payload.shift_id)
    if not machine or not shift:
        raise HTTPException(status_code=404, detail="Machine or shift not found.")
    if payload.actual_processed_qty <= 0:
        raise HTTPException(status_code=422, detail="Actual processed quantity must be positive.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.actual_processed_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted + Rejected must equal Actual CNC Processed Quantity.")

    cur = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "cnc")
    if payload.actual_processed_qty > float(cur.pending_qty or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Insufficient CNC pending stock for {payload.pipe_diameter} ({payload.pipe_length}). Pending: {cur.pending_qty}.")

    prev_pending = float(cur.pending_qty or 0)
    cur.processed_qty = round(float(cur.processed_qty or 0) + payload.actual_processed_qty, 4)
    cur.accepted_qty = round(float(cur.accepted_qty or 0) + payload.accepted_qty, 4)
    cur.rejected_qty = round(float(cur.rejected_qty or 0) + payload.rejected_qty, 4)
    cur.pending_qty = max(0.0, round(prev_pending - payload.actual_processed_qty, 4))

    op_id, op_name = _resolve_emp(db, payload.operator_id, (payload.operator_name or "").strip() or None)
    inc_id, inc_name = _resolve_emp(db, payload.incharge_id, (payload.incharge_name or "").strip() or None)
    size_label = f"{payload.pipe_diameter.strip()} / {payload.pipe_length.strip()}".strip(" /")

    entry = MPCNCEntry(
        production_date=payload.production_date,
        shift_id=shift.id,
        shift_name=shift.shift_name,
        machine_id=machine.id,
        machine_name=machine.machine_name,
        machine_code=machine.machine_code,
        pipe_size=size_label,
        pipe_diameter=payload.pipe_diameter.strip(),
        pipe_length=payload.pipe_length.strip(),
        total_pending_qty=prev_pending,
        actual_processed_qty=payload.actual_processed_qty,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        rejection_reason=payload.rejection_reason,
        operator_id=op_id,
        operator_name=op_name,
        incharge_id=inc_id,
        incharge_name=inc_name,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(entry)

    # Transfer ONLY accepted quantity to Painting Pending Stock
    if payload.accepted_qty > 0:
        nxt = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "painting")
        nxt.received_qty = round(float(nxt.received_qty or 0) + payload.accepted_qty, 4)
        nxt.pending_qty = round(float(nxt.pending_qty or 0) + payload.accepted_qty, 4)

    db.commit()
    return {"id": entry.id}


# ---------------------------------------------------------------------------
# STAGE 4: PAINTING -> transfers accepted to Ready for Dispatch
# ---------------------------------------------------------------------------

@router.get("/painting")
def list_painting(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MPPaintingEntry).order_by(MPPaintingEntry.painting_date.desc(), MPPaintingEntry.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "painting_date": str(r.painting_date),
            "shift_id": r.shift_id,
            "shift_name": r.shift_name,
            "product_size": r.product_size,
            "pipe_diameter": r.pipe_diameter,
            "pipe_length": r.pipe_length,
            "paint_type": r.paint_type,
            "paint_colour": r.paint_colour,
            "total_received_qty": r.total_received_qty,
            "actual_painted_qty": r.actual_painted_qty,
            "accepted_qty": r.accepted_qty,
            "rejected_qty": r.rejected_qty,
            "operator_name": r.operator_name,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/painting")
def create_painting(payload: MPPaintingPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shift = db.get(MPShift, payload.shift_id)
    if not shift:
        raise HTTPException(status_code=404, detail="Shift not found.")
    if payload.actual_painted_qty <= 0:
        raise HTTPException(status_code=422, detail="Actual painted quantity must be positive.")
    if abs((payload.accepted_qty + payload.rejected_qty) - payload.actual_painted_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Accepted + Rejected must equal Actual Painted Quantity.")

    cur = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "painting")
    if payload.actual_painted_qty > float(cur.pending_qty or 0) + 1e-6:
        raise HTTPException(status_code=422, detail=f"Insufficient Painting pending stock for {payload.pipe_diameter} ({payload.pipe_length}). Pending: {cur.pending_qty}.")

    prev_pending = float(cur.pending_qty or 0)
    cur.processed_qty = round(float(cur.processed_qty or 0) + payload.actual_painted_qty, 4)
    cur.accepted_qty = round(float(cur.accepted_qty or 0) + payload.accepted_qty, 4)
    cur.rejected_qty = round(float(cur.rejected_qty or 0) + payload.rejected_qty, 4)
    cur.pending_qty = max(0.0, round(prev_pending - payload.actual_painted_qty, 4))

    op_id, op_name = _resolve_emp(db, payload.operator_id, (payload.operator_name or "").strip() or None)
    size_label = f"{payload.pipe_diameter.strip()} / {payload.pipe_length.strip()}".strip(" /")

    entry = MPPaintingEntry(
        painting_date=payload.painting_date,
        shift_id=shift.id,
        shift_name=shift.shift_name,
        product_size=size_label,
        pipe_diameter=payload.pipe_diameter.strip(),
        pipe_length=payload.pipe_length.strip(),
        paint_type=payload.paint_type,
        paint_colour=payload.paint_colour,
        total_received_qty=prev_pending,
        actual_painted_qty=payload.actual_painted_qty,
        accepted_qty=payload.accepted_qty,
        rejected_qty=payload.rejected_qty,
        operator_id=op_id,
        operator_name=op_name,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(entry)

    # Transfer ONLY painting-approved quantity to Ready for Dispatch Stock
    if payload.accepted_qty > 0:
        nxt = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "ready_dispatch")
        nxt.received_qty = round(float(nxt.received_qty or 0) + payload.accepted_qty, 4)
        nxt.accepted_qty = round(float(nxt.accepted_qty or 0) + payload.accepted_qty, 4)
        nxt.pending_qty = round(float(nxt.pending_qty or 0) + payload.accepted_qty, 4)

    db.commit()
    return {"id": entry.id}


# ---------------------------------------------------------------------------
# STAGE 5: FINAL DISPATCH (only painting-approved ready_dispatch stock)
# ---------------------------------------------------------------------------

@router.get("/dispatches")
def list_dispatches(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MPDispatch).order_by(MPDispatch.dispatch_date.desc(), MPDispatch.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "dispatch_date": str(r.dispatch_date),
            "customer_name": r.customer_name,
            "customer_po_number": r.customer_po_number,
            "product_name": r.product_name,
            "pipe_diameter": r.pipe_diameter,
            "pipe_length": r.pipe_length,
            "dispatch_qty": r.dispatch_qty,
            "pending_qty": r.pending_qty,
            "vehicle_number": r.vehicle_number,
            "transporter_name": r.transporter_name,
            "challan_number": r.challan_number,
            "remarks": r.remarks,
        }
        for r in rows
    ]


@router.post("/dispatches")
def create_dispatch(payload: MPDispatchPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.dispatch_qty <= 0:
        raise HTTPException(status_code=422, detail="Dispatch quantity must be positive.")

    cur = _get_or_create_stage_stock(db, payload.pipe_diameter, payload.pipe_length, "ready_dispatch")
    if payload.dispatch_qty > float(cur.pending_qty or 0) + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Only painting-approved finished goods can be dispatched. Ready stock for {payload.pipe_diameter} ({payload.pipe_length}): {cur.pending_qty}.",
        )

    remaining = max(0.0, round(float(cur.pending_qty or 0) - payload.dispatch_qty, 4))
    cur.dispatched_qty = round(float(cur.dispatched_qty or 0) + payload.dispatch_qty, 4)
    cur.pending_qty = remaining

    obj = MPDispatch(
        dispatch_date=payload.dispatch_date,
        customer_name=payload.customer_name.strip(),
        customer_po_number=payload.customer_po_number,
        product_name=payload.product_name.strip() or "Micropile",
        pipe_diameter=payload.pipe_diameter.strip(),
        pipe_length=payload.pipe_length.strip(),
        dispatch_qty=payload.dispatch_qty,
        pending_qty=remaining,
        vehicle_number=payload.vehicle_number,
        transporter_name=payload.transporter_name,
        challan_number=payload.challan_number,
        remarks=payload.remarks,
        created_by=_actor(user),
    )
    db.add(obj)
    db.commit()
    return {"id": obj.id, "remaining_ready_qty": remaining}


class MPOpeningFGPayload(BaseModel):
    pipe_diameter: str
    pipe_length: str = "6 mtr"
    quantity: float
    stock_date: Optional[date] = None
    remarks: Optional[str] = None


@router.get("/finished-goods-summary")
def mp_finished_goods_summary(
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Micropile-only item-wise summary: Opening, Newly Packed, Total Packed, Dispatched, and Balance."""
    rows = (
        db.query(MPStageStock)
        .filter(MPStageStock.stage == "ready_dispatch")
        .order_by(MPStageStock.pipe_diameter.asc(), MPStageStock.pipe_length.asc())
        .all()
    )

    paint_entries = db.query(MPPaintingEntry).all() if (from_date or to_date) else []
    disp_entries = db.query(MPDispatch).all() if (from_date or to_date) else []

    result = []
    for r in rows:
        if from_date or to_date:
            key = (r.pipe_diameter, r.pipe_length)
            all_paint_total = sum(float(p.accepted_qty or 0) for p in paint_entries if (p.pipe_diameter, p.pipe_length) == key)
            base_opening = max(0.0, float(r.received_qty or 0) - all_paint_total)
            before_packed = sum(
                float(p.accepted_qty or 0)
                for p in paint_entries
                if (p.pipe_diameter, p.pipe_length) == key and from_date and p.entry_date and p.entry_date < from_date
            )
            before_disp = sum(
                float(d.dispatch_qty or 0)
                for d in disp_entries
                if (d.pipe_diameter, d.pipe_length) == key and from_date and d.dispatch_date and d.dispatch_date < from_date
            )
            opening = round(max(0.0, base_opening + before_packed - before_disp), 2)
            newly_packed = round(sum(
                float(p.accepted_qty or 0)
                for p in paint_entries
                if (p.pipe_diameter, p.pipe_length) == key
                and (not from_date or (p.entry_date and p.entry_date >= from_date))
                and (not to_date or (p.entry_date and p.entry_date <= to_date))
            ), 2)
            dispatched = round(sum(
                float(d.dispatch_qty or 0)
                for d in disp_entries
                if (d.pipe_diameter, d.pipe_length) == key
                and (not from_date or (d.dispatch_date and d.dispatch_date >= from_date))
                and (not to_date or (d.dispatch_date and d.dispatch_date <= to_date))
            ), 2)
            total_packed = round(opening + newly_packed, 2)
            balance = round(max(0.0, total_packed - dispatched), 2)
        else:
            total_packed = round(float(r.received_qty or 0), 2)
            newly_packed = round(float(r.accepted_qty or 0), 2)
            opening = round(max(0.0, total_packed - newly_packed), 2)
            dispatched = round(float(r.dispatched_qty or 0), 2)
            balance = round(float(r.pending_qty or 0), 2)
        if total_packed == 0 and dispatched == 0 and balance == 0:
            continue
        result.append({
            "id": r.id,
            "pipe_diameter": r.pipe_diameter,
            "pipe_length": r.pipe_length,
            "size_label": f"{r.pipe_diameter} / {r.pipe_length}".strip(" /"),
            "opening_qty": opening,
            "newly_packed_qty": newly_packed,
            "total_packed_qty": total_packed,
            "dispatched_qty": dispatched,
            "balance_qty": balance,
        })
    return result


@router.post("/finished-goods/opening-stock")
def add_mp_opening_fg(
    payload: MPOpeningFGPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.quantity <= 0:
        raise HTTPException(status_code=422, detail="Opening stock quantity must be positive.")
    dia = payload.pipe_diameter.strip()
    if not dia:
        raise HTTPException(status_code=422, detail="Pipe diameter is required.")
    length = (payload.pipe_length or "").strip() or "6 mtr"

    today = date.today()
    eff_date = payload.stock_date or today
    is_prev_month = (eff_date.year, eff_date.month) < (today.year, today.month)

    cur = _get_or_create_stage_stock(db, dia, length, "ready_dispatch")
    cur.received_qty = round(float(cur.received_qty or 0) + payload.quantity, 4)
    if not is_prev_month:
        cur.accepted_qty = round(float(cur.accepted_qty or 0) + payload.quantity, 4)
    cur.pending_qty = round(float(cur.pending_qty or 0) + payload.quantity, 4)
    db.commit()
    return {"pipe_diameter": dia, "pipe_length": length, "bucket": "Opening Stock" if is_prev_month else "Newly Packed", "balance_qty": cur.pending_qty}


@router.put("/finished-goods/opening-stock")
def update_mp_opening_fg(
    payload: MPOpeningFGPayload,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.quantity < 0:
        raise HTTPException(status_code=422, detail="Opening stock quantity cannot be negative.")
    dia = payload.pipe_diameter.strip()
    if not dia:
        raise HTTPException(status_code=422, detail="Pipe diameter is required.")
    length = (payload.pipe_length or "").strip() or "6 mtr"

    cur = _get_or_create_stage_stock(db, dia, length, "ready_dispatch")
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
    db.commit()
    return {"pipe_diameter": dia, "pipe_length": length, "opening_qty": payload.quantity, "balance_qty": cur.pending_qty}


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

    rms = db.query(MPRawMaterial).all()
    cuts_q = db.query(MPCuttingEntry)
    thrds_q = db.query(MPThreadingEntry)
    cncs_q = db.query(MPCNCEntry)
    paints_q = db.query(MPPaintingEntry)
    disps_q = db.query(MPDispatch)
    if start_d and end_d:
        cuts_q = cuts_q.filter(MPCuttingEntry.production_date >= start_d, MPCuttingEntry.production_date <= end_d)
        thrds_q = thrds_q.filter(MPThreadingEntry.production_date >= start_d, MPThreadingEntry.production_date <= end_d)
        cncs_q = cncs_q.filter(MPCNCEntry.production_date >= start_d, MPCNCEntry.production_date <= end_d)
        paints_q = paints_q.filter(MPPaintingEntry.production_date >= start_d, MPPaintingEntry.production_date <= end_d)
        disps_q = disps_q.filter(MPDispatch.dispatch_date >= start_d, MPDispatch.dispatch_date <= end_d)

    cuts = cuts_q.all()
    thrds = thrds_q.all()
    cncs = cncs_q.all()
    paints = paints_q.all()
    disps = disps_q.all()
    machines = db.query(MPMachine).all()
    stocks = db.query(MPStageStock).all()

    total_rm_nos = sum(float(r.received_qty_nos or 0) for r in rms)
    total_rm_kg = sum(float(r.total_weight_kg or 0) for r in rms)
    avail_rm_nos = sum(float(r.available_qty_nos or 0) for r in rms)
    avail_rm_kg = sum(float(r.available_weight_kg or 0) for r in rms)

    cutting_acc = sum(float(r.accepted_qty or 0) for r in cuts)
    threading_acc = sum(float(r.accepted_qty or 0) for r in thrds)
    cnc_acc = sum(float(r.accepted_qty or 0) for r in cncs)
    painting_acc = sum(float(r.accepted_qty or 0) for r in paints)
    ready_dispatch = sum(float(s.pending_qty or 0) for s in stocks if s.stage == "ready_dispatch")
    total_dispatched = sum(float(d.dispatch_qty or 0) for d in disps)
    pending_prod = sum(float(s.pending_qty or 0) for s in stocks if s.stage in ("threading", "cnc", "painting"))
    rejected_total = (
        sum(float(r.rejected_qty or 0) for r in cuts)
        + sum(float(r.rejected_qty or 0) for r in thrds)
        + sum(float(r.rejected_qty or 0) for r in cncs)
        + sum(float(r.rejected_qty or 0) for r in paints)
    )
    active_machines = sum(1 for m in machines if m.is_active and m.status in ("Running", "Idle"))
    breakdown_machines = sum(1 for m in machines if m.status == "Breakdown")

    # Machine-wise summary
    machine_summary: dict[str, dict[str, Any]] = {}
    for stage_label, items in (("Cutting", cuts), ("Threading", thrds), ("CNC", cncs)):
        for r in items:
            key = f"{r.machine_name} ({stage_label})"
            entry = machine_summary.setdefault(key, {"machine": r.machine_name, "stage": stage_label, "accepted": 0.0, "rejected": 0.0})
            entry["accepted"] += float(r.accepted_qty or 0)
            entry["rejected"] += float(r.rejected_qty or 0)

    # Shift-wise summary
    shift_summary: dict[str, dict[str, float]] = {}
    for items in (cuts, thrds, cncs, paints):
        for r in items:
            s_name = r.shift_name or "Unknown"
            entry = shift_summary.setdefault(s_name, {"accepted": 0.0, "rejected": 0.0})
            entry["accepted"] += float(r.accepted_qty or 0)
            entry["rejected"] += float(r.rejected_qty or 0)

    # Size-wise summary
    size_summary: dict[str, dict[str, Any]] = {}
    for s in stocks:
        key = f"{s.pipe_diameter} / {s.pipe_length}".strip(" /")
        entry = size_summary.setdefault(key, {"size": key, "threading": 0.0, "cnc": 0.0, "painting": 0.0, "ready_dispatch": 0.0, "dispatched": 0.0})
        if s.stage in ("threading", "cnc", "painting", "ready_dispatch"):
            entry[s.stage] += float(s.pending_qty or 0)
        if s.stage == "ready_dispatch":
            entry["dispatched"] += float(s.dispatched_qty or 0)

    return {
        "kpis": {
            "total_rm_nos": round(total_rm_nos, 2),
            "total_rm_kg": round(total_rm_kg, 2),
            "avail_rm_nos": round(avail_rm_nos, 2),
            "avail_rm_kg": round(avail_rm_kg, 2),
            "cutting_production": round(cutting_acc, 2),
            "threading_production": round(threading_acc, 2),
            "cnc_production": round(cnc_acc, 2),
            "painting_completed": round(painting_acc, 2),
            "ready_for_dispatch": round(ready_dispatch, 2),
            "total_dispatched": round(total_dispatched, 2),
            "pending_production": round(pending_prod, 2),
            "rejected_qty": round(rejected_total, 2),
            "active_machines": active_machines,
            "breakdown_machines": breakdown_machines,
        },
        "machine_summary": list(machine_summary.values()),
        "shift_summary": [{"shift": k, **v} for k, v in shift_summary.items()],
        "size_summary": list(size_summary.values()),
    }


# ---------------------------------------------------------------------------
# REPORTS (13 reports + Excel export)
# ---------------------------------------------------------------------------

def _build_report(
    report_type: str,
    db: Session,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    machine_id: Optional[int] = None,
    employee_id: Optional[int] = None,
    shift_id: Optional[int] = None,
    pipe_size: Optional[str] = None,
) -> dict[str, Any]:
    rt = report_type.strip().lower()
    ps = pipe_size.strip().lower() if pipe_size else None

    def _f_date(q, col):
        if date_from:
            q = q.filter(col >= date_from)
        if date_to:
            q = q.filter(col <= date_to)
        return q

    def _f_size(items):
        if not ps:
            return items
        return [r for r in items if ps in f"{getattr(r, 'pipe_diameter', '')} {getattr(r, 'pipe_length', '')}".lower()]

    if rt == "raw_material":
        q = _f_date(db.query(MPRawMaterial), MPRawMaterial.received_date)
        rows = _f_size(q.order_by(MPRawMaterial.received_date.desc()).all())
        return {
            "title": "Micropile Raw Material Received Report",
            "columns": ["Date", "Batch No", "Material", "Pipe Type", "Dia", "Thickness", "Length", "Supplier", "Received (Nos)", "Weight (KG)", "Available (Nos)", "Available (KG)", "Status"],
            "rows": [[str(r.received_date), r.batch_number, r.material_name, r.pipe_type, r.pipe_diameter, r.pipe_thickness, r.pipe_length, r.supplier_name, r.received_qty_nos, r.total_weight_kg, r.available_qty_nos, r.available_weight_kg, r.status] for r in rows],
        }

    if rt == "cutting":
        q = _f_date(db.query(MPCuttingEntry), MPCuttingEntry.production_date)
        if machine_id: q = q.filter(MPCuttingEntry.machine_id == machine_id)
        if shift_id: q = q.filter(MPCuttingEntry.shift_id == shift_id)
        if employee_id: q = q.filter((MPCuttingEntry.operator_id == employee_id) | (MPCuttingEntry.incharge_id == employee_id))
        rows = _f_size(q.order_by(MPCuttingEntry.production_date.desc()).all())
        return {
            "title": "Micropile Cutting Production Report",
            "columns": ["Date", "Shift", "Machine", "Batch", "Dia", "Cut Length", "Pipes Issued", "Weight Issued", "Pieces Cut", "Accepted", "Rejected", "Wastage", "Operator", "Incharge"],
            "rows": [[str(r.production_date), r.shift_name, r.machine_name, r.batch_number, r.pipe_diameter, r.required_cutting_length, r.total_pipes_issued, r.total_weight_issued, r.total_pieces_cut, r.accepted_qty, r.rejected_qty, r.wastage, r.operator_name, r.incharge_name] for r in rows],
        }

    if rt == "threading":
        q = _f_date(db.query(MPThreadingEntry), MPThreadingEntry.production_date)
        if machine_id: q = q.filter(MPThreadingEntry.machine_id == machine_id)
        if shift_id: q = q.filter(MPThreadingEntry.shift_id == shift_id)
        if employee_id: q = q.filter((MPThreadingEntry.operator_id == employee_id) | (MPThreadingEntry.incharge_id == employee_id))
        rows = _f_size(q.order_by(MPThreadingEntry.production_date.desc()).all())
        return {
            "title": "Micropile Threading Production Report",
            "columns": ["Date", "Shift", "Machine", "Dia", "Length", "Thread Size", "Thread Len", "Received", "Processed", "Accepted", "Rejected", "Reason", "Operator", "Incharge"],
            "rows": [[str(r.production_date), r.shift_name, r.machine_name, r.pipe_diameter, r.pipe_length, r.thread_size, r.thread_length, r.total_received_qty, r.actual_threading_qty, r.accepted_qty, r.rejected_qty, r.rejection_reason, r.operator_name, r.incharge_name] for r in rows],
        }

    if rt == "cnc":
        q = _f_date(db.query(MPCNCEntry), MPCNCEntry.production_date)
        if machine_id: q = q.filter(MPCNCEntry.machine_id == machine_id)
        if shift_id: q = q.filter(MPCNCEntry.shift_id == shift_id)
        if employee_id: q = q.filter((MPCNCEntry.operator_id == employee_id) | (MPCNCEntry.incharge_id == employee_id))
        rows = _f_size(q.order_by(MPCNCEntry.production_date.desc()).all())
        return {
            "title": "Micropile CNC Production Report",
            "columns": ["Date", "Shift", "Machine", "Pipe Size", "Pending Before", "Processed", "Accepted", "Rejected", "Reason", "Operator", "Incharge"],
            "rows": [[str(r.production_date), r.shift_name, r.machine_name, r.pipe_size, r.total_pending_qty, r.actual_processed_qty, r.accepted_qty, r.rejected_qty, r.rejection_reason, r.operator_name, r.incharge_name] for r in rows],
        }

    if rt == "painting":
        q = _f_date(db.query(MPPaintingEntry), MPPaintingEntry.painting_date)
        if shift_id: q = q.filter(MPPaintingEntry.shift_id == shift_id)
        if employee_id: q = q.filter(MPPaintingEntry.operator_id == employee_id)
        rows = _f_size(q.order_by(MPPaintingEntry.painting_date.desc()).all())
        return {
            "title": "Micropile Painting Report",
            "columns": ["Date", "Shift", "Product Size", "Paint Type", "Colour", "Received", "Painted", "Accepted", "Rejected", "Operator", "Remarks"],
            "rows": [[str(r.painting_date), r.shift_name, r.product_size, r.paint_type, r.paint_colour, r.total_received_qty, r.actual_painted_qty, r.accepted_qty, r.rejected_qty, r.operator_name, r.remarks] for r in rows],
        }

    if rt == "machine":
        summary: dict[tuple[str, str], list[float]] = {}
        for st, model in (("Cutting", MPCuttingEntry), ("Threading", MPThreadingEntry), ("CNC", MPCNCEntry)):
            q = _f_date(db.query(model), model.production_date)
            if machine_id: q = q.filter(model.machine_id == machine_id)
            if shift_id: q = q.filter(model.shift_id == shift_id)
            for r in _f_size(q.all()):
                k = (r.machine_name, st)
                summary.setdefault(k, [0.0, 0.0])
                summary[k][0] += float(r.accepted_qty or 0)
                summary[k][1] += float(r.rejected_qty or 0)
        return {
            "title": "Micropile Machine-wise Production Report",
            "columns": ["Machine", "Stage", "Accepted Qty", "Rejected Qty"],
            "rows": [[k[0], k[1], round(v[0], 2), round(v[1], 2)] for k, v in sorted(summary.items())],
        }

    if rt == "shift":
        summary_s: dict[tuple[str, str], list[float]] = {}
        for st, model, dcol in (("Cutting", MPCuttingEntry, MPCuttingEntry.production_date), ("Threading", MPThreadingEntry, MPThreadingEntry.production_date), ("CNC", MPCNCEntry, MPCNCEntry.production_date), ("Painting", MPPaintingEntry, MPPaintingEntry.painting_date)):
            q = _f_date(db.query(model), dcol)
            if shift_id: q = q.filter(model.shift_id == shift_id)
            for r in _f_size(q.all()):
                k = (r.shift_name, st)
                summary_s.setdefault(k, [0.0, 0.0])
                summary_s[k][0] += float(r.accepted_qty or 0)
                summary_s[k][1] += float(r.rejected_qty or 0)
        return {
            "title": "Micropile Shift-wise Production Report",
            "columns": ["Shift", "Stage", "Accepted Qty", "Rejected Qty"],
            "rows": [[k[0], k[1], round(v[0], 2), round(v[1], 2)] for k, v in sorted(summary_s.items())],
        }

    if rt == "employee":
        summary_e: dict[tuple[str, str], list[float]] = {}
        for st, model, dcol in (("Cutting", MPCuttingEntry, MPCuttingEntry.production_date), ("Threading", MPThreadingEntry, MPThreadingEntry.production_date), ("CNC", MPCNCEntry, MPCNCEntry.production_date), ("Painting", MPPaintingEntry, MPPaintingEntry.painting_date)):
            q = _f_date(db.query(model), dcol)
            if shift_id: q = q.filter(model.shift_id == shift_id)
            if employee_id: q = q.filter(model.operator_id == employee_id)
            for r in _f_size(q.all()):
                k = (r.operator_name or "Unassigned", st)
                summary_e.setdefault(k, [0.0, 0.0])
                summary_e[k][0] += float(r.accepted_qty or 0)
                summary_e[k][1] += float(r.rejected_qty or 0)
        return {
            "title": "Micropile Employee-wise Production Report",
            "columns": ["Employee (Operator)", "Stage", "Accepted Qty", "Rejected Qty"],
            "rows": [[k[0], k[1], round(v[0], 2), round(v[1], 2)] for k, v in sorted(summary_e.items())],
        }

    if rt == "rejection":
        out = []
        for st, model, dcol in (("Cutting", MPCuttingEntry, MPCuttingEntry.production_date), ("Threading", MPThreadingEntry, MPThreadingEntry.production_date), ("CNC", MPCNCEntry, MPCNCEntry.production_date), ("Painting", MPPaintingEntry, MPPaintingEntry.painting_date)):
            q = _f_date(db.query(model), dcol).filter(model.rejected_qty > 0)
            if shift_id: q = q.filter(model.shift_id == shift_id)
            for r in _f_size(q.all()):
                out.append([str(getattr(r, "production_date", None) or getattr(r, "painting_date", "")), st, r.shift_name, r.pipe_diameter, r.pipe_length, r.rejected_qty, getattr(r, "rejection_reason", "") or "", r.operator_name or ""])
        return {
            "title": "Micropile Rejection Report",
            "columns": ["Date", "Stage", "Shift", "Dia", "Length", "Rejected Qty", "Reason", "Operator"],
            "rows": out,
        }

    if rt == "wastage":
        q = _f_date(db.query(MPCuttingEntry), MPCuttingEntry.production_date).filter(MPCuttingEntry.wastage > 0)
        if machine_id: q = q.filter(MPCuttingEntry.machine_id == machine_id)
        if shift_id: q = q.filter(MPCuttingEntry.shift_id == shift_id)
        rows = _f_size(q.order_by(MPCuttingEntry.production_date.desc()).all())
        return {
            "title": "Micropile Wastage Report",
            "columns": ["Date", "Shift", "Machine", "Batch", "Dia", "Pipes Issued", "Wastage", "Operator"],
            "rows": [[str(r.production_date), r.shift_name, r.machine_name, r.batch_number, r.pipe_diameter, r.total_pipes_issued, r.wastage, r.operator_name] for r in rows],
        }

    if rt == "ready_dispatch":
        rows = _f_size(db.query(MPStageStock).filter(MPStageStock.stage == "ready_dispatch", MPStageStock.pending_qty > 0).all())
        return {
            "title": "Micropile Ready for Dispatch Report",
            "columns": ["Pipe Diameter", "Pipe Length", "Total Approved", "Dispatched", "Ready Qty"],
            "rows": [[r.pipe_diameter, r.pipe_length, r.accepted_qty, r.dispatched_qty, r.pending_qty] for r in rows],
        }

    if rt == "dispatch":
        q = _f_date(db.query(MPDispatch), MPDispatch.dispatch_date)
        rows = _f_size(q.order_by(MPDispatch.dispatch_date.desc()).all())
        return {
            "title": "Micropile Dispatch Report",
            "columns": ["Date", "Customer", "PO Number", "Product", "Dia", "Length", "Dispatched Qty", "Pending After", "Vehicle", "Transporter", "Challan"],
            "rows": [[str(r.dispatch_date), r.customer_name, r.customer_po_number, r.product_name, r.pipe_diameter, r.pipe_length, r.dispatch_qty, r.pending_qty, r.vehicle_number, r.transporter_name, r.challan_number] for r in rows],
        }

    if rt == "finished_goods":
        rows = _f_size(db.query(MPStageStock).filter(MPStageStock.stage == "ready_dispatch").all())
        return {
            "title": "Micropile Finished Goods Stock Report",
            "columns": ["Pipe Diameter", "Pipe Length", "Painting Approved", "Dispatched", "Available Stock"],
            "rows": [[r.pipe_diameter, r.pipe_length, r.accepted_qty, r.dispatched_qty, r.pending_qty] for r in rows],
        }

    raise HTTPException(status_code=404, detail=f"Unknown Micropile report type '{report_type}'.")


@router.get("/reports/{report_type}")
def get_report(
    report_type: str,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    machine_id: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    shift_id: Optional[int] = Query(default=None),
    pipe_size: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return _build_report(report_type, db, date_from, date_to, machine_id, employee_id, shift_id, pipe_size)


@router.get("/reports/{report_type}/export/excel")
def export_report_excel(
    report_type: str,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    machine_id: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    shift_id: Optional[int] = Query(default=None),
    pipe_size: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    report = _build_report(report_type, db, date_from, date_to, machine_id, employee_id, shift_id, pipe_size)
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

    return make_excel_response(wb, f"micropile_{report_type}_report.xlsx")
