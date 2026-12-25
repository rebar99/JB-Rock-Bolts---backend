"""Shared helpers for Machine Daily Activity & Category management across Coupler, Micropile, and DCP Anchor."""
from datetime import date
import json
from typing import Any, Optional

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.models.models import ProdSetting


class SharedMachineDailyActivityPayload(BaseModel):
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


class SharedCategoryRenamePayload(BaseModel):
    old_name: str
    new_name: str


def compute_machine_activity_aggregates(db: Session, activity_model) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    """Return (act_total_map, bd_map) keyed by machine_id."""
    act_rows = db.query(activity_model).order_by(activity_model.id.asc()).all()
    act_total_map: dict[int, dict[str, Any]] = {}
    bd_map: dict[int, dict[str, Any]] = {}
    for a in act_rows:
        tot_bucket = act_total_map.setdefault(
            a.machine_id,
            {"running_hours": 0.0, "breaktime_hours": 0.0, "production_qty": 0.0, "production_unit": a.production_unit or "Nos"},
        )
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
    return act_total_map, bd_map


def serialize_shared_activity(a, machine=None, category_attr: str = "category") -> dict:
    return {
        "id": a.id,
        "machine_id": a.machine_id,
        "machine_name": machine.machine_name if machine else "",
        "machine_code": machine.machine_code if machine else "",
        "machine_type": getattr(machine, category_attr, "") if machine else "",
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


def validate_shared_activity_payload(payload: SharedMachineDailyActivityPayload) -> None:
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


def sync_shared_machine_latest_status(db: Session, mach, activity_model) -> None:
    latest = (
        db.query(activity_model)
        .filter(activity_model.machine_id == mach.id)
        .order_by(activity_model.activity_date.desc(), activity_model.id.desc())
        .first()
    )
    if latest and latest.machine_status:
        mach.status = latest.machine_status


def list_shared_machine_activities(
    db: Session,
    machine_model,
    activity_model,
    machine_id: int,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    shift: Optional[str] = None,
    status: Optional[str] = None,
    category_attr: str = "category",
) -> dict:
    mach = db.get(machine_model, machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")

    q = db.query(activity_model).filter(activity_model.machine_id == machine_id)
    if date_from:
        q = q.filter(activity_model.activity_date >= date_from)
    if date_to:
        q = q.filter(activity_model.activity_date <= date_to)
    if shift:
        q = q.filter(activity_model.shift == shift)
    if status:
        q = q.filter(activity_model.machine_status == status)

    rows = q.order_by(activity_model.activity_date.desc(), activity_model.id.desc()).all()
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
            "machine_type": getattr(mach, category_attr, ""),
            "capacity": mach.capacity,
            "location": mach.location,
            "status": mach.status,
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
        "activities": [serialize_shared_activity(r, mach, category_attr=category_attr) for r in rows],
    }


def get_setting_categories(db: Session, setting_key: str, default_categories: list[dict[str, str]]) -> list[dict[str, str]]:
    row = db.query(ProdSetting).filter(ProdSetting.setting_key == setting_key).first()
    if row and row.setting_value:
        try:
            parsed = json.loads(row.setting_value)
            if isinstance(parsed, list) and parsed:
                return parsed
        except Exception:
            pass
    return list(default_categories)


def save_setting_categories(db: Session, setting_key: str, cats: list[dict[str, str]], actor_name: str) -> None:
    row = db.query(ProdSetting).filter(ProdSetting.setting_key == setting_key).first()
    if not row:
        db.add(ProdSetting(setting_key=setting_key, setting_value=json.dumps(cats), updated_by=actor_name))
    else:
        row.setting_value = json.dumps(cats)
        row.updated_by = actor_name
