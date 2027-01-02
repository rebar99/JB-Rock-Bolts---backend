"""
HR Department – FastAPI Router
Endpoints: /api/hr/...
"""
import calendar
import os
import re
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import (
    HRAttendance,
    HRAttendanceChangeRequest,
    HRAttendanceClose,
    HRAttendanceTrackedEmployee,
    HRBirthdayDisplaySetting,
    HREmployee,
    HREmployeeCategory,
    HREmployeeLeaveAccount,
    HRESIDetail,
    HRGroup,
    HRLeaveTransaction,
    HRLocation,
    HRPFDetail,
    HRSalary,
    HRSalaryAudit,
    HRSalaryConfig,
    SystemLog,
    User,
)
from app.services import hr_leave
from app.routers.upload_helpers import delete_uploaded_file, make_excel_response, read_upload_bytes, save_upload_bytes, style_header_row
from app.utils.auth import get_current_user, application_role, get_hr_department, require_super_admin, user_hr_department_access, user_hr_allowed_depts
from app import notifications

router = APIRouter(prefix="/api/hr", tags=["HR Department"])

# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

VALID_STATUSES = {"P", "A", "H", "HD", "HOL", "HP", "L", "PL", "CL", "CCL", "UL", "WO", "TR"}

DEFAULT_SALARY_CONFIG = [
    ("working_days_per_month", "26", "Working days considered for full salary calculation"),
    ("half_day_factor", "0.5", "Half-day counts as this fraction of a full day"),
    ("overtime_rate_per_hour", "0", "Overtime rate per hour (Rs.)"),
    ("ot_hours_divisor", "12", "OT hours divisor per day (daily working hours base, default 12)"),
    ("pf_percentage", "12", "PF % of Basic Salary"),
    ("esi_percentage", "0.75", "ESI % of Gross Salary (applied only if gross <= 21000)"),
    ("hra_percentage", "40", "HRA % of Basic Salary"),
    ("conveyance_allowance", "1600", "Monthly Conveyance Allowance (Rs.)"),
    ("medical_allowance", "1250", "Monthly Medical Allowance (Rs.)"),
    ("travel_allowance_rate", "0", "Travel Allowance per travel day (Rs.)"),
    ("tds_percentage", "0", "TDS % of Gross Salary"),
]


def _ensure_salary_config(db: Session, dept: str = "head_office"):
    for key, val, desc in DEFAULT_SALARY_CONFIG:
        exists = db.query(HRSalaryConfig).filter(
            HRSalaryConfig.config_key == key,
            HRSalaryConfig.hr_department == dept,
        ).first()
        if not exists:
            db.add(HRSalaryConfig(config_key=key, config_value=val, description=desc, hr_department=dept))
    db.commit()


def _get_config(db: Session, dept: str = "head_office") -> dict:
    eff_dept = "head_office" if dept == "all" else dept
    _ensure_salary_config(db, eff_dept)
    rows = db.query(HRSalaryConfig).filter(HRSalaryConfig.hr_department == eff_dept).all()
    return {r.config_key: r.config_value for r in rows}


def _hr_log_workspace(dept: str = "head_office") -> str:
    return "HR - Site" if dept == "site" else "HR - Head Office"


DEFAULT_EMPLOYEE_CATEGORIES = [
    ("head_office", "Rebar Employee", 1),
    ("site", "Site Employee", 2),
]


def _ensure_employee_categories(db: Session) -> None:
    existing = db.query(HREmployeeCategory.code).all()
    existing_codes = {r[0] for r in existing}
    if not existing_codes:
        for code, name, order in DEFAULT_EMPLOYEE_CATEGORIES:
            db.add(HREmployeeCategory(code=code, name=name, display_order=order, is_active=True))
        db.commit()


class EmployeeCategoryCreate(BaseModel):
    name: str


class EmployeeCategoryUpdate(BaseModel):
    name: str


def _slugify_category_code(name: str, existing_codes: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or "category"
    base = base[:24]
    code = base
    idx = 2
    while code in existing_codes:
        suffix = f"_{idx}"
        code = f"{base[:30 - len(suffix)]}{suffix}"
        idx += 1
    return code


@router.get("/categories")
def list_employee_categories(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _ensure_employee_categories(db)
    cats = (
        db.query(HREmployeeCategory)
        .filter(HREmployeeCategory.is_active == True)
        .order_by(HREmployeeCategory.display_order.asc(), HREmployeeCategory.id.asc())
        .all()
    )
    counts = dict(
        db.query(HREmployee.hr_department, func.count(HREmployee.id))
        .group_by(HREmployee.hr_department)
        .all()
    )
    return [
        {
            "id": c.id,
            "code": c.code,
            "name": c.name,
            "display_order": c.display_order,
            "employee_count": int(counts.get(c.code, 0) or 0),
        }
        for c in cats
    ]


@router.post("/categories")
def create_employee_category(
    payload: EmployeeCategoryCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    _ensure_employee_categories(db)
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(400, "Category name is required.")
    dup = (
        db.query(HREmployeeCategory)
        .filter(func.lower(HREmployeeCategory.name) == name.lower())
        .first()
    )
    if dup:
        raise HTTPException(400, f"Category '{name}' already exists.")
    existing_codes = {r[0] for r in db.query(HREmployeeCategory.code).all()}
    code = _slugify_category_code(name, existing_codes)
    max_order = db.query(func.max(HREmployeeCategory.display_order)).scalar() or 0
    cat = HREmployeeCategory(
        code=code,
        name=name,
        display_order=int(max_order) + 1,
        is_active=True,
        created_by=current_user.name,
    )
    db.add(cat)
    db.commit()
    db.refresh(cat)
    _ensure_salary_config(db, code)
    try:
        log = SystemLog(
            action="Category Created",
            entity_type="HREmployee",
            entity_name=cat.name,
            details=f"Employee category '{cat.name}' ({cat.code}) added by {current_user.name}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"id": cat.id, "code": cat.code, "name": cat.name, "display_order": cat.display_order, "employee_count": 0}


@router.put("/categories/{cat_id}")
def update_employee_category(
    cat_id: int,
    payload: EmployeeCategoryUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    cat = db.get(HREmployeeCategory, cat_id)
    if not cat:
        raise HTTPException(404, "Category not found.")
    new_name = (payload.name or "").strip()
    if not new_name:
        raise HTTPException(400, "Category name is required.")
    dup = (
        db.query(HREmployeeCategory)
        .filter(func.lower(HREmployeeCategory.name) == new_name.lower(), HREmployeeCategory.id != cat_id)
        .first()
    )
    if dup:
        raise HTTPException(400, f"Category '{new_name}' already exists.")
    old_name = cat.name
    cat.name = new_name
    db.commit()
    db.refresh(cat)
    try:
        log = SystemLog(
            action="Category Renamed",
            entity_type="HREmployee",
            entity_name=cat.name,
            details=f"Employee category '{old_name}' renamed to '{cat.name}' by {current_user.name}.",
            changed_fields=f"Name: {old_name} → {cat.name}",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"id": cat.id, "code": cat.code, "name": cat.name, "display_order": cat.display_order}


@router.delete("/categories/{cat_id}")
def delete_employee_category(
    cat_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    cat = db.get(HREmployeeCategory, cat_id)
    if not cat:
        raise HTTPException(404, "Category not found.")
    total_cats = db.query(func.count(HREmployeeCategory.id)).filter(HREmployeeCategory.is_active == True).scalar() or 0
    if total_cats <= 1:
        raise HTTPException(400, "At least one employee category must remain.")
    emp_count = db.query(func.count(HREmployee.id)).filter(HREmployee.hr_department == cat.code).scalar() or 0
    if emp_count > 0:
        raise HTTPException(400, f"Cannot delete '{cat.name}' because {emp_count} employee(s) exist in this category.")
    cat_name = cat.name
    db.delete(cat)
    db.commit()
    try:
        log = SystemLog(
            action="Category Deleted",
            entity_type="HREmployee",
            entity_name=cat_name,
            details=f"Employee category '{cat_name}' deleted by {current_user.name}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"success": True}


ATTENDANCE_AUTO_LOCK_HOURS = 48


def _is_attendance_locked(rec: Optional[HRAttendance]) -> bool:
    if not rec:
        return False
    if getattr(rec, "is_locked", False):
        return True
    # Timer always starts from when attendance was FIRST marked (created_at), never resets on edit
    ref_dt = getattr(rec, "created_at", None) or getattr(rec, "updated_at", None)
    if not ref_dt:
        return False
    if ref_dt.tzinfo is not None:
        ref_dt = ref_dt.replace(tzinfo=None)
    return (datetime.utcnow() - ref_dt).total_seconds() >= ATTENDANCE_AUTO_LOCK_HOURS * 3600


def _month_auto_lock_info(db: Session, month: int, year: int, depts: list[str]) -> dict:
    """Compute auto-lock status and remaining countdown for a past month based on earliest mark time (created_at)."""
    today = date.today()
    if (year, month) >= (today.year, today.month) or not depts:
        return {"is_auto_locked": False, "auto_lock_at": None, "remaining_seconds": None}
    rows = (
        db.query(HRAttendance.created_at, HRAttendance.updated_at, HRAttendance.is_locked)
        .join(HREmployee, HREmployee.id == HRAttendance.employee_id)
        .filter(
            HREmployee.hr_department.in_(depts),
            HRAttendance.month == month,
            HRAttendance.year == year,
        )
        .all()
    )
    if not rows:
        return {"is_auto_locked": False, "auto_lock_at": None, "remaining_seconds": None}
    now = datetime.utcnow()
    threshold_sec = ATTENDANCE_AUTO_LOCK_HOURS * 3600
    latest_lock_dt = None
    for created_at, updated_at, is_locked in rows:
        if is_locked:
            continue
        ref_dt = created_at or updated_at
        if not ref_dt:
            return {"is_auto_locked": False, "auto_lock_at": None, "remaining_seconds": None}
        if ref_dt.tzinfo is not None:
            ref_dt = ref_dt.replace(tzinfo=None)
        lock_dt = ref_dt + timedelta(seconds=threshold_sec)
        if lock_dt > now:
            if latest_lock_dt is None or lock_dt > latest_lock_dt:
                latest_lock_dt = lock_dt
    if latest_lock_dt is None:
        return {"is_auto_locked": True, "auto_lock_at": None, "remaining_seconds": 0}
    remaining = max(0, int((latest_lock_dt - now).total_seconds()))
    return {
        "is_auto_locked": False,
        "auto_lock_at": latest_lock_dt.isoformat() + "Z",
        "remaining_seconds": remaining,
    }


def _is_month_auto_locked(db: Session, month: int, year: int, depts: list[str]) -> bool:
    """Return True when a past month has attendance records and all of them are locked (>48h since first mark)."""
    return bool(_month_auto_lock_info(db, month, year, depts)["is_auto_locked"])


def _target_depts(db: Session, user: User, dept: str) -> list[str]:
    if dept == "all":
        return user_hr_allowed_depts(user, db)[1]
    return [dept]


def _get_dept_employee(db: Session, emp_id: int, dept: str, user: Optional[User] = None) -> HREmployee:
    emp = db.get(HREmployee, emp_id)
    emp_dept = (emp.hr_department or "head_office") if emp else None
    if not emp:
        raise HTTPException(404, "Employee not found")
    if dept == "all":
        allowed = user_hr_allowed_depts(user, db)[1] if user else None
        if allowed is not None and emp_dept not in allowed:
            raise HTTPException(404, "Employee not found")
    elif emp_dept != dept:
        raise HTTPException(404, "Employee not found")
    return emp


def _category_rank_map(db: Session) -> dict[str, int]:
    _ensure_employee_categories(db)
    cats = (
        db.query(HREmployeeCategory)
        .filter(HREmployeeCategory.is_active == True)
        .order_by(HREmployeeCategory.display_order.asc(), HREmployeeCategory.id.asc())
        .all()
    )
    return {c.code: idx for idx, c in enumerate(cats)}


def _get_dept_salary(db: Session, sal_id: int, dept: str) -> HRSalary:
    s = db.get(HRSalary, sal_id)
    if not s:
        raise HTTPException(404, "Salary record not found")
    emp = s.employee or db.get(HREmployee, s.employee_id)
    if not emp or (dept != "all" and (emp.hr_department or "head_office") != dept):
        raise HTTPException(404, "Salary record not found")
    return s


def _next_employee_code(db: Session, dept: str = "head_office") -> str:
    last = (
        db.query(HREmployee.employee_code)
        .filter(HREmployee.hr_department == dept)
        .order_by(HREmployee.id.desc())
        .first()
    )
    if not last:
        return "EC-001"
    try:
        num = int(last[0].split("-")[-1])
        return f"EC-{num + 1:03d}"
    except Exception:
        count = db.query(func.count(HREmployee.id)).filter(HREmployee.hr_department == dept).scalar() or 0
        return f"EC-{count + 1:03d}"


def _mask_aadhaar(val):
    if not val or len(val) < 4:
        return val
    return "XXXX-XXXX-" + val[-4:]


def _mask_pan(val):
    if not val or len(val) < 10:
        return val
    return val[:2] + "***" + val[5:]


def _employee_to_dict(emp: HREmployee, detail: bool = False) -> dict:
    today = date.today()
    age = None
    if emp.date_of_birth:
        age = today.year - emp.date_of_birth.year - (
            (today.month, today.day) < (emp.date_of_birth.month, emp.date_of_birth.day)
        )
    experience = None
    if emp.date_of_joining:
        delta_months = (today.year - emp.date_of_joining.year) * 12 + (
            today.month - emp.date_of_joining.month
        )
        years, months = divmod(max(0, delta_months), 12)
        if years and months:
            experience = f"{years} yr {months} mo"
        elif years:
            experience = f"{years} yr"
        else:
            experience = f"{months} mo"

    acc_num = emp.bank_account_number
    masked_acc = ("XXXX" + acc_num[-4:]) if acc_num and len(acc_num) >= 4 else acc_num

    return {
        "id": emp.id,
        "display_order": getattr(emp, "display_order", 0) or 0,
        "employee_code": emp.employee_code,
        "group_name": getattr(emp, "group_name", None),
        "name": emp.name,
        "designation": emp.designation,
        "father_name": emp.father_name,
        "gender": emp.gender,
        "marital_status": emp.marital_status,
        "email": emp.email,
        "date_of_birth": emp.date_of_birth.isoformat() if emp.date_of_birth else None,
        "age": age,
        "mobile": emp.mobile,
        "address": emp.address,
        "date_of_joining": emp.date_of_joining.isoformat() if emp.date_of_joining else None,
        "experience": experience,
        "starting_salary": float(emp.starting_salary or 0),
        "present_salary": float(emp.present_salary or 0),
        "location": emp.location,
        "weekly_off_day": getattr(emp, "weekly_off_day", None) or "Sunday",
        "qualification": emp.qualification,
        "qualification_doc_url": emp.qualification_doc_url if detail else None,
        "aadhaar_number": emp.aadhaar_number if detail else _mask_aadhaar(emp.aadhaar_number),
        "pan_number": emp.pan_number if detail else _mask_pan(emp.pan_number),
        "bank_account_holder": emp.bank_account_holder,
        "bank_name": emp.bank_name,
        "bank_account_number": emp.bank_account_number if detail else masked_acc,
        "bank_ifsc": emp.bank_ifsc,
        "bank_branch": emp.bank_branch,
        "profile_image_url": emp.profile_image_url,
        "aadhaar_doc_url": emp.aadhaar_doc_url if detail else None,
        "pan_doc_url": emp.pan_doc_url if detail else None,
        "bank_doc_url": emp.bank_doc_url if detail else None,
        "is_active": emp.is_active,
        "inactive_date": emp.inactive_date.isoformat() if getattr(emp, "inactive_date", None) else None,
        "created_by": emp.created_by,
        "updated_by": emp.updated_by,
        "created_at": emp.created_at.isoformat() if emp.created_at else None,
        "updated_at": emp.updated_at.isoformat() if emp.updated_at else None,
        "last_opened_by": getattr(emp, "last_opened_by", None),
        "last_opened_at": getattr(emp, "last_opened_at", None).isoformat() if getattr(emp, "last_opened_at", None) else None,
    }


# ─────────────────────────────────────────────
# Pydantic Schemas
# ─────────────────────────────────────────────

class EmployeeCreate(BaseModel):
    employee_code: Optional[str] = None
    group_name: Optional[str] = None
    name: str
    designation: Optional[str] = None
    father_name: Optional[str] = None
    gender: Optional[str] = None
    marital_status: Optional[str] = None
    email: Optional[str] = None
    date_of_birth: Optional[date] = None
    mobile: Optional[str] = None
    address: Optional[str] = None
    date_of_joining: Optional[date] = None
    starting_salary: Optional[float] = 0
    present_salary: Optional[float] = 0
    location: Optional[str] = None
    weekly_off_day: Optional[str] = "Sunday"
    qualification: Optional[str] = None
    qualification_doc_url: Optional[str] = None
    aadhaar_number: Optional[str] = None
    pan_number: Optional[str] = None
    bank_account_holder: Optional[str] = None
    bank_name: Optional[str] = None
    bank_account_number: Optional[str] = None
    bank_ifsc: Optional[str] = None
    bank_branch: Optional[str] = None


class EmployeeUpdate(EmployeeCreate):
    name: Optional[str] = None


class EmployeeReorderPayload(BaseModel):
    employee_ids: List[int]


class HRGroupPayload(BaseModel):
    name: str


class HRLocationPayload(BaseModel):
    name: str


class AttendanceMark(BaseModel):
    employee_id: int
    attendance_date: date
    status: str
    leave_duration: Optional[float] = None


class BulkAttendanceMark(BaseModel):
    records: List[AttendanceMark]


class AttendanceCloseRequest(BaseModel):
    month: int
    year: int
    notes: Optional[str] = None


class SalaryGenerateRequest(BaseModel):
    employee_id: int
    month: int
    year: int
    overtime_amount: Optional[float] = 0
    allowances: Optional[float] = 0
    bonus: Optional[float] = 0
    advance_deduction: Optional[float] = 0
    pf_deduction: Optional[float] = None
    esi_deduction: Optional[float] = None
    tds_deduction: Optional[float] = None
    other_deductions: Optional[float] = 0
    travel_allowance_amount: Optional[float] = 0
    hra_amount: Optional[float] = None
    conveyance_amount: Optional[float] = None
    medical_amount: Optional[float] = None
    remarks: Optional[str] = None


class SalaryUpdateRequest(BaseModel):
    overtime_amount: Optional[float] = None
    travel_allowance_amount: Optional[float] = None
    allowances: Optional[float] = None
    bonus: Optional[float] = None
    advance_deduction: Optional[float] = None
    pf_deduction: Optional[float] = None
    esi_deduction: Optional[float] = None
    tds_deduction: Optional[float] = None
    other_deductions: Optional[float] = None
    basic_amount: Optional[float] = None
    hra_amount: Optional[float] = None
    conveyance_amount: Optional[float] = None
    medical_amount: Optional[float] = None
    remarks: Optional[str] = None


class MarkPaidRequest(BaseModel):
    payment_date: date
    payment_mode: str
    transaction_ref: Optional[str] = None
    remarks: Optional[str] = None


class SalaryConfigUpdate(BaseModel):
    configs: dict


class ToggleStatusRequest(BaseModel):
    inactive_date: Optional[date] = None


# ─────────────────────────────────────────────
# Dashboard
# ─────────────────────────────────────────────

@router.get("/dashboard")
def hr_dashboard(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    day: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = date.today()
    sel_month = month or today.month
    sel_year = year or today.year
    days_in_sel_month = calendar.monthrange(sel_year, sel_month)[1]
    is_current_month_flag = (sel_month == today.month and sel_year == today.year)
    if day is not None and day > 0:
        sel_day = min(day, days_in_sel_month)
        target_date = date(sel_year, sel_month, sel_day)
    elif day == 0:
        sel_day = None
        target_date = None
    elif is_current_month_flag:
        sel_day = today.day
        target_date = today
    else:
        sel_day = None
        target_date = None

    _ensure_employee_categories(db)
    allowed_depts = [
        c.code
        for c in db.query(HREmployeeCategory)
        .filter(HREmployeeCategory.is_active == True)
        .order_by(HREmployeeCategory.display_order.asc(), HREmployeeCategory.id.asc())
        .all()
    ] or ["head_office", "site"]
    dept = allowed_depts[0]

    MONTH_NAMES = [
        "", "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December"
    ]

    total_emp = db.query(func.count(HREmployee.id)).filter(HREmployee.hr_department.in_(allowed_depts)).scalar() or 0
    active_emp = db.query(func.count(HREmployee.id)).filter(HREmployee.hr_department.in_(allowed_depts), HREmployee.is_active == True).scalar() or 0

    pf_count = db.query(func.count(HRPFDetail.id)).join(
        HREmployee, HRPFDetail.employee_id == HREmployee.id
    ).filter(HREmployee.hr_department.in_(allowed_depts)).scalar() or 0
    pf_applicable_count = db.query(func.count(HRPFDetail.id)).join(
        HREmployee, HRPFDetail.employee_id == HREmployee.id
    ).filter(HREmployee.hr_department.in_(allowed_depts), HRPFDetail.pf_applicable == True).scalar() or 0

    esi_count = db.query(func.count(HRESIDetail.id)).join(
        HREmployee, HRESIDetail.employee_id == HREmployee.id
    ).filter(HREmployee.hr_department.in_(allowed_depts)).scalar() or 0
    esi_applicable_count = db.query(func.count(HRESIDetail.id)).join(
        HREmployee, HRESIDetail.employee_id == HREmployee.id
    ).filter(HREmployee.hr_department.in_(allowed_depts), HRESIDetail.esi_applicable == True).scalar() or 0

    PRESENT_STATUSES = ["P", "TR", "WO", "HOL", "CL"]
    LEAVE_STATUSES = ["A", "H", "HD", "HP", "L", "PL", "CCL", "UL"]

    # Selected day (or today's) live attendance
    att_date_for_count = target_date or today
    present_today = db.query(func.count(func.distinct(HRAttendance.employee_id))).join(
        HREmployee, HRAttendance.employee_id == HREmployee.id
    ).filter(
        HREmployee.hr_department.in_(allowed_depts),
        HRAttendance.attendance_date == att_date_for_count, HRAttendance.status.in_(PRESENT_STATUSES),
    ).scalar() or 0

    leave_today = db.query(func.count(func.distinct(HRAttendance.employee_id))).join(
        HREmployee, HRAttendance.employee_id == HREmployee.id
    ).filter(
        HREmployee.hr_department.in_(allowed_depts),
        HRAttendance.attendance_date == att_date_for_count, HRAttendance.status.in_(LEAVE_STATUSES),
    ).scalar() or 0

    # Selected month attendance close status
    att_close = db.query(HRAttendanceClose).filter(
        HRAttendanceClose.hr_department.in_(allowed_depts),
        HRAttendanceClose.month == sel_month, HRAttendanceClose.year == sel_year,
        HRAttendanceClose.is_closed == True,
    ).first()
    is_attendance_closed = bool(att_close and att_close.is_closed) or _is_month_auto_locked(db, sel_month, sel_year, allowed_depts)

    employees_present_in_month = db.query(func.count(func.distinct(HRAttendance.employee_id))).join(
        HREmployee, HRAttendance.employee_id == HREmployee.id
    ).filter(
        HREmployee.hr_department.in_(allowed_depts),
        HRAttendance.month == sel_month, HRAttendance.year == sel_year, HRAttendance.status.in_(PRESENT_STATUSES),
    ).scalar() or 0

    employees_on_leave_in_month = db.query(func.count(func.distinct(HRAttendance.employee_id))).join(
        HREmployee, HRAttendance.employee_id == HREmployee.id
    ).filter(
        HREmployee.hr_department.in_(allowed_depts),
        HRAttendance.month == sel_month, HRAttendance.year == sel_year, HRAttendance.status.in_(LEAVE_STATUSES),
    ).scalar() or 0

    # Detailed lists for clickable dashboard cards
    emp_map = {
        e.id: e
        for e in db.query(HREmployee).filter(HREmployee.hr_department.in_(allowed_depts)).order_by(HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    }

    present_details = []
    leave_details = []

    if target_date is not None:
        today_att = db.query(HRAttendance).join(HREmployee, HRAttendance.employee_id == HREmployee.id).filter(HREmployee.hr_department.in_(allowed_depts), HRAttendance.attendance_date == target_date).all()
        for rec in today_att:
            e = emp_map.get(rec.employee_id)
            if not e:
                continue
            item = {
                "employee_id": e.id,
                "employee_code": e.employee_code,
                "name": e.name,
                "designation": e.designation or "—",
                "location": e.location or "—",
                "group_name": getattr(e, "group_name", None) or "—",
                "status": rec.status,
            }
            if rec.status in PRESENT_STATUSES:
                present_details.append(item)
            elif rec.status in LEAVE_STATUSES:
                leave_details.append(item)
    else:
        month_att = db.query(HRAttendance).join(HREmployee, HRAttendance.employee_id == HREmployee.id).filter(
            HREmployee.hr_department.in_(allowed_depts),
            HRAttendance.month == sel_month,
            HRAttendance.year == sel_year,
            HRAttendance.status.in_(PRESENT_STATUSES + LEAVE_STATUSES),
        ).all()
        p_map = {}
        l_map = {}
        for rec in month_att:
            eid = rec.employee_id
            st = rec.status
            if st in PRESENT_STATUSES:
                entry = p_map.setdefault(eid, {"present_days": 0, "wo_days": 0, "hol_days": 0, "cl_days": 0})
                if st in ("P", "TR"):
                    entry["present_days"] += 1
                elif st == "WO":
                    entry["wo_days"] += 1
                elif st == "HOL":
                    entry["hol_days"] += 1
                elif st == "CL":
                    entry["cl_days"] += 1
            elif st in LEAVE_STATUSES:
                entry = l_map.setdefault(eid, {"absent_days": 0, "half_ded_days": 0, "half_noded_days": 0, "pl_days": 0, "ul_days": 0})
                if st == "A":
                    entry["absent_days"] += 1
                elif st == "H":
                    entry["half_ded_days"] += 1
                elif st in ("HD", "HP"):
                    entry["half_noded_days"] += 1
                elif st in ("PL", "L"):
                    entry["pl_days"] += 1
                elif st == "UL":
                    entry["ul_days"] += 1

        for eid, e in emp_map.items():
            if eid in p_map:
                c = p_map[eid]
                present_details.append({
                    "employee_id": e.id,
                    "employee_code": e.employee_code,
                    "name": e.name,
                    "designation": e.designation or "—",
                    "location": e.location or "—",
                    "group_name": getattr(e, "group_name", None) or "—",
                    **c,
                    "days": c["present_days"] + c["wo_days"] + c["hol_days"] + c["cl_days"],
                })
            if eid in l_map:
                c = l_map[eid]
                leave_details.append({
                    "employee_id": e.id,
                    "employee_code": e.employee_code,
                    "name": e.name,
                    "designation": e.designation or "—",
                    "location": e.location or "—",
                    "group_name": getattr(e, "group_name", None) or "—",
                    **c,
                    "days": c["absent_days"] + c["half_ded_days"] + c["half_noded_days"] + c["pl_days"] + c["ul_days"],
                })

    # Selected month salaries
    month_salaries = db.query(HRSalary).join(HREmployee, HRSalary.employee_id == HREmployee.id).filter(
        HREmployee.hr_department.in_(allowed_depts),
        HRSalary.month == sel_month, HRSalary.year == sel_year,
    ).all()

    monthly_total = sum(float(s.net_salary or 0) for s in month_salaries)
    salary_paid = sum(float(s.net_salary or 0) for s in month_salaries if s.payment_status == "Paid")
    salary_pending = sum(float(s.net_salary or 0) for s in month_salaries if s.payment_status in ("Pending", "Approved"))
    salary_on_hold = sum(float(s.net_salary or 0) for s in month_salaries if s.payment_status == "On Hold")

    paid_days_map = _build_salary_paid_days_map(month_salaries, db, dept=dept)
    salaries_list = []
    for s in month_salaries:
        salaries_list.append({
            "id": s.id,
            "employee_id": s.employee_id,
            "employee_name": s.employee.name if s.employee else "Unknown",
            "employee_code": s.employee.employee_code if s.employee else "",
            "designation": s.employee.designation if s.employee else "",
            "location": s.employee.location if s.employee else "",
            "present_days": float(s.present_days or 0),
            "total_paid_days": paid_days_map.get(s.id, float(s.present_days or 0)),
            "basic_salary": float(s.basic_salary or 0),
            "total_deductions": float(s.total_deductions or 0),
            "net_salary": float(s.net_salary or 0),
            "payment_status": s.payment_status,
            "payment_date": s.payment_date.isoformat() if s.payment_date else None,
            "payment_mode": s.payment_mode or "",
        })

    # Historical monthly summary (all months that have salary or attendance records)
    months_seen = set()
    sal_months = db.query(HRSalary.year, HRSalary.month).join(HREmployee, HRSalary.employee_id == HREmployee.id).filter(HREmployee.hr_department.in_(allowed_depts)).distinct().all()
    for y, m in sal_months:
        months_seen.add((y, m))
    att_months = db.query(HRAttendanceClose.year, HRAttendanceClose.month).filter(HRAttendanceClose.hr_department.in_(allowed_depts)).distinct().all()
    for y, m in att_months:
        months_seen.add((y, m))
    months_seen.add((today.year, today.month))

    sorted_months = sorted(list(months_seen), key=lambda x: (x[0], x[1]), reverse=True)
    history_records = []
    for y, m in sorted_months:
        m_sals = db.query(HRSalary).join(HREmployee, HRSalary.employee_id == HREmployee.id).filter(HREmployee.hr_department.in_(allowed_depts), HRSalary.month == m, HRSalary.year == y).all()
        m_close = db.query(HRAttendanceClose).filter(HRAttendanceClose.hr_department.in_(allowed_depts), HRAttendanceClose.month == m, HRAttendanceClose.year == y, HRAttendanceClose.is_closed == True).first()
        m_total = sum(float(s.net_salary or 0) for s in m_sals)
        m_paid = sum(float(s.net_salary or 0) for s in m_sals if s.payment_status == "Paid")
        m_pending = sum(float(s.net_salary or 0) for s in m_sals if s.payment_status in ("Pending", "Approved"))
        history_records.append({
            "year": y,
            "month": m,
            "month_name": MONTH_NAMES[m],
            "total_employees": len(m_sals),
            "total_payout": m_total,
            "salary_paid": m_paid,
            "salary_pending": m_pending,
            "is_attendance_closed": bool(m_close and m_close.is_closed) or _is_month_auto_locked(db, m, y, allowed_depts),
            "closed_by": m_close.closed_by if m_close and m_close.is_closed else ("Auto-locked (48 hrs)" if _is_month_auto_locked(db, m, y, allowed_depts) else None),
            "salaries_count": len(m_sals),
        })

    # Month calendar summary (Total Days, Sundays/Week Offs, Holidays, Expected Working Days)
    sundays_in_month = sum(
        1 for d in range(1, days_in_sel_month + 1)
        if date(sel_year, sel_month, d).weekday() == 6
    )
    hol_dates = {
        rec.attendance_date
        for rec in db.query(HRAttendance.attendance_date).join(HREmployee, HRAttendance.employee_id == HREmployee.id).filter(
            HREmployee.hr_department.in_(allowed_depts),
            HRAttendance.month == sel_month,
            HRAttendance.year == sel_year,
            HRAttendance.status == "HOL",
        ).all()
        if rec.attendance_date
    }
    holidays_in_month = len(hol_dates)
    non_sunday_holidays = len([d for d in hol_dates if d.weekday() != 6])
    expected_working_days = max(0, days_in_sel_month - sundays_in_month - non_sunday_holidays)

    # Today's Birthdays (strictly filtered to Super Admin selected employees)
    bday_rows = (
        db.query(HREmployee)
        .join(HRBirthdayDisplaySetting, HRBirthdayDisplaySetting.employee_id == HREmployee.id)
        .filter(HREmployee.date_of_birth != None)
        .order_by(HREmployee.name.asc())
        .all()
    )
    today_birthdays = [
        {
            "employee_id": e.id,
            "name": e.name,
            "employee_code": e.employee_code or "",
            "designation": e.designation or "",
            "date_of_birth": e.date_of_birth.isoformat(),
            "birthday_label": f"{e.date_of_birth.day} {MONTH_NAMES[e.date_of_birth.month]}",
            "profile_image_url": e.profile_image_url,
        }
        for e in bday_rows
        if e.date_of_birth.month == today.month and e.date_of_birth.day == today.day
    ]

    return {
        "selected_period": {
            "day": sel_day,
            "month": sel_month,
            "year": sel_year,
            "month_name": MONTH_NAMES[sel_month],
            "date": target_date.isoformat() if target_date else None,
            "is_current_month": (sel_month == today.month and sel_year == today.year),
            "is_today": (target_date == today) if target_date else False,
        },
        "month_summary": {
            "days_in_month": days_in_sel_month,
            "week_offs": sundays_in_month,
            "holidays": holidays_in_month,
            "expected_working_days": expected_working_days,
        },
        "total_employees": total_emp,
        "active_employees": active_emp,
        "pf_count": pf_count,
        "pf_applicable_count": pf_applicable_count,
        "esi_count": esi_count,
        "esi_applicable_count": esi_applicable_count,
        "present_today": present_today,
        "on_leave_today": leave_today,
        "employees_present_in_month": employees_present_in_month,
        "employees_on_leave_in_month": employees_on_leave_in_month,
        "present_details": present_details,
        "leave_details": leave_details,
        "is_attendance_closed": is_attendance_closed,
        "attendance_closed_by": att_close.closed_by if att_close and att_close.is_closed else None,
        "attendance_closed_at": att_close.closed_at.isoformat() if att_close and att_close.closed_at else None,
        "monthly_salary_total": monthly_total,
        "salary_paid": salary_paid,
        "salary_pending": salary_pending,
        "salary_on_hold": salary_on_hold,
        "salaries_count": len(month_salaries),
        "salaries": salaries_list,
        "monthly_history": history_records,
        "today_birthdays": today_birthdays,
    }


# ─────────────────────────────────────────────
# Employees
# ─────────────────────────────────────────────

def _require_hr_admin(current_user: User, db: Session):
    is_admin = bool(
        getattr(current_user, "is_super_admin", False)
        or application_role(current_user, db, "hr") == "admin"
    )
    if not is_admin:
        raise HTTPException(403, "Only HR Admin or Super Admin can perform this action.")


def _require_hr_master_manager(current_user: User, db: Session):
    allowed = bool(
        getattr(current_user, "is_super_admin", False)
        or getattr(current_user, "hr_can_manage_masters", False)
    )
    if not allowed:
        raise HTTPException(403, "You do not have permission to manage Group Names and Locations.")


@router.get("/groups")
def list_hr_groups(db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    target_depts = _target_depts(db, current_user, dept)
    grp_q = db.query(HRGroup).filter(HRGroup.hr_department.in_(target_depts))
    cnt_q = db.query(func.lower(func.trim(HREmployee.group_name)), func.count(HREmployee.id)).filter(
        HREmployee.hr_department.in_(target_depts), HREmployee.group_name != None, HREmployee.group_name != ""
    )
    groups = grp_q.order_by(HRGroup.name.asc()).all()
    counts_rows = cnt_q.group_by(func.lower(func.trim(HREmployee.group_name))).all()
    count_map = {k: cnt for k, cnt in counts_rows if k}
    return [
        {
            "id": g.id,
            "name": g.name,
            "employee_count": count_map.get(g.name.strip().lower(), 0),
            "created_by": g.created_by,
            "created_at": g.created_at.isoformat() if g.created_at else None,
        }
        for g in groups
    ]


@router.post("/groups", status_code=201)
def create_hr_group(
    payload: HRGroupPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_master_manager(current_user, db)
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(400, "Group Name cannot be empty.")
    existing = db.query(HRGroup).filter(HRGroup.hr_department == dept, func.lower(func.trim(HRGroup.name)) == name.lower()).first()
    if existing:
        raise HTTPException(400, f"Group Name '{existing.name}' already exists.")
    grp = HRGroup(name=name, created_by=current_user.name, hr_department=dept)
    db.add(grp)
    db.commit()
    db.refresh(grp)
    try:
        log = SystemLog(
            action="HR Group Added",
            entity_type="HRGroup",
            entity_id=grp.id,
            entity_name=grp.name,
            details=f"Admin {current_user.name} added Group Name '{grp.name}'.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
    except Exception:
        pass
    return {"id": grp.id, "name": grp.name, "employee_count": 0, "created_by": grp.created_by}


@router.put("/groups/{group_id}")
def update_hr_group(
    group_id: int,
    payload: HRGroupPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_master_manager(current_user, db)
    grp = db.get(HRGroup, group_id)
    if not grp or (grp.hr_department or "head_office") != dept:
        raise HTTPException(404, "Group Name not found.")
    new_name = (payload.name or "").strip()
    if not new_name:
        raise HTTPException(400, "Group Name cannot be empty.")
    conflict = (
        db.query(HRGroup)
        .filter(HRGroup.hr_department == dept, HRGroup.id != grp.id, func.lower(func.trim(HRGroup.name)) == new_name.lower())
        .first()
    )
    if conflict:
        raise HTTPException(400, f"Group Name '{conflict.name}' already exists.")

    old_name = grp.name
    grp.name = new_name
    if old_name != new_name:
        db.query(HREmployee).filter(
            HREmployee.hr_department == dept,
            func.lower(func.trim(HREmployee.group_name)) == old_name.strip().lower()
        ).update({"group_name": new_name}, synchronize_session=False)
    db.commit()
    db.refresh(grp)
    try:
        log = SystemLog(
            action="HR Group Updated",
            entity_type="HRGroup",
            entity_id=grp.id,
            entity_name=grp.name,
            details=f"Admin {current_user.name} renamed Group Name '{old_name}' to '{new_name}'.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
    except Exception:
        pass
    emp_count = (
        db.query(func.count(HREmployee.id))
        .filter(HREmployee.hr_department == dept, func.lower(func.trim(HREmployee.group_name)) == new_name.lower())
        .scalar()
        or 0
    )
    return {"id": grp.id, "name": grp.name, "employee_count": emp_count, "created_by": grp.created_by}


@router.delete("/groups/{group_id}")
def delete_hr_group(
    group_id: int,
    force: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_master_manager(current_user, db)
    grp = db.get(HRGroup, group_id)
    if not grp or (grp.hr_department or "head_office") != dept:
        raise HTTPException(404, "Group Name not found.")
    old_name = grp.name
    assigned_q = db.query(HREmployee).filter(
        HREmployee.hr_department == dept,
        func.lower(func.trim(HREmployee.group_name)) == old_name.strip().lower()
    )
    assigned_count = assigned_q.count()
    if assigned_count > 0 and not force:
        raise HTTPException(
            400,
            f"Group Name '{old_name}' is currently assigned to {assigned_count} employee(s). Please confirm deletion to unassign it from those employees."
        )
    if assigned_count > 0 and force:
        assigned_q.update({"group_name": None}, synchronize_session=False)
    db.delete(grp)
    db.commit()
    try:
        log = SystemLog(
            action="HR Group Deleted",
            entity_type="HRGroup",
            entity_id=group_id,
            entity_name=old_name,
            details=f"Admin {current_user.name} deleted Group Name '{old_name}' (unassigned from {assigned_count} employee(s)).",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
    except Exception:
        pass
    return {"success": True, "deleted": old_name, "unassigned_count": assigned_count}


def _seed_hr_locations_if_empty(db: Session, dept: str = "head_office"):
    existing_count = db.query(func.count(HRLocation.id)).filter(HRLocation.hr_department == dept).scalar() or 0
    if existing_count == 0:
        emp_locs = (
            db.query(HREmployee.location)
            .filter(HREmployee.hr_department == dept, HREmployee.location != None, HREmployee.location != "")
            .distinct()
            .all()
        )
        seen = set()
        for (loc_val,) in emp_locs:
            clean = (loc_val or "").strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                db.add(HRLocation(name=clean, created_by="System", hr_department=dept))
        if seen:
            db.commit()


@router.get("/locations")
def list_hr_locations(db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    target_depts = _target_depts(db, current_user, dept)
    if dept != "all":
        _seed_hr_locations_if_empty(db, dept)
    loc_q = db.query(HRLocation).filter(HRLocation.hr_department.in_(target_depts))
    cnt_q = db.query(func.lower(func.trim(HREmployee.location)), func.count(HREmployee.id)).filter(
        HREmployee.hr_department.in_(target_depts), HREmployee.location != None, HREmployee.location != ""
    )
    locs = loc_q.order_by(HRLocation.name.asc()).all()
    counts_rows = cnt_q.group_by(func.lower(func.trim(HREmployee.location))).all()
    count_map = {k: cnt for k, cnt in counts_rows if k}
    return [
        {
            "id": loc.id,
            "name": loc.name,
            "employee_count": count_map.get(loc.name.strip().lower(), 0),
            "created_by": loc.created_by,
            "created_at": loc.created_at.isoformat() if loc.created_at else None,
        }
        for loc in locs
    ]


@router.post("/locations", status_code=201)
def create_hr_location(
    payload: HRLocationPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_master_manager(current_user, db)
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(400, "Location cannot be empty.")
    existing = db.query(HRLocation).filter(HRLocation.hr_department == dept, func.lower(func.trim(HRLocation.name)) == name.lower()).first()
    if existing:
        raise HTTPException(400, f"Location '{existing.name}' already exists.")
    loc = HRLocation(name=name, created_by=current_user.name, hr_department=dept)
    db.add(loc)
    db.commit()
    db.refresh(loc)
    try:
        log = SystemLog(
            action="HR Location Added",
            entity_type="HRLocation",
            entity_id=loc.id,
            entity_name=loc.name,
            details=f"Admin {current_user.name} added Location '{loc.name}'.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
    except Exception:
        pass
    return {"id": loc.id, "name": loc.name, "employee_count": 0, "created_by": loc.created_by}


@router.put("/locations/{location_id}")
def update_hr_location(
    location_id: int,
    payload: HRLocationPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_master_manager(current_user, db)
    loc = db.get(HRLocation, location_id)
    if not loc or (loc.hr_department or "head_office") != dept:
        raise HTTPException(404, "Location not found.")
    new_name = (payload.name or "").strip()
    if not new_name:
        raise HTTPException(400, "Location cannot be empty.")
    conflict = (
        db.query(HRLocation)
        .filter(HRLocation.hr_department == dept, HRLocation.id != loc.id, func.lower(func.trim(HRLocation.name)) == new_name.lower())
        .first()
    )
    if conflict:
        raise HTTPException(400, f"Location '{conflict.name}' already exists.")

    old_name = loc.name
    loc.name = new_name
    if old_name != new_name:
        db.query(HREmployee).filter(
            HREmployee.hr_department == dept,
            func.lower(func.trim(HREmployee.location)) == old_name.strip().lower()
        ).update({"location": new_name}, synchronize_session=False)
    db.commit()
    db.refresh(loc)
    try:
        log = SystemLog(
            action="HR Location Updated",
            entity_type="HRLocation",
            entity_id=loc.id,
            entity_name=loc.name,
            details=f"Admin {current_user.name} renamed Location '{old_name}' to '{new_name}'.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
    except Exception:
        pass
    emp_count = (
        db.query(func.count(HREmployee.id))
        .filter(HREmployee.hr_department == dept, func.lower(func.trim(HREmployee.location)) == new_name.lower())
        .scalar()
        or 0
    )
    return {"id": loc.id, "name": loc.name, "employee_count": emp_count, "created_by": loc.created_by}


@router.delete("/locations/{location_id}")
def delete_hr_location(
    location_id: int,
    force: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_master_manager(current_user, db)
    loc = db.get(HRLocation, location_id)
    if not loc or (loc.hr_department or "head_office") != dept:
        raise HTTPException(404, "Location not found.")
    old_name = loc.name
    assigned_q = db.query(HREmployee).filter(
        HREmployee.hr_department == dept,
        func.lower(func.trim(HREmployee.location)) == old_name.strip().lower()
    )
    assigned_count = assigned_q.count()
    if assigned_count > 0 and not force:
        raise HTTPException(
            400,
            f"Location '{old_name}' is currently assigned to {assigned_count} employee(s). Please confirm deletion to unassign it from those employees."
        )
    if assigned_count > 0 and force:
        assigned_q.update({"location": None}, synchronize_session=False)
    db.delete(loc)
    db.commit()
    try:
        log = SystemLog(
            action="HR Location Deleted",
            entity_type="HRLocation",
            entity_id=location_id,
            entity_name=old_name,
            details=f"Admin {current_user.name} deleted Location '{old_name}' (unassigned from {assigned_count} employee(s)).",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
    except Exception:
        pass
    return {"success": True, "deleted": old_name, "unassigned_count": assigned_count}


@router.get("/employees/meta/designations")
def get_designations(db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    target_depts = _target_depts(db, current_user, dept)
    rows = db.query(HREmployee.designation).filter(HREmployee.hr_department.in_(target_depts), HREmployee.designation != None).distinct().all()
    return sorted([r[0] for r in rows if r[0]])


@router.get("/employees/meta/locations")
def get_locations(db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    target_depts = _target_depts(db, current_user, dept)
    if dept != "all":
        _seed_hr_locations_if_empty(db, dept)
    loc_rows = db.query(HRLocation.name).filter(HRLocation.hr_department.in_(target_depts)).all()
    emp_rows = db.query(HREmployee.location).filter(HREmployee.hr_department.in_(target_depts), HREmployee.location != None).distinct().all()
    names = {r[0].strip() for r in loc_rows if r[0] and r[0].strip()}
    for (r,) in emp_rows:
        if r and r.strip():
            names.add(r.strip())
    return sorted(names, key=lambda x: x.lower())


@router.get("/employees/meta/next-code")
def get_next_employee_code(db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    return {"next_code": _next_employee_code(db, dept)}


@router.get("/employees")
def list_employees(
    is_active: Optional[bool] = None,
    designation: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    target_depts = _target_depts(db, current_user, dept)
    q = db.query(HREmployee).filter(HREmployee.hr_department.in_(target_depts))
    if is_active is not None:
        q = q.filter(HREmployee.is_active == is_active)
    if designation:
        q = q.filter(HREmployee.designation.ilike(f"%{designation}%"))
    if location:
        q = q.filter(HREmployee.location.ilike(f"%{location}%"))
    if group_name:
        q = q.filter(func.lower(func.trim(HREmployee.group_name)) == group_name.strip().lower())
    if search:
        q = q.filter(
            HREmployee.name.ilike(f"%{search}%")
            | HREmployee.employee_code.ilike(f"%{search}%")
            | HREmployee.mobile.ilike(f"%{search}%")
        )
    employees = q.order_by(HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    if dept == "all":
        cat_rank = _category_rank_map(db)
        employees.sort(
            key=lambda e: (
                cat_rank.get(e.hr_department or "head_office", 9999),
                e.display_order if e.display_order is not None else 0,
                e.id,
            )
        )
    return [_employee_to_dict(e, detail=False) for e in employees]


@router.put("/employees/reorder")
@router.post("/employees/reorder")
def reorder_employees(
    payload: EmployeeReorderPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    if not payload.employee_ids:
        raise HTTPException(400, "employee_ids list cannot be empty")
    for order_idx, emp_id in enumerate(payload.employee_ids, start=1):
        db.query(HREmployee).filter(HREmployee.id == emp_id, HREmployee.hr_department == dept).update({"display_order": order_idx})
    db.commit()

    try:
        log = SystemLog(
            action="Employee Arrangement Updated",
            entity_type="HREmployee",
            details=f"Admin {current_user.name} saved new employee display arrangement for {len(payload.employee_ids)} employees.",
            changed_fields=f"Reordered {len(payload.employee_ids)} employees",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "reordered_count": len(payload.employee_ids)}


@router.post("/employees", status_code=201)
def create_employee(
    payload: EmployeeCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    if dept == "all":
        raise HTTPException(400, "Please select a specific employee category to add an employee.")
    req_code = (payload.employee_code or "").strip().upper()
    code = req_code if req_code else _next_employee_code(db, dept)
    existing = db.query(HREmployee).filter(HREmployee.employee_code == code, HREmployee.hr_department == dept).first()
    if existing:
        raise HTTPException(400, f"Employee code '{code}' already exists. Please choose a unique code.")
    grp_val = (payload.group_name or "").strip()
    if not grp_val:
        raise HTTPException(400, "Group Name is mandatory. Please select a Group Name.")
    grp_obj = db.query(HRGroup).filter(
        HRGroup.hr_department.in_(_target_depts(db, current_user, dept)),
        func.lower(func.trim(HRGroup.name)) == grp_val.lower(),
    ).first()
    if not grp_obj:
        raise HTTPException(400, f"Selected Group Name '{grp_val}' does not exist. Please ask Admin to create it first.")
    data = payload.model_dump(exclude_unset=True)
    data["group_name"] = grp_obj.name
    if data.get("mobile"):
        mob = re.sub(r"\D", "", data["mobile"])
        if len(mob) != 10:
            raise HTTPException(400, "Mobile number exactly 10 digits hona chahiye.")
        data["mobile"] = mob
    data["employee_code"] = code
    max_order = db.query(func.max(HREmployee.display_order)).filter(HREmployee.hr_department == dept).scalar() or 0
    emp = HREmployee(created_by=current_user.name, display_order=max_order + 1, hr_department=dept, **data)
    db.add(emp)
    db.commit()
    db.refresh(emp)
    # ── Activity log ──────────────────────────────────────────────────────
    try:
        log = SystemLog(
            action="Employee Added",
            entity_type="HREmployee",
            entity_id=emp.id,
            entity_name=emp.name,
            details=f"New employee {emp.name} ({emp.employee_code}) added. Designation: {emp.designation or '—'}, Location: {emp.location or '—'}, Salary: ₹{float(emp.present_salary or 0):,.2f}.",
            changed_fields=f"Code: {emp.employee_code}, Desig: {emp.designation or '—'}, Salary: ₹{float(emp.present_salary or 0):,.2f}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _employee_to_dict(emp, detail=True)


@router.get("/employees/{emp_id}")
def get_employee(emp_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    emp = _get_dept_employee(db, emp_id, dept)
    data = _employee_to_dict(emp, detail=True)
    logs = (
        db.query(SystemLog)
        .filter(
            SystemLog.entity_type == "HREmployee",
            (SystemLog.entity_id == emp.id)
            | (SystemLog.entity_name == emp.name)
            | (SystemLog.details.like(f"%({emp.employee_code})%")),
        )
        .order_by(SystemLog.created_at.desc())
        .limit(10)
        .all()
    )
    data["history"] = [
        {
            "id": l.id,
            "action": l.action,
            "details": l.details,
            "changed_fields": l.changed_fields,
            "user": l.user,
            "created_at": l.created_at.isoformat() if l.created_at else None,
        }
        for l in logs
    ]
    return data


@router.put("/employees/{emp_id}")
def update_employee(
    emp_id: int,
    payload: EmployeeUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    emp = _get_dept_employee(db, emp_id, dept, current_user)
    emp_dept = emp.hr_department or "head_office"
    data = payload.model_dump(exclude_unset=True)
    if "employee_code" in data and data["employee_code"]:
        req_code = data["employee_code"].strip().upper()
        if req_code != emp.employee_code:
            existing = db.query(HREmployee).filter(HREmployee.employee_code == req_code, HREmployee.hr_department == emp_dept, HREmployee.id != emp.id).first()
            if existing:
                raise HTTPException(400, f"Employee code '{req_code}' already exists. Please choose a unique code.")
            data["employee_code"] = req_code
    if data.get("mobile"):
        mob = re.sub(r"\D", "", data["mobile"])
        if len(mob) != 10:
            raise HTTPException(400, "Mobile number exactly 10 digits hona chahiye.")
        data["mobile"] = mob

    if "group_name" in data:
        grp_val = (data["group_name"] or "").strip()
        if not grp_val:
            raise HTTPException(400, "Group Name is mandatory. Please select a Group Name.")
        grp_obj = db.query(HRGroup).filter(
        HRGroup.hr_department.in_(_target_depts(db, current_user, dept)),
        func.lower(func.trim(HRGroup.name)) == grp_val.lower(),
    ).first()
        if not grp_obj:
            raise HTTPException(400, f"Selected Group Name '{grp_val}' does not exist.")
        data["group_name"] = grp_obj.name

    FIELD_LABELS = {
        "employee_code": "Emp Code",
        "group_name": "Group Name",
        "name": "Name",
        "father_name": "Father Name",
        "designation": "Designation",
        "location": "Location",
        "weekly_off_day": "Weekly Off Day",
        "mobile": "Mobile",
        "email": "Email",
        "date_of_birth": "DOB",
        "date_of_joining": "Joining Date",
        "inactive_date": "Inactive Date",
        "blood_group": "Blood Group",
        "emergency_contact": "Emergency Contact",
        "permanent_address": "Permanent Address",
        "current_address": "Current Address",
        "aadhar_no": "Aadhar No",
        "pan_no": "PAN No",
        "bank_name": "Bank Name",
        "bank_account_no": "Account No",
        "ifsc_code": "IFSC Code",
        "starting_salary": "Starting Salary",
        "present_salary": "Present Salary",
        "experience": "Experience",
        "remarks": "Remarks",
        "is_active": "Status",
    }
    changes = []
    for k, v in data.items():
        old_val = getattr(emp, k, None)
        old_str = "" if old_val is None else str(old_val).strip()
        new_str = "" if v is None else str(v).strip()
        if old_str != new_str:
            label = FIELD_LABELS.get(k, k.replace("_", " ").title())
            if k in ("present_salary", "starting_salary"):
                try:
                    old_display = f"₹{float(old_val or 0):,.2f}"
                    new_display = f"₹{float(v or 0):,.2f}"
                except Exception:
                    old_display = old_str or "—"
                    new_display = new_str or "—"
                changes.append(f"{label}: {old_display} → {new_display}")
            else:
                changes.append(f"{label}: '{old_str or '—'}' → '{new_str or '—'}'")
        setattr(emp, k, v)

    emp.updated_by = current_user.name
    db.commit()
    db.refresh(emp)
    # ── Activity log ──────────────────────────────────────────────────────
    try:
        details_text = f"Employee {emp.name} ({emp.employee_code}) updated: {'; '.join(changes)}" if changes else f"Employee {emp.name} ({emp.employee_code}) details updated."
        changed_fields_text = ", ".join(changes) if changes else None
        log = SystemLog(
            action="Employee Updated",
            entity_type="HREmployee",
            entity_id=emp.id,
            entity_name=emp.name,
            details=details_text,
            changed_fields=changed_fields_text,
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _employee_to_dict(emp, detail=True)


@router.patch("/employees/{emp_id}/toggle-status")
def toggle_employee_status(
    emp_id: int,
    payload: Optional[ToggleStatusRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    emp = _get_dept_employee(db, emp_id, dept)
    emp.is_active = not emp.is_active
    if not emp.is_active:
        emp.inactive_date = (payload.inactive_date if (payload and payload.inactive_date) else date.today())
    else:
        emp.inactive_date = None
    emp.updated_by = current_user.name
    db.commit()
    db.refresh(emp)
    # ── Activity log ──────────────────────────────────────────────────────
    try:
        status_label = "Activated" if emp.is_active else "Deactivated"
        log = SystemLog(
            action=f"Employee {status_label}",
            entity_type="HREmployee",
            entity_id=emp.id,
            entity_name=emp.name,
            details=f"Employee {emp.name} ({emp.employee_code}) status changed to {status_label} by {current_user.name}." + (f" Inactive Date: {emp.inactive_date}" if not emp.is_active and emp.inactive_date else ""),
            changed_fields=f"Status: {status_label}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _employee_to_dict(emp, detail=True)


@router.delete("/employees/{emp_id}")
def delete_employee(
    emp_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    emp = _get_dept_employee(db, emp_id, dept)

    # Delete related salary audits and salaries
    salaries = db.query(HRSalary).filter(HRSalary.employee_id == emp_id).all()
    for sal in salaries:
        db.query(HRSalaryAudit).filter(HRSalaryAudit.salary_id == sal.id).delete()
        db.delete(sal)

    # Delete related attendance and performance-tracking records
    db.query(HRAttendance).filter(HRAttendance.employee_id == emp_id).delete()
    db.query(HRAttendanceTrackedEmployee).filter(
        HRAttendanceTrackedEmployee.employee_id == emp_id
    ).delete()

    emp_name = emp.name
    emp_code = emp.employee_code
    db.delete(emp)
    db.commit()
    # ── Activity log ──────────────────────────────────────────────────────
    try:
        log = SystemLog(
            action="Employee Deleted",
            entity_type="HREmployee",
            entity_name=emp_name,
            details=f"Employee {emp_name} ({emp_code}) deleted by {current_user.name}.",
            changed_fields=f"Deleted: {emp_name} ({emp_code})",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
        notifications.broadcast(log)
    except Exception:
        pass
    return {"message": f"Employee {emp_name} ({emp_code}) deleted successfully"}


@router.post("/employees/{emp_id}/upload/{doc_type}")
async def upload_employee_doc(
    emp_id: int,
    doc_type: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    valid_types = {"aadhaar", "pan", "bank", "profile", "qualification"}
    if doc_type not in valid_types:
        raise HTTPException(400, f"doc_type must be one of: {valid_types}")
    emp = _get_dept_employee(db, emp_id, dept)
    content = await read_upload_bytes(file)
    url = save_upload_bytes(content, file.filename or "file", subfolder="hr")
    field_map = {
        "aadhaar": "aadhaar_doc_url",
        "pan": "pan_doc_url",
        "bank": "bank_doc_url",
        "profile": "profile_image_url",
        "qualification": "qualification_doc_url",
    }
    old_url = getattr(emp, field_map[doc_type], None)
    setattr(emp, field_map[doc_type], url)
    emp.updated_by = current_user.name
    db.commit()
    if old_url and old_url != url:
        delete_uploaded_file(old_url)
    try:
        doc_labels = {
            "aadhaar": "Aadhaar Card",
            "pan": "PAN Card",
            "bank": "Bank Document",
            "profile": "Profile Photo",
            "qualification": "Qualification Document",
        }
        doc_label = doc_labels.get(doc_type, doc_type.title())
        log = SystemLog(
            action="Employee Document Uploaded",
            entity_type="HREmployee",
            entity_id=emp.id,
            entity_name=emp.name,
            details=f"{doc_label} uploaded for {emp.name} ({emp.employee_code}) by {current_user.name}.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"url": url, "doc_type": doc_type}


@router.delete("/employees/{emp_id}/upload/{doc_type}")
def delete_employee_doc(
    emp_id: int,
    doc_type: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    valid_types = {"aadhaar", "pan", "bank", "profile", "qualification"}
    if doc_type not in valid_types:
        raise HTTPException(400, f"doc_type must be one of: {valid_types}")
    emp = _get_dept_employee(db, emp_id, dept)
    field_map = {
        "aadhaar": "aadhaar_doc_url",
        "pan": "pan_doc_url",
        "bank": "bank_doc_url",
        "profile": "profile_image_url",
        "qualification": "qualification_doc_url",
    }
    doc_labels = {
        "aadhaar": "Aadhaar Card",
        "pan": "PAN Card",
        "bank": "Bank Document",
        "profile": "Profile Photo",
        "qualification": "Qualification Document",
    }
    doc_label = doc_labels.get(doc_type, doc_type.title())
    old_url = getattr(emp, field_map[doc_type], None)
    setattr(emp, field_map[doc_type], None)
    emp.updated_by = current_user.name
    db.commit()
    if old_url:
        delete_uploaded_file(old_url)
    try:
        log = SystemLog(
            action="Employee Document Deleted",
            entity_type="HREmployee",
            entity_id=emp.id,
            entity_name=emp.name,
            details=f"{doc_label} deleted for {emp.name} ({emp.employee_code}) by {current_user.name}.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"message": f"{doc_label} deleted successfully", "doc_type": doc_type}


# ─────────────────────────────────────────────
# Attendance
# ─────────────────────────────────────────────

@router.get("/attendance")
def get_monthly_attendance(
    month: int = Query(...),
    year: int = Query(...),
    location: Optional[str] = Query(None),
    designation: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    days_in_month = calendar.monthrange(year, month)[1]
    target_depts = _target_depts(db, current_user, dept)
    q = db.query(HREmployee).filter(HREmployee.hr_department.in_(target_depts))
    if location:
        q = q.filter(HREmployee.location.ilike(f"%{location}%"))
    if designation:
        q = q.filter(HREmployee.designation.ilike(f"%{designation}%"))
    if group_name:
        q = q.filter(func.lower(func.trim(HREmployee.group_name)) == group_name.strip().lower())
    if search:
        q = q.filter(HREmployee.name.ilike(f"%{search}%") | HREmployee.employee_code.ilike(f"%{search}%"))
    employees = q.order_by(HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    if dept == "all":
        cat_rank = _category_rank_map(db)
        employees.sort(
            key=lambda e: (
                cat_rank.get(e.hr_department or "head_office", 9999),
                e.display_order if e.display_order is not None else 0,
                e.id,
            )
        )

    att_q = db.query(HRAttendance).join(HREmployee, HRAttendance.employee_id == HREmployee.id).filter(
        HREmployee.hr_department.in_(target_depts), HRAttendance.month == month, HRAttendance.year == year,
    )
    att_records = att_q.all()
    att_map: dict = {}
    locked_map: dict = {}
    ot_map: dict = {}   # employee_id → {day → ot_hours}
    leave_duration_map: dict = {}  # employee_id → {day → leave_duration}
    for rec in att_records:
        att_map.setdefault(rec.employee_id, {})[rec.attendance_date.day] = rec.status
        if _is_attendance_locked(rec):
            locked_map.setdefault(rec.employee_id, {})[rec.attendance_date.day] = True
        if rec.status in ("PL", "L", "CCL") and getattr(rec, "leave_duration", None) is not None:
            leave_duration_map.setdefault(rec.employee_id, {})[rec.attendance_date.day] = float(rec.leave_duration)
        if rec.ot_hours and rec.ot_hours > 0:
            ot_map.setdefault(rec.employee_id, {})[rec.attendance_date.day] = {
                "ot_hours": rec.ot_hours,
                "ot_remarks": rec.ot_remarks,
            }

    if dept == "all":
        close_rec = db.query(HRAttendanceClose).filter(
            HRAttendanceClose.month == month, HRAttendanceClose.year == year, HRAttendanceClose.is_closed == True,
        ).first()
    else:
        close_rec = db.query(HRAttendanceClose).filter(
            HRAttendanceClose.hr_department == dept, HRAttendanceClose.month == month, HRAttendanceClose.year == year,
        ).first()
    target_depts = _target_depts(db, current_user, dept)
    manually_closed = bool(close_rec and close_rec.is_closed)
    auto_locked = (not manually_closed) and _is_month_auto_locked(db, month, year, target_depts)
    is_closed = manually_closed or auto_locked

    result = []
    for emp in employees:
        emp_att = att_map.get(emp.id, {})

        # If employee is inactive and requested month/year is strictly after their inactive date, hide them
        inact = getattr(emp, "inactive_date", None)
        doj = getattr(emp, "date_of_joining", None)
        if not emp.is_active and inact:
            if ((year > inact.year) or (year == inact.year and month > inact.month)) and not emp_att:
                continue

        counts = {"P": 0, "A": 0, "H": 0, "HD": 0, "HOL": 0, "HP": 0, "PL": 0, "CL": 0, "CCL": 0, "UL": 0, "TR": 0, "WO": 0, "L": 0}
        for rec in att_records:
            if rec.employee_id != emp.id:
                continue
            s = rec.status
            if s in ("PL", "L", "CCL"):
                dur = float(rec.leave_duration) if getattr(rec, "leave_duration", None) is not None else 1.0
                counts[s] = round(counts[s] + dur, 2)
                if dur == 0.5:
                    counts["P"] = round(counts["P"] + 0.5, 2)
            elif s in ("HD", "HP"):
                counts["P"] = round(counts["P"] + 0.5, 2)
                counts["PL"] = round(counts["PL"] + 0.5, 2)
            elif s in counts:
                counts[s] += 1
        # Merge legacy "L" into "PL" for clean unified display
        counts["PL"] = _normalize_day_count(counts["PL"] + counts.get("L", 0))
        counts["P"] = _normalize_day_count(counts["P"])
        counts["L"] = 0
        counts["HD"] = 0
        counts["HP"] = 0
        # Total OT hours for this employee this month
        emp_ot = ot_map.get(emp.id, {})
        total_ot_hours = sum(v["ot_hours"] for v in emp_ot.values())
        result.append({
            "employee_id": emp.id,
            "employee_code": emp.employee_code,
            "name": emp.name,
            "designation": emp.designation,
            "location": emp.location,
            "weekly_off_day": getattr(emp, "weekly_off_day", None) or "Sunday",
            "group_name": getattr(emp, "group_name", None),
            "is_active": emp.is_active,
            "inactive_date": inact.isoformat() if inact else None,
            "date_of_joining": doj.isoformat() if doj else None,
            "attendance": emp_att,
            "locked": locked_map.get(emp.id, {}),
            "leave_durations": leave_duration_map.get(emp.id, {}),
            "ot": emp_ot,
            "total_ot_hours": total_ot_hours if "total_ot_hours" in dir() else 0,
            "summary": counts,
        })

    return {
        "month": month,
        "year": year,
        "days_in_month": days_in_month,
        "is_closed": is_closed,
        "closed_by": close_rec.closed_by if close_rec and close_rec.is_closed else None,
        "closed_at": close_rec.closed_at.isoformat() if close_rec and close_rec.closed_at else None,
        "employees": result,
    }


@router.post("/attendance/mark")
def mark_attendance(
    payload: AttendanceMark,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    if payload.attendance_date > date.today():
        raise HTTPException(400, "Attendance cannot be marked for future dates. Only up to today is allowed.")
    _get_dept_employee(db, payload.employee_id, dept)
    if payload.status in ("CLEAR", "", "NONE"):
        existing = db.query(HRAttendance).filter(
            HRAttendance.employee_id == payload.employee_id,
            HRAttendance.attendance_date == payload.attendance_date,
        ).first()
        if existing:
            if _is_attendance_locked(existing):
                raise HTTPException(403, "Attendance for this date is automatically locked after 48 hours.")
            try:
                hr_leave.reverse_attendance_leave_if_needed(
                    db, existing, actor=current_user.name, reason="attendance cleared"
                )
                db.delete(existing)
                db.flush()
                if payload.attendance_date >= hr_leave.LEAVE_START_DATE:
                    hr_leave.sync_employee_leave_year(
                        db, payload.employee_id, payload.attendance_date.year, actor=current_user.name
                    )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {"success": True, "employee_id": payload.employee_id,
                "date": payload.attendance_date.isoformat(), "status": None}
    if payload.status not in VALID_STATUSES:
        raise HTTPException(400, f"Invalid status. Use: {sorted(VALID_STATUSES)}")
    emp = _get_dept_employee(db, payload.employee_id, dept)
    if not emp.is_active:
        raise HTTPException(400, f"Cannot mark attendance: {emp.name} is Inactive.")
    if emp.date_of_joining and payload.attendance_date < emp.date_of_joining:
        raise HTTPException(
            400,
            f"Cannot mark attendance for {emp.name} before joining date ({emp.date_of_joining.strftime('%d-%m-%Y')}).",
        )
    is_leave_status = payload.status in ("PL", "L", "CCL")
    leave_duration = None
    if is_leave_status:
        leave_duration = float(payload.leave_duration) if payload.leave_duration is not None else 1.0
        if leave_duration not in (0.5, 1.0):
            raise HTTPException(400, "Leave duration must be 1.0 (Full Day) or 0.5 (Half Day).")

    existing = db.query(HRAttendance).filter(
        HRAttendance.employee_id == payload.employee_id,
        HRAttendance.attendance_date == payload.attendance_date,
    ).first()
    if existing and _is_attendance_locked(existing):
        raise HTTPException(403, "Attendance for this date is automatically locked after 48 hours.")
    old_status = existing.status if existing else "Unmarked"
    try:
        if existing:
            hr_leave.reverse_attendance_leave_if_needed(
                db, existing, actor=current_user.name, reason="attendance edited"
            )
            existing.status = payload.status
            existing.leave_duration = leave_duration
            existing.updated_by = current_user.name
            att_rec = existing
        else:
            att_rec = HRAttendance(
                employee_id=payload.employee_id,
                attendance_date=payload.attendance_date,
                status=payload.status,
                leave_duration=leave_duration,
                month=payload.attendance_date.month,
                year=payload.attendance_date.year,
                created_by=current_user.name,
            )
            db.add(att_rec)
        db.flush()

        if payload.attendance_date >= hr_leave.LEAVE_START_DATE:
            if is_leave_status:
                hr_leave.apply_attendance_leave_deduction(
                    db, att_rec, float(leave_duration or 1.0), actor=current_user.name
                )
            else:
                hr_leave.sync_employee_leave_year(
                    db, payload.employee_id, payload.attendance_date.year, actor=current_user.name
                )
        db.commit()
    except Exception:
        db.rollback()
        raise

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        status_names = {
            "P": "Present",
            "A": "Absent",
            "H": "Half Day (Deducted)",
            "HD": "Half Day (No Deduction)",
            "HOL": "Holiday",
            "HP": "Half Day (No Deduction)",
            "PL": "Paid Leave",
            "CL": "Compensatory Leave",
            "CCL": "Casual Leave",
            "L": "Paid Leave",
            "UL": "Unpaid Leave",
            "TR": "Travel/Tour",
            "WO": "Weekly Off",
        }
        new_name = status_names.get(payload.status, payload.status)
        old_name = status_names.get(old_status, old_status)
        if old_status != payload.status:
            dt_str = payload.attendance_date.strftime("%d-%b-%Y")
            log = SystemLog(
                action="Attendance Marked",
                entity_type="HRAttendance",
                entity_name=emp.name,
                details=f"Attendance for {emp.name} ({emp.employee_code}) on {dt_str} marked as {new_name} (was {old_name}) by {current_user.name}.",
                changed_fields=f"{dt_str}: {old_name} → {new_name}",
                user=current_user.name,
                workspace=_hr_log_workspace(dept),
            )
            db.add(log)
            db.commit()
            db.refresh(log)
            notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "employee_id": payload.employee_id,
            "date": payload.attendance_date.isoformat(), "status": payload.status}


@router.post("/attendance/bulk-mark")
def bulk_mark_attendance(
    payload: BulkAttendanceMark,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    target_depts = _target_depts(db, current_user, dept)
    active_emp_rows = db.query(HREmployee.id, HREmployee.date_of_joining, HREmployee.name).filter(
        HREmployee.hr_department.in_(target_depts), HREmployee.is_active == True
    ).all()
    active_emp_doj = {e.id: e.date_of_joining for e in active_emp_rows}
    active_emp_names = {e.id: e.name for e in active_emp_rows}
    valid_records = []
    for rec in payload.records:
        # Allow Weekly Off (WO) to be pre-marked for the full month; keep other statuses restricted up to today
        if rec.status != "WO" and rec.attendance_date > date.today():
            continue  # Future dates are skipped
        if rec.employee_id not in active_emp_doj:
            continue  # Inactive employees are skipped
        doj = active_emp_doj[rec.employee_id]
        if doj and rec.attendance_date < doj:
            continue  # Pre-joining dates are skipped
        if rec.status not in VALID_STATUSES:
            raise HTTPException(400, f"Invalid status '{rec.status}'")
        valid_records.append(rec)

    affected_emp_years: set[tuple[int, int]] = set()
    try:
        for rec in valid_records:
            is_leave_status = rec.status in ("PL", "L", "CCL")
            dur = (float(rec.leave_duration) if rec.leave_duration in (0.5, 1.0) else 1.0) if is_leave_status else None
            existing = db.query(HRAttendance).filter(
                HRAttendance.employee_id == rec.employee_id,
                HRAttendance.attendance_date == rec.attendance_date,
            ).first()
            if existing:
                if _is_attendance_locked(existing):
                    continue
                hr_leave.reverse_attendance_leave_if_needed(
                    db, existing, actor=current_user.name, reason="bulk attendance edited"
                )
                existing.status = rec.status
                existing.leave_duration = dur
                existing.updated_by = current_user.name
                att_rec = existing
            else:
                att_rec = HRAttendance(
                    employee_id=rec.employee_id,
                    attendance_date=rec.attendance_date,
                    status=rec.status,
                    leave_duration=dur,
                    month=rec.attendance_date.month,
                    year=rec.attendance_date.year,
                    created_by=current_user.name,
                )
                db.add(att_rec)
            db.flush()
            if rec.attendance_date >= hr_leave.LEAVE_START_DATE:
                if is_leave_status:
                    hr_leave.apply_attendance_leave_deduction(
                        db, att_rec, float(dur or 1.0), actor=current_user.name
                    )
                else:
                    affected_emp_years.add((rec.employee_id, rec.attendance_date.year))

        for eid, yr in affected_emp_years:
            hr_leave.sync_employee_leave_year(db, eid, yr, actor=current_user.name)
        db.commit()
    except Exception:
        db.rollback()
        raise

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        if valid_records:
            unique_names = []
            seen_names = set()
            for r in valid_records:
                nm = active_emp_names.get(r.employee_id)
                if nm and nm not in seen_names:
                    seen_names.add(nm)
                    unique_names.append(nm)
            if len(unique_names) == 0:
                ent_label = "Multiple Employees"
            elif len(unique_names) <= 3:
                ent_label = ", ".join(unique_names)
            else:
                ent_label = f"{', '.join(unique_names[:3])} & {len(unique_names) - 3} more"
            dates_str = sorted({r.attendance_date.strftime("%d-%b-%Y") for r in valid_records})
            date_summary = dates_str[0] if len(dates_str) == 1 else f"{dates_str[0]} to {dates_str[-1]}"
            log = SystemLog(
                action="Bulk Attendance Marked",
                entity_type="HRAttendance",
                entity_name=ent_label,
                details=f"Bulk attendance marked for {len(valid_records)} record(s) ({ent_label}) on {date_summary} by {current_user.name}.",
                changed_fields=f"{len(valid_records)} attendance record(s) ({date_summary})",
                user=current_user.name,
                workspace=_hr_log_workspace(dept),
            )
            db.add(log)
            db.commit()
            db.refresh(log)
            notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "count": len(valid_records)}


@router.get("/attendance/close-status")
def attendance_close_status(
    month: int = Query(...),
    year: int = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    if dept == "all":
        rec = db.query(HRAttendanceClose).filter(
            HRAttendanceClose.month == month, HRAttendanceClose.year == year, HRAttendanceClose.is_closed == True,
        ).first()
    else:
        rec = db.query(HRAttendanceClose).filter(
            HRAttendanceClose.hr_department == dept, HRAttendanceClose.month == month, HRAttendanceClose.year == year,
        ).first()
    target_depts = _target_depts(db, current_user, dept)
    manually_closed = bool(rec and rec.is_closed)
    lock_info = _month_auto_lock_info(db, month, year, target_depts) if not manually_closed else {"is_auto_locked": False, "auto_lock_at": None, "remaining_seconds": None}
    auto_locked = bool(lock_info["is_auto_locked"])
    if not rec:
        if auto_locked:
            return {
                "month": month, "year": year,
                "is_closed": True,
                "auto_locked": True,
                "closed_by": "Auto-locked (48 hrs)",
                "closed_at": None,
                "auto_lock_at": None,
                "remaining_seconds": 0,
            }
        return {
            "month": month, "year": year,
            "is_closed": False,
            "auto_locked": False,
            "auto_lock_at": lock_info["auto_lock_at"],
            "remaining_seconds": lock_info["remaining_seconds"],
        }
    return {
        "month": month, "year": year,
        "is_closed": manually_closed or auto_locked,
        "auto_locked": auto_locked,
        "closed_by": rec.closed_by if manually_closed else ("Auto-locked (48 hrs)" if auto_locked else rec.closed_by),
        "closed_at": rec.closed_at.isoformat() if rec.closed_at else None,
        "reopened_by": rec.reopened_by,
        "reopened_at": rec.reopened_at.isoformat() if rec.reopened_at else None,
        "notes": getattr(rec, "notes", None),
        "auto_lock_at": None if (manually_closed or auto_locked) else lock_info["auto_lock_at"],
        "remaining_seconds": 0 if (manually_closed or auto_locked) else lock_info["remaining_seconds"],
    }


@router.post("/attendance/close")
def close_attendance(
    payload: AttendanceCloseRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    rec = db.query(HRAttendanceClose).filter(
        HRAttendanceClose.hr_department == dept, HRAttendanceClose.month == payload.month, HRAttendanceClose.year == payload.year,
    ).first()
    if rec and rec.is_closed:
        raise HTTPException(400, "Attendance already closed for this month.")
    if not rec:
        rec = HRAttendanceClose(month=payload.month, year=payload.year, hr_department=dept)
        db.add(rec)
    rec.is_closed = True
    rec.closed_by = current_user.name
    rec.closed_at = datetime.utcnow()
    rec.notes = payload.notes
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[payload.month] if 1 <= payload.month <= 12 else str(payload.month)
        log = SystemLog(
            action="Attendance Closed",
            entity_type="HRAttendanceClose",
            entity_name=f"{m_name} {payload.year}",
            details=f"Attendance for {m_name} {payload.year} locked and closed by {current_user.name}." + (f" Notes: {payload.notes}" if payload.notes else ""),
            changed_fields=f"Status: Closed/Locked ({m_name} {payload.year})",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "message": f"Attendance for {payload.month}/{payload.year} closed."}


@router.post("/attendance/reopen")
def reopen_attendance(
    payload: AttendanceCloseRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    rec = db.query(HRAttendanceClose).filter(
        HRAttendanceClose.hr_department == dept, HRAttendanceClose.month == payload.month, HRAttendanceClose.year == payload.year,
    ).first()
    if not rec or not rec.is_closed:
        raise HTTPException(400, "Attendance is not closed for this month.")
    rec.is_closed = False
    rec.reopened_by = current_user.name
    rec.reopened_at = datetime.utcnow()
    rec.notes = payload.notes or f"Reopened by {current_user.name}"
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[payload.month] if 1 <= payload.month <= 12 else str(payload.month)
        log = SystemLog(
            action="Attendance Reopened",
            entity_type="HRAttendanceClose",
            entity_name=f"{m_name} {payload.year}",
            details=f"Attendance for {m_name} {payload.year} reopened by {current_user.name}." + (f" Notes: {payload.notes}" if payload.notes else ""),
            changed_fields=f"Status: Reopened ({m_name} {payload.year})",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "message": f"Attendance for {payload.month}/{payload.year} reopened."}


# ─────────────────────────────────────────────
# Locked Attendance Change Approval Workflow
# ─────────────────────────────────────────────

_ATT_APPROVER_CONFIG_KEY = "attendance_change_approver_user_id"
_ATT_APPROVER_CONFIG_DEPT = "global"


class AttendanceChangeApproverPayload(BaseModel):
    user_id: int


class AttendanceChangeRequestCreatePayload(BaseModel):
    employee_id: int
    attendance_date: date
    new_status: str
    new_leave_duration: Optional[float] = None
    reason: str


class AttendanceChangeReviewPayload(BaseModel):
    remarks: Optional[str] = None


def _get_configured_att_approver(db: Session) -> Optional[User]:
    cfg = db.query(HRSalaryConfig).filter(
        HRSalaryConfig.config_key == _ATT_APPROVER_CONFIG_KEY,
        HRSalaryConfig.hr_department == _ATT_APPROVER_CONFIG_DEPT,
    ).first()
    if not cfg or not cfg.config_value:
        return None
    try:
        uid = int(str(cfg.config_value).strip())
    except ValueError:
        return None
    return db.get(User, uid)


def _serialize_att_change_req(r: HRAttendanceChangeRequest) -> dict:
    emp = r.employee
    return {
        "id": r.id,
        "employee_id": r.employee_id,
        "employee_code": emp.employee_code if emp else "",
        "employee_name": emp.name if emp else "",
        "group_name": emp.group_name if emp else "",
        "hr_department": r.hr_department,
        "attendance_date": r.attendance_date.isoformat() if r.attendance_date else None,
        "old_status": r.old_status,
        "new_status": r.new_status,
        "new_leave_duration": r.new_leave_duration,
        "reason": r.reason,
        "status": r.status,
        "requested_by_id": r.requested_by_id,
        "requested_by_name": r.requested_by_name,
        "requested_at": r.requested_at.isoformat() if r.requested_at else None,
        "approver_id": r.approver_id,
        "approver_name": r.approver_name,
        "reviewed_by_id": r.reviewed_by_id,
        "reviewed_by_name": r.reviewed_by_name,
        "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
        "review_remarks": r.review_remarks,
    }


@router.get("/attendance/change-approver")
def get_attendance_change_approver(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    approver = _get_configured_att_approver(db)
    is_approver = bool(approver and current_user.id == approver.id)
    return {
        "approver_user_id": approver.id if approver else None,
        "approver_name": approver.name if approver else None,
        "approver_email": approver.email if approver else None,
        "can_approve": bool(current_user.is_super_admin or is_approver),
        "is_super_admin": bool(current_user.is_super_admin),
    }


@router.get("/attendance/change-approver/candidates")
def list_attendance_change_approver_candidates(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    users = (
        db.query(User)
        .filter(User.is_active == True)
        .order_by(User.name.asc())
        .all()
    )
    return [
        {
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "is_super_admin": bool(u.is_super_admin),
        }
        for u in users
    ]


@router.put("/attendance/change-approver")
def set_attendance_change_approver(
    payload: AttendanceChangeApproverPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    target_user = db.get(User, payload.user_id)
    if not target_user or not target_user.is_active:
        raise HTTPException(404, "Selected user not found or inactive.")
    cfg = db.query(HRSalaryConfig).filter(
        HRSalaryConfig.config_key == _ATT_APPROVER_CONFIG_KEY,
        HRSalaryConfig.hr_department == _ATT_APPROVER_CONFIG_DEPT,
    ).first()
    if cfg:
        cfg.config_value = str(target_user.id)
        cfg.updated_by = current_user.name
    else:
        db.add(HRSalaryConfig(
            config_key=_ATT_APPROVER_CONFIG_KEY,
            config_value=str(target_user.id),
            description="User ID allowed to approve locked HR attendance change requests",
            updated_by=current_user.name,
            hr_department=_ATT_APPROVER_CONFIG_DEPT,
        ))
    db.commit()
    try:
        log = SystemLog(
            action="Attendance Approver Updated",
            entity_type="HRSalaryConfig",
            entity_name=target_user.name,
            details=f"Super Admin {current_user.name} set '{target_user.name}' ({target_user.email}) as locked attendance change approver.",
            user=current_user.name,
            workspace="hr_head_office",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {
        "success": True,
        "approver_user_id": target_user.id,
        "approver_name": target_user.name,
        "approver_email": target_user.email,
    }


@router.post("/attendance/change-requests", status_code=201)
def create_attendance_change_request(
    payload: AttendanceChangeRequestCreatePayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(400, "Reason is required to request an attendance change.")
    if payload.attendance_date > date.today():
        raise HTTPException(400, "Cannot request attendance change for future dates.")
    new_status = (payload.new_status or "").strip().upper()
    if new_status not in VALID_STATUSES:
        raise HTTPException(400, f"Invalid status. Use: {sorted(VALID_STATUSES)}")
    emp = _get_dept_employee(db, payload.employee_id, dept, current_user)
    if not emp.is_active:
        raise HTTPException(400, f"Cannot change attendance: {emp.name} is Inactive.")
    if emp.date_of_joining and payload.attendance_date < emp.date_of_joining:
        raise HTTPException(400, f"Cannot mark attendance before joining date ({emp.date_of_joining.strftime('%d-%m-%Y')}).")

    leave_duration = None
    if new_status in ("PL", "L", "CCL"):
        leave_duration = float(payload.new_leave_duration) if payload.new_leave_duration is not None else 1.0
        if leave_duration not in (0.5, 1.0):
            raise HTTPException(400, "Leave duration must be 1.0 (Full Day) or 0.5 (Half Day).")

    approver = _get_configured_att_approver(db)
    if not approver:
        raise HTTPException(400, "No attendance change approver is configured yet. Please ask Super Admin to select an approver.")

    existing = db.query(HRAttendance).filter(
        HRAttendance.employee_id == payload.employee_id,
        HRAttendance.attendance_date == payload.attendance_date,
    ).first()
    old_status = existing.status if existing else "Unmarked"

    dup = db.query(HRAttendanceChangeRequest).filter(
        HRAttendanceChangeRequest.employee_id == payload.employee_id,
        HRAttendanceChangeRequest.attendance_date == payload.attendance_date,
        HRAttendanceChangeRequest.status == "pending",
    ).first()
    if dup:
        raise HTTPException(400, "A pending approval request already exists for this employee and date.")

    req = HRAttendanceChangeRequest(
        employee_id=emp.id,
        hr_department=emp.hr_department or "head_office",
        attendance_date=payload.attendance_date,
        old_status=old_status,
        new_status=new_status,
        new_leave_duration=leave_duration,
        reason=reason,
        status="pending",
        requested_by_id=current_user.id,
        requested_by_name=current_user.name,
        approver_id=approver.id,
        approver_name=approver.name,
    )
    db.add(req)
    db.commit()
    db.refresh(req)

    try:
        log = SystemLog(
            action="Attendance Change Requested",
            entity_type="HRAttendanceChangeRequest",
            entity_id=req.id,
            entity_name=f"{emp.name} ({payload.attendance_date.isoformat()})",
            details=f"{current_user.name} requested change {old_status} → {new_status} for {emp.name} on {payload.attendance_date.strftime('%d-%m-%Y')}. Reason: {reason}. Sent to {approver.name} for approval.",
            user=current_user.name,
            workspace=_hr_log_workspace(emp.hr_department or "head_office"),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "request": _serialize_att_change_req(req)}


@router.get("/attendance/change-requests")
def list_attendance_change_requests(
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    approver = _get_configured_att_approver(db)
    can_approve = bool(current_user.is_super_admin or (approver and current_user.id == approver.id))
    q = db.query(HRAttendanceChangeRequest)
    if not can_approve:
        q = q.filter(HRAttendanceChangeRequest.requested_by_id == current_user.id)
    if status and status.lower() in ("pending", "approved", "rejected"):
        q = q.filter(HRAttendanceChangeRequest.status == status.lower())
    rows = q.order_by(HRAttendanceChangeRequest.id.desc()).limit(200).all()
    pending_count_q = db.query(func.count(HRAttendanceChangeRequest.id)).filter(
        HRAttendanceChangeRequest.status == "pending"
    )
    if not can_approve:
        pending_count_q = pending_count_q.filter(HRAttendanceChangeRequest.requested_by_id == current_user.id)
    return {
        "can_approve": can_approve,
        "pending_count": pending_count_q.scalar() or 0,
        "requests": [_serialize_att_change_req(r) for r in rows],
    }


@router.post("/attendance/change-requests/{req_id}/approve")
def approve_attendance_change_request(
    req_id: int,
    payload: AttendanceChangeReviewPayload = AttendanceChangeReviewPayload(),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = db.get(HRAttendanceChangeRequest, req_id)
    if not req:
        raise HTTPException(404, "Approval request not found.")
    if req.status != "pending":
        raise HTTPException(400, f"Request is already {req.status}.")
    approver = _get_configured_att_approver(db)
    if not (current_user.is_super_admin or (approver and current_user.id == approver.id)):
        raise HTTPException(403, "Only the configured approver or Super Admin can approve this request.")

    emp = db.get(HREmployee, req.employee_id)
    if not emp:
        raise HTTPException(404, "Employee not found.")

    is_leave_status = req.new_status in ("PL", "L", "CCL")
    leave_duration = float(req.new_leave_duration or 1.0) if is_leave_status else None

    try:
        existing = db.query(HRAttendance).filter(
            HRAttendance.employee_id == req.employee_id,
            HRAttendance.attendance_date == req.attendance_date,
        ).first()
        if existing:
            hr_leave.reverse_attendance_leave_if_needed(
                db, existing, actor=current_user.name, reason="locked attendance change approved"
            )
            existing.status = req.new_status
            existing.leave_duration = leave_duration
            existing.updated_by = current_user.name
            att_rec = existing
        else:
            att_rec = HRAttendance(
                employee_id=req.employee_id,
                attendance_date=req.attendance_date,
                status=req.new_status,
                leave_duration=leave_duration,
                month=req.attendance_date.month,
                year=req.attendance_date.year,
                created_by=current_user.name,
            )
            db.add(att_rec)
        db.flush()

        if req.attendance_date >= hr_leave.LEAVE_START_DATE:
            if is_leave_status:
                hr_leave.apply_attendance_leave_deduction(
                    db, att_rec, float(leave_duration or 1.0), actor=current_user.name
                )
            else:
                hr_leave.sync_employee_leave_year(
                    db, req.employee_id, req.attendance_date.year, actor=current_user.name
                )

        req.status = "approved"
        req.reviewed_by_id = current_user.id
        req.reviewed_by_name = current_user.name
        req.reviewed_at = datetime.utcnow()
        req.review_remarks = (payload.remarks or "").strip() or None
        db.commit()
        db.refresh(req)
    except Exception:
        db.rollback()
        raise

    try:
        log = SystemLog(
            action="Attendance Change Approved",
            entity_type="HRAttendanceChangeRequest",
            entity_id=req.id,
            entity_name=f"{emp.name} ({req.attendance_date.isoformat()})",
            details=f"{current_user.name} approved attendance change for {emp.name} on {req.attendance_date.strftime('%d-%m-%Y')}: {req.old_status} → {req.new_status}. Requested by {req.requested_by_name}.",
            user=current_user.name,
            workspace=_hr_log_workspace(emp.hr_department or "head_office"),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "request": _serialize_att_change_req(req)}


@router.post("/attendance/change-requests/{req_id}/reject")
def reject_attendance_change_request(
    req_id: int,
    payload: AttendanceChangeReviewPayload = AttendanceChangeReviewPayload(),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    req = db.get(HRAttendanceChangeRequest, req_id)
    if not req:
        raise HTTPException(404, "Approval request not found.")
    if req.status != "pending":
        raise HTTPException(400, f"Request is already {req.status}.")
    approver = _get_configured_att_approver(db)
    if not (current_user.is_super_admin or (approver and current_user.id == approver.id)):
        raise HTTPException(403, "Only the configured approver or Super Admin can reject this request.")

    req.status = "rejected"
    req.reviewed_by_id = current_user.id
    req.reviewed_by_name = current_user.name
    req.reviewed_at = datetime.utcnow()
    req.review_remarks = (payload.remarks or "").strip() or None
    db.commit()
    db.refresh(req)

    try:
        emp = req.employee
        log = SystemLog(
            action="Attendance Change Rejected",
            entity_type="HRAttendanceChangeRequest",
            entity_id=req.id,
            entity_name=f"{emp.name if emp else req.employee_id} ({req.attendance_date.isoformat()})",
            details=f"{current_user.name} rejected attendance change for {emp.name if emp else req.employee_id} on {req.attendance_date.strftime('%d-%m-%Y')}: {req.old_status} → {req.new_status}." + (f" Remarks: {req.review_remarks}" if req.review_remarks else ""),
            user=current_user.name,
            workspace=_hr_log_workspace(req.hr_department or "head_office"),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "request": _serialize_att_change_req(req)}


# ─────────────────────────────────────────────
# OT (Overtime) – Save & Fetch
# ─────────────────────────────────────────────

class OTMarkRequest(BaseModel):
    employee_id: int
    attendance_date: date
    ot_hours: float
    ot_remarks: Optional[str] = None


@router.post("/attendance/ot")
def mark_ot(
    payload: OTMarkRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Save/update overtime hours for a specific employee & date.
    Does NOT change the existing attendance status (P/A/TR etc.).
    If no attendance record exists for that date, creates one (status kept as-is or we raise error).
    """
    if payload.attendance_date > date.today():
        raise HTTPException(400, "Future dates ke liye OT mark nahi kar sakte.")

    if payload.ot_hours < 0:
        raise HTTPException(400, "OT hours negative nahi ho sakti.")

    emp = _get_dept_employee(db, payload.employee_id, dept)
    if not emp.is_active:
        raise HTTPException(400, f"Cannot mark OT: {emp.name} is Inactive.")
    if emp.date_of_joining and payload.attendance_date < emp.date_of_joining:
        raise HTTPException(
            400,
            f"Cannot mark OT for {emp.name} before joining date ({emp.date_of_joining.strftime('%d-%m-%Y')}).",
        )

    existing = db.query(HRAttendance).filter(
        HRAttendance.employee_id == payload.employee_id,
        HRAttendance.attendance_date == payload.attendance_date,
    ).first()
    if existing and _is_attendance_locked(existing):
        raise HTTPException(403, "Attendance for this date is automatically locked after 48 hours.")

    if existing:
        # Update only OT fields — do NOT touch status
        existing.ot_hours = payload.ot_hours if payload.ot_hours > 0 else None
        existing.ot_remarks = payload.ot_remarks or None
        existing.updated_by = current_user.name
    else:
        # Create a new record with no status (unmarked) but with OT hours
        db.add(HRAttendance(
            employee_id=payload.employee_id,
            attendance_date=payload.attendance_date,
            status="P",   # default to Present for OT days
            month=payload.attendance_date.month,
            year=payload.attendance_date.year,
            ot_hours=payload.ot_hours if payload.ot_hours > 0 else None,
            ot_remarks=payload.ot_remarks or None,
            created_by=current_user.name,
        ))

    db.commit()

    # Activity log
    try:
        dt_str = payload.attendance_date.strftime("%d-%b-%Y")
        log = SystemLog(
            action="OT Marked",
            entity_type="HRAttendance",
            entity_name=emp.name,
            details=f"OT {payload.ot_hours} hrs for {emp.name} ({emp.employee_code}) on {dt_str} by {current_user.name}. Remarks: {payload.ot_remarks or '—'}",
            changed_fields=f"{dt_str}: OT = {payload.ot_hours} hrs",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {
        "success": True,
        "employee_id": payload.employee_id,
        "date": payload.attendance_date.isoformat(),
        "ot_hours": payload.ot_hours,
    }


@router.delete("/attendance/ot")
def clear_ot(
    employee_id: int = Query(...),
    attendance_date: date = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Clear OT hours for a specific employee & date."""
    emp = _get_dept_employee(db, employee_id, dept)
    existing = db.query(HRAttendance).filter(
        HRAttendance.employee_id == employee_id,
        HRAttendance.attendance_date == attendance_date,
    ).first()
    if existing:
        old_ot = existing.ot_hours
        existing.ot_hours = None
        existing.ot_remarks = None
        existing.updated_by = current_user.name
        db.commit()
        try:
            dt_str = attendance_date.strftime("%d-%b-%Y")
            log = SystemLog(
                action="OT Cleared",
                entity_type="HRAttendance",
                entity_id=emp.id,
                entity_name=emp.name,
                details=f"OT hours cleared for {emp.name} ({emp.employee_code}) on {dt_str} by {current_user.name}.",
                changed_fields=f"OT on {dt_str}: {old_ot or 0} hrs → Cleared",
                user=current_user.name,
                workspace=_hr_log_workspace(dept),
            )
            db.add(log)
            db.commit()
            db.refresh(log)
            notifications.broadcast(log)
        except Exception:
            pass
    return {"success": True}


# ─────────────────────────────────────────────
# Attendance Performance & Sunday Working Tracking (Selected Employees Only)
# ─────────────────────────────────────────────

class PerformanceSelectionUpdate(BaseModel):
    employee_ids: List[int]


def _build_performance_report(
    db: Session,
    month: int,
    year: int,
    employee_id: Optional[int] = None,
    sunday_working_only: bool = False,
    full_attendance_only: bool = False,
    search: Optional[str] = None,
    dept: str = "head_office",
) -> dict:
    """Compute monthly attendance performance & Sunday working metrics for selected employees only."""
    if not 1 <= month <= 12:
        raise HTTPException(400, "Month must be between 1 and 12.")
    days_in_month = calendar.monthrange(year, month)[1]

    tracked_ids = {
        row[0]
        for row in db.query(HRAttendanceTrackedEmployee.employee_id)
        .join(HREmployee, HRAttendanceTrackedEmployee.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department == dept)
        .all()
    }

    if not tracked_ids:
        return {
            "month": month,
            "year": year,
            "days_in_month": days_in_month,
            "selected_count": 0,
            "selected_employees": [],
            "employees": [],
            "summary": {
                "selected_count": 0,
                "filtered_count": 0,
                "total_present_days": 0,
                "sunday_working_days": 0,
                "weekly_off": 0,
                "holidays": 0,
                "absent_days": 0,
                "half_days": 0,
                "paid_leaves": 0,
                "unpaid_leaves": 0,
                "total_leaves": 0,
                "attendance_percentage": 0.0,
                "sunday_working_employees_count": 0,
                "full_attendance_employees_count": 0,
            },
        }

    selected_employees = (
        db.query(HREmployee)
        .filter(HREmployee.hr_department == dept, HREmployee.id.in_(tracked_ids))
        .order_by(HREmployee.display_order.asc(), HREmployee.id.asc())
        .all()
    )

    selected_employees_meta = [
        {
            "employee_id": emp.id,
            "employee_code": emp.employee_code,
            "name": emp.name,
            "designation": emp.designation,
            "location": emp.location,
            "weekly_off_day": getattr(emp, "weekly_off_day", None) or "Sunday",
            "group_name": getattr(emp, "group_name", None),
            "is_active": emp.is_active,
        }
        for emp in selected_employees
    ]

    att_records = (
        db.query(HRAttendance)
        .filter(
            HRAttendance.employee_id.in_(tracked_ids),
            HRAttendance.month == month,
            HRAttendance.year == year,
        )
        .all()
    )
    records_by_emp: dict = {}
    for rec in att_records:
        records_by_emp.setdefault(rec.employee_id, []).append(rec)

    from collections import Counter
    wo_counts_non_zero = [
        sum(1 for r in records_by_emp.get(e.id, []) if r.status == "WO")
        for e in selected_employees
    ]
    wo_counts_non_zero = [c for c in wo_counts_non_zero if c > 0]
    standard_wo_count = Counter(wo_counts_non_zero).most_common(1)[0][0] if wo_counts_non_zero else 0

    search_q = (search or "").strip().lower()
    rows = []
    sum_working_days = 0
    sum_effective_present = 0.0

    for emp in selected_employees:
        if employee_id is not None and emp.id != employee_id:
            continue
        if search_q:
            haystack = f"{emp.name or ''} {emp.employee_code or ''} {emp.designation or ''} {emp.location or ''}".lower()
            if search_q not in haystack:
                continue

        recs = records_by_emp.get(emp.id, [])
        day_status_map = {r.attendance_date.day: r.status for r in recs}
        att_summary = _summarize_attendance_records(recs)
        p_count = att_summary["present"]
        tr_count = att_summary["travel"]
        work_present = p_count + tr_count
        total_present = att_summary["total_paid_days"]

        weekly_off = att_summary["wo"]
        holidays = att_summary["hol"]
        absent = att_summary["absent"]
        half_deducted = att_summary["half"]
        half_no_deduction = att_summary["half_paid"]
        half_days = half_deducted + half_no_deduction
        paid_leaves = att_summary["paid_leave"]
        comp_leaves = att_summary["cl"]
        unpaid_leaves = att_summary["unpaid_leave"]
        total_leaves = paid_leaves + comp_leaves + unpaid_leaves

        # Expected working days in the month up to reference_days (excluding WO, HOL, and unmarked Sundays)
        today_dt = date.today()
        if (year, month) < (today_dt.year, today_dt.month):
            reference_days = days_in_month
        elif (year, month) == (today_dt.year, today_dt.month):
            max_marked_day = max(day_status_map.keys(), default=0)
            reference_days = max(today_dt.day, max_marked_day)
        else:
            reference_days = 0

        # Expected WO for this employee (adjusted if joined mid-month)
        doj = getattr(emp, "date_of_joining", None)
        expected_wo = standard_wo_count
        if doj:
            if (doj.year, doj.month) > (year, month):
                expected_wo = 0
            elif (doj.year, doj.month) == (year, month) and doj.day > 1:
                sundays_since_doj = sum(
                    1 for d in range(doj.day, reference_days + 1)
                    if date(year, month, d).weekday() == 6
                )
                expected_wo = min(standard_wo_count, sundays_since_doj)

        # Off-Day / Sunday Working: Sundays worked (P, TR, HD, HP, H) OR Weekly Off shortfall vs standard month WOs
        sunday_working_dates = sorted(
            r.attendance_date.isoformat()
            for r in recs
            if r.attendance_date.weekday() == 6 and r.status in ("P", "TR", "HD", "HP", "H")
        )
        unpaid_on_sunday = sum(
            1 for r in recs
            if r.attendance_date.weekday() == 6 and r.status in ("A", "UL")
        )
        effective_expected_wo = max(0, expected_wo - unpaid_on_sunday)
        wo_shortfall = 0
        if (
            effective_expected_wo > 0
            and weekly_off < effective_expected_wo
            and (weekly_off > 0 or len(recs) >= max(1, reference_days - 2))
        ):
            wo_shortfall = max(0, effective_expected_wo - weekly_off)

        sunday_working = max(len(sunday_working_dates), wo_shortfall)
        wo_shortfall_days = max(0, sunday_working - len(sunday_working_dates))

        working_days = 0
        for d in range(1, reference_days + 1):
            st_d = day_status_map.get(d)
            if st_d in ("WO", "HOL"):
                continue
            if st_d is None and date(year, month, d).weekday() == 6:
                continue
            working_days += 1

        effective_present = work_present + (half_days * 0.5)
        attendance_pct = round(min(100.0, (effective_present / working_days) * 100), 1) if working_days > 0 else 0.0
        is_full_attendance = bool(working_days > 0 and attendance_pct == 100.0)

        if sunday_working_only and sunday_working <= 0:
            continue
        if full_attendance_only and not is_full_attendance:
            continue

        sum_working_days += working_days
        sum_effective_present += effective_present

        rows.append({
            "employee_id": emp.id,
            "employee_code": emp.employee_code,
            "name": emp.name,
            "designation": emp.designation,
            "location": emp.location,
            "weekly_off_day": getattr(emp, "weekly_off_day", None) or "Sunday",
            "group_name": getattr(emp, "group_name", None),
            "is_active": emp.is_active,
            "present_only": p_count,
            "travel_days": tr_count,
            "work_present": work_present,
            "total_present": total_present,
            "sunday_working": sunday_working,
            "sunday_working_dates": sunday_working_dates,
            "expected_wo": expected_wo,
            "wo_shortfall_days": wo_shortfall_days,
            "weekly_off": weekly_off,
            "holidays": holidays,
            "absent": absent,
            "half_days": half_days,
            "half_days_deducted": half_deducted,
            "half_days_no_deduction": half_no_deduction,
            "paid_leaves": paid_leaves,
            "compensatory_leaves": comp_leaves,
            "unpaid_leaves": unpaid_leaves,
            "leaves": total_leaves,
            "working_days": working_days,
            "effective_present": effective_present,
            "attendance_percentage": attendance_pct,
            "is_full_attendance": is_full_attendance,
        })

    agg_pct = round((sum_effective_present / sum_working_days) * 100, 1) if sum_working_days > 0 else 0.0

    return {
        "month": month,
        "year": year,
        "days_in_month": days_in_month,
        "selected_count": len(selected_employees),
        "selected_employees": selected_employees_meta,
        "employees": rows,
        "summary": {
            "selected_count": len(selected_employees),
            "filtered_count": len(rows),
            "total_present_days": sum(r["total_present"] for r in rows),
            "sunday_working_days": sum(r["sunday_working"] for r in rows),
            "weekly_off": sum(r["weekly_off"] for r in rows),
            "holidays": sum(r["holidays"] for r in rows),
            "absent_days": sum(r["absent"] for r in rows),
            "half_days": sum(r["half_days"] for r in rows),
            "paid_leaves": sum(r["paid_leaves"] for r in rows),
            "unpaid_leaves": sum(r["unpaid_leaves"] for r in rows),
            "total_leaves": sum(r["leaves"] for r in rows),
            "attendance_percentage": agg_pct,
            "sunday_working_employees_count": sum(1 for r in rows if r["sunday_working"] > 0),
            "full_attendance_employees_count": sum(1 for r in rows if r["is_full_attendance"]),
        },
    }


@router.get("/attendance/performance/selection")
def get_performance_employee_selection(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Return all employees with their saved selection state for Performance & Sunday Working tracking."""
    employees = db.query(HREmployee).filter(HREmployee.hr_department == dept).order_by(HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    tracked_ids = {
        row[0]
        for row in db.query(HRAttendanceTrackedEmployee.employee_id)
        .join(HREmployee, HRAttendanceTrackedEmployee.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department == dept)
        .all()
    }
    return {
        "selected_ids": [e.id for e in employees if e.id in tracked_ids],
        "employees": [
            {
                "id": e.id,
                "employee_code": e.employee_code,
                "name": e.name,
                "designation": e.designation,
                "location": e.location,
                "is_active": e.is_active,
                "inactive_date": e.inactive_date.isoformat() if e.inactive_date else None,
                "selected": e.id in tracked_ids,
            }
            for e in employees
        ],
    }


@router.put("/attendance/performance/selection")
def update_performance_employee_selection(
    payload: PerformanceSelectionUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Persist checkbox selection of employees for Performance & Sunday Working tracking."""
    requested_ids = set(payload.employee_ids or [])
    valid_ids = set()
    if requested_ids:
        valid_ids = {
            row[0]
            for row in db.query(HREmployee.id).filter(HREmployee.hr_department == dept, HREmployee.id.in_(requested_ids)).all()
        }

    existing_rows = (
        db.query(HRAttendanceTrackedEmployee)
        .join(HREmployee, HRAttendanceTrackedEmployee.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department == dept)
        .all()
    )
    existing_ids = {r.employee_id for r in existing_rows}

    to_remove = existing_ids - valid_ids
    to_add = valid_ids - existing_ids

    if to_remove:
        db.query(HRAttendanceTrackedEmployee).filter(
            HRAttendanceTrackedEmployee.employee_id.in_(to_remove)
        ).delete(synchronize_session=False)

    for emp_id in sorted(to_add):
        db.add(HRAttendanceTrackedEmployee(
            employee_id=emp_id,
            selected_by=current_user.name,
        ))

    db.commit()

    try:
        log = SystemLog(
            action="Attendance Performance Selection Updated",
            entity_type="HRAttendanceTrackedEmployee",
            entity_name="Performance Tracking",
            details=f"{current_user.name} updated tracked employees for Attendance Performance & Sunday Working ({len(valid_ids)} selected).",
            changed_fields=f"Selected Employees: {len(valid_ids)}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    ordered_ids = [
        row[0]
        for row in db.query(HREmployee.id)
        .filter(HREmployee.id.in_(valid_ids))
        .order_by(HREmployee.display_order.asc(), HREmployee.id.asc())
        .all()
    ] if valid_ids else []

    return {"success": True, "selected_ids": ordered_ids, "selected_count": len(ordered_ids)}


@router.get("/attendance/performance")
def get_attendance_performance_report(
    month: int = Query(...),
    year: int = Query(...),
    employee_id: Optional[int] = Query(None),
    sunday_working_only: bool = Query(False),
    full_attendance_only: bool = Query(False),
    search: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Fetch Attendance Performance & Sunday Working report for selected employees only."""
    return _build_performance_report(
        db=db,
        month=month,
        year=year,
        employee_id=employee_id,
        sunday_working_only=sunday_working_only,
        full_attendance_only=full_attendance_only,
        search=search,
        dept=dept,
    )


@router.get("/attendance/performance/export")
def export_attendance_performance_excel(
    month: int = Query(...),
    year: int = Query(...),
    employee_id: Optional[int] = Query(None),
    sunday_working_only: bool = Query(False),
    full_attendance_only: bool = Query(False),
    search: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Export Attendance Performance & Sunday Working report (selected employees only) to Excel (.xlsx)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    report = _build_performance_report(
        db=db,
        month=month,
        year=year,
        employee_id=employee_id,
        sunday_working_only=sunday_working_only,
        full_attendance_only=full_attendance_only,
        search=search,
        dept=dept,
    )

    MONTH_NAMES = [
        "", "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ]
    month_label = MONTH_NAMES[month] if 1 <= month <= 12 else str(month)

    wb = Workbook()
    ws = wb.active
    ws.title = "Performance & Off-Day Working"

    headers = [
        "S.No",
        "Employee Name",
        "Employee Code",
        "Designation",
        "Location",
        "Total Present",
        "Off-Day Working",
        "Weekly Off",
        "Holidays",
        "Absent",
        "Half Day",
        "Paid Leaves",
        "Unpaid Leaves",
        "Total Leaves",
        "Attendance %",
        "Off-Day Working Details",
    ]
    ws.append(headers)
    style_header_row(ws, len(headers))

    thin_border = Border(
        left=Side(style="thin", color="D1D5DB"),
        right=Side(style="thin", color="D1D5DB"),
        top=Side(style="thin", color="D1D5DB"),
        bottom=Side(style="thin", color="D1D5DB"),
    )

    for idx, emp in enumerate(report["employees"], start=1):
        detail_parts = [
            datetime.strptime(d, "%Y-%m-%d").strftime("%d %b")
            for d in emp["sunday_working_dates"]
        ]
        if emp.get("wo_shortfall_days", 0) > 0:
            detail_parts.append(f"WO {emp['weekly_off']}/{emp['expected_wo']}")
        sunday_dates_str = ", ".join(detail_parts) if detail_parts else "-"
        ws.append([
            idx,
            emp["name"],
            emp["employee_code"],
            emp["designation"] or "-",
            emp["location"] or "-",
            emp["total_present"],
            emp["sunday_working"],
            emp["weekly_off"],
            emp["holidays"],
            emp["absent"],
            emp["half_days"],
            emp["paid_leaves"],
            emp["unpaid_leaves"],
            emp["leaves"],
            f"{emp['attendance_percentage']}%",
            sunday_dates_str,
        ])

    # Summary / Totals row
    s = report["summary"]
    if report["employees"]:
        total_row_idx = len(report["employees"]) + 2
        ws.append([
            "",
            f"TOTAL ({len(report['employees'])} Selected)",
            "",
            "",
            "",
            s["total_present_days"],
            s["sunday_working_days"],
            s["weekly_off"],
            s["holidays"],
            s["absent_days"],
            s["half_days"],
            s["paid_leaves"],
            s["unpaid_leaves"],
            s["total_leaves"],
            f"{s['attendance_percentage']}%",
            "",
        ])
        total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
        total_font = Font(bold=True, size=10)
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=total_row_idx, column=col_idx)
            c.fill = total_fill
            c.font = total_font
            c.border = thin_border
            c.alignment = Alignment(horizontal="center" if col_idx not in (2, 4, 5, 16) else "left", vertical="center")

    for row_idx in range(2, len(report["employees"]) + 2):
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=row_idx, column=col_idx)
            c.border = thin_border
            c.alignment = Alignment(horizontal="center" if col_idx not in (2, 4, 5, 16) else "left", vertical="center")

    col_widths = [8, 24, 15, 18, 16, 14, 16, 12, 11, 10, 11, 12, 14, 13, 14, 28]
    for col_idx, w in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    filename = f"Attendance_Performance_{month_label}_{year}.xlsx"
    return make_excel_response(wb, filename)




@router.get("/salary/config")
def get_salary_config(db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    return _get_config(db, dept)


@router.put("/salary/config")
def update_salary_config(
    payload: SalaryConfigUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    for key, value in payload.configs.items():
        row = db.query(HRSalaryConfig).filter(HRSalaryConfig.config_key == key, HRSalaryConfig.hr_department == dept).first()
        if row:
            row.config_value = str(value)
            row.updated_by = current_user.name
        else:
            db.add(HRSalaryConfig(config_key=key, config_value=str(value), updated_by=current_user.name, hr_department=dept))
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        cfg_summary = ", ".join(f"{k}: {v}" for k, v in payload.configs.items())
        log = SystemLog(
            action="Salary Config Updated",
            entity_type="HRSalaryConfig",
            entity_name="Salary Rules",
            details=f"Salary configuration updated by {current_user.name}: {cfg_summary}.",
            changed_fields=cfg_summary,
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _get_config(db, dept)


# ─────────────────────────────────────────────
# Salary
# ─────────────────────────────────────────────

def _normalize_day_count(val: float):
    rounded = round(float(val or 0), 1)
    return int(rounded) if rounded == int(rounded) else rounded


def _summarize_attendance_records(att_records, half_day_factor: float = 0.5) -> dict:
    """Count attendance statuses and compute total paid days from HRAttendance rows."""
    half_paid = sum(1 for a in att_records if a.status in ("HD", "HP"))
    half_leave_worked = sum(
        0.5 for a in att_records
        if a.status in ("PL", "L", "CCL") and getattr(a, "leave_duration", None) == 0.5
    )
    present = _normalize_day_count(sum(1 for a in att_records if a.status == "P") + half_paid * 0.5 + half_leave_worked)
    travel = sum(1 for a in att_records if a.status == "TR")
    absent = sum(1 for a in att_records if a.status == "A")
    half = sum(1 for a in att_records if a.status == "H")
    paid_leave = _normalize_day_count(
        sum(float(a.leave_duration if getattr(a, "leave_duration", None) is not None else 1.0) for a in att_records if a.status in ("L", "PL"))
        + half_paid * 0.5
    )
    comp_leave = sum(1 for a in att_records if a.status == "CL")
    casual_leave = _normalize_day_count(sum(float(a.leave_duration if getattr(a, "leave_duration", None) is not None else 1.0) for a in att_records if a.status == "CCL"))
    unpaid_leave = sum(1 for a in att_records if a.status == "UL")
    wo = sum(1 for a in att_records if a.status == "WO")
    hol = sum(1 for a in att_records if a.status == "HOL")
    total_paid_days = _normalize_day_count(
        present + travel + paid_leave + comp_leave + casual_leave + wo + hol + half * half_day_factor
    )
    return {
        "present": present,
        "travel": travel,
        "absent": absent,
        "half": half,
        "half_paid": half_paid,
        "paid_leave": paid_leave,
        "cl": comp_leave,
        "ccl": casual_leave,
        "unpaid_leave": unpaid_leave,
        "wo": wo,
        "hol": hol,
        "total_paid_days": total_paid_days,
    }


def _build_salary_paid_days_map(salaries: List[HRSalary], db: Session, half_day_factor: Optional[float] = None, dept: str = "head_office") -> dict:
    """Batch-resolve total paid days (P + TR + PL + HD + WO + HOL + H*factor) per salary ID."""
    if not salaries:
        return {}
    if half_day_factor is None:
        cfg = _get_config(db, dept)
        half_day_factor = float(cfg.get("half_day_factor", 0.5))
    emp_ids = {s.employee_id for s in salaries}
    months = {s.month for s in salaries}
    years = {s.year for s in salaries}
    att_rows = (
        db.query(HRAttendance)
        .filter(
            HRAttendance.employee_id.in_(emp_ids),
            HRAttendance.month.in_(months),
            HRAttendance.year.in_(years),
        )
        .all()
    )
    by_key: dict = {}
    for rec in att_rows:
        by_key.setdefault((rec.employee_id, rec.month, rec.year), []).append(rec)

    result = {}
    for s in salaries:
        recs = by_key.get((s.employee_id, s.month, s.year))
        if recs:
            result[s.id] = _summarize_attendance_records(recs, half_day_factor)["total_paid_days"]
        else:
            fallback = (
                float(s.present_days or 0)
                + float(s.paid_leave_days or 0)
                + float(s.weekly_offs or 0)
                + float(s.holidays or 0)
                + float(s.half_days or 0) * half_day_factor
            )
            result[s.id] = _normalize_day_count(fallback if fallback > 0 else float(s.total_working_days or 0))
    return result


def _calculate_salary(emp: HREmployee, month: int, year: int, cfg: dict, db: Session, overrides: dict) -> dict:
    import calendar as cal_module
    days_in_month = cal_module.monthrange(year, month)[1]

    # Divisor for per-day calculation: default to total calendar days in that month
    raw_working_days = cfg.get("working_days_per_month")
    try:
        cfg_val = int(raw_working_days) if raw_working_days else days_in_month
        # If configured as 30 or 31 (calendar month mode), adapt to the actual days in current month
        if cfg_val in (30, 31):
            working_days = days_in_month
        elif cfg_val > 0:
            working_days = cfg_val
        else:
            working_days = days_in_month
    except (ValueError, TypeError):
        working_days = days_in_month

    half_day_factor = float(cfg.get("half_day_factor", 0.5))

    att_records = db.query(HRAttendance).filter(
        HRAttendance.employee_id == emp.id,
        HRAttendance.month == month,
        HRAttendance.year == year,
    ).all()

    att_summary = _summarize_attendance_records(att_records, half_day_factor)
    present = att_summary["present"]
    travel = att_summary["travel"]
    absent = att_summary["absent"]
    half = att_summary["half"]
    half_paid = att_summary["half_paid"]
    paid_leave = att_summary["paid_leave"]
    comp_leave = att_summary["cl"]
    casual_leave = att_summary["ccl"]
    unpaid_leave = att_summary["unpaid_leave"]
    wo = att_summary["wo"]
    hd = att_summary["hol"]

    # IMPORTANT:
    # 1) Weekly Off (WO), Holiday (HOL), Paid Leave (PL/L), Compensatory Leave (CL), Casual Leave (CCL), Travel (TR), and Half Day (HD/HP) are 100% PAID (no salary cut).
    # 2) Travel (TR) counts as Present on official tour/duty.
    # 3) Half Day (H) is paid half_day_factor (0.5), remainder (0.5) is deducted.
    # 4) Half Day (HD/HP) is 100% paid (no deduction).
    # 5) Unpaid Leave (UL) and Absent (A) have full day salary deducted (paise katenge).
    total_paid_days = att_summary["total_paid_days"]
    total_present_days = total_paid_days

    # Detect unmarked/missing days in the month (e.g. joined mid-month or unrecorded dates)
    total_marked = present + travel + absent + half + paid_leave + comp_leave + casual_leave + unpaid_leave + wo + hd
    unmarked_days = max(0, days_in_month - total_marked)

    present_salary = float(emp.present_salary or 0)
    # Per day salary based on actual calendar days in the salary month
    per_day = int(round(present_salary / days_in_month)) if days_in_month else 0

    overtime = float(overrides.get("overtime_amount") or 0)
    allowances = float(overrides.get("allowances") or 0)   # kept for legacy/bonus use
    bonus = float(overrides.get("bonus") or 0)

    # Deductions summary for information display:
    absent_deduction = int(round(per_day * absent))
    unpaid_leave_deduction = int(round(per_day * unpaid_leave))
    half_deduction = int(round(per_day * half * (1 - half_day_factor)))
    unmarked_deduction = int(round(per_day * unmarked_days))
    salary_deduction = int(round(absent_deduction + unpaid_leave_deduction + half_deduction + unmarked_deduction))

    # ── EXCEL SALARY SHEET CALCULATION LOGIC ─────────────────────────────
    # 1. Monthly Component Calculations
    # Medical Allowance = 5% of Present Salary
    monthly_medical = int(round(present_salary * 0.05))

    # Basic Salary & CONV (Conveyance Allowance) & HRA:
    # If Present Salary > 25,000:
    #   Basic = 50% of Present Salary
    #   HRA = 25% of Present Salary
    #   CONV = 20% of Present Salary
    # If Present Salary <= 25,000:
    #   Basic = Fixed ₹12,750
    #   CONV = 10% of Present Salary
    #   HRA = Present Salary - Basic Salary - CONV - Medical Allowance
    if present_salary > 25000:
        monthly_conveyance = int(round(present_salary * 0.20))
        monthly_basic = int(round(present_salary * 0.50))
        monthly_hra = int(round(present_salary * 0.25))
    else:
        monthly_conveyance = int(round(present_salary * 0.10))
        monthly_basic = 12750 if present_salary > 0 else 0
        calc_hra = int(round(present_salary - monthly_basic - monthly_conveyance - monthly_medical))
        monthly_hra = calc_hra

    monthly_gross = int(round(monthly_basic + monthly_hra + monthly_conveyance + monthly_medical))

    # 2. Attendance-Based Payable Calculation
    # Formula: Payable Component = Monthly Component * Paid Days / Total Days in Salary Month
    attendance_ratio = (total_paid_days / days_in_month) if days_in_month > 0 else 0.0

    # Payable components (can be overridden by user if custom amount entered)
    if overrides.get("basic_amount") is not None:
        payable_basic = int(round(float(overrides["basic_amount"])))
    else:
        payable_basic = int(round(monthly_basic * attendance_ratio))

    if overrides.get("conveyance_amount") is not None:
        payable_conveyance = int(round(float(overrides["conveyance_amount"])))
    else:
        payable_conveyance = int(round(monthly_conveyance * attendance_ratio))

    if overrides.get("medical_amount") is not None:
        payable_medical = int(round(float(overrides["medical_amount"])))
    else:
        payable_medical = int(round(monthly_medical * attendance_ratio))

    if overrides.get("hra_amount") is not None:
        payable_hra = int(round(float(overrides["hra_amount"])))
    elif present_salary > 25000:
        payable_hra = int(round(monthly_hra * attendance_ratio))
    else:
        # HRA = (Monthly Salary * Total Paid Days / Total Days in Month) - Basic - CONV - Medical (preserves negative HRA)
        earned_salary = int(round(present_salary * attendance_ratio))
        payable_hra = earned_salary - payable_basic - payable_conveyance - payable_medical

    # Gross Salary = Basic Salary + HRA + CONV + Medical Allowance
    gross_salary = int(round(payable_basic + payable_hra + payable_conveyance + payable_medical))

    # Travel Allowance (additional earning)
    if overrides.get("travel_allowance_amount") is not None:
        travel_allowance_amount = int(round(float(overrides["travel_allowance_amount"])))
    else:
        travel_rate = float(cfg.get("travel_allowance_rate", 0))
        travel_allowance_amount = int(round(travel * travel_rate))

    # OT Amount Calculation:
    # Formula: (Monthly Salary / Days in Month / OT Hours Divisor) × Approved OT Hours
    # OT Hours Divisor = configurable (default 12 hours/day)
    total_ot_hours = 0.0
    if overrides.get("overtime_amount") is not None and float(overrides["overtime_amount"] or 0) > 0:
        # Manual override from salary modal
        overtime = int(round(float(overrides["overtime_amount"])))
    else:
        # Auto-calculate from attendance OT hours
        ot_hours_divisor = float(cfg.get("ot_hours_divisor", 12))
        # Fetch total OT hours for this employee & month from attendance records
        ot_records = db.query(HRAttendance).filter(
            HRAttendance.employee_id == emp.id,
            HRAttendance.month == month,
            HRAttendance.year == year,
            HRAttendance.ot_hours != None,
        ).all()
        total_ot_hours = sum(float(r.ot_hours or 0) for r in ot_records)
        if total_ot_hours > 0 and days_in_month > 0 and ot_hours_divisor > 0:
            overtime = int(round((present_salary / days_in_month / ot_hours_divisor) * total_ot_hours))
        else:
            overtime = 0

    # Total Earnings = Gross + OT + TA
    total_earnings = int(round(gross_salary + overtime + travel_allowance_amount))

    # 3. Deductions (PF & ESI checked independently against dedicated tables):
    pf_rec = db.query(HRPFDetail).filter(HRPFDetail.employee_id == emp.id).first()
    has_pf_record = pf_rec is not None and bool((pf_rec.uan_number or "").strip())
    pf_applicable = bool(has_pf_record and pf_rec.pf_applicable)

    esi_rec = db.query(HRESIDetail).filter(HRESIDetail.employee_id == emp.id).first()
    has_esi_record = esi_rec is not None and bool((esi_rec.ip_number or "").strip())
    esi_applicable = bool(has_esi_record and esi_rec.esi_applicable)

    # PF Deduction Logic:
    # - Applied ONLY if PF details exist AND PF Applicable = Yes
    # - If monthly Basic Salary > ₹25,000 → ₹3,000 pro-rated by paid days (attendance_ratio)
    # - If monthly Basic Salary ≤ ₹25,000 → 12% of payable Basic Salary (already pro-rated)
    # - If PF Applicable = No or PF details unavailable → ₹0
    if not pf_applicable:
        pf_deduction = 0
    elif overrides.get("pf_deduction") is not None:
        pf_deduction = int(round(float(overrides["pf_deduction"])))
    else:
        if monthly_basic > 25000:
            pf_deduction = int(round(3000 * attendance_ratio))
        else:
            pf_deduction = int(round(payable_basic * 12 / 100))

    # ESI Deduction Logic:
    # - Applied ONLY if ESI details exist AND ESI Applicable = Yes
    # - 0.75% of Gross Earned Salary
    # - If ESI Applicable = No or ESI details unavailable → ₹0
    if not esi_applicable:
        esi_deduction = 0
    elif overrides.get("esi_deduction") is not None:
        esi_deduction = int(round(float(overrides["esi_deduction"])))
    else:
        esi_deduction = int(round(gross_salary * 0.75 / 100))

    # TDS on Gross Salary (or user override)
    if overrides.get("tds_deduction") is not None:
        tds_deduction = int(round(float(overrides["tds_deduction"])))
    else:
        tds_pct = float(cfg.get("tds_percentage", 0))
        tds_deduction = int(round(gross_salary * tds_pct / 100))

    advance = int(round(float(overrides.get("advance_deduction") or 0)))
    other = int(round(float(overrides.get("other_deductions") or 0)))

    # Total deductions = PF + ESI + Advance + TDS + Other
    total_deductions = int(round(pf_deduction + esi_deduction + advance + tds_deduction + other))
    net = int(round(max(0, total_earnings - total_deductions)))

    return {
        "present_salary": present_salary,
        "total_working_days": working_days,
        "days_in_month": days_in_month,
        "present_days": present,
        "travel_days": travel,
        "paid_leave_days": paid_leave,
        "unpaid_leave_days": unpaid_leave,
        "absent_days": absent,
        "half_days": half,
        "weekly_offs": wo,
        "holidays": hd,
        "total_present_days": total_present_days,
        "total_paid_days": total_paid_days,
        "unmarked_days": unmarked_days,
        "per_day_salary": per_day,
        # Monthly Components (Structure)
        "monthly_basic": monthly_basic,
        "monthly_hra": monthly_hra,
        "monthly_conveyance": monthly_conveyance,
        "monthly_medical": monthly_medical,
        "monthly_gross": monthly_gross,
        # Payable Components (Attendance-adjusted)
        "base_salary": payable_basic,
        "basic_salary": payable_basic,
        "hra": payable_hra,
        "conveyance": payable_conveyance,
        "conveyance_amount": payable_conveyance,
        "medical_allowance": payable_medical,
        "medical_amount": payable_medical,
        "gross_salary": gross_salary,
        "overtime_amount": overtime,
        "total_ot_hours": total_ot_hours if "total_ot_hours" in dir() else 0,
        "travel_allowance": travel_allowance_amount,
        "total_earnings": total_earnings,
        # Deductions
        "allowances": allowances,
        "bonus": bonus,
        "absent_deduction": absent_deduction,
        "unpaid_leave_deduction": unpaid_leave_deduction,
        "half_deduction": half_deduction,
        "unmarked_deduction": unmarked_deduction,
        "salary_deduction": 0.0,
        "attendance_deduction_info": salary_deduction,
        "advance_deduction": advance,
        "other_deductions": other,
        "pf_deduction": pf_deduction,
        "esi_deduction": esi_deduction,
        "has_pf_record": has_pf_record,
        "pf_applicable": pf_applicable,
        "has_esi_record": has_esi_record,
        "esi_applicable": esi_applicable,
        "tds_deduction": tds_deduction,
        "total_deductions": total_deductions,
        "net_salary": net,
    }


def _salary_to_dict(s: HRSalary, total_paid_days: Optional[float] = None, db: Optional[Session] = None) -> dict:
    if total_paid_days is None and db is not None:
        total_paid_days = _build_salary_paid_days_map([s], db).get(s.id)
    if total_paid_days is None:
        fallback = (
            float(s.present_days or 0)
            + float(s.paid_leave_days or 0)
            + float(s.weekly_offs or 0)
            + float(s.holidays or 0)
            + float(s.half_days or 0) * 0.5
        )
        total_paid_days = _normalize_day_count(fallback if fallback > 0 else float(s.total_working_days or 0))
    d = {
        "id": s.id,
        "employee_id": s.employee_id,
        "month": s.month,
        "year": s.year,
        "present_salary": float(s.present_salary or 0),
        "total_working_days": s.total_working_days,
        "present_days": float(s.present_days or 0),
        "total_paid_days": total_paid_days,
        "paid_leave_days": float(s.paid_leave_days or 0),
        "unpaid_leave_days": float(s.unpaid_leave_days or 0),
        "absent_days": float(s.absent_days or 0),
        "half_days": float(s.half_days or 0),
        "weekly_offs": float(s.weekly_offs or 0),
        "holidays": float(s.holidays or 0),
        "basic_salary": float(s.basic_salary or 0),
        "hra": float(s.hra or 0),
        "conveyance": float(s.conveyance or 0),
        "medical_allowance": float(s.medical_allowance or 0),
        "overtime_amount": float(s.overtime_amount or 0),
        "allowances": float(s.allowances or 0),
        "bonus": float(s.bonus or 0),
        "travel_allowance": float(s.travel_allowance or 0),
        "total_earnings": float(s.total_earnings or 0),
        "gross_salary": float(s.gross_salary or 0),
        "salary_deduction": float(s.salary_deduction or 0),
        "advance_deduction": float(s.advance_deduction or 0),
        "pf_deduction": float(s.pf_deduction or 0),
        "esi_deduction": float(s.esi_deduction or 0),
        "tds_deduction": float(s.tds_deduction or 0),
        "other_deductions": float(s.other_deductions or 0),
        "total_deductions": float(s.total_deductions or 0),
        "net_salary": float(s.net_salary or 0),
        "payment_status": s.payment_status,
        "payment_date": s.payment_date.isoformat() if s.payment_date else None,
        "payment_mode": s.payment_mode,
        "transaction_ref": s.transaction_ref,
        "payment_proof_url": s.payment_proof_url,
        "remarks": s.remarks,
        "generated_by": s.generated_by,
        "approved_by": s.approved_by,
        "paid_by": s.paid_by,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }
    if s.employee:
        d["employee_name"] = s.employee.name
        d["employee_code"] = s.employee.employee_code
        d["designation"] = s.employee.designation
        d["location"] = s.employee.location
        d["group_name"] = getattr(s.employee, "group_name", None)
        d["bank_account_number"] = s.employee.bank_account_number or ""
        d["bank_ifsc"] = s.employee.bank_ifsc or ""
        d["bank_name"] = s.employee.bank_name or ""
        d["display_order"] = getattr(s.employee, "display_order", 0) or 0
    return d


class SalaryPreviewRequest(BaseModel):
    employee_id: int
    month: int
    year: int
    overtime_amount: Optional[float] = 0
    allowances: Optional[float] = 0
    bonus: Optional[float] = 0
    advance_deduction: Optional[float] = 0
    pf_deduction: Optional[float] = None
    esi_deduction: Optional[float] = None
    tds_deduction: Optional[float] = None
    other_deductions: Optional[float] = 0
    travel_allowance_amount: Optional[float] = 0
    hra_amount: Optional[float] = None
    conveyance_amount: Optional[float] = None
    medical_amount: Optional[float] = None
    force_recalc: bool = False


@router.post("/salary/preview")
def preview_salary(
    payload: SalaryPreviewRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """
    Calculate salary for preview without saving. Works even if attendance is not closed.
    Returns full calculation breakdown + employee info + attendance summary.
    """
    emp = _get_dept_employee(db, payload.employee_id, dept)

    import calendar as cal_module
    days_in_month = cal_module.monthrange(payload.year, payload.month)[1]

    att_records = db.query(HRAttendance).filter(
        HRAttendance.employee_id == payload.employee_id,
        HRAttendance.month == payload.month,
        HRAttendance.year == payload.year,
    ).all()

    half_paid = sum(1 for a in att_records if a.status in ("HD", "HP"))
    half_leave_worked = sum(
        0.5 for a in att_records
        if a.status in ("PL", "L", "CCL") and getattr(a, "leave_duration", None) == 0.5
    )
    present = _normalize_day_count(sum(1 for a in att_records if a.status == "P") + half_paid * 0.5 + half_leave_worked)
    travel = sum(1 for a in att_records if a.status == "TR")
    absent = sum(1 for a in att_records if a.status == "A")
    half = sum(1 for a in att_records if a.status == "H")
    paid_leave = _normalize_day_count(
        sum(float(a.leave_duration if getattr(a, "leave_duration", None) is not None else 1.0) for a in att_records if a.status in ("L", "PL"))
        + half_paid * 0.5
    )
    comp_leave = sum(1 for a in att_records if a.status == "CL")
    casual_leave = round(sum(float(a.leave_duration if getattr(a, "leave_duration", None) is not None else 1.0) for a in att_records if a.status == "CCL"), 2)
    unpaid_leave = sum(1 for a in att_records if a.status == "UL")
    wo = sum(1 for a in att_records if a.status == "WO")
    hd = sum(1 for a in att_records if a.status in ("HOL",))

    cfg = _get_config(db, dept)
    overrides = {
        "overtime_amount": payload.overtime_amount,
        "allowances": payload.allowances,
        "bonus": payload.bonus,
        "advance_deduction": payload.advance_deduction,
        "pf_deduction": payload.pf_deduction,
        "esi_deduction": payload.esi_deduction,
        "tds_deduction": payload.tds_deduction,
        "other_deductions": payload.other_deductions,
        "travel_allowance_amount": payload.travel_allowance_amount,
        "hra_amount": payload.hra_amount,
        "conveyance_amount": payload.conveyance_amount,
        "medical_amount": payload.medical_amount,
    }
    calc = _calculate_salary(emp, payload.month, payload.year, cfg, db, overrides)

    # Check if salary already exists for this employee/month/year
    existing_salary = db.query(HRSalary).filter(
        HRSalary.employee_id == payload.employee_id,
        HRSalary.month == payload.month,
        HRSalary.year == payload.year,
    ).first()

    is_salary_out_of_sync = False
    if existing_salary:
        is_salary_out_of_sync = (
            existing_salary.payment_status != "Paid"
            and (
                (float(existing_salary.hra or 0) == 0 and float(calc["hra"]) < 0)
                or float(existing_salary.basic_salary or 0) != float(calc["basic_salary"])
                or float(existing_salary.present_salary or 0) != float(calc["present_salary"])
            )
        )
        if not payload.force_recalc and payload.hra_amount is None and payload.conveyance_amount is None and payload.medical_amount is None:
            saved_adv = float(existing_salary.advance_deduction or 0)
            saved_other = float(existing_salary.other_deductions or 0)
            if is_salary_out_of_sync:
                # Attendance or formula changed: keep live Basic, HRA, CONV, Med, PF, ESI, TDS, OT, TA
                # while preserving manual advance/other deductions.
                calc["advance_deduction"] = saved_adv
                calc["other_deductions"] = saved_other
                calc["total_deductions"] = int(round(calc["pf_deduction"] + calc["esi_deduction"] + calc["tds_deduction"] + saved_adv + saved_other))
                calc["net_salary"] = int(round(max(0, calc["total_earnings"] - calc["total_deductions"])))
            else:
                if existing_salary.payment_status == "Paid":
                    calc["present_salary"] = float(existing_salary.present_salary if existing_salary.present_salary is not None else calc["present_salary"])
                    calc["base_salary"] = float(existing_salary.basic_salary if existing_salary.basic_salary is not None else 0)
                    calc["basic_salary"] = calc["base_salary"]
                calc["hra"] = float(existing_salary.hra if existing_salary.hra is not None else 0)
                calc["conveyance"] = float(existing_salary.conveyance if existing_salary.conveyance is not None else 0)
                calc["conveyance_amount"] = calc["conveyance"]
                calc["medical_allowance"] = float(existing_salary.medical_allowance if existing_salary.medical_allowance is not None else 0)
                calc["medical_amount"] = calc["medical_allowance"]
                calc["gross_salary"] = float(existing_salary.gross_salary or 0)
                calc["overtime_amount"] = float(existing_salary.overtime_amount or 0)
                calc["travel_allowance"] = float(existing_salary.travel_allowance or 0)
                calc["total_earnings"] = float(existing_salary.total_earnings or 0)
                calc["pf_deduction"] = float(existing_salary.pf_deduction or 0)
                calc["esi_deduction"] = float(existing_salary.esi_deduction or 0)
                calc["tds_deduction"] = float(existing_salary.tds_deduction or 0)
                calc["advance_deduction"] = saved_adv
                calc["other_deductions"] = saved_other
                calc["total_deductions"] = float(existing_salary.total_deductions or 0)
                calc["net_salary"] = float(existing_salary.net_salary or 0)

    close_rec = db.query(HRAttendanceClose).filter(
        HRAttendanceClose.hr_department == dept,
        HRAttendanceClose.month == payload.month,
        HRAttendanceClose.year == payload.year,
    ).first()

    MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June",
                   "July", "August", "September", "October", "November", "December"]

    return {
        "employee": {
            "id": emp.id,
            "employee_code": emp.employee_code,
            "name": emp.name,
            "designation": emp.designation or "",
            "date_of_joining": emp.date_of_joining.isoformat() if emp.date_of_joining else None,
            "starting_salary": float(emp.starting_salary or 0),
            "present_salary": float(emp.present_salary or 0),
            "location": emp.location or "",
        },
        "period": {
            "month": payload.month,
            "year": payload.year,
            "month_name": MONTH_NAMES[payload.month],
            "days_in_month": days_in_month,
        },
        "attendance_summary": {
            "total_calendar_days": days_in_month,
            "present": present,
            "travel": travel,
            "absent": absent,
            "half_day": half,
            "half_day_paid": half_paid,
            "paid_leave": paid_leave,
            "compensatory_leave": comp_leave,
            "casual_leave": casual_leave,
            "unpaid_leave": unpaid_leave,
            "weekly_off": wo,
            "holiday": hd,
            "total_present_days": calc["total_present_days"],
            "total_paid_days": calc["total_paid_days"],
        },
        "calculation": calc,
        "salary_config": cfg,
        "existing_salary_id": existing_salary.id if existing_salary else None,
        "existing_salary_status": existing_salary.payment_status if existing_salary else None,
        "existing_salary_data": _salary_to_dict(existing_salary, total_paid_days=calc["total_paid_days"]) if existing_salary else None,
        "is_salary_out_of_sync": is_salary_out_of_sync,
        "is_attendance_closed": bool(close_rec and close_rec.is_closed),
    }


@router.post("/salary/generate", status_code=201)
def generate_salary(
    payload: SalaryGenerateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    emp = _get_dept_employee(db, payload.employee_id, dept)
    if not emp.is_active:
        raise HTTPException(400, "Cannot generate salary for inactive employee.")

    existing = db.query(HRSalary).filter(
        HRSalary.employee_id == payload.employee_id,
        HRSalary.month == payload.month,
        HRSalary.year == payload.year,
    ).first()
    if existing:
        raise HTTPException(400, f"Salary already generated for {emp.name} ({payload.month}/{payload.year}).")

    cfg = _get_config(db, dept)
    overrides = {
        "overtime_amount": payload.overtime_amount,
        "allowances": payload.allowances,
        "bonus": payload.bonus,
        "advance_deduction": payload.advance_deduction,
        "pf_deduction": payload.pf_deduction,
        "esi_deduction": payload.esi_deduction,
        "tds_deduction": payload.tds_deduction,
        "other_deductions": payload.other_deductions,
        "travel_allowance_amount": payload.travel_allowance_amount,
        "hra_amount": payload.hra_amount,
        "conveyance_amount": payload.conveyance_amount,
        "medical_amount": payload.medical_amount,
    }
    calc = _calculate_salary(emp, payload.month, payload.year, cfg, db, overrides)

    sal = HRSalary(
        employee_id=payload.employee_id,
        month=payload.month,
        year=payload.year,
        generated_by=current_user.name,
        remarks=payload.remarks,
        **{k: v for k, v in calc.items() if hasattr(HRSalary, k)},
    )
    db.add(sal)
    db.commit()
    db.refresh(sal)

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[payload.month] if 1 <= payload.month <= 12 else str(payload.month)
        log = SystemLog(
            action="Salary Generated",
            entity_type="HRSalary",
            entity_name=emp.name,
            details=f"Salary for {emp.name} ({emp.employee_code}) generated for {m_name} {payload.year} by {current_user.name}. Net Salary: ₹{float(sal.net_salary or 0):,.2f}.",
            changed_fields=f"Net: ₹{float(sal.net_salary or 0):,.2f}, Basic: ₹{float(sal.basic_salary or 0):,.2f}, Present: {sal.present_days} days",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _salary_to_dict(sal, total_paid_days=calc["total_paid_days"])


@router.get("/salary")
def list_salaries(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    status: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    employee_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    target_depts = _target_depts(db, current_user, dept)
    q = db.query(HRSalary).join(HREmployee).filter(HREmployee.hr_department.in_(target_depts))
    if month:
        q = q.filter(HRSalary.month == month)
    if year:
        q = q.filter(HRSalary.year == year)
    if status:
        q = q.filter(HRSalary.payment_status == status)
    if group_name:
        q = q.filter(func.lower(func.trim(HREmployee.group_name)) == group_name.strip().lower())
    if employee_id:
        q = q.filter(HRSalary.employee_id == employee_id)
    salaries = q.order_by(HRSalary.year.desc(), HRSalary.month.desc(), HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    if dept == "all":
        cat_rank = _category_rank_map(db)
        salaries.sort(
            key=lambda s: (
                -(s.year or 0),
                -(s.month or 0),
                cat_rank.get((s.employee.hr_department if s.employee else None) or "head_office", 9999),
                (s.employee.display_order if s.employee and s.employee.display_order is not None else 0),
                s.employee_id,
            )
        )
    paid_days_map = _build_salary_paid_days_map(salaries, db, dept=dept)
    return [_salary_to_dict(s, total_paid_days=paid_days_map.get(s.id)) for s in salaries]


@router.get("/salary/export")
def export_salary_excel(
    month: int = Query(...),
    year: int = Query(...),
    status: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    mode: str = Query("proper"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    from openpyxl import Workbook
    from openpyxl.styles import Font

    target_depts = _target_depts(db, current_user, dept)
    q = db.query(HRSalary).join(HREmployee).filter(HREmployee.hr_department.in_(target_depts), HRSalary.month == month, HRSalary.year == year)
    if status:
        q = q.filter(HRSalary.payment_status == status)
    if group_name:
        q = q.filter(func.lower(func.trim(HREmployee.group_name)) == group_name.strip().lower())

    salaries = q.order_by(HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    if dept == "all":
        cat_rank = _category_rank_map(db)
        salaries.sort(
            key=lambda s: (
                cat_rank.get((s.employee.hr_department if s.employee else None) or "head_office", 9999),
                (s.employee.display_order if s.employee and s.employee.display_order is not None else 0),
                s.employee_id,
            )
        )
    if not salaries:
        raise HTTPException(404, "No salary records found to export.")

    paid_days_map = _build_salary_paid_days_map(salaries, db, dept=dept)
    rows_data = [_salary_to_dict(s, total_paid_days=paid_days_map.get(s.id)) for s in salaries]

    headers = [
        "SR No",
        "Employee Code",
        "Account No.",
        "IFSC Code",
        "Name",
        "Group Name",
        "Designation",
        "Salary",
        "Total Days",
        "Basic Salary",
        "HRA",
        "CONV",
        "Med. Allow.",
        "Gross Earned",
        "OT / TA",
        "PF",
        "ESI",
        "Adv.",
        "TDS",
        "Total Deductions",
        "Net Payable",
        "Status",
    ]

    def _populate_sheet(ws, items):
        ws.append(headers)
        style_header_row(ws, len(headers))

        totals = {
            "present_salary": 0.0,
            "basic_salary": 0.0,
            "hra": 0.0,
            "conveyance": 0.0,
            "medical_allowance": 0.0,
            "gross_salary": 0.0,
            "ot_ta": 0.0,
            "pf_deduction": 0.0,
            "esi_deduction": 0.0,
            "advance_deduction": 0.0,
            "tds_deduction": 0.0,
            "total_deductions": 0.0,
            "net_salary": 0.0,
        }

        for idx, sal in enumerate(items, start=1):
            ot_ta = round(float(sal.get("overtime_amount") or 0) + float(sal.get("travel_allowance") or 0), 2)
            totals["present_salary"] += float(sal.get("present_salary") or 0)
            totals["basic_salary"] += float(sal.get("basic_salary") or 0)
            totals["hra"] += float(sal.get("hra") or 0)
            totals["conveyance"] += float(sal.get("conveyance") or 0)
            totals["medical_allowance"] += float(sal.get("medical_allowance") or 0)
            totals["gross_salary"] += float(sal.get("gross_salary") or 0)
            totals["ot_ta"] += ot_ta
            totals["pf_deduction"] += float(sal.get("pf_deduction") or 0)
            totals["esi_deduction"] += float(sal.get("esi_deduction") or 0)
            totals["advance_deduction"] += float(sal.get("advance_deduction") or 0)
            totals["tds_deduction"] += float(sal.get("tds_deduction") or 0)
            totals["total_deductions"] += float(sal.get("total_deductions") or 0)
            totals["net_salary"] += float(sal.get("net_salary") or 0)

            ws.append([
                idx,
                sal.get("employee_code") or "",
                str(sal.get("bank_account_number") or ""),
                sal.get("bank_ifsc") or "",
                sal.get("employee_name") or "",
                sal.get("group_name") or "",
                sal.get("designation") or "",
                round(float(sal.get("present_salary") or 0), 2),
                float(sal.get("total_paid_days") or 0),
                round(float(sal.get("basic_salary") or 0), 2),
                round(float(sal.get("hra") or 0), 2),
                round(float(sal.get("conveyance") or 0), 2),
                round(float(sal.get("medical_allowance") or 0), 2),
                round(float(sal.get("gross_salary") or 0), 2),
                ot_ta,
                round(float(sal.get("pf_deduction") or 0), 2),
                round(float(sal.get("esi_deduction") or 0), 2),
                round(float(sal.get("advance_deduction") or 0), 2),
                round(float(sal.get("tds_deduction") or 0), 2),
                round(float(sal.get("total_deductions") or 0), 2),
                round(float(sal.get("net_salary") or 0), 2),
                sal.get("payment_status") or "",
            ])

        total_row_idx = ws.max_row + 1
        ws.append([
            "TOTAL",
            "",
            "",
            "",
            f"{len(items)} employee(s)",
            "",
            "",
            round(totals["present_salary"], 2),
            "",
            round(totals["basic_salary"], 2),
            round(totals["hra"], 2),
            round(totals["conveyance"], 2),
            round(totals["medical_allowance"], 2),
            round(totals["gross_salary"], 2),
            round(totals["ot_ta"], 2),
            round(totals["pf_deduction"], 2),
            round(totals["esi_deduction"], 2),
            round(totals["advance_deduction"], 2),
            round(totals["tds_deduction"], 2),
            round(totals["total_deductions"], 2),
            round(totals["net_salary"], 2),
            "",
        ])
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=total_row_idx, column=col_idx).font = Font(bold=True)

    wb = Workbook()
    month_name = calendar.month_name[month] if 1 <= month <= 12 else str(month)

    if mode == "group_wise":
        grouped = {}
        for row in rows_data:
            g_name = (row.get("group_name") or "").strip() or "Unassigned"
            grouped.setdefault(g_name, []).append(row)

        used_titles = set()
        first = True
        for g_name, items in grouped.items():
            clean_title = re.sub(r"[\[\]:*?/\\]", "_", g_name).strip() or "Group"
            base_title = clean_title[:31]
            sheet_title = base_title
            counter = 2
            while sheet_title.lower() in used_titles:
                suffix = f"_{counter}"
                sheet_title = f"{base_title[:31 - len(suffix)]}{suffix}"
                counter += 1
            used_titles.add(sheet_title.lower())

            if first:
                ws = wb.active
                ws.title = sheet_title
                first = False
            else:
                ws = wb.create_sheet(title=sheet_title)
            _populate_sheet(ws, items)

        filename = f"Salary_Sheet_GroupWise_{month_name}_{year}.xlsx"
        return make_excel_response(wb, filename)

    ws = wb.active
    ws.title = "Salary Sheet"
    _populate_sheet(ws, rows_data)
    filename = f"Salary_Sheet_{month_name}_{year}.xlsx"
    return make_excel_response(wb, filename)


@router.get("/salary/{sal_id}")
def get_salary(sal_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    s = _get_dept_salary(db, sal_id, dept)
    result = _salary_to_dict(s, db=db)
    result["audit_logs"] = [
        {"action": a.action, "old_status": a.old_status, "new_status": a.new_status,
         "changed_by": a.changed_by,
         "changed_at": a.changed_at.isoformat() if a.changed_at else None,
         "notes": a.notes}
        for a in s.audit_logs
    ]
    return result


@router.put("/salary/{sal_id}")
def update_salary(
    sal_id: int,
    payload: SalaryUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    s = _get_dept_salary(db, sal_id, dept)
    if s.payment_status == "Paid":
        raise HTTPException(400, "Cannot edit a paid salary record.")
    for k, v in payload.model_dump(exclude_unset=True).items():
        if v is not None and hasattr(s, k):
            setattr(s, k, v)
    if payload.basic_amount is not None:
        s.basic_salary = payload.basic_amount
    if payload.hra_amount is not None:
        s.hra = payload.hra_amount
    if payload.conveyance_amount is not None:
        s.conveyance = payload.conveyance_amount
    if payload.medical_amount is not None:
        s.medical_allowance = payload.medical_amount
    if payload.travel_allowance_amount is not None:
        s.travel_allowance = payload.travel_allowance_amount

    # Recalculate gross = base+hra+conv+med
    base_sal = float(s.basic_salary or 0)
    gross = int(round(base_sal + float(s.hra or 0) + float(s.conveyance or 0) + float(s.medical_allowance or 0)))
    s.gross_salary = gross
    total_earn = int(round(gross + float(s.overtime_amount or 0) + float(s.travel_allowance or 0)))
    s.total_earnings = total_earn
    s.salary_deduction = 0.0
    total_ded = int(round(float(s.advance_deduction or 0) +
                       float(s.pf_deduction or 0) + float(s.esi_deduction or 0) +
                       float(s.tds_deduction or 0) + float(s.other_deductions or 0)))
    s.total_deductions = total_ded
    s.net_salary = int(round(max(0.0, total_earn - total_ded)))
    db.commit()
    db.refresh(s)

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        emp_name = s.employee.name if s.employee else "Employee"
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[s.month] if 1 <= s.month <= 12 else str(s.month)
        log = SystemLog(
            action="Salary Updated",
            entity_type="HRSalary",
            entity_name=emp_name,
            details=f"Salary for {emp_name} ({m_name} {s.year}) updated by {current_user.name}. Net: ₹{float(s.net_salary or 0):,.2f}, Deductions: ₹{float(s.total_deductions or 0):,.2f}.",
            changed_fields=f"Net: ₹{float(s.net_salary or 0):,.2f}, Gross: ₹{float(s.gross_salary or 0):,.2f}, Ded: ₹{float(s.total_deductions or 0):,.2f}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _salary_to_dict(s, db=db)


class SalaryMonthRecalcRequest(BaseModel):
    month: int
    year: int


def _apply_salary_recalculation(s: HRSalary, emp: HREmployee, cfg: dict, db: Session, changed_by: str) -> dict:
    old_net = float(s.net_salary or 0)
    old_basic = float(s.basic_salary or 0)
    overrides = {
        "advance_deduction": float(s.advance_deduction or 0),
        "other_deductions": float(s.other_deductions or 0),
        "allowances": float(s.allowances or 0),
        "bonus": float(s.bonus or 0),
    }
    calc = _calculate_salary(emp, s.month, s.year, cfg, db, overrides)
    for k, v in calc.items():
        if hasattr(HRSalary, k):
            setattr(s, k, v)
    db.add(HRSalaryAudit(
        salary_id=s.id,
        action="recalculate",
        old_status=s.payment_status,
        new_status=s.payment_status,
        changed_by=changed_by,
        notes=(
            f"Recalculated from attendance ({calc['total_paid_days']} paid days): "
            f"Basic ₹{old_basic:,.0f} → ₹{float(s.basic_salary or 0):,.0f}, "
            f"Net ₹{old_net:,.0f} → ₹{float(s.net_salary or 0):,.0f}"
        ),
    ))
    return {"calc": calc, "old_basic": old_basic, "old_net": old_net}


@router.post("/salary/recalculate-month")
def recalculate_month_salaries(
    payload: SalaryMonthRecalcRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Recalculate all non-Paid salary records in the given month/year from latest attendance and formula."""
    salaries = (
        db.query(HRSalary)
        .join(HREmployee, HRSalary.employee_id == HREmployee.id)
        .filter(
            HREmployee.hr_department == dept,
            HRSalary.month == payload.month,
            HRSalary.year == payload.year,
            HRSalary.payment_status != "Paid",
        )
        .all()
    )
    if not salaries:
        return {"recalculated_count": 0, "message": "No unpaid salary records found for this month."}
    cfg = _get_config(db, dept)
    updated_count = 0
    for s in salaries:
        emp = s.employee or db.get(HREmployee, s.employee_id)
        if not emp:
            continue
        _apply_salary_recalculation(s, emp, cfg, db, current_user.name)
        updated_count += 1
    db.commit()
    try:
        if updated_count > 0:
            MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
            m_name = MONTH_NAMES[payload.month] if 1 <= payload.month <= 12 else str(payload.month)
            log = SystemLog(
                action="Monthly Salary Recalculated",
                entity_type="HRSalary",
                entity_name=f"{m_name} {payload.year}",
                details=f"Recalculated {updated_count} unpaid salary record(s) for {m_name} {payload.year} by {current_user.name}.",
                changed_fields=f"{updated_count} salary record(s) updated",
                user=current_user.name,
                workspace=_hr_log_workspace(dept),
            )
            db.add(log)
            db.commit()
            db.refresh(log)
            notifications.broadcast(log)
    except Exception:
        pass
    return {"recalculated_count": updated_count, "message": f"Recalculated {updated_count} salary record(s)."}


@router.post("/salary/{sal_id}/recalculate")
def recalculate_salary(
    sal_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Recalculate an existing (non-Paid) salary record from latest attendance and employee salary."""
    s = _get_dept_salary(db, sal_id, dept)
    if s.payment_status == "Paid":
        raise HTTPException(400, "Cannot recalculate a paid salary record.")
    emp = s.employee or db.get(HREmployee, s.employee_id)
    if not emp:
        raise HTTPException(404, "Employee not found")

    cfg = _get_config(db, dept)
    info = _apply_salary_recalculation(s, emp, cfg, db, current_user.name)
    calc = info["calc"]
    old_basic = info["old_basic"]
    old_net = info["old_net"]
    db.commit()
    db.refresh(s)

    try:
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[s.month] if 1 <= s.month <= 12 else str(s.month)
        log = SystemLog(
            action="Salary Recalculated",
            entity_type="HRSalary",
            entity_name=emp.name,
            details=f"Salary for {emp.name} ({m_name} {s.year}) recalculated from latest attendance by {current_user.name}. Net: ₹{float(s.net_salary or 0):,.2f}.",
            changed_fields=f"Basic: ₹{old_basic:,.0f} → ₹{float(s.basic_salary or 0):,.0f}, Net: ₹{old_net:,.0f} → ₹{float(s.net_salary or 0):,.0f}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _salary_to_dict(s, total_paid_days=calc["total_paid_days"])


@router.post("/salary/{sal_id}/approve")
def approve_salary(sal_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    s = _get_dept_salary(db, sal_id, dept)
    old = s.payment_status
    s.payment_status = "Approved"
    s.approved_by = current_user.name
    db.add(HRSalaryAudit(salary_id=s.id, action="approve", old_status=old, new_status="Approved", changed_by=current_user.name))
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        emp_name = s.employee.name if s.employee else "Employee"
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[s.month] if 1 <= s.month <= 12 else str(s.month)
        log = SystemLog(
            action="Salary Approved",
            entity_type="HRSalary",
            entity_name=emp_name,
            details=f"Salary for {emp_name} ({m_name} {s.year}) approved by {current_user.name}. Amount: ₹{float(s.net_salary or 0):,.2f}.",
            changed_fields=f"Status: {old} → Approved, Net: ₹{float(s.net_salary or 0):,.2f}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _salary_to_dict(s, db=db)


@router.post("/salary/{sal_id}/mark-paid")
def mark_salary_paid(
    sal_id: int,
    payload: MarkPaidRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    s = _get_dept_salary(db, sal_id, dept)
    old = s.payment_status
    s.payment_status = "Paid"
    s.payment_date = payload.payment_date
    s.payment_mode = payload.payment_mode
    s.transaction_ref = payload.transaction_ref
    if payload.remarks:
        s.remarks = payload.remarks
    s.paid_by = current_user.name
    db.add(HRSalaryAudit(
        salary_id=s.id, action="mark_paid", old_status=old, new_status="Paid",
        changed_by=current_user.name,
        notes=f"Mode: {payload.payment_mode}, Ref: {payload.transaction_ref}",
    ))
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        emp_name = s.employee.name if s.employee else "Employee"
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[s.month] if 1 <= s.month <= 12 else str(s.month)
        log = SystemLog(
            action="Salary Paid",
            entity_type="HRSalary",
            entity_name=emp_name,
            details=f"Salary for {emp_name} ({m_name} {s.year}) marked as Paid by {current_user.name}. Amount: ₹{float(s.net_salary or 0):,.2f}. Mode: {payload.payment_mode or '—'}" + (f", Ref: {payload.transaction_ref}" if payload.transaction_ref else ""),
            changed_fields=f"Status: {old} → Paid, Mode: {payload.payment_mode}, Date: {payload.payment_date}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _salary_to_dict(s, db=db)


@router.post("/salary/{sal_id}/hold")
def hold_salary(sal_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    s = _get_dept_salary(db, sal_id, dept)
    old = s.payment_status
    s.payment_status = "On Hold"
    db.add(HRSalaryAudit(salary_id=s.id, action="hold", old_status=old, new_status="On Hold", changed_by=current_user.name))
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        emp_name = s.employee.name if s.employee else "Employee"
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[s.month] if 1 <= s.month <= 12 else str(s.month)
        log = SystemLog(
            action="Salary On Hold",
            entity_type="HRSalary",
            entity_name=emp_name,
            details=f"Salary for {emp_name} ({m_name} {s.year}) put On Hold by {current_user.name}.",
            changed_fields=f"Status: {old} → On Hold",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return _salary_to_dict(s, db=db)


@router.delete("/salary/{sal_id}")
def delete_salary(sal_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    s = _get_dept_salary(db, sal_id, dept)
    emp_name = s.employee.name if s.employee else "Employee"
    sal_month = s.month
    sal_year = s.year
    net_amt = float(s.net_salary or 0)
    db.query(HRSalaryAudit).filter(HRSalaryAudit.salary_id == sal_id).delete()
    db.delete(s)
    db.commit()

    # ── Activity log ──────────────────────────────────────────────────────
    try:
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[sal_month] if 1 <= sal_month <= 12 else str(sal_month)
        log = SystemLog(
            action="Salary Deleted",
            entity_type="HRSalary",
            entity_name=emp_name,
            details=f"Salary record for {emp_name} ({m_name} {sal_year}) deleted by {current_user.name}.",
            changed_fields=f"Deleted salary {m_name} {sal_year} (₹{net_amt:,.2f})",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass

    return {"success": True, "message": "Salary record deleted successfully."}


@router.post("/salary/{sal_id}/upload-proof")
async def upload_salary_proof(
    sal_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    s = _get_dept_salary(db, sal_id, dept)
    content = await read_upload_bytes(file)
    if len(content) > 100 * 1024:
        raise HTTPException(status_code=413, detail="File too large! Maximum allowed size is 100 KB.")
    url = save_upload_bytes(content, file.filename or "proof", subfolder="hr/payments")
    s.payment_proof_url = url
    db.commit()
    try:
        emp = s.employee or db.get(HREmployee, s.employee_id)
        emp_name = emp.name if emp else f"Employee #{s.employee_id}"
        MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        m_name = MONTH_NAMES[s.month] if 1 <= s.month <= 12 else str(s.month)
        log = SystemLog(
            action="Salary Payment Proof Uploaded",
            entity_type="HRSalary",
            entity_id=s.id,
            entity_name=emp_name,
            details=f"Salary payment proof uploaded for {emp_name} ({m_name} {s.year}) by {current_user.name}.",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"url": url}


@router.get("/salary/{sal_id}/slip")
def salary_slip(sal_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user), dept: str = Depends(get_hr_department)):
    s = _get_dept_salary(db, sal_id, dept)
    emp = s.employee
    paid_days = _build_salary_paid_days_map([s], db, dept=dept).get(s.id, float(s.present_days or 0))
    MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June",
                   "July", "August", "September", "October", "November", "December"]
    return {
        "slip": {
            "company_name": "JB Engineering",
            "salary_month": f"{MONTH_NAMES[s.month]} {s.year}",
            "employee_name": emp.name,
            "employee_code": emp.employee_code,
            "designation": emp.designation or "",
            "location": emp.location or "",
            "bank_name": emp.bank_name or "",
            "bank_account_number": emp.bank_account_number or "",
            "bank_ifsc": emp.bank_ifsc or "",
            "date_of_joining": emp.date_of_joining.isoformat() if emp.date_of_joining else "",
            "attendance": {
                "total_working_days": s.total_working_days,
                "present_days": float(s.present_days or 0),
                "total_paid_days": paid_days,
                "paid_leave_days": float(s.paid_leave_days or 0),
                "absent_days": float(s.absent_days or 0),
                "half_days": float(s.half_days or 0),
                "weekly_offs": float(s.weekly_offs or 0),
                "holidays": float(s.holidays or 0),
            },
            "earnings": {
                "basic_salary": float(s.basic_salary or 0),
                "hra": float(s.hra or 0),
                "conveyance": float(s.conveyance or 0),
                "medical_allowance": float(s.medical_allowance or 0),
                "gross_salary": float(s.gross_salary or 0),
                "overtime": float(s.overtime_amount or 0),
                "travel_allowance": float(s.travel_allowance or 0),
                "total_earnings": float(s.total_earnings or 0),
            },
            "deductions": {
                "salary_deduction": float(s.salary_deduction or 0),
                "advance_deduction": float(s.advance_deduction or 0),
                "pf_deduction": float(s.pf_deduction or 0),
                "esi_deduction": float(s.esi_deduction or 0),
                "tds_deduction": float(s.tds_deduction or 0),
                "other_deductions": float(s.other_deductions or 0),
                "total_deductions": float(s.total_deductions or 0),
            },
            "net_salary": float(s.net_salary or 0),
            "payment_status": s.payment_status,
            "payment_date": s.payment_date.isoformat() if s.payment_date else None,
            "payment_mode": s.payment_mode,
            "transaction_ref": s.transaction_ref,
            "payment_proof_url": s.payment_proof_url,
            "remarks": s.remarks,
        }
    }


# ─────────────────────────────────────────────
# Employee Leave Management (PL & CCL) - Effective 1 Jan 2027
# ─────────────────────────────────────────────

class LeaveAdjustmentPayload(BaseModel):
    employee_id: int
    leave_type: str  # "PL" or "CCL"
    calendar_year: int = 2026
    adjustment_days: float
    adjustment_date: Optional[date] = None
    reason: str
    transaction_type: str = "Adjustment"  # "Adjustment" or "Encashment"


class LeaveManualEditPayload(BaseModel):
    employee_id: int
    calendar_year: int = 2026
    pl_opening_balance: Optional[float] = None
    pl_adjustment_days: float = 0.0
    ccl_adjustment_days: float = 0.0
    pl_working_days_adjustment: float = 0.0
    ccl_working_days_adjustment: float = 0.0
    reason: Optional[str] = None


class LeaveEncashmentPayload(BaseModel):
    employee_id: int
    calendar_year: int
    days: float
    divisor: int = 30  # 30 (calendar standard) or 26 (working days) or 31
    daily_rate: Optional[float] = None  # optional manual override
    encash_date: Optional[date] = None
    reason: Optional[str] = None


def _filtered_leave_employees(
    db: Session,
    search: Optional[str] = None,
    employee_code: Optional[str] = None,
    group_name: Optional[str] = None,
    location: Optional[str] = None,
    dept: str = "head_office",
    user: Optional[User] = None,
):
    target_depts = _target_depts(db, user, dept) if (dept == "all" and user is not None) else ([dept] if dept != "all" else None)
    q = db.query(HREmployee).filter(HREmployee.is_active == True)
    if target_depts is not None:
        q = q.filter(HREmployee.hr_department.in_(target_depts))
    if search:
        term = f"%{search.strip()}%"
        q = q.filter(HREmployee.name.ilike(term) | HREmployee.employee_code.ilike(term))
    if employee_code:
        q = q.filter(HREmployee.employee_code.ilike(f"%{employee_code.strip()}%"))
    if group_name:
        q = q.filter(func.lower(func.trim(HREmployee.group_name)) == group_name.strip().lower())
    if location:
        q = q.filter(HREmployee.location.ilike(f"%{location.strip()}%"))
    employees = q.order_by(HREmployee.display_order.asc(), HREmployee.id.asc()).all()
    if dept == "all":
        cat_rank = _category_rank_map(db)
        employees.sort(
            key=lambda e: (
                cat_rank.get(e.hr_department or "head_office", 9999),
                e.display_order if e.display_order is not None else 0,
                e.id,
            )
        )
    return employees


def _build_leave_balance_rows(
    db: Session,
    year: int,
    employees: list[HREmployee],
    mode: str = "year",
    month: Optional[int] = None,
) -> list[dict]:
    norm_mode = "month" if str(mode).lower() == "month" else "year"
    eff_month = (month or date.today().month) if norm_mode == "month" else None
    if norm_mode == "month" and (eff_month < 1 or eff_month > 12):
        raise HTTPException(400, "Month must be between 1 and 12.")

    rows = []
    for idx, emp in enumerate(employees, start=1):
        accounts = hr_leave.sync_employee_leave_year(db, emp.id, year)
        pl = accounts["PL"]
        ccl = accounts["CCL"]

        pl_elig = float(pl.eligible_days or 0.0)
        pl_elig_adj = float(getattr(pl, "eligible_days_adjustment", 0.0) or 0.0)
        pl_earned_yr = float(pl.total_earned or 0.0)
        pl_progress = hr_leave.get_cycle_progress(
            pl_elig, hr_leave.PL_DAYS_PER_CREDIT, hr_leave.PL_MAX_ANNUAL_EARNING, pl_earned_yr
        ) if year >= hr_leave.LEAVE_START_YEAR else 0.0
        pl_next_due = hr_leave.get_next_credit_remaining(
            pl_elig, hr_leave.PL_DAYS_PER_CREDIT, hr_leave.PL_MAX_ANNUAL_EARNING, pl_earned_yr
        ) if year >= hr_leave.LEAVE_START_YEAR else 0.0
        pl_wd_display = f"{hr_leave.format_days(pl_progress)}/{int(hr_leave.PL_DAYS_PER_CREDIT)}"

        elig = float(ccl.eligible_days or 0.0)
        ccl_elig_adj = float(getattr(ccl, "eligible_days_adjustment", 0.0) or 0.0)
        ccl_earned = float(ccl.total_earned or 0.0)
        ccl_progress = hr_leave.get_cycle_progress(
            elig, hr_leave.CCL_DAYS_PER_CREDIT, hr_leave.CCL_MAX_ANNUAL_EARNING, ccl_earned
        ) if year >= hr_leave.LEAVE_START_YEAR else 0.0
        next_due = hr_leave.get_next_credit_remaining(
            elig, hr_leave.CCL_DAYS_PER_CREDIT, hr_leave.CCL_MAX_ANNUAL_EARNING, ccl_earned
        ) if year >= hr_leave.LEAVE_START_YEAR else 0.0
        ccl_wd_display = f"{hr_leave.format_days(ccl_progress)}/{int(hr_leave.CCL_DAYS_PER_CREDIT)}"

        if norm_mode == "month" and eff_month is not None:
            txs = (
                db.query(HRLeaveTransaction)
                .filter(
                    HRLeaveTransaction.employee_id == emp.id,
                    HRLeaveTransaction.calendar_year == year,
                )
                .order_by(HRLeaveTransaction.transaction_date.asc(), HRLeaveTransaction.id.asc())
                .all()
            )
            pl_opening_m = 0.0
            pl_earned_m = 0.0
            pl_adj_m = 0.0
            pl_used_m = 0.0
            pl_rev_m = 0.0
            pl_enc_m = 0.0

            ccl_prev_m = 0.0
            ccl_earned_m = 0.0
            ccl_adj_m = 0.0
            ccl_used_m = 0.0
            ccl_rev_m = 0.0
            ccl_exp_m = 0.0

            for tx in txs:
                c = float(tx.credit_days or 0.0)
                d = float(tx.deduction_days or 0.0)
                ttype = tx.transaction_type
                tx_m = tx.transaction_date.month
                if tx.leave_type == "PL":
                    if ttype == "Carry Forward" or tx_m < eff_month:
                        pl_opening_m = hr_leave.round_leave(pl_opening_m + c - d)
                    elif tx_m == eff_month:
                        if ttype == "Credit":
                            pl_earned_m = hr_leave.round_leave(pl_earned_m + c)
                        elif ttype == "Adjustment":
                            pl_adj_m = hr_leave.round_leave(pl_adj_m + c - d)
                        elif ttype == "Used":
                            pl_used_m = hr_leave.round_leave(pl_used_m + d)
                        elif ttype == "Reversal":
                            pl_rev_m = hr_leave.round_leave(pl_rev_m + c)
                        elif ttype == "Encashment":
                            pl_enc_m = hr_leave.round_leave(pl_enc_m + d)
                elif tx.leave_type == "CCL":
                    if tx_m < eff_month:
                        ccl_prev_m = hr_leave.round_leave(ccl_prev_m + c - d)
                    elif tx_m == eff_month:
                        if ttype == "Credit":
                            ccl_earned_m = hr_leave.round_leave(ccl_earned_m + c)
                        elif ttype == "Adjustment":
                            ccl_adj_m = hr_leave.round_leave(ccl_adj_m + c - d)
                        elif ttype == "Used":
                            ccl_used_m = hr_leave.round_leave(ccl_used_m + d)
                        elif ttype == "Reversal":
                            ccl_rev_m = hr_leave.round_leave(ccl_rev_m + c)
                        elif ttype == "Expiry":
                            ccl_exp_m = hr_leave.round_leave(ccl_exp_m + d)

            net_pl_used_m = hr_leave.round_leave(max(0.0, pl_used_m - pl_rev_m) + pl_enc_m)
            pl_rem_m = hr_leave.round_leave(pl_opening_m + pl_earned_m + pl_adj_m - net_pl_used_m)
            net_ccl_used_m = hr_leave.round_leave(max(0.0, ccl_used_m - ccl_rev_m))
            ccl_rem_m = hr_leave.round_leave(ccl_prev_m + ccl_earned_m + ccl_adj_m - net_ccl_used_m - ccl_exp_m)

            rows.append({
                "s_no": idx,
                "employee_id": emp.id,
                "employee_name": emp.name,
                "employee_code": emp.employee_code,
                "group_name": emp.group_name or "",
                "location": emp.location or "",
                "present_salary": round(float(emp.present_salary or 0.0), 2),
                "year": year,
                "month": eff_month,
                "pl_opening_balance": pl_opening_m,
                "yearly_pl_opening_balance": hr_leave.round_leave(pl.opening_balance),
                "pl_earned": pl_earned_m,
                "pl_used": net_pl_used_m,
                "pl_encashed": pl_enc_m,
                "pl_adjustments": pl_adj_m,
                "pl_remaining": pl_rem_m,
                "yearly_pl_remaining": hr_leave.round_leave(pl.closing_balance),
                "ccl_earned": ccl_earned_m,
                "ccl_used": net_ccl_used_m,
                "ccl_adjustments": ccl_adj_m,
                "ccl_expired": ccl_exp_m,
                "ccl_remaining": ccl_rem_m,
                "pl_eligible_days": hr_leave.round_leave(pl_elig),
                "pl_eligible_days_adjustment": hr_leave.round_leave(pl_elig_adj),
                "pl_working_days_progress": pl_progress,
                "pl_working_days_target": int(hr_leave.PL_DAYS_PER_CREDIT),
                "pl_working_days_display": pl_wd_display,
                "pl_next_credit_days": pl_next_due,
                "ccl_eligible_days": hr_leave.round_leave(elig),
                "ccl_eligible_days_adjustment": hr_leave.round_leave(ccl_elig_adj),
                "ccl_working_days_progress": ccl_progress,
                "ccl_working_days_target": int(hr_leave.CCL_DAYS_PER_CREDIT),
                "ccl_working_days_display": ccl_wd_display,
                "ccl_next_credit_days": next_due,
            })
        else:
            rows.append({
                "s_no": idx,
                "employee_id": emp.id,
                "employee_name": emp.name,
                "employee_code": emp.employee_code,
                "group_name": emp.group_name or "",
                "location": emp.location or "",
                "present_salary": round(float(emp.present_salary or 0.0), 2),
                "year": year,
                "pl_opening_balance": hr_leave.round_leave(pl.opening_balance),
                "yearly_pl_opening_balance": hr_leave.round_leave(pl.opening_balance),
                "pl_earned": hr_leave.round_leave(pl.total_earned),
                "pl_used": hr_leave.round_leave(pl.total_used),
                "pl_encashed": hr_leave.round_leave(pl.encashed),
                "pl_adjustments": hr_leave.round_leave(pl.adjustments),
                "pl_remaining": hr_leave.round_leave(pl.closing_balance),
                "yearly_pl_remaining": hr_leave.round_leave(pl.closing_balance),
                "ccl_earned": hr_leave.round_leave(ccl.total_earned),
                "ccl_used": hr_leave.round_leave(ccl.total_used),
                "ccl_adjustments": hr_leave.round_leave(ccl.adjustments),
                "ccl_expired": hr_leave.round_leave(ccl.expired),
                "ccl_remaining": hr_leave.round_leave(ccl.closing_balance),
                "pl_eligible_days": hr_leave.round_leave(pl_elig),
                "pl_eligible_days_adjustment": hr_leave.round_leave(pl_elig_adj),
                "pl_working_days_progress": pl_progress,
                "pl_working_days_target": int(hr_leave.PL_DAYS_PER_CREDIT),
                "pl_working_days_display": pl_wd_display,
                "pl_next_credit_days": pl_next_due,
                "ccl_eligible_days": hr_leave.round_leave(elig),
                "ccl_eligible_days_adjustment": hr_leave.round_leave(ccl_elig_adj),
                "ccl_working_days_progress": ccl_progress,
                "ccl_working_days_target": int(hr_leave.CCL_DAYS_PER_CREDIT),
                "ccl_working_days_display": ccl_wd_display,
                "ccl_next_credit_days": next_due,
            })
    db.commit()
    return rows


@router.get("/leave/popup-info")
def get_leave_popup_info(
    employee_id: int = Query(...),
    year: int = Query(...),
    month: int = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    info = hr_leave.get_employee_leave_popup_info(db, employee_id, year, month)
    db.commit()
    return info


@router.get("/leave/balances")
def get_leave_balances(
    year: int = Query(default=max(2026, date.today().year)),
    mode: str = Query(default="year"),
    month: Optional[int] = Query(default=None),
    search: Optional[str] = Query(None),
    employee_code: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    norm_mode = "month" if str(mode).lower() == "month" else "year"
    eff_month = (month or date.today().month) if norm_mode == "month" else None
    employees = _filtered_leave_employees(db, search=search, employee_code=employee_code, group_name=group_name, location=location, dept=dept)
    rows = _build_leave_balance_rows(db, year, employees, mode=norm_mode, month=eff_month)
    return {"mode": norm_mode, "year": year, "month": eff_month, "employees": rows}


@router.get("/leave/balances/export")
def export_leave_balances(
    year: int = Query(default=max(2026, date.today().year)),
    mode: str = Query(default="year"),
    month: Optional[int] = Query(default=None),
    search: Optional[str] = Query(None),
    employee_code: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    import calendar as cal_module
    import openpyxl

    norm_mode = "month" if str(mode).lower() == "month" else "year"
    eff_month = (month or date.today().month) if norm_mode == "month" else None
    employees = _filtered_leave_employees(db, search=search, employee_code=employee_code, group_name=group_name, location=location, dept=dept)
    rows = _build_leave_balance_rows(db, year, employees, mode=norm_mode, month=eff_month)

    wb = openpyxl.Workbook()
    ws = wb.active
    period_label = f"{cal_module.month_abbr[eff_month]}_{year}" if norm_mode == "month" else str(year)
    ws.title = f"Leave Balance {period_label}"[:31]

    period_word = "Current Month" if norm_mode == "month" else "Current Year"
    headers = [
        "S.No.",
        "Employee Name",
        "Employee Code",
        "Group Name",
        "Location",
        "PL Working Days",
        "PL Earned",
        "Paid Leave Opening Balance",
        f"Paid Leave {period_word}",
        "Paid Leave Used",
        "Paid Leave Encashed",
        "Paid Leave Remaining",
        "CL Working Days",
        "CL Earned",
        f"Casual Leave {period_word}",
        "Casual Leave Used",
        "Casual Leave Remaining",
    ]
    ws.append(headers)
    style_header_row(ws, len(headers))

    for r in rows:
        ws.append([
            r["s_no"],
            r["employee_name"],
            r["employee_code"],
            r["group_name"],
            r["location"],
            r["pl_working_days_display"],
            r["pl_earned"],
            r["pl_opening_balance"],
            hr_leave.round_leave(r["pl_earned"] + r["pl_adjustments"]),
            r["pl_used"],
            r.get("pl_encashed", 0),
            r["pl_remaining"],
            r["ccl_working_days_display"],
            r["ccl_earned"],
            hr_leave.round_leave(r["ccl_earned"] + r["ccl_adjustments"]),
            r["ccl_used"],
            r["ccl_remaining"],
        ])

    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 32)

    return make_excel_response(wb, f"Leave_Balance_{year}.xlsx")


@router.get("/leave/employee/{employee_id}")
def get_employee_leave_details(
    employee_id: int,
    year: int = Query(default=max(2026, date.today().year)),
    leave_type: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    emp = _get_dept_employee(db, employee_id, dept)

    accounts = hr_leave.sync_employee_leave_year(db, employee_id, year)
    pl = accounts["PL"]
    ccl = accounts["CCL"]

    # Monthly earned PL breakdown for the requested year
    monthly_txs = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == employee_id,
            HRLeaveTransaction.leave_type == "PL",
            HRLeaveTransaction.calendar_year == year,
            HRLeaveTransaction.transaction_type == "Credit",
        )
        .order_by(HRLeaveTransaction.transaction_date.asc())
        .all()
    )
    monthly_earned = [
        {
            "month": tx.transaction_date.month,
            "month_name": tx.transaction_date.strftime("%B"),
            "earned_days": hr_leave.round_leave(tx.credit_days),
            "date": tx.transaction_date.isoformat(),
            "remarks": tx.remarks,
        }
        for tx in monthly_txs
    ]

    elig = float(ccl.eligible_days or 0.0)
    ccl_earned = float(ccl.total_earned or 0.0)
    if year < hr_leave.LEAVE_START_YEAR or ccl_earned >= hr_leave.CCL_MAX_ANNUAL_EARNING:
        next_due = 0.0
    else:
        rem = hr_leave.CCL_DAYS_PER_CREDIT - (elig % hr_leave.CCL_DAYS_PER_CREDIT)
        next_due = hr_leave.round_leave(rem if rem > 0 else hr_leave.CCL_DAYS_PER_CREDIT)

    tx_q = db.query(HRLeaveTransaction).filter(
        HRLeaveTransaction.employee_id == employee_id,
        HRLeaveTransaction.calendar_year == year,
    )
    if leave_type in ("PL", "CCL"):
        tx_q = tx_q.filter(HRLeaveTransaction.leave_type == leave_type)
    txs = tx_q.order_by(HRLeaveTransaction.transaction_date.desc(), HRLeaveTransaction.id.desc()).all()

    db.commit()
    return {
        "employee": {
            "id": emp.id,
            "name": emp.name,
            "employee_code": emp.employee_code,
            "group_name": emp.group_name,
            "location": emp.location,
            "date_of_joining": emp.date_of_joining.isoformat() if emp.date_of_joining else None,
        },
        "year": year,
        "paid_leave_summary": {
            "opening_balance": hr_leave.round_leave(pl.opening_balance),
            "monthly_earned": monthly_earned,
            "total_earned": hr_leave.round_leave(pl.total_earned),
            "total_used": hr_leave.round_leave(pl.total_used),
            "adjustments": hr_leave.round_leave(pl.adjustments),
            "encashed": hr_leave.round_leave(pl.encashed),
            "remaining_balance": hr_leave.round_leave(pl.closing_balance),
            "previous_year_carry_forward": hr_leave.round_leave(pl.opening_balance),
        },
        "casual_leave_summary": {
            "year": year,
            "eligible_days_completed": hr_leave.round_leave(elig),
            "total_earned": hr_leave.round_leave(ccl.total_earned),
            "total_used": hr_leave.round_leave(ccl.total_used),
            "adjustments": hr_leave.round_leave(ccl.adjustments),
            "expired": hr_leave.round_leave(ccl.expired),
            "remaining_balance": hr_leave.round_leave(ccl.closing_balance),
            "next_credit_due": next_due,
            "annual_cap": hr_leave.CCL_MAX_ANNUAL_EARNING,
        },
        "transactions": [
            {
                "id": tx.id,
                "date": tx.transaction_date.isoformat(),
                "leave_type": tx.leave_type,
                "transaction_type": tx.transaction_type,
                "earned_days": hr_leave.round_leave(tx.credit_days),
                "used_days": hr_leave.round_leave(tx.deduction_days),
                "balance_after": hr_leave.round_leave(tx.balance_after),
                "remarks": tx.remarks or "",
                "updated_by": tx.created_by or "System",
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
            }
            for tx in txs
        ],
    }


@router.post("/leave/adjust")
def adjust_employee_leave(
    payload: LeaveAdjustmentPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    if payload.leave_type not in ("PL", "CCL"):
        raise HTTPException(400, "leave_type must be 'PL' or 'CCL'.")
    if payload.calendar_year < hr_leave.LEAVE_START_YEAR:
        raise HTTPException(400, "Leave Management starts from 1 January 2026. Cannot adjust earlier years.")
    if payload.adjustment_days == 0:
        raise HTTPException(400, "adjustment_days cannot be zero.")
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(400, "Reason is required for manual leave adjustment.")
    if payload.transaction_type not in ("Adjustment", "Encashment"):
        raise HTTPException(400, "transaction_type must be 'Adjustment' or 'Encashment'.")

    emp = _get_dept_employee(db, payload.employee_id, dept)

    adj_date = payload.adjustment_date or date(payload.calendar_year, 1, 1)
    if adj_date.year != payload.calendar_year:
        adj_date = date(payload.calendar_year, adj_date.month, adj_date.day)

    try:
        accounts = hr_leave.sync_employee_leave_year(db, payload.employee_id, payload.calendar_year, actor=current_user.name)
        acc = accounts[payload.leave_type]

        if payload.transaction_type == "Encashment":
            if payload.leave_type != "PL":
                raise HTTPException(400, "Only Paid Leave (PL) supports encashment.")
            ded = abs(float(payload.adjustment_days))
            if acc.closing_balance < ded:
                raise HTTPException(400, f"Insufficient PL balance ({acc.closing_balance:g}) for encashment.")
            credit_days, deduction_days = 0.0, ded
        else:
            if payload.adjustment_days > 0:
                if payload.leave_type == "CCL":
                    projected_cl = hr_leave.round_leave(acc.total_earned + max(0.0, acc.adjustments) + payload.adjustment_days)
                    if projected_cl > hr_leave.CCL_MAX_ANNUAL_EARNING:
                        raise HTTPException(
                            400,
                            f"Cannot exceed annual Casual Leave limit of {int(hr_leave.CCL_MAX_ANNUAL_EARNING)} days per year.",
                        )
                credit_days, deduction_days = float(payload.adjustment_days), 0.0
            else:
                ded = abs(float(payload.adjustment_days))
                if acc.closing_balance < ded:
                    raise HTTPException(400, f"Adjustment would make {payload.leave_type} balance negative.")
                credit_days, deduction_days = 0.0, ded

        db.add(HRLeaveTransaction(
            employee_id=payload.employee_id,
            leave_type=payload.leave_type,
            calendar_year=payload.calendar_year,
            transaction_type=payload.transaction_type,
            transaction_date=adj_date,
            credit_days=hr_leave.round_leave(credit_days),
            deduction_days=hr_leave.round_leave(deduction_days),
            balance_after=0.0,
            remarks=f"{payload.transaction_type}: {reason}",
            created_by=current_user.name,
        ))
        db.flush()
        updated = hr_leave.recompute_account_from_ledger(db, payload.employee_id, payload.leave_type, payload.calendar_year)
        if updated.closing_balance < 0:
            raise HTTPException(400, "Leave balance cannot become negative.")

        db.add(SystemLog(
            action=f"Leave {payload.transaction_type}",
            entity_type="HRLeave",
            entity_name=emp.name,
            details=f"{payload.transaction_type} of {payload.adjustment_days:+g} {payload.leave_type} day(s) for {emp.name} ({payload.calendar_year}) by {current_user.name}. Reason: {reason}",
            changed_fields=f"{payload.leave_type} ({payload.calendar_year}): {payload.adjustment_days:+g}d -> Bal {updated.closing_balance:g}",
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "success": True,
        "employee_id": payload.employee_id,
        "leave_type": payload.leave_type,
        "calendar_year": payload.calendar_year,
        "new_balance": hr_leave.round_leave(updated.closing_balance),
    }


@router.post("/leave/manual-edit")
def manual_edit_employee_leave(
    payload: LeaveManualEditPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Manually edit PL Opening (previous year carry-forward) and/or PL/CCL balance adjustments."""
    _require_hr_admin(current_user, db)
    if payload.calendar_year < hr_leave.LEAVE_START_YEAR:
        raise HTTPException(400, "Leave Management starts from 1 January 2026. Cannot edit earlier years.")
    if payload.pl_opening_balance is not None and payload.pl_opening_balance < 0:
        raise HTTPException(400, "PL Opening balance cannot be negative.")

    emp = _get_dept_employee(db, payload.employee_id, dept)

    reason = (payload.reason or "").strip() or "Manual leave balance edit"
    today = date.today()
    adj_date = today if today.year == payload.calendar_year else date(payload.calendar_year, 1, 1)

    try:
        accounts = hr_leave.sync_employee_leave_year(
            db, payload.employee_id, payload.calendar_year, actor=current_user.name
        )
        pl_acc = accounts["PL"]
        ccl_acc = accounts["CCL"]
        changes: list[str] = []

        # 1. Update PL Opening Balance (Previous year carry-forward)
        if payload.pl_opening_balance is not None:
            target_opening = hr_leave.round_leave(payload.pl_opening_balance)
            current_opening = hr_leave.round_leave(pl_acc.opening_balance)
            if target_opening != current_opening:
                manual_key = f"MANUAL_PL_OPENING:{payload.employee_id}:{payload.calendar_year}"
                cf_txs = (
                    db.query(HRLeaveTransaction)
                    .filter(
                        HRLeaveTransaction.employee_id == payload.employee_id,
                        HRLeaveTransaction.leave_type == "PL",
                        HRLeaveTransaction.calendar_year == payload.calendar_year,
                        HRLeaveTransaction.transaction_type == "Carry Forward",
                    )
                    .all()
                )
                auto_cf = 0.0
                manual_tx = None
                for tx in cf_txs:
                    if tx.idempotency_key == manual_key:
                        manual_tx = tx
                    else:
                        auto_cf = hr_leave.round_leave(auto_cf + float(tx.credit_days or 0.0) - float(tx.deduction_days or 0.0))

                needed_manual = hr_leave.round_leave(target_opening - auto_cf)
                if needed_manual == 0:
                    if manual_tx:
                        db.delete(manual_tx)
                        db.flush()
                else:
                    c_days = needed_manual if needed_manual > 0 else 0.0
                    d_days = abs(needed_manual) if needed_manual < 0 else 0.0
                    remark_txt = f"Manual PL Opening Balance ({target_opening:g}d): {reason}"
                    if manual_tx:
                        manual_tx.credit_days = c_days
                        manual_tx.deduction_days = d_days
                        manual_tx.remarks = remark_txt
                        manual_tx.created_by = current_user.name
                        db.flush()
                    else:
                        db.add(HRLeaveTransaction(
                            employee_id=payload.employee_id,
                            leave_type="PL",
                            calendar_year=payload.calendar_year,
                            transaction_type="Carry Forward",
                            transaction_date=date(payload.calendar_year, 1, 1),
                            credit_days=c_days,
                            deduction_days=d_days,
                            balance_after=0.0,
                            remarks=remark_txt,
                            idempotency_key=manual_key,
                            created_by=current_user.name,
                        ))
                        db.flush()

                pl_acc = hr_leave.recompute_account_from_ledger(
                    db, payload.employee_id, "PL", payload.calendar_year
                )
                changes.append(f"PL Opening: {current_opening:g} -> {target_opening:g}")

        # 2. Manual PL Adjustment (+/-)
        pl_adj = hr_leave.round_leave(payload.pl_adjustment_days or 0.0)
        if pl_adj != 0:
            c_days = pl_adj if pl_adj > 0 else 0.0
            d_days = abs(pl_adj) if pl_adj < 0 else 0.0
            db.add(HRLeaveTransaction(
                employee_id=payload.employee_id,
                leave_type="PL",
                calendar_year=payload.calendar_year,
                transaction_type="Adjustment",
                transaction_date=adj_date,
                credit_days=c_days,
                deduction_days=d_days,
                balance_after=0.0,
                remarks=f"Manual Edit: {reason}",
                created_by=current_user.name,
            ))
            db.flush()
            pl_acc = hr_leave.recompute_account_from_ledger(
                db, payload.employee_id, "PL", payload.calendar_year
            )
            changes.append(f"PL Adj: {pl_adj:+g}d")

        # 3. Manual CL (CCL) Adjustment (+/-)
        ccl_adj = hr_leave.round_leave(payload.ccl_adjustment_days or 0.0)
        if ccl_adj != 0:
            if ccl_adj > 0:
                projected_cl = hr_leave.round_leave(
                    ccl_acc.total_earned + max(0.0, ccl_acc.adjustments) + ccl_adj
                )
                if projected_cl > hr_leave.CCL_MAX_ANNUAL_EARNING:
                    raise HTTPException(
                        400,
                        f"Cannot exceed annual Casual Leave limit of {int(hr_leave.CCL_MAX_ANNUAL_EARNING)} days per year.",
                    )
            c_days = ccl_adj if ccl_adj > 0 else 0.0
            d_days = abs(ccl_adj) if ccl_adj < 0 else 0.0
            db.add(HRLeaveTransaction(
                employee_id=payload.employee_id,
                leave_type="CCL",
                calendar_year=payload.calendar_year,
                transaction_type="Adjustment",
                transaction_date=adj_date,
                credit_days=c_days,
                deduction_days=d_days,
                balance_after=0.0,
                remarks=f"Manual Edit: {reason}",
                created_by=current_user.name,
            ))
            db.flush()
            ccl_acc = hr_leave.recompute_account_from_ledger(
                db, payload.employee_id, "CCL", payload.calendar_year
            )
            changes.append(f"CL Adj: {ccl_adj:+g}d")

        # 3b. Manual Working-Day Counter Adjustments (re-syncs PL/CL credits dynamically)
        pl_wd_adj_delta = hr_leave.round_leave(payload.pl_working_days_adjustment or 0.0)
        ccl_wd_adj_delta = hr_leave.round_leave(payload.ccl_working_days_adjustment or 0.0)
        if pl_wd_adj_delta != 0 or ccl_wd_adj_delta != 0:
            if pl_wd_adj_delta != 0:
                old_pl_elig = hr_leave.round_leave(pl_acc.eligible_days or 0.0)
                pl_acc.eligible_days_adjustment = hr_leave.round_leave(
                    float(getattr(pl_acc, "eligible_days_adjustment", 0.0) or 0.0) + pl_wd_adj_delta
                )
                db.flush()
            if ccl_wd_adj_delta != 0:
                old_ccl_elig = hr_leave.round_leave(ccl_acc.eligible_days or 0.0)
                ccl_acc.eligible_days_adjustment = hr_leave.round_leave(
                    float(getattr(ccl_acc, "eligible_days_adjustment", 0.0) or 0.0) + ccl_wd_adj_delta
                )
                db.flush()

            synced = hr_leave.sync_employee_leave_year(
                db, payload.employee_id, payload.calendar_year, actor=current_user.name
            )
            pl_acc = synced["PL"]
            ccl_acc = synced["CCL"]

            if pl_wd_adj_delta != 0:
                new_pl_elig = hr_leave.round_leave(pl_acc.eligible_days or 0.0)
                changes.append(f"PL Working Days: {old_pl_elig:g} -> {new_pl_elig:g} ({pl_wd_adj_delta:+g}d)")
            if ccl_wd_adj_delta != 0:
                new_ccl_elig = hr_leave.round_leave(ccl_acc.eligible_days or 0.0)
                changes.append(f"CL Working Days: {old_ccl_elig:g} -> {new_ccl_elig:g} ({ccl_wd_adj_delta:+g}d)")

        # Re-sync any already-initialized future years so PL carry-forward propagates
        max_existing_year = (
            db.query(func.max(HREmployeeLeaveAccount.calendar_year))
            .filter(HREmployeeLeaveAccount.employee_id == payload.employee_id)
            .scalar()
        )
        if max_existing_year and max_existing_year > payload.calendar_year:
            hr_leave.sync_employee_leave_year(
                db, payload.employee_id, max_existing_year, actor=current_user.name
            )

        if changes:
            db.add(SystemLog(
                action="Leave Manual Edit",
                entity_type="HRLeave",
                entity_name=emp.name,
                details=f"Manual leave balance edit for {emp.name} ({payload.calendar_year}) by {current_user.name}: {', '.join(changes)}. Reason: {reason}",
                changed_fields=f"{payload.calendar_year}: {', '.join(changes)}",
                user=current_user.name,
                workspace=_hr_log_workspace(dept),
            ))

        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "success": True,
        "employee_id": payload.employee_id,
        "calendar_year": payload.calendar_year,
        "pl_opening_balance": hr_leave.round_leave(pl_acc.opening_balance),
        "pl_remaining": hr_leave.round_leave(pl_acc.closing_balance),
        "ccl_remaining": hr_leave.round_leave(ccl_acc.closing_balance),
    }


@router.post("/leave/encash")
def encash_paid_leave(
    payload: LeaveEncashmentPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Encash Paid Leave (PL) days into cash payout and deduct from available PL balance."""
    _require_hr_admin(current_user, db)
    if payload.calendar_year < hr_leave.LEAVE_START_YEAR:
        raise HTTPException(400, "Leave Management starts from 1 January 2026.")
    days = hr_leave.round_leave(payload.days)
    if days <= 0:
        raise HTTPException(400, "Encashment days must be greater than 0.")
    if payload.divisor not in (26, 30, 31):
        raise HTTPException(400, "Salary divisor must be 26, 30, or 31.")

    emp = _get_dept_employee(db, payload.employee_id, dept)
    present_salary = round(float(emp.present_salary or 0.0), 2)

    if payload.daily_rate is not None:
        per_day_rate = round(float(payload.daily_rate), 2)
        if per_day_rate < 0:
            raise HTTPException(400, "Daily rate cannot be negative.")
        basis_label = f"Custom ₹{per_day_rate:,.2f}/day"
    else:
        per_day_rate = round(present_salary / payload.divisor, 2) if payload.divisor else 0.0
        basis_label = f"Salary ₹{present_salary:,.2f} ÷ {payload.divisor}"

    encashment_amount = round(days * per_day_rate, 2)
    today = date.today()
    enc_date = payload.encash_date or (today if today.year == payload.calendar_year else date(payload.calendar_year, 12, 31))
    if enc_date.year != payload.calendar_year:
        enc_date = date(payload.calendar_year, enc_date.month, enc_date.day)
    reason = (payload.reason or "").strip() or "PL Leave Encashment"

    try:
        accounts = hr_leave.sync_employee_leave_year(
            db, payload.employee_id, payload.calendar_year, actor=current_user.name
        )
        pl_acc = accounts["PL"]
        available = hr_leave.round_leave(pl_acc.closing_balance)
        if available < days:
            raise HTTPException(
                400,
                f"Insufficient Paid Leave balance ({available:g} available). Cannot encash {days:g} day(s).",
            )

        remarks = (
            f"PL Encashment: {days:g} day(s) ₹{per_day_rate:,.2f}/day = "
            f"₹{encashment_amount:,.2f} ({basis_label}) | {reason}"
        )
        db.add(HRLeaveTransaction(
            employee_id=payload.employee_id,
            leave_type="PL",
            calendar_year=payload.calendar_year,
            transaction_type="Encashment",
            transaction_date=enc_date,
            credit_days=0.0,
            deduction_days=days,
            balance_after=0.0,
            remarks=remarks,
            created_by=current_user.name,
        ))
        db.flush()
        updated = hr_leave.recompute_account_from_ledger(
            db, payload.employee_id, "PL", payload.calendar_year
        )

        # Propagate updated closing balance as carry-forward to any future year
        max_existing_year = (
            db.query(func.max(HREmployeeLeaveAccount.calendar_year))
            .filter(HREmployeeLeaveAccount.employee_id == payload.employee_id)
            .scalar()
        )
        if max_existing_year and max_existing_year > payload.calendar_year:
            hr_leave.sync_employee_leave_year(
                db, payload.employee_id, max_existing_year, actor=current_user.name
            )

        db.add(SystemLog(
            action="PL Encashment",
            entity_type="HRLeave",
            entity_name=emp.name,
            details=(
                f"Encashed {days:g} PL day(s) for {emp.name} ({emp.employee_code}) "
                f"in {payload.calendar_year}: ₹{encashment_amount:,.2f} ({basis_label}) "
                f"by {current_user.name}. Reason: {reason}"
            ),
            changed_fields=(
                f"PL ({payload.calendar_year}): {available:g} -> {updated.closing_balance:g} "
                f"(Encashed {days:g}d = ₹{encashment_amount:,.2f})"
            ),
            user=current_user.name,
            workspace=_hr_log_workspace(dept),
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "success": True,
        "employee_id": payload.employee_id,
        "calendar_year": payload.calendar_year,
        "encashed_days": days,
        "present_salary": present_salary,
        "per_day_rate": per_day_rate,
        "encashment_amount": encashment_amount,
        "pl_encashed_total": hr_leave.round_leave(updated.encashed),
        "pl_remaining": hr_leave.round_leave(updated.closing_balance),
    }


@router.get("/leave/encashment-history")
def get_encashment_history(
    year: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    search: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Return PL Encashment history from permanent HRLeaveTransaction ledger."""
    import re

    _require_hr_admin(current_user, db)
    q = (
        db.query(HRLeaveTransaction, HREmployee)
        .join(HREmployee, HREmployee.id == HRLeaveTransaction.employee_id)
        .filter(
            HRLeaveTransaction.transaction_type == "Encashment",
            HRLeaveTransaction.leave_type == "PL",
        )
    )
    if dept != "all":
        q = q.filter(HREmployee.hr_department == dept)
    if year is not None:
        q = q.filter(HRLeaveTransaction.calendar_year == year)
    if employee_id is not None:
        q = q.filter(HRLeaveTransaction.employee_id == employee_id)
    if search:
        term = f"%{search.strip()}%"
        q = q.filter(HREmployee.name.ilike(term) | HREmployee.employee_code.ilike(term))

    rows = q.order_by(
        HRLeaveTransaction.transaction_date.desc(),
        HRLeaveTransaction.id.desc(),
    ).all()

    rate_re = re.compile(r"(?:@\s*)?₹([\d,]+(?:\.\d+)?)/day")
    amt_re = re.compile(r"=\s*₹([\d,]+(?:\.\d+)?)")

    history = []
    total_days = 0.0
    total_amount = 0.0

    for tx, emp in rows:
        rem_text = tx.remarks or ""
        rate_match = rate_re.search(rem_text)
        amt_match = amt_re.search(rem_text)
        per_day_rate = float(rate_match.group(1).replace(",", "")) if rate_match else None
        enc_amount = float(amt_match.group(1).replace(",", "")) if amt_match else None

        days = hr_leave.round_leave(tx.deduction_days)
        total_days = hr_leave.round_leave(total_days + days)
        if enc_amount is not None:
            total_amount = round(total_amount + enc_amount, 2)

        history.append({
            "id": tx.id,
            "employee_id": emp.id,
            "employee_name": emp.name,
            "employee_code": emp.employee_code,
            "group_name": emp.group_name or "",
            "location": emp.location or "",
            "calendar_year": tx.calendar_year,
            "date": tx.transaction_date.isoformat(),
            "days": days,
            "per_day_rate": per_day_rate,
            "amount": enc_amount,
            "balance_after": hr_leave.round_leave(tx.balance_after),
            "remarks": rem_text,
            "created_by": tx.created_by or "System",
            "created_at": tx.created_at.isoformat() if tx.created_at else None,
        })

    return {
        "year": year,
        "employee_id": employee_id,
        "total_records": len(history),
        "total_days": total_days,
        "total_amount": total_amount,
        "history": history,
    }


def _build_attendance_report_rows(
    db: Session,
    *,
    mode: str,
    year: int,
    month: Optional[int],
    employees: list[HREmployee],
) -> tuple[int, list[dict]]:
    import calendar as cal_module

    if mode == "month":
        m = month or date.today().month
        if m < 1 or m > 12:
            raise HTTPException(400, "Month must be between 1 and 12.")
        out_of = cal_module.monthrange(year, m)[1]
        att_q = db.query(HRAttendance).filter(
            HRAttendance.year == year,
            HRAttendance.month == m,
        )
    else:
        out_of = 366 if cal_module.isleap(year) else 365
        att_q = db.query(HRAttendance).filter(
            HRAttendance.year == year,
        )

    emp_ids = [e.id for e in employees]
    att_by_emp: dict[int, list[HRAttendance]] = {}
    if emp_ids:
        for rec in att_q.filter(HRAttendance.employee_id.in_(emp_ids)).all():
            att_by_emp.setdefault(rec.employee_id, []).append(rec)

    rows = []
    for idx, emp in enumerate(employees, start=1):
        recs = att_by_emp.get(emp.id, [])
        p_cnt = 0.0
        tr_cnt = 0
        pl_cnt = 0.0
        ccl_cnt = 0.0
        wo_cnt = 0
        cl_cnt = 0
        hol_cnt = 0
        a_cnt = 0
        h_cnt = 0
        ul_cnt = 0
        ot_hrs = 0.0

        for r in recs:
            st = r.status
            if st == "P":
                p_cnt += 1
            elif st == "TR":
                tr_cnt += 1
            elif st in ("PL", "L"):
                dur = float(r.leave_duration) if getattr(r, "leave_duration", None) is not None else 1.0
                pl_cnt = round(pl_cnt + dur, 2)
                if dur == 0.5:
                    p_cnt = round(p_cnt + 0.5, 2)
            elif st == "CCL":
                dur = float(r.leave_duration) if getattr(r, "leave_duration", None) is not None else 1.0
                ccl_cnt = round(ccl_cnt + dur, 2)
                if dur == 0.5:
                    p_cnt = round(p_cnt + 0.5, 2)
            elif st == "WO":
                wo_cnt += 1
            elif st == "CL":
                cl_cnt += 1
            elif st == "HOL":
                hol_cnt += 1
            elif st == "A":
                a_cnt += 1
            elif st == "H":
                h_cnt += 1
            elif st == "UL":
                ul_cnt += 1
            elif st in ("HD", "HP"):
                p_cnt = round(p_cnt + 0.5, 2)
                pl_cnt = round(pl_cnt + 0.5, 2)
            if r.ot_hours:
                ot_hrs = round(ot_hrs + float(r.ot_hours), 2)

        total_present = _normalize_day_count(
            p_cnt + tr_cnt + pl_cnt + ccl_cnt + wo_cnt + cl_cnt + hol_cnt + (h_cnt * 0.5)
        )
        pct = round((float(total_present) / out_of) * 100, 1) if out_of > 0 else 0.0

        rows.append({
            "s_no": idx,
            "employee_id": emp.id,
            "employee_name": emp.name,
            "employee_code": emp.employee_code,
            "designation": emp.designation or "",
            "group_name": emp.group_name or "",
            "location": emp.location or "",
            "present": _normalize_day_count(p_cnt),
            "tr": tr_cnt,
            "pl": _normalize_day_count(pl_cnt),
            "ccl": _normalize_day_count(ccl_cnt),
            "wo": wo_cnt,
            "cl": cl_cnt,
            "hol": hol_cnt,
            "a": a_cnt,
            "h": h_cnt,
            "ul": ul_cnt,
            "ot_hours": _normalize_day_count(ot_hrs),
            "total_present": total_present,
            "out_of": out_of,
            "percentage": pct,
        })

    return out_of, rows


@router.get("/attendance/report")
def get_attendance_report(
    mode: str = Query(default="month"),
    year: int = Query(default=date.today().year),
    month: Optional[int] = Query(default=None),
    search: Optional[str] = Query(None),
    employee_code: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    norm_mode = "year" if str(mode).lower() == "year" else "month"
    eff_month = (month or date.today().month) if norm_mode == "month" else None
    employees = _filtered_leave_employees(
        db,
        search=search,
        employee_code=employee_code,
        group_name=group_name,
        location=location,
        dept=dept,
        user=current_user,
    )
    out_of, rows = _build_attendance_report_rows(
        db, mode=norm_mode, year=year, month=eff_month, employees=employees
    )
    return {
        "mode": norm_mode,
        "year": year,
        "month": eff_month,
        "out_of": out_of,
        "employees": rows,
    }


@router.get("/attendance/report/employee/{emp_id}")
def get_attendance_report_employee_details(
    emp_id: int,
    mode: str = Query(default="month"),
    year: int = Query(default=date.today().year),
    month: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    emp = _get_dept_employee(db, emp_id, dept, user=current_user)
    norm_mode = "year" if str(mode).lower() == "year" else "month"
    eff_month = (month or date.today().month) if norm_mode == "month" else None

    _, summary_rows = _build_attendance_report_rows(
        db, mode=norm_mode, year=year, month=eff_month, employees=[emp]
    )
    summary = summary_rows[0] if summary_rows else {}

    att_q = db.query(HRAttendance).filter(
        HRAttendance.employee_id == emp.id,
        HRAttendance.year == year,
    )
    if norm_mode == "month" and eff_month:
        att_q = att_q.filter(HRAttendance.month == eff_month)
    records = att_q.order_by(HRAttendance.attendance_date.asc()).all()

    status_labels = {
        "P": "Present",
        "TR": "Travel / Tour",
        "PL": "Paid Leave",
        "L": "Paid Leave",
        "CCL": "Casual Leave",
        "WO": "Weekly Off",
        "CL": "Compensatory Leave",
        "HOL": "Holiday",
        "A": "Absent",
        "H": "Half Day (Deducted)",
        "HD": "Half Day (No Deduction)",
        "HP": "Half Day (No Deduction)",
        "UL": "Unpaid Leave",
    }

    day_wise = []
    for rec in records:
        st = rec.status
        dur = getattr(rec, "leave_duration", None)
        label = status_labels.get(st, st)
        if st in ("PL", "L", "CCL") and dur is not None and float(dur) == 0.5:
            label = f"{label} (Half Day - 0.5)"
        day_wise.append({
            "date": rec.attendance_date.isoformat(),
            "day": rec.attendance_date.strftime("%a"),
            "status": "PL" if st == "L" else st,
            "status_label": label,
            "leave_duration": float(dur) if dur is not None else None,
            "ot_hours": float(rec.ot_hours) if getattr(rec, "ot_hours", None) else 0,
            "ot_remarks": getattr(rec, "ot_remarks", None) or "",
        })

    cat = db.query(HREmployeeCategory).filter(HREmployeeCategory.code == (emp.hr_department or "head_office")).first()

    lb_rows = _build_leave_balance_rows(db, year, [emp], mode=norm_mode, month=eff_month)
    lb = lb_rows[0] if lb_rows else {}

    return {
        "employee": {
            "id": emp.id,
            "employee_code": emp.employee_code,
            "name": emp.name,
            "designation": emp.designation or "—",
            "group_name": emp.group_name or "—",
            "location": emp.location or "—",
            "mobile": emp.mobile or "—",
            "date_of_joining": emp.date_of_joining.isoformat() if emp.date_of_joining else None,
            "weekly_off_day": getattr(emp, "weekly_off_day", None) or "Sunday",
            "category": cat.name if cat else (emp.hr_department or "head_office"),
        },
        "summary": summary,
        "leave_balance": {
            "paid_leave": {
                "opening_balance": lb.get("pl_opening_balance", 0),
                "total_earned": lb.get("pl_earned", 0),
                "total_used": lb.get("pl_used", 0),
                "adjustments": lb.get("pl_adjustments", 0),
                "available_balance": max(0.0, float(lb.get("pl_remaining", 0) or 0)),
            },
            "casual_leave": {
                "total_earned": lb.get("ccl_earned", 0),
                "total_used": lb.get("ccl_used", 0),
                "adjustments": lb.get("ccl_adjustments", 0),
                "remaining_balance": max(0.0, float(lb.get("ccl_remaining", 0) or 0)),
            },
        },
        "records": day_wise,
    }


@router.get("/attendance/report/export")
def export_attendance_report(
    mode: str = Query(default="month"),
    year: int = Query(default=date.today().year),
    month: Optional[int] = Query(default=None),
    search: Optional[str] = Query(None),
    employee_code: Optional[str] = Query(None),
    group_name: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    _require_hr_admin(current_user, db)
    import calendar as cal_module
    import openpyxl

    norm_mode = "year" if str(mode).lower() == "year" else "month"
    eff_month = (month or date.today().month) if norm_mode == "month" else None
    employees = _filtered_leave_employees(
        db,
        search=search,
        employee_code=employee_code,
        group_name=group_name,
        location=location,
        dept=dept,
        user=current_user,
    )
    out_of, rows = _build_attendance_report_rows(
        db, mode=norm_mode, year=year, month=eff_month, employees=employees
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    period_label = f"{cal_module.month_abbr[eff_month]}_{year}" if norm_mode == "month" else f"Full_Year_{year}"
    ws.title = f"Attendance_{period_label}"[:31]

    headers = [
        "S.No.",
        "Employee Name",
        "Employee Code",
        "Designation",
        "Group",
        "Location",
        "Present (P)",
        "Travel (TR)",
        "Paid Leave / Half Day (PL)",
        "Casual Leave (CCL)",
        "Weekly Off (WO)",
        "Compensatory Leave (CL)",
        "Holiday (HOL)",
        "Absent (A)",
        "Half Day (H)",
        "Unpaid Leave (UL)",
        "Overtime (OT Hrs)",
        "Total Present",
        "Out Of",
        "Percentage (%)",
    ]
    ws.append(headers)
    style_header_row(ws, len(headers))

    for r in rows:
        ws.append([
            r["s_no"],
            r["employee_name"],
            r["employee_code"],
            r["designation"],
            r["group_name"],
            r["location"],
            r["present"],
            r["tr"],
            r["pl"],
            r["ccl"],
            r["wo"],
            r["cl"],
            r["hol"],
            r["a"],
            r["h"],
            r["ul"],
            r["ot_hours"],
            r["total_present"],
            r["out_of"],
            f"{r['percentage']}%",
        ])

    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 10), 30)

    return make_excel_response(wb, f"Attendance_Report_{period_label}.xlsx")


# ─────────────────────────────────────────────────────────────────────────────
# PF & ESI Management Module (Separate tables linked to hr_employees.id)
# ─────────────────────────────────────────────────────────────────────────────

def _clean_aadhaar(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    digits = re.sub(r"\D", "", str(val))
    if not digits:
        return None
    if len(digits) != 12:
        raise HTTPException(400, "Aadhaar Card Number must be exactly 12 digits.")
    return digits


def _is_hr_admin_user(user: User, db: Session) -> bool:
    return bool(
        getattr(user, "is_super_admin", False)
        or application_role(user, db, "hr") == "admin"
    )


def _pf_to_dict(rec: HRPFDetail, detail: bool = False, include_full_aadhaar: bool = False) -> dict:
    emp = rec.employee
    raw_aadhaar = rec.aadhaar_number or (emp.aadhaar_number if emp else None)
    aadhaar_out = raw_aadhaar if (detail and include_full_aadhaar) else _mask_aadhaar(raw_aadhaar)
    return {
        "id": rec.id,
        "employee_id": rec.employee_id,
        "uan_number": rec.uan_number,
        "employee_name": rec.employee_name or (emp.name if emp else ""),
        "employee_code": rec.employee_code or (emp.employee_code if emp else ""),
        "date_of_birth": rec.date_of_birth.isoformat() if rec.date_of_birth else None,
        "aadhaar_number": aadhaar_out,
        "aadhaar_masked": _mask_aadhaar(raw_aadhaar),
        "gender": rec.gender,
        "father_or_husband_name": rec.father_or_husband_name,
        "mobile": rec.mobile,
        "date_of_joining": rec.date_of_joining.isoformat() if rec.date_of_joining else None,
        "pf_applicable": bool(rec.pf_applicable),
        "created_by": rec.created_by,
        "updated_by": rec.updated_by,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


def _esi_to_dict(rec: HRESIDetail, detail: bool = False, include_full_aadhaar: bool = False) -> dict:
    emp = rec.employee
    raw_aadhaar = rec.aadhaar_number or (emp.aadhaar_number if emp else None)
    aadhaar_out = raw_aadhaar if (detail and include_full_aadhaar) else _mask_aadhaar(raw_aadhaar)
    return {
        "id": rec.id,
        "employee_id": rec.employee_id,
        "ip_number": rec.ip_number,
        "uan_number": rec.uan_number,
        "employee_name": rec.employee_name or (emp.name if emp else ""),
        "employee_code": rec.employee_code or (emp.employee_code if emp else ""),
        "date_of_birth": rec.date_of_birth.isoformat() if rec.date_of_birth else None,
        "aadhaar_number": aadhaar_out,
        "aadhaar_masked": _mask_aadhaar(raw_aadhaar),
        "gender": rec.gender,
        "father_or_husband_name": rec.father_or_husband_name,
        "mobile": rec.mobile,
        "date_of_joining": rec.date_of_joining.isoformat() if rec.date_of_joining else None,
        "esi_applicable": bool(rec.esi_applicable),
        "family_nominee_details": rec.family_nominee_details,
        "created_by": rec.created_by,
        "updated_by": rec.updated_by,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


class PFDetailCreate(BaseModel):
    employee_id: int
    uan_number: str
    employee_name: Optional[str] = None
    employee_code: Optional[str] = None
    date_of_birth: Optional[date] = None
    aadhaar_number: Optional[str] = None
    gender: Optional[str] = None
    father_or_husband_name: Optional[str] = None
    mobile: Optional[str] = None
    date_of_joining: Optional[date] = None
    pf_applicable: bool = True


class PFDetailUpdate(BaseModel):
    uan_number: Optional[str] = None
    employee_name: Optional[str] = None
    employee_code: Optional[str] = None
    date_of_birth: Optional[date] = None
    aadhaar_number: Optional[str] = None
    gender: Optional[str] = None
    father_or_husband_name: Optional[str] = None
    mobile: Optional[str] = None
    date_of_joining: Optional[date] = None
    pf_applicable: Optional[bool] = None


class ESIDetailCreate(BaseModel):
    employee_id: int
    ip_number: str
    uan_number: Optional[str] = None
    employee_name: Optional[str] = None
    employee_code: Optional[str] = None
    date_of_birth: Optional[date] = None
    aadhaar_number: Optional[str] = None
    gender: Optional[str] = None
    father_or_husband_name: Optional[str] = None
    mobile: Optional[str] = None
    date_of_joining: Optional[date] = None
    esi_applicable: bool = True
    family_nominee_details: Optional[str] = None


class ESIDetailUpdate(BaseModel):
    ip_number: Optional[str] = None
    uan_number: Optional[str] = None
    employee_name: Optional[str] = None
    employee_code: Optional[str] = None
    date_of_birth: Optional[date] = None
    aadhaar_number: Optional[str] = None
    gender: Optional[str] = None
    father_or_husband_name: Optional[str] = None
    mobile: Optional[str] = None
    date_of_joining: Optional[date] = None
    esi_applicable: Optional[bool] = None
    family_nominee_details: Optional[str] = None


def _pf_esi_allowed_depts(db: Session, current_user: User, dept: str) -> list[str]:
    if dept == "all":
        depts = user_hr_allowed_depts(current_user, db)[1]
        if depts:
            return depts
    else:
        return [dept]
    return [
        c.code
        for c in db.query(HREmployeeCategory)
        .filter(HREmployeeCategory.is_active == True)
        .all()
    ] or ["head_office", "site"]


@router.get("/pf-esi/employees")
def list_pf_esi_employees(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    """Employee list for PF/ESI dropdown auto-fill (includes PF/ESI existence flags)."""
    target_depts = _pf_esi_allowed_depts(db, current_user, dept)
    is_admin = _is_hr_admin_user(current_user, db)
    emps = (
        db.query(HREmployee)
        .filter(HREmployee.hr_department.in_(target_depts))
        .order_by(HREmployee.name.asc())
        .all()
    )
    pf_ids = {r[0] for r in db.query(HRPFDetail.employee_id).all()}
    esi_ids = {r[0] for r in db.query(HRESIDetail.employee_id).all()}
    return [
        {
            "id": e.id,
            "name": e.name,
            "employee_code": e.employee_code,
            "date_of_birth": e.date_of_birth.isoformat() if e.date_of_birth else None,
            "aadhaar_number": e.aadhaar_number if is_admin else _mask_aadhaar(e.aadhaar_number),
            "aadhaar_masked": _mask_aadhaar(e.aadhaar_number),
            "gender": e.gender or "",
            "father_name": e.father_name or "",
            "mobile": e.mobile or "",
            "date_of_joining": e.date_of_joining.isoformat() if e.date_of_joining else None,
            "is_active": bool(e.is_active),
            "has_pf": e.id in pf_ids,
            "has_esi": e.id in esi_ids,
        }
        for e in emps
    ]


# ─── PF Details Endpoints ────────────────────────────────────────────────────

@router.get("/pf-details")
def list_pf_details(
    search: Optional[str] = Query(None),
    applicable: Optional[str] = Query(None),  # "all" | "yes" | "no"
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    target_depts = _pf_esi_allowed_depts(db, current_user, dept)
    q = (
        db.query(HRPFDetail)
        .join(HREmployee, HRPFDetail.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department.in_(target_depts))
    )
    if applicable in ("yes", "true", "1"):
        q = q.filter(HRPFDetail.pf_applicable == True)
    elif applicable in ("no", "false", "0"):
        q = q.filter(HRPFDetail.pf_applicable == False)
    if search and search.strip():
        s = f"%{search.strip()}%"
        q = q.filter(
            (HRPFDetail.uan_number.ilike(s))
            | (HRPFDetail.employee_name.ilike(s))
            | (HRPFDetail.employee_code.ilike(s))
            | (HRPFDetail.mobile.ilike(s))
        )
    rows = q.order_by(HRPFDetail.employee_name.asc()).all()
    items = [_pf_to_dict(r, detail=False, include_full_aadhaar=False) for r in rows]
    return {
        "items": items,
        "total": len(items),
        "applicable_count": sum(1 for r in rows if r.pf_applicable),
        "not_applicable_count": sum(1 for r in rows if not r.pf_applicable),
    }


@router.get("/pf-details/export")
def export_pf_details(
    search: Optional[str] = Query(None),
    applicable: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    import openpyxl

    target_depts = _pf_esi_allowed_depts(db, current_user, dept)
    q = (
        db.query(HRPFDetail)
        .join(HREmployee, HRPFDetail.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department.in_(target_depts))
    )
    if applicable in ("yes", "true", "1"):
        q = q.filter(HRPFDetail.pf_applicable == True)
    elif applicable in ("no", "false", "0"):
        q = q.filter(HRPFDetail.pf_applicable == False)
    if search and search.strip():
        s = f"%{search.strip()}%"
        q = q.filter(
            (HRPFDetail.uan_number.ilike(s))
            | (HRPFDetail.employee_name.ilike(s))
            | (HRPFDetail.employee_code.ilike(s))
            | (HRPFDetail.mobile.ilike(s))
        )
    rows = q.order_by(HRPFDetail.employee_name.asc()).all()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "PF Details"
    headers = [
        "S.No", "UAN Number", "Employee Name", "Emp Code", "DOB",
        "Aadhaar (Masked)", "Gender", "Father's / Husband's Name",
        "Mobile Number", "Date of Joining", "PF Applicable",
    ]
    ws.append(headers)
    style_header_row(ws)
    for idx, r in enumerate(rows, start=1):
        d = _pf_to_dict(r, detail=False, include_full_aadhaar=False)
        ws.append([
            idx,
            d["uan_number"] or "",
            d["employee_name"] or "",
            d["employee_code"] or "",
            d["date_of_birth"] or "",
            d["aadhaar_masked"] or "",
            d["gender"] or "",
            d["father_or_husband_name"] or "",
            d["mobile"] or "",
            d["date_of_joining"] or "",
            "Yes" if d["pf_applicable"] else "No",
        ])
    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 34)
    return make_excel_response(wb, "PF_Details_Summary.xlsx")


@router.get("/pf-details/{pf_id}")
def get_pf_detail(
    pf_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rec = db.get(HRPFDetail, pf_id)
    if not rec:
        raise HTTPException(404, "PF record not found.")
    is_admin = _is_hr_admin_user(current_user, db)
    return _pf_to_dict(rec, detail=True, include_full_aadhaar=is_admin)


@router.post("/pf-details", status_code=201)
def create_pf_detail(
    payload: PFDetailCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_hr_admin(current_user, db)
    emp = db.get(HREmployee, payload.employee_id)
    if not emp:
        raise HTTPException(404, "Selected employee not found.")
    dup = db.query(HRPFDetail).filter(HRPFDetail.employee_id == payload.employee_id).first()
    if dup:
        raise HTTPException(400, f"PF details already exist for {emp.name} ({emp.employee_code}). Please edit the existing record.")
    uan = (payload.uan_number or "").strip()
    if not uan:
        raise HTTPException(400, "UAN Number is required.")
    aadhaar_clean = _clean_aadhaar(payload.aadhaar_number) if payload.aadhaar_number and "X" not in payload.aadhaar_number.upper() else _clean_aadhaar(emp.aadhaar_number) if emp.aadhaar_number else None

    rec = HRPFDetail(
        employee_id=emp.id,
        uan_number=uan,
        employee_name=(payload.employee_name or emp.name).strip(),
        employee_code=(payload.employee_code or emp.employee_code or "").strip() or None,
        date_of_birth=payload.date_of_birth or emp.date_of_birth,
        aadhaar_number=aadhaar_clean,
        gender=(payload.gender if payload.gender is not None else emp.gender) or None,
        father_or_husband_name=(payload.father_or_husband_name if payload.father_or_husband_name is not None else emp.father_name) or None,
        mobile=(payload.mobile if payload.mobile is not None else emp.mobile) or None,
        date_of_joining=payload.date_of_joining or emp.date_of_joining,
        pf_applicable=bool(payload.pf_applicable),
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    try:
        log = SystemLog(
            action="PF Details Created",
            entity_type="HRPFDetail",
            entity_name=rec.employee_name,
            details=f"PF record added for {rec.employee_name} ({rec.employee_code}), UAN: {rec.uan_number}, Applicable: {'Yes' if rec.pf_applicable else 'No'}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _pf_to_dict(rec, detail=True, include_full_aadhaar=True)


@router.put("/pf-details/{pf_id}")
def update_pf_detail(
    pf_id: int,
    payload: PFDetailUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_hr_admin(current_user, db)
    rec = db.get(HRPFDetail, pf_id)
    if not rec:
        raise HTTPException(404, "PF record not found.")
    data = payload.model_dump(exclude_unset=True)
    if "uan_number" in data:
        uan = (data["uan_number"] or "").strip()
        if not uan:
            raise HTTPException(400, "UAN Number cannot be empty.")
        rec.uan_number = uan
    if "aadhaar_number" in data:
        val = data["aadhaar_number"]
        if val and "X" not in str(val).upper():
            rec.aadhaar_number = _clean_aadhaar(val)
        elif val == "":
            rec.aadhaar_number = None
    for field in ("employee_name", "employee_code", "date_of_birth", "gender", "father_or_husband_name", "mobile", "date_of_joining"):
        if field in data:
            setattr(rec, field, data[field] or None)
    if "pf_applicable" in data and data["pf_applicable"] is not None:
        rec.pf_applicable = bool(data["pf_applicable"])
    rec.updated_by = current_user.name
    db.commit()
    db.refresh(rec)
    try:
        log = SystemLog(
            action="PF Details Updated",
            entity_type="HRPFDetail",
            entity_name=rec.employee_name,
            details=f"PF record updated for {rec.employee_name} ({rec.employee_code}), Applicable: {'Yes' if rec.pf_applicable else 'No'}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _pf_to_dict(rec, detail=True, include_full_aadhaar=True)


@router.delete("/pf-details/{pf_id}")
def delete_pf_detail(
    pf_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_hr_admin(current_user, db)
    rec = db.get(HRPFDetail, pf_id)
    if not rec:
        raise HTTPException(404, "PF record not found.")
    emp_name = rec.employee_name
    emp_code = rec.employee_code
    db.delete(rec)
    db.commit()
    try:
        log = SystemLog(
            action="PF Details Deleted",
            entity_type="HRPFDetail",
            entity_name=emp_name,
            details=f"PF record deleted for {emp_name} ({emp_code}) by {current_user.name}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"success": True}


# ─── ESI Details Endpoints ───────────────────────────────────────────────────

@router.get("/esi-details")
def list_esi_details(
    search: Optional[str] = Query(None),
    applicable: Optional[str] = Query(None),  # "all" | "yes" | "no"
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    target_depts = _pf_esi_allowed_depts(db, current_user, dept)
    q = (
        db.query(HRESIDetail)
        .join(HREmployee, HRESIDetail.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department.in_(target_depts))
    )
    if applicable in ("yes", "true", "1"):
        q = q.filter(HRESIDetail.esi_applicable == True)
    elif applicable in ("no", "false", "0"):
        q = q.filter(HRESIDetail.esi_applicable == False)
    if search and search.strip():
        s = f"%{search.strip()}%"
        q = q.filter(
            (HRESIDetail.ip_number.ilike(s))
            | (HRESIDetail.uan_number.ilike(s))
            | (HRESIDetail.employee_name.ilike(s))
            | (HRESIDetail.employee_code.ilike(s))
            | (HRESIDetail.mobile.ilike(s))
        )
    rows = q.order_by(HRESIDetail.employee_name.asc()).all()
    items = [_esi_to_dict(r, detail=False, include_full_aadhaar=False) for r in rows]
    return {
        "items": items,
        "total": len(items),
        "applicable_count": sum(1 for r in rows if r.esi_applicable),
        "not_applicable_count": sum(1 for r in rows if not r.esi_applicable),
    }


@router.get("/esi-details/export")
def export_esi_details(
    search: Optional[str] = Query(None),
    applicable: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dept: str = Depends(get_hr_department),
):
    import openpyxl

    target_depts = _pf_esi_allowed_depts(db, current_user, dept)
    q = (
        db.query(HRESIDetail)
        .join(HREmployee, HRESIDetail.employee_id == HREmployee.id)
        .filter(HREmployee.hr_department.in_(target_depts))
    )
    if applicable in ("yes", "true", "1"):
        q = q.filter(HRESIDetail.esi_applicable == True)
    elif applicable in ("no", "false", "0"):
        q = q.filter(HRESIDetail.esi_applicable == False)
    if search and search.strip():
        s = f"%{search.strip()}%"
        q = q.filter(
            (HRESIDetail.ip_number.ilike(s))
            | (HRESIDetail.uan_number.ilike(s))
            | (HRESIDetail.employee_name.ilike(s))
            | (HRESIDetail.employee_code.ilike(s))
            | (HRESIDetail.mobile.ilike(s))
        )
    rows = q.order_by(HRESIDetail.employee_name.asc()).all()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ESI Details"
    headers = [
        "S.No", "IP Number", "UAN Number", "Employee Name", "Emp Code", "DOB",
        "Aadhaar (Masked)", "Gender", "Father's / Husband's Name",
        "Mobile Number", "Date of Joining", "ESI Applicable", "Family / Nominee Details",
    ]
    ws.append(headers)
    style_header_row(ws)
    for idx, r in enumerate(rows, start=1):
        d = _esi_to_dict(r, detail=False, include_full_aadhaar=False)
        ws.append([
            idx,
            d["ip_number"] or "",
            d["uan_number"] or "",
            d["employee_name"] or "",
            d["employee_code"] or "",
            d["date_of_birth"] or "",
            d["aadhaar_masked"] or "",
            d["gender"] or "",
            d["father_or_husband_name"] or "",
            d["mobile"] or "",
            d["date_of_joining"] or "",
            "Yes" if d["esi_applicable"] else "No",
            d["family_nominee_details"] or "",
        ])
    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 34)
    return make_excel_response(wb, "ESI_Details_Summary.xlsx")


@router.get("/esi-details/{esi_id}")
def get_esi_detail(
    esi_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rec = db.get(HRESIDetail, esi_id)
    if not rec:
        raise HTTPException(404, "ESI record not found.")
    is_admin = _is_hr_admin_user(current_user, db)
    return _esi_to_dict(rec, detail=True, include_full_aadhaar=is_admin)


@router.post("/esi-details", status_code=201)
def create_esi_detail(
    payload: ESIDetailCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_hr_admin(current_user, db)
    emp = db.get(HREmployee, payload.employee_id)
    if not emp:
        raise HTTPException(404, "Selected employee not found.")
    dup = db.query(HRESIDetail).filter(HRESIDetail.employee_id == payload.employee_id).first()
    if dup:
        raise HTTPException(400, f"ESI details already exist for {emp.name} ({emp.employee_code}). Please edit the existing record.")
    ip_num = (payload.ip_number or "").strip()
    if not ip_num:
        raise HTTPException(400, "IP Number is required.")
    aadhaar_clean = _clean_aadhaar(payload.aadhaar_number) if payload.aadhaar_number and "X" not in payload.aadhaar_number.upper() else _clean_aadhaar(emp.aadhaar_number) if emp.aadhaar_number else None

    rec = HRESIDetail(
        employee_id=emp.id,
        ip_number=ip_num,
        uan_number=(payload.uan_number or "").strip() or None,
        employee_name=(payload.employee_name or emp.name).strip(),
        employee_code=(payload.employee_code or emp.employee_code or "").strip() or None,
        date_of_birth=payload.date_of_birth or emp.date_of_birth,
        aadhaar_number=aadhaar_clean,
        gender=(payload.gender if payload.gender is not None else emp.gender) or None,
        father_or_husband_name=(payload.father_or_husband_name if payload.father_or_husband_name is not None else emp.father_name) or None,
        mobile=(payload.mobile if payload.mobile is not None else emp.mobile) or None,
        date_of_joining=payload.date_of_joining or emp.date_of_joining,
        esi_applicable=bool(payload.esi_applicable),
        family_nominee_details=(payload.family_nominee_details or "").strip() or None,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    try:
        log = SystemLog(
            action="ESI Details Created",
            entity_type="HRESIDetail",
            entity_name=rec.employee_name,
            details=f"ESI record added for {rec.employee_name} ({rec.employee_code}), IP: {rec.ip_number}, Applicable: {'Yes' if rec.esi_applicable else 'No'}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _esi_to_dict(rec, detail=True, include_full_aadhaar=True)


@router.put("/esi-details/{esi_id}")
def update_esi_detail(
    esi_id: int,
    payload: ESIDetailUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_hr_admin(current_user, db)
    rec = db.get(HRESIDetail, esi_id)
    if not rec:
        raise HTTPException(404, "ESI record not found.")
    data = payload.model_dump(exclude_unset=True)
    if "ip_number" in data:
        ip_num = (data["ip_number"] or "").strip()
        if not ip_num:
            raise HTTPException(400, "IP Number cannot be empty.")
        rec.ip_number = ip_num
    if "aadhaar_number" in data:
        val = data["aadhaar_number"]
        if val and "X" not in str(val).upper():
            rec.aadhaar_number = _clean_aadhaar(val)
        elif val == "":
            rec.aadhaar_number = None
    for field in ("uan_number", "employee_name", "employee_code", "date_of_birth", "gender", "father_or_husband_name", "mobile", "date_of_joining", "family_nominee_details"):
        if field in data:
            setattr(rec, field, data[field] or None)
    if "esi_applicable" in data and data["esi_applicable"] is not None:
        rec.esi_applicable = bool(data["esi_applicable"])
    rec.updated_by = current_user.name
    db.commit()
    db.refresh(rec)
    try:
        log = SystemLog(
            action="ESI Details Updated",
            entity_type="HRESIDetail",
            entity_name=rec.employee_name,
            details=f"ESI record updated for {rec.employee_name} ({rec.employee_code}), Applicable: {'Yes' if rec.esi_applicable else 'No'}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return _esi_to_dict(rec, detail=True, include_full_aadhaar=True)


@router.delete("/esi-details/{esi_id}")
def delete_esi_detail(
    esi_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_hr_admin(current_user, db)
    rec = db.get(HRESIDetail, esi_id)
    if not rec:
        raise HTTPException(404, "ESI record not found.")
    emp_name = rec.employee_name
    emp_code = rec.employee_code
    db.delete(rec)
    db.commit()
    try:
        log = SystemLog(
            action="ESI Details Deleted",
            entity_type="HRESIDetail",
            entity_name=emp_name,
            details=f"ESI record deleted for {emp_name} ({emp_code}) by {current_user.name}.",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"success": True}


# ─────────────────────────────────────────────────────────────────────────────
# Employee Birthday Display Management (Super Admin)
# ─────────────────────────────────────────────────────────────────────────────

_BDAY_MONTH_NAMES = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


class BirthdaySettingsUpdate(BaseModel):
    employee_ids: List[int]


@router.get("/birthdays/today")
def get_today_birthdays(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns selected employees whose birthday matches today's date."""
    today = date.today()
    rows = (
        db.query(HREmployee)
        .join(HRBirthdayDisplaySetting, HRBirthdayDisplaySetting.employee_id == HREmployee.id)
        .filter(HREmployee.date_of_birth != None)
        .order_by(HREmployee.name.asc())
        .all()
    )
    return [
        {
            "employee_id": e.id,
            "name": e.name,
            "employee_code": e.employee_code or "",
            "designation": e.designation or "",
            "date_of_birth": e.date_of_birth.isoformat(),
            "birthday_label": f"{e.date_of_birth.day} {_BDAY_MONTH_NAMES[e.date_of_birth.month]}",
            "profile_image_url": e.profile_image_url,
        }
        for e in rows
        if e.date_of_birth.month == today.month and e.date_of_birth.day == today.day
    ]


@router.get("/birthdays/settings")
def get_birthday_display_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    """Super Admin: List all employees with their DOB and Dashboard birthday display toggle."""
    selected_ids = {r[0] for r in db.query(HRBirthdayDisplaySetting.employee_id).all()}
    emps = (
        db.query(HREmployee)
        .order_by(HREmployee.name.asc())
        .all()
    )
    today = date.today()
    items = []
    for e in emps:
        dob = e.date_of_birth
        items.append({
            "employee_id": e.id,
            "name": e.name,
            "employee_code": e.employee_code or "",
            "designation": e.designation or "",
            "hr_department": e.hr_department or "head_office",
            "date_of_birth": dob.isoformat() if dob else None,
            "birthday_label": f"{dob.day} {_BDAY_MONTH_NAMES[dob.month]}" if dob else None,
            "is_today": bool(dob and dob.month == today.month and dob.day == today.day),
            "is_active": bool(e.is_active),
            "is_selected": e.id in selected_ids,
        })
    return {
        "items": items,
        "selected_count": len([x for x in items if x["is_selected"]]),
        "total_count": len(items),
    }


@router.put("/birthdays/settings")
def update_birthday_display_settings(
    payload: BirthdaySettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
):
    """Super Admin: Save the set of employees whose birthdays should display on HR Dashboard."""
    desired_ids = {int(i) for i in (payload.employee_ids or [])}
    valid_ids = {
        r[0]
        for r in db.query(HREmployee.id).filter(HREmployee.id.in_(desired_ids)).all()
    } if desired_ids else set()

    existing_rows = db.query(HRBirthdayDisplaySetting).all()
    existing_ids = {r.employee_id for r in existing_rows}

    # Remove deselected
    for r in existing_rows:
        if r.employee_id not in valid_ids:
            db.delete(r)

    # Add newly selected
    for emp_id in valid_ids - existing_ids:
        db.add(HRBirthdayDisplaySetting(employee_id=emp_id, selected_by=current_user.name))

    db.commit()
    try:
        log = SystemLog(
            action="Birthday Settings Updated",
            entity_type="HRBirthdayDisplaySetting",
            entity_name="Dashboard Birthday Display",
            details=f"Super Admin {current_user.name} updated birthday display selection ({len(valid_ids)} employee(s) selected).",
            user=current_user.name,
            workspace="HR",
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        notifications.broadcast(log)
    except Exception:
        pass
    return {"success": True, "selected_count": len(valid_ids)}
