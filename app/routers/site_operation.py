import calendar
from datetime import date, datetime
from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import Client, Project, User
from app.models.site_operation_models import (
    SiteAuditLog,
    SiteDPREntry,
    SiteDPRLine,
    SiteDPRSize,
    SiteEquipment,
    SiteMaterialConsumption,
    SiteMaterialInward,
    SiteMaterialIssue,
    SiteMaterialMaster,
    SiteStation,
    SiteUserAssignment,
)
from app.routers.upload_helpers import make_excel_response, read_upload_bytes, save_upload_bytes
from app.utils.auth import application_role, get_current_user, require_application_access

router = APIRouter(prefix="/api/site-operation", tags=["Site Operation"])

DPR_SIZES = ["16mm", "20mm", "25mm", "32mm", "40mm"]
VALID_SHIFTS = {"Day", "Night"}


def _get_dpr_sizes(db: Session) -> List[str]:
    rows = db.query(SiteDPRSize).order_by(SiteDPRSize.sort_order, SiteDPRSize.id).all()
    if not rows:
        for idx, sz in enumerate(DPR_SIZES, start=1):
            db.add(SiteDPRSize(name=sz, sort_order=idx, created_by="System"))
        db.commit()
        rows = db.query(SiteDPRSize).order_by(SiteDPRSize.sort_order, SiteDPRSize.id).all()
    return [r.name for r in rows]


class DPRSizePayload(BaseModel):
    name: str


# ─────────────────────────────────────────────────────────────────────────────
# Auth & Access Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _require_site_access(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    return require_application_access(current_user, db, "site_operation", admin=False)


def _is_site_admin(user: User, db: Session) -> bool:
    if user.is_super_admin:
        return True
    return application_role(user, db, "site_operation") == "admin"


def _require_site_admin(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    return require_application_access(current_user, db, "site_operation", admin=True)


def _get_user_scope(user: User, db: Session):
    """Returns (is_admin, allowed_project_ids, allowed_stations_by_project, can_edit_dpr, can_delete).
    If allowed_project_ids is None, user has access to all projects/stations.
    """
    if _is_site_admin(user, db):
        return True, None, None, True, True
    rows = db.query(SiteUserAssignment).filter(SiteUserAssignment.user_id == user.id).all()
    if not rows:
        return False, None, None, True, False
    proj_ids = set()
    stations_by_proj: Dict[int, Optional[set]] = {}
    can_edit = False
    can_del = False
    for r in rows:
        proj_ids.add(r.project_id)
        if r.can_edit_dpr:
            can_edit = True
        if r.can_delete:
            can_del = True
        if r.station_id is None:
            stations_by_proj[r.project_id] = None
        else:
            if r.project_id not in stations_by_proj:
                stations_by_proj[r.project_id] = set()
            if stations_by_proj[r.project_id] is not None:
                stations_by_proj[r.project_id].add(r.station_id)
    return False, proj_ids, stations_by_proj, can_edit, can_del


def _check_project_station_access(user: User, db: Session, project_id: int, station_id: Optional[int] = None):
    is_admin, proj_ids, stations_by_proj, _, _ = _get_user_scope(user, db)
    if is_admin or proj_ids is None:
        return
    if project_id not in proj_ids:
        raise HTTPException(status_code=403, detail="You are not assigned to this project.")
    if station_id is not None:
        allowed_stations = stations_by_proj.get(project_id)
        if allowed_stations is not None and station_id not in allowed_stations:
            raise HTTPException(status_code=403, detail="You are not assigned to this station.")


def _apply_scope_filter(q, model_cls, user: User, db: Session):
    is_admin, proj_ids, stations_by_proj, _, _ = _get_user_scope(user, db)
    if is_admin or proj_ids is None:
        return q
    if not proj_ids:
        return q.filter(model_cls.id == -1)
    q = q.filter(model_cls.project_id.in_(proj_ids))
    # Restrict stations where station_id is explicitly scoped
    from sqlalchemy import or_, and_
    clauses = []
    for pid in proj_ids:
        st_set = stations_by_proj.get(pid)
        if st_set is None:
            clauses.append(model_cls.project_id == pid)
        elif st_set:
            clauses.append(and_(model_cls.project_id == pid, model_cls.station_id.in_(st_set)))
    if clauses:
        q = q.filter(or_(*clauses))
    else:
        q = q.filter(model_cls.id == -1)
    return q


def _audit(db: Session, entity_type: str, entity_id: int, action: str, details: str, actor: User):
    db.add(
        SiteAuditLog(
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            details=details,
            performed_by=actor.name,
        )
    )


def _compute_available_stock(
    db: Session,
    material_id: int,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    up_to_date: Optional[date] = None,
) -> float:
    """Transaction-based stock calculation:
    Available Stock = Total Received - Total Issued + Total Returned.
    Actual Consumed & Wastage are reconciled against Issued, never double-deducted.
    """
    inw_q = db.query(func.coalesce(func.sum(SiteMaterialInward.quantity_received), 0.0)).filter(
        SiteMaterialInward.is_deleted == False,
        SiteMaterialInward.material_id == material_id,
    )
    iss_q = db.query(func.coalesce(func.sum(SiteMaterialIssue.issue_quantity), 0.0)).filter(
        SiteMaterialIssue.is_deleted == False,
        SiteMaterialIssue.material_id == material_id,
    )
    ret_q = db.query(func.coalesce(func.sum(SiteMaterialConsumption.returned_quantity), 0.0)).filter(
        SiteMaterialConsumption.is_deleted == False,
        SiteMaterialConsumption.material_id == material_id,
    )
    if project_id:
        inw_q = inw_q.filter(SiteMaterialInward.project_id == project_id)
        iss_q = iss_q.filter(SiteMaterialIssue.project_id == project_id)
        ret_q = ret_q.filter(SiteMaterialConsumption.project_id == project_id)
    if station_id:
        inw_q = inw_q.filter(SiteMaterialInward.station_id == station_id)
        iss_q = iss_q.filter(SiteMaterialIssue.station_id == station_id)
        ret_q = ret_q.filter(SiteMaterialConsumption.station_id == station_id)
    if up_to_date:
        inw_q = inw_q.filter(SiteMaterialInward.inward_date <= up_to_date)
        iss_q = iss_q.filter(SiteMaterialIssue.issue_date <= up_to_date)
        ret_q = ret_q.filter(SiteMaterialConsumption.consumption_date <= up_to_date)

    received = float(inw_q.scalar() or 0.0)
    issued = float(iss_q.scalar() or 0.0)
    returned = float(ret_q.scalar() or 0.0)
    return round(received - issued + returned, 4)


# ─────────────────────────────────────────────────────────────────────────────
# Pydantic Schemas
# ─────────────────────────────────────────────────────────────────────────────

class StationPayload(BaseModel):
    project_id: int
    name: str
    code: Optional[str] = None
    location: Optional[str] = None
    status: str = "Active"


class EquipmentPayload(BaseModel):
    project_id: Optional[int] = None
    station_id: Optional[int] = None
    name: str
    code: Optional[str] = None
    equipment_type: Optional[str] = None
    status: str = "Active"


class AssignmentPayload(BaseModel):
    user_id: int
    project_id: int
    station_id: Optional[int] = None
    can_edit_dpr: bool = True
    can_delete: bool = False


class DPRLinePayload(BaseModel):
    line_date: Optional[date] = None
    size: str
    shift: str
    a_type_qty: float = Field(ge=0)
    b_type_qty: float = Field(ge=0)


class DPRPayload(BaseModel):
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    station_id: Optional[int] = None
    station_name: Optional[str] = None
    dpr_month: Optional[int] = Field(default=None, ge=1, le=12)
    dpr_year: Optional[int] = Field(default=None, ge=2000, le=2100)
    dpr_date: Optional[date] = None
    equipment_id: Optional[int] = None
    equipment_name: Optional[str] = None
    remarks: Optional[str] = None
    lines: List[DPRLinePayload]


class MaterialPayload(BaseModel):
    material_name: str
    material_code: str
    category: str = "General"
    unit: str = "Nos"
    min_stock_level: float = Field(default=0.0, ge=0)
    description: Optional[str] = None
    status: str = "Active"


class InwardPayload(BaseModel):
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    station_id: Optional[int] = None
    station_name: Optional[str] = None
    inward_date: date
    material_id: Optional[int] = None
    material_name: Optional[str] = None
    quantity_received: float = Field(gt=0)
    unit: str
    supplier_name: Optional[str] = None
    invoice_challan_no: Optional[str] = None
    bill_file_url: Optional[str] = None
    remarks: Optional[str] = None


class IssuePayload(BaseModel):
    issue_date: date
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    station_id: Optional[int] = None
    station_name: Optional[str] = None
    material_id: Optional[int] = None
    material_name: Optional[str] = None
    issue_quantity: float = Field(gt=0)
    unit: str
    issued_to: str
    purpose: Optional[str] = None
    shift: str = "Day"
    remarks: Optional[str] = None


class ConsumptionPayload(BaseModel):
    consumption_date: date
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    station_id: Optional[int] = None
    station_name: Optional[str] = None
    equipment_id: Optional[int] = None
    equipment_name: Optional[str] = None
    shift: str = "Day"
    material_id: Optional[int] = None
    material_name: Optional[str] = None
    issue_id: Optional[int] = None
    issued_quantity: float = Field(default=0.0, ge=0)
    actual_consumed_quantity: float = Field(default=0.0, ge=0)
    returned_quantity: float = Field(default=0.0, ge=0)
    wastage_quantity: float = Field(default=0.0, ge=0)
    remarks: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────────────
# Permissions / Scope Endpoint
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/my-permissions")
def my_permissions(current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    is_admin, proj_ids, stations_by_proj, can_edit, can_del = _get_user_scope(current_user, db)
    return {
        "is_admin": is_admin,
        "can_edit_dpr": is_admin or can_edit,
        "can_delete": is_admin or can_del,
        "assigned_project_ids": list(proj_ids) if proj_ids is not None else None,
        "assigned_stations_by_project": (
            {str(k): (list(v) if v is not None else None) for k, v in stations_by_proj.items()}
            if stations_by_proj is not None
            else None
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Clients, Projects, Stations, Equipment & User Assignments
# ─────────────────────────────────────────────────────────────────────────────

def _site_project_ids(db: Session) -> set:
    """Return only Project IDs that belong to Site Operation records (DPR, Station, Consumables)."""
    ids = set()
    for q in (
        db.query(SiteDPREntry.project_id).filter(SiteDPREntry.is_deleted == False).distinct(),
        db.query(SiteStation.project_id).filter(SiteStation.is_deleted == False).distinct(),
        db.query(SiteMaterialInward.project_id).filter(SiteMaterialInward.is_deleted == False).distinct(),
        db.query(SiteMaterialIssue.project_id).filter(SiteMaterialIssue.is_deleted == False).distinct(),
        db.query(SiteMaterialConsumption.project_id).filter(SiteMaterialConsumption.is_deleted == False).distinct(),
    ):
        for (pid,) in q.all():
            if pid:
                ids.add(pid)
    return ids


def _site_client_ids(db: Session) -> set:
    """Return only Client IDs that belong to Site Operation records."""
    ids = set()
    for q in (
        db.query(SiteDPREntry.client_id).filter(SiteDPREntry.is_deleted == False).distinct(),
        db.query(SiteMaterialInward.client_id).filter(SiteMaterialInward.is_deleted == False).distinct(),
        db.query(SiteMaterialConsumption.client_id).filter(SiteMaterialConsumption.is_deleted == False).distinct(),
    ):
        for (cid,) in q.all():
            if cid:
                ids.add(cid)
    site_pids = _site_project_ids(db)
    if site_pids:
        for (cid,) in db.query(Project.client_id).filter(Project.id.in_(site_pids)).distinct().all():
            if cid:
                ids.add(cid)
    return ids


@router.get("/clients")
def list_site_clients(current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    is_admin, proj_ids, _, _, _ = _get_user_scope(current_user, db)
    site_cids = _site_client_ids(db)
    if not site_cids:
        return []
    if is_admin or proj_ids is None:
        clients = db.query(Client).filter(Client.id.in_(site_cids)).order_by(Client.name).all()
    else:
        if not proj_ids:
            return []
        c_ids = {r[0] for r in db.query(Project.client_id).filter(Project.id.in_(proj_ids)).distinct().all()} & site_cids
        if not c_ids:
            return []
        clients = db.query(Client).filter(Client.id.in_(c_ids)).order_by(Client.name).all()
    return [{"id": c.id, "name": c.name, "location": c.location} for c in clients]


@router.get("/projects")
def list_site_projects(
    client_id: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, proj_ids, _, _, _ = _get_user_scope(current_user, db)
    site_pids = _site_project_ids(db)
    if not site_pids:
        return []
    q = db.query(Project).filter(Project.id.in_(site_pids))
    if client_id:
        q = q.filter(Project.client_id == client_id)
    if not is_admin and proj_ids is not None:
        if not proj_ids:
            return []
        q = q.filter(Project.id.in_(proj_ids))
    projects = q.order_by(Project.name).all()
    client_map = {c.id: c.name for c in db.query(Client).all()}
    return [
        {
            "id": p.id,
            "name": p.name,
            "client_id": p.client_id,
            "client_name": client_map.get(p.client_id, ""),
        }
        for p in projects
    ]


@router.get("/stations")
def list_stations(
    project_id: Optional[int] = None,
    client_id: Optional[int] = None,
    active_only: bool = False,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, proj_ids, stations_by_proj, _, _ = _get_user_scope(current_user, db)
    q = db.query(SiteStation).filter(SiteStation.is_deleted == False)
    if project_id:
        q = q.filter(SiteStation.project_id == project_id)
    if client_id:
        p_ids = [p.id for p in db.query(Project.id).filter(Project.client_id == client_id).all()]
        q = q.filter(SiteStation.project_id.in_(p_ids or [-1]))
    if active_only:
        q = q.filter(SiteStation.status == "Active")
    if not is_admin and proj_ids is not None:
        if not proj_ids:
            return []
        q = q.filter(SiteStation.project_id.in_(proj_ids))
    rows = q.order_by(SiteStation.name).all()
    if not is_admin and proj_ids is not None:
        filtered = []
        for r in rows:
            st_set = stations_by_proj.get(r.project_id)
            if st_set is None or r.id in st_set:
                filtered.append(r)
        rows = filtered
    proj_map = {p.id: p for p in db.query(Project).all()}
    client_map = {c.id: c.name for c in db.query(Client).all()}
    return [
        {
            "id": s.id,
            "project_id": s.project_id,
            "project_name": proj_map[s.project_id].name if s.project_id in proj_map else "",
            "client_id": proj_map[s.project_id].client_id if s.project_id in proj_map else None,
            "client_name": client_map.get(proj_map[s.project_id].client_id, "") if s.project_id in proj_map else "",
            "name": s.name,
            "code": s.code,
            "location": s.location,
            "status": s.status,
            "created_by": s.created_by,
            "created_at": s.created_at,
            "updated_by": s.updated_by,
            "updated_at": s.updated_at,
        }
        for s in rows
    ]


@router.post("/stations", status_code=status.HTTP_201_CREATED)
def create_station(
    payload: StationPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    proj = db.get(Project, payload.project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found.")
    st = SiteStation(
        project_id=payload.project_id,
        name=payload.name.strip(),
        code=(payload.code or "").strip() or None,
        location=(payload.location or "").strip() or None,
        status=payload.status,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(st)
    db.commit()
    db.refresh(st)
    _audit(db, "Station", st.id, "CREATE", f"Created station {st.name} under project {proj.name}", current_user)
    db.commit()
    return {"id": st.id, "name": st.name, "project_id": st.project_id, "status": st.status}


@router.put("/stations/{station_id}")
def update_station(
    station_id: int,
    payload: StationPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    st = db.get(SiteStation, station_id)
    if not st or st.is_deleted:
        raise HTTPException(status_code=404, detail="Station not found.")
    st.project_id = payload.project_id
    st.name = payload.name.strip()
    st.code = (payload.code or "").strip() or None
    st.location = (payload.location or "").strip() or None
    st.status = payload.status
    st.updated_by = current_user.name
    _audit(db, "Station", st.id, "UPDATE", f"Updated station {st.name}", current_user)
    db.commit()
    return {"id": st.id, "name": st.name, "status": st.status}


@router.delete("/stations/{station_id}")
def delete_station(
    station_id: int,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    st = db.get(SiteStation, station_id)
    if not st or st.is_deleted:
        raise HTTPException(status_code=404, detail="Station not found.")
    st.is_deleted = True
    st.updated_by = current_user.name
    _audit(db, "Station", st.id, "DELETE", f"Deleted station {st.name}", current_user)
    db.commit()
    return {"detail": "Station deleted."}


@router.get("/equipment")
def list_equipment(
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    active_only: bool = False,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    q = db.query(SiteEquipment).filter(SiteEquipment.is_deleted == False)
    if project_id:
        q = q.filter((SiteEquipment.project_id == project_id) | (SiteEquipment.project_id.is_(None)))
    if station_id:
        q = q.filter((SiteEquipment.station_id == station_id) | (SiteEquipment.station_id.is_(None)))
    if active_only:
        q = q.filter(SiteEquipment.status == "Active")
    rows = q.order_by(SiteEquipment.name).all()
    proj_map = {p.id: p.name for p in db.query(Project).all()}
    st_map = {s.id: s.name for s in db.query(SiteStation).all()}
    return [
        {
            "id": e.id,
            "project_id": e.project_id,
            "project_name": proj_map.get(e.project_id, "All Projects") if e.project_id else "All Projects",
            "station_id": e.station_id,
            "station_name": st_map.get(e.station_id, "All Stations") if e.station_id else "All Stations",
            "name": e.name,
            "code": e.code,
            "equipment_type": e.equipment_type,
            "status": e.status,
            "created_by": e.created_by,
            "created_at": e.created_at,
            "updated_by": e.updated_by,
            "updated_at": e.updated_at,
        }
        for e in rows
    ]


@router.post("/equipment", status_code=status.HTTP_201_CREATED)
def create_equipment(
    payload: EquipmentPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    eq = SiteEquipment(
        project_id=payload.project_id,
        station_id=payload.station_id,
        name=payload.name.strip(),
        code=(payload.code or "").strip() or None,
        equipment_type=(payload.equipment_type or "").strip() or None,
        status=payload.status,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(eq)
    db.commit()
    db.refresh(eq)
    _audit(db, "Equipment", eq.id, "CREATE", f"Created equipment {eq.name}", current_user)
    db.commit()
    return {"id": eq.id, "name": eq.name, "status": eq.status}


@router.put("/equipment/{equipment_id}")
def update_equipment(
    equipment_id: int,
    payload: EquipmentPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    eq = db.get(SiteEquipment, equipment_id)
    if not eq or eq.is_deleted:
        raise HTTPException(status_code=404, detail="Equipment not found.")
    eq.project_id = payload.project_id
    eq.station_id = payload.station_id
    eq.name = payload.name.strip()
    eq.code = (payload.code or "").strip() or None
    eq.equipment_type = (payload.equipment_type or "").strip() or None
    eq.status = payload.status
    eq.updated_by = current_user.name
    _audit(db, "Equipment", eq.id, "UPDATE", f"Updated equipment {eq.name}", current_user)
    db.commit()
    return {"id": eq.id, "name": eq.name, "status": eq.status}


@router.delete("/equipment/{equipment_id}")
def delete_equipment(
    equipment_id: int,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    eq = db.get(SiteEquipment, equipment_id)
    if not eq or eq.is_deleted:
        raise HTTPException(status_code=404, detail="Equipment not found.")
    eq.is_deleted = True
    eq.updated_by = current_user.name
    _audit(db, "Equipment", eq.id, "DELETE", f"Deleted equipment {eq.name}", current_user)
    db.commit()
    return {"detail": "Equipment deleted."}


@router.get("/user-assignments")
def list_user_assignments(current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    rows = db.query(SiteUserAssignment).order_by(SiteUserAssignment.id.desc()).all()
    user_map = {u.id: {"name": u.name, "email": u.email} for u in db.query(User).all()}
    proj_map = {p.id: p.name for p in db.query(Project).all()}
    st_map = {s.id: s.name for s in db.query(SiteStation).all()}
    return [
        {
            "id": r.id,
            "user_id": r.user_id,
            "user_name": user_map.get(r.user_id, {}).get("name", ""),
            "user_email": user_map.get(r.user_id, {}).get("email", ""),
            "project_id": r.project_id,
            "project_name": proj_map.get(r.project_id, ""),
            "station_id": r.station_id,
            "station_name": st_map.get(r.station_id, "All Stations") if r.station_id else "All Stations",
            "can_edit_dpr": r.can_edit_dpr,
            "can_delete": r.can_delete,
            "created_by": r.created_by,
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.get("/site-users")
def list_site_users(current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    users = db.query(User).filter(User.is_active == True).order_by(User.name).all()
    return [{"id": u.id, "name": u.name, "email": u.email, "is_super_admin": u.is_super_admin} for u in users]


@router.post("/user-assignments", status_code=status.HTTP_201_CREATED)
def create_user_assignment(
    payload: AssignmentPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    existing = (
        db.query(SiteUserAssignment)
        .filter(
            SiteUserAssignment.user_id == payload.user_id,
            SiteUserAssignment.project_id == payload.project_id,
            SiteUserAssignment.station_id == payload.station_id,
        )
        .first()
    )
    if existing:
        existing.can_edit_dpr = payload.can_edit_dpr
        existing.can_delete = payload.can_delete
        db.commit()
        return {"id": existing.id, "detail": "Updated existing assignment."}
    row = SiteUserAssignment(
        user_id=payload.user_id,
        project_id=payload.project_id,
        station_id=payload.station_id,
        can_edit_dpr=payload.can_edit_dpr,
        can_delete=payload.can_delete,
        created_by=current_user.name,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    _audit(db, "UserAssignment", row.id, "CREATE", f"Assigned user {payload.user_id} to project {payload.project_id}", current_user)
    db.commit()
    return {"id": row.id}


@router.delete("/user-assignments/{assignment_id}")
def delete_user_assignment(
    assignment_id: int,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    row = db.get(SiteUserAssignment, assignment_id)
    if not row:
        raise HTTPException(status_code=404, detail="Assignment not found.")
    db.delete(row)
    _audit(db, "UserAssignment", assignment_id, "DELETE", f"Removed assignment {assignment_id}", current_user)
    db.commit()
    return {"detail": "Assignment removed."}


# ─────────────────────────────────────────────────────────────────────────────
# 1. DASHBOARD
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/dashboard")
def get_dashboard(
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    today = date.today()
    sel_month = month or today.month
    sel_year = year or today.year
    days_in_month = calendar.monthrange(sel_year, sel_month)[1]
    month_start = date(sel_year, sel_month, 1)
    month_end = date(sel_year, sel_month, days_in_month)
    year_start = date(sel_year, 1, 1)
    year_end = date(sel_year, 12, 31)

    is_admin, proj_ids, stations_by_proj, _, _ = _get_user_scope(current_user, db)

    # Counts
    site_pids = _site_project_ids(db)
    proj_q = db.query(Project).filter(Project.id.in_(site_pids or {-1}))
    if client_id:
        proj_q = proj_q.filter(Project.client_id == client_id)
    if project_id:
        proj_q = proj_q.filter(Project.id == project_id)
    if not is_admin and proj_ids is not None:
        proj_q = proj_q.filter(Project.id.in_(proj_ids or {-1}))
    total_projects = proj_q.count()

    st_q = db.query(SiteStation).filter(SiteStation.is_deleted == False, SiteStation.status == "Active")
    if project_id:
        st_q = st_q.filter(SiteStation.project_id == project_id)
    if station_id:
        st_q = st_q.filter(SiteStation.id == station_id)
    if client_id:
        c_p_ids = [p.id for p in db.query(Project.id).filter(Project.client_id == client_id).all()]
        st_q = st_q.filter(SiteStation.project_id.in_(c_p_ids or [-1]))
    if not is_admin and proj_ids is not None:
        st_q = st_q.filter(SiteStation.project_id.in_(proj_ids or {-1}))
    total_active_stations = st_q.count()

    eq_q = db.query(SiteEquipment).filter(SiteEquipment.is_deleted == False, SiteEquipment.status == "Active")
    if project_id:
        eq_q = eq_q.filter((SiteEquipment.project_id == project_id) | (SiteEquipment.project_id.is_(None)))
    if station_id:
        eq_q = eq_q.filter((SiteEquipment.station_id == station_id) | (SiteEquipment.station_id.is_(None)))
    total_equipment = eq_q.count()

    # DPR Base Query
    dpr_base = db.query(SiteDPREntry).filter(SiteDPREntry.is_deleted == False)
    dpr_base = _apply_scope_filter(dpr_base, SiteDPREntry, current_user, db)
    if client_id:
        dpr_base = dpr_base.filter(SiteDPREntry.client_id == client_id)
    if project_id:
        dpr_base = dpr_base.filter(SiteDPREntry.project_id == project_id)
    if station_id:
        dpr_base = dpr_base.filter(SiteDPREntry.station_id == station_id)

    # Today's Production
    today_month_entries = dpr_base.filter(
        (SiteDPREntry.dpr_date == today)
        | ((SiteDPREntry.dpr_month == today.month) & (SiteDPREntry.dpr_year == today.year))
    ).all()
    todays_prod = 0.0
    day_shift_prod = 0.0
    night_shift_prod = 0.0
    for e in today_month_entries:
        for ln in e.lines:
            eff_date = ln.line_date or e.dpr_date
            if eff_date != today:
                continue
            todays_prod += ln.total_qty
            if ln.shift == "Day":
                day_shift_prod += ln.total_qty
            else:
                night_shift_prod += ln.total_qty

    # Selected Month Entries
    month_entries = dpr_base.filter(
        ((SiteDPREntry.dpr_month == sel_month) & (SiteDPREntry.dpr_year == sel_year))
        | ((SiteDPREntry.dpr_month.is_(None)) & (SiteDPREntry.dpr_date >= month_start) & (SiteDPREntry.dpr_date <= month_end))
    ).all()
    current_month_prod = 0.0
    daily_map: Dict[int, Dict[str, float]] = {d: {"day_shift": 0.0, "night_shift": 0.0, "total": 0.0} for d in range(1, days_in_month + 1)}
    size_map: Dict[str, Dict[str, float]] = {sz: {"a_type": 0.0, "b_type": 0.0, "day_shift": 0.0, "night_shift": 0.0, "total": 0.0} for sz in DPR_SIZES}
    total_day_chart = 0.0
    total_night_chart = 0.0
    total_a_chart = 0.0
    total_b_chart = 0.0
    proj_prod_map: Dict[int, Dict[str, float]] = {}

    for e in month_entries:
        if e.project_id not in proj_prod_map:
            proj_prod_map[e.project_id] = {"total": 0.0, "day_shift": 0.0, "night_shift": 0.0}
        for ln in e.lines:
            eff_date = ln.line_date or e.dpr_date
            if eff_date.month != sel_month or eff_date.year != sel_year:
                continue
            d_num = eff_date.day
            current_month_prod += ln.total_qty
            daily_map[d_num]["total"] += ln.total_qty
            proj_prod_map[e.project_id]["total"] += ln.total_qty
            if ln.shift == "Day":
                daily_map[d_num]["day_shift"] += ln.total_qty
                total_day_chart += ln.total_qty
                proj_prod_map[e.project_id]["day_shift"] += ln.total_qty
            else:
                daily_map[d_num]["night_shift"] += ln.total_qty
                total_night_chart += ln.total_qty
                proj_prod_map[e.project_id]["night_shift"] += ln.total_qty

            total_a_chart += ln.a_type_qty
            total_b_chart += ln.b_type_qty
            if ln.size not in size_map:
                size_map[ln.size] = {"a_type": 0.0, "b_type": 0.0, "day_shift": 0.0, "night_shift": 0.0, "total": 0.0}
            size_map[ln.size]["a_type"] += ln.a_type_qty
            size_map[ln.size]["b_type"] += ln.b_type_qty
            size_map[ln.size]["total"] += ln.total_qty
            if ln.shift == "Day":
                size_map[ln.size]["day_shift"] += ln.total_qty
            else:
                size_map[ln.size]["night_shift"] += ln.total_qty

    daily_production_trend = [
        {"date": f"{d:02d}-{sel_month:02d}", "day": d, **daily_map[d]}
        for d in range(1, days_in_month + 1)
    ]

    # Monthly trend for the selected year
    year_entries = dpr_base.filter(
        (SiteDPREntry.dpr_year == sel_year)
        | ((SiteDPREntry.dpr_year.is_(None)) & (SiteDPREntry.dpr_date >= year_start) & (SiteDPREntry.dpr_date <= year_end))
    ).all()
    m_map = {m: {"a_type": 0.0, "b_type": 0.0, "total": 0.0} for m in range(1, 13)}
    for e in year_entries:
        for ln in e.lines:
            eff_date = ln.line_date or e.dpr_date
            if eff_date.year != sel_year:
                continue
            m = eff_date.month
            m_map[m]["a_type"] += ln.a_type_qty
            m_map[m]["b_type"] += ln.b_type_qty
            m_map[m]["total"] += ln.total_qty
    monthly_production = [
        {"month": m, "label": calendar.month_abbr[m], **m_map[m]}
        for m in range(1, 13)
    ]

    size_wise_production = [{"size": sz, **vals} for sz, vals in size_map.items()]
    all_proj_names = {p.id: p.name for p in db.query(Project).all()}
    project_wise_production = [
        {"project_id": pid, "project_name": all_proj_names.get(pid, f"Project #{pid}"), **vals}
        for pid, vals in proj_prod_map.items()
    ]

    # Consumable stock KPIs
    materials = db.query(SiteMaterialMaster).filter(SiteMaterialMaster.is_deleted == False, SiteMaterialMaster.status == "Active").all()
    total_consumable_stock = 0.0
    low_stock_items = []
    for mat in materials:
        avail = _compute_available_stock(db, mat.id, project_id=project_id, station_id=station_id)
        total_consumable_stock += avail
        if avail < mat.min_stock_level:
            low_stock_items.append({
                "id": mat.id,
                "material_name": mat.material_name,
                "material_code": mat.material_code,
                "unit": mat.unit,
                "available_stock": avail,
                "min_stock_level": mat.min_stock_level,
            })

    return {
        "kpis": {
            "total_projects": total_projects,
            "total_active_stations": total_active_stations,
            "total_equipment": total_equipment,
            "todays_production": round(todays_prod, 2),
            "day_shift_production": round(day_shift_prod, 2),
            "night_shift_production": round(night_shift_prod, 2),
            "current_month_production": round(current_month_prod, 2),
            "total_consumable_stock": round(total_consumable_stock, 2),
            "low_stock_alerts_count": len(low_stock_items),
        },
        "low_stock_items": low_stock_items,
        "charts": {
            "daily_production_trend": daily_production_trend,
            "monthly_production": monthly_production,
            "size_wise_production": size_wise_production,
            "day_vs_night": [
                {"name": "Day Shift", "value": round(total_day_chart, 2)},
                {"name": "Night Shift", "value": round(total_night_chart, 2)},
            ],
            "a_vs_b_type": [
                {"name": "A Type", "value": round(total_a_chart, 2)},
                {"name": "B Type", "value": round(total_b_chart, 2)},
            ],
            "project_wise_production": project_wise_production,
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# 2. DPR MANAGEMENT
# ─────────────────────────────────────────────────────────────────────────────

def _serialize_dpr(entry: SiteDPREntry, client_map: dict, proj_map: dict, st_map: dict, eq_map: dict) -> dict:
    lines_out = [
        {
            "id": ln.id,
            "line_date": (ln.line_date or entry.dpr_date).isoformat(),
            "size": ln.size,
            "shift": ln.shift,
            "a_type_qty": ln.a_type_qty,
            "b_type_qty": ln.b_type_qty,
            "total_qty": ln.total_qty,
        }
        for ln in entry.lines
    ]
    total_prod = sum(ln["total_qty"] for ln in lines_out)
    eff_month = entry.dpr_month or entry.dpr_date.month
    eff_year = entry.dpr_year or entry.dpr_date.year
    return {
        "id": entry.id,
        "client_id": entry.client_id,
        "client_name": client_map.get(entry.client_id, ""),
        "project_id": entry.project_id,
        "project_name": proj_map.get(entry.project_id, ""),
        "station_id": entry.station_id,
        "station_name": st_map.get(entry.station_id, ""),
        "dpr_date": entry.dpr_date.isoformat(),
        "dpr_month": eff_month,
        "dpr_year": eff_year,
        "equipment_id": entry.equipment_id,
        "equipment_name": eq_map.get(entry.equipment_id, "") if entry.equipment_id else "",
        "remarks": entry.remarks,
        "lines": lines_out,
        "total_production": round(total_prod, 2),
        "created_by": entry.created_by,
        "created_at": entry.created_at,
        "updated_by": entry.updated_by,
        "updated_at": entry.updated_at,
    }


@router.get("/dpr/sizes")
def list_dpr_sizes(
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    return _get_dpr_sizes(db)


@router.post("/dpr/sizes", status_code=status.HTTP_201_CREATED)
def add_dpr_size(
    payload: DPRSizePayload,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    _get_dpr_sizes(db)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Size name is required.")
    existing = db.query(SiteDPRSize).filter(func.lower(func.trim(SiteDPRSize.name)) == name.lower()).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Size '{existing.name}' already exists.")
    max_order = db.query(func.coalesce(func.max(SiteDPRSize.sort_order), 0)).scalar() or 0
    row = SiteDPRSize(name=name, sort_order=max_order + 1, created_by=current_user.name)
    db.add(row)
    db.commit()
    return {"name": row.name, "sizes": _get_dpr_sizes(db)}


@router.delete("/dpr/sizes/{size_name}")
def delete_dpr_size(
    size_name: str,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    row = db.query(SiteDPRSize).filter(func.lower(func.trim(SiteDPRSize.name)) == size_name.strip().lower()).first()
    if not row:
        raise HTTPException(status_code=404, detail="Size not found.")
    db.delete(row)
    db.commit()
    return {"detail": f"Size '{size_name}' removed.", "sizes": _get_dpr_sizes(db)}


@router.get("/dpr")
def list_dpr_entries(
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    equipment_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    q = db.query(SiteDPREntry).filter(SiteDPREntry.is_deleted == False)
    q = _apply_scope_filter(q, SiteDPREntry, current_user, db)
    if client_id:
        q = q.filter(SiteDPREntry.client_id == client_id)
    if project_id:
        q = q.filter(SiteDPREntry.project_id == project_id)
    if station_id:
        q = q.filter(SiteDPREntry.station_id == station_id)
    if equipment_id:
        q = q.filter(SiteDPREntry.equipment_id == equipment_id)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(
            ((SiteDPREntry.dpr_month == month) & (SiteDPREntry.dpr_year == year))
            | ((SiteDPREntry.dpr_month.is_(None)) & (SiteDPREntry.dpr_date >= date(year, month, 1)) & (SiteDPREntry.dpr_date <= date(year, month, dim)))
        )
    elif year:
        q = q.filter(
            (SiteDPREntry.dpr_year == year)
            | ((SiteDPREntry.dpr_year.is_(None)) & (SiteDPREntry.dpr_date >= date(year, 1, 1)) & (SiteDPREntry.dpr_date <= date(year, 12, 31)))
        )

    entries = q.order_by(SiteDPREntry.dpr_date.desc(), SiteDPREntry.id.desc()).all()
    client_map = {c.id: c.name for c in db.query(Client).all()}
    proj_map = {p.id: p.name for p in db.query(Project).all()}
    st_map = {s.id: s.name for s in db.query(SiteStation).all()}
    eq_map = {e.id: e.name for e in db.query(SiteEquipment).all()}
    return [_serialize_dpr(e, client_map, proj_map, st_map, eq_map) for e in entries]


def _resolve_or_create_client(db: Session, client_id: Optional[int], client_name: Optional[str]) -> int:
    if client_id:
        return client_id
    name = (client_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Client name is required.")
    existing = db.query(Client).filter(func.lower(func.trim(Client.name)) == name.lower()).first()
    if existing:
        return existing.id
    c = Client(name=name, location="Site")
    db.add(c)
    db.flush()
    return c.id


def _resolve_or_create_project(db: Session, project_id: Optional[int], project_name: Optional[str], client_id: Optional[int]) -> int:
    if project_id:
        return project_id
    name = (project_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Project name is required.")
    q = db.query(Project).filter(func.lower(func.trim(Project.name)) == name.lower())
    if client_id:
        q = q.filter(Project.client_id == client_id)
    existing = q.first()
    if existing:
        return existing.id
    if not client_id:
        # fallback to first client or create a default one
        c = db.query(Client).first()
        if not c:
            c = Client(name="General Client", location="Site")
            db.add(c)
            db.flush()
        client_id = c.id
    p = Project(name=name, client_id=client_id)
    db.add(p)
    db.flush()
    return p.id


def _resolve_or_create_station(db: Session, station_id: Optional[int], station_name: Optional[str], project_id: int, actor: User) -> int:
    if station_id:
        return station_id
    name = (station_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Station name is required.")
    existing = db.query(SiteStation).filter(
        SiteStation.project_id == project_id,
        SiteStation.is_deleted == False,
        func.lower(func.trim(SiteStation.name)) == name.lower(),
    ).first()
    if existing:
        return existing.id
    st = SiteStation(project_id=project_id, name=name, status="Active", created_by=actor.name, updated_by=actor.name)
    db.add(st)
    db.flush()
    return st.id


def _resolve_or_create_equipment(db: Session, equipment_id: Optional[int], equipment_name: Optional[str], project_id: int, station_id: int, actor: User) -> int:
    if equipment_id:
        return equipment_id
    name = (equipment_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Equipment name is required.")
    existing = db.query(SiteEquipment).filter(
        SiteEquipment.is_deleted == False,
        func.lower(func.trim(SiteEquipment.name)) == name.lower(),
    ).first()
    if existing:
        return existing.id
    eq = SiteEquipment(project_id=project_id, station_id=station_id, name=name, status="Active", created_by=actor.name, updated_by=actor.name)
    db.add(eq)
    db.flush()
    return eq.id


def _resolve_or_create_material(db: Session, material_id: Optional[int], material_name: Optional[str], unit: str, actor: User) -> int:
    if material_id:
        return material_id
    name = (material_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Material name is required.")
    existing = db.query(SiteMaterialMaster).filter(
        SiteMaterialMaster.is_deleted == False,
        func.lower(func.trim(SiteMaterialMaster.material_name)) == name.lower(),
    ).first()
    if existing:
        return existing.id
    import uuid
    code = f"MAT-{str(uuid.uuid4())[:6].upper()}"
    mat = SiteMaterialMaster(
        material_name=name,
        material_code=code,
        category="General",
        unit=unit or "Nos",
        min_stock_level=0.0,
        status="Active",
        created_by=actor.name,
        updated_by=actor.name,
    )
    db.add(mat)
    db.flush()
    return mat.id


def _prepare_dpr_period_and_lines(db: Session, payload: DPRPayload, current_user: User) -> tuple[int, int, date, list[tuple[date, str, str, float, float, float]]]:
    """Validate monthly DPR period & production rows, returning (month, year, anchor_date, prepared_lines)."""
    if not payload.lines:
        raise HTTPException(status_code=422, detail="At least one production row is required.")

    if payload.dpr_month and payload.dpr_year:
        sel_month, sel_year = payload.dpr_month, payload.dpr_year
    elif payload.dpr_date:
        sel_month, sel_year = payload.dpr_date.month, payload.dpr_date.year
    else:
        raise HTTPException(status_code=422, detail="Month and Year are required.")

    prepared = []
    for ln in payload.lines:
        if ln.shift not in VALID_SHIFTS:
            raise HTTPException(status_code=422, detail="Shift must be Day or Night.")
        sz = (ln.size or "").strip()
        if not sz:
            raise HTTPException(status_code=422, detail="Size is required.")
        eff_date = ln.line_date or payload.dpr_date
        if not eff_date:
            raise HTTPException(status_code=422, detail="Date is required for each production row.")
        if eff_date.month != sel_month or eff_date.year != sel_year:
            raise HTTPException(
                status_code=422,
                detail=f"Row date {eff_date.strftime('%d-%m-%Y')} must belong to {calendar.month_name[sel_month]} {sel_year}.",
            )
        a_qty = float(ln.a_type_qty)
        b_qty = float(ln.b_type_qty)
        if a_qty < 0 or b_qty < 0 or (a_qty + b_qty) <= 0:
            raise HTTPException(status_code=422, detail="Each production row must have valid A Type or B Type quantity > 0.")

        if not db.query(SiteDPRSize).filter(func.lower(func.trim(SiteDPRSize.name)) == sz.lower()).first():
            _get_dpr_sizes(db)
            max_order = db.query(func.coalesce(func.max(SiteDPRSize.sort_order), 0)).scalar() or 0
            db.add(SiteDPRSize(name=sz, sort_order=max_order + 1, created_by=current_user.name))
            db.flush()

        prepared.append((eff_date, sz, ln.shift, a_qty, b_qty, round(a_qty + b_qty, 4)))

    anchor_date = payload.dpr_date or min(item[0] for item in prepared)
    return sel_month, sel_year, anchor_date, prepared


@router.post("/dpr", status_code=status.HTTP_201_CREATED)
def create_dpr_entry(
    payload: DPRPayload,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    client_id = _resolve_or_create_client(db, payload.client_id, payload.client_name)
    project_id = _resolve_or_create_project(db, payload.project_id, payload.project_name, client_id)
    station_id = _resolve_or_create_station(db, payload.station_id, payload.station_name, project_id, current_user)
    equipment_id = None
    if payload.equipment_id or (payload.equipment_name and payload.equipment_name.strip()):
        equipment_id = _resolve_or_create_equipment(db, payload.equipment_id, payload.equipment_name, project_id, station_id, current_user)

    _check_project_station_access(current_user, db, project_id, station_id)
    sel_month, sel_year, anchor_date, prepared_lines = _prepare_dpr_period_and_lines(db, payload, current_user)

    entry = SiteDPREntry(
        client_id=client_id,
        project_id=project_id,
        station_id=station_id,
        dpr_date=anchor_date,
        dpr_month=sel_month,
        dpr_year=sel_year,
        equipment_id=equipment_id,
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(entry)
    db.flush()

    for eff_date, sz, sh, a_qty, b_qty, tot in prepared_lines:
        db.add(
            SiteDPRLine(
                dpr_id=entry.id,
                line_date=eff_date,
                size=sz,
                shift=sh,
                a_type_qty=a_qty,
                b_type_qty=b_qty,
                total_qty=tot,
            )
        )

    _audit(db, "DPR", entry.id, "CREATE", f"Created Monthly DPR for {calendar.month_name[sel_month]} {sel_year} with {len(prepared_lines)} rows", current_user)
    db.commit()
    return {"id": entry.id, "detail": "DPR saved successfully."}


@router.put("/dpr/{dpr_id}")
def update_dpr_entry(
    dpr_id: int,
    payload: DPRPayload,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, _, _, can_edit, _ = _get_user_scope(current_user, db)
    if not is_admin and not can_edit:
        raise HTTPException(status_code=403, detail="You do not have permission to edit DPR records.")
    client_id = _resolve_or_create_client(db, payload.client_id, payload.client_name)
    project_id = _resolve_or_create_project(db, payload.project_id, payload.project_name, client_id)
    station_id = _resolve_or_create_station(db, payload.station_id, payload.station_name, project_id, current_user)
    equipment_id = None
    if payload.equipment_id or (payload.equipment_name and payload.equipment_name.strip()):
        equipment_id = _resolve_or_create_equipment(db, payload.equipment_id, payload.equipment_name, project_id, station_id, current_user)
    _check_project_station_access(current_user, db, project_id, station_id)

    entry = db.get(SiteDPREntry, dpr_id)
    if not entry or entry.is_deleted:
        raise HTTPException(status_code=404, detail="DPR entry not found.")

    sel_month, sel_year, anchor_date, prepared_lines = _prepare_dpr_period_and_lines(db, payload, current_user)

    entry.client_id = client_id
    entry.project_id = project_id
    entry.station_id = station_id
    entry.dpr_date = anchor_date
    entry.dpr_month = sel_month
    entry.dpr_year = sel_year
    entry.equipment_id = equipment_id
    entry.remarks = payload.remarks
    entry.updated_by = current_user.name

    db.query(SiteDPRLine).filter(SiteDPRLine.dpr_id == entry.id).delete()
    for eff_date, sz, sh, a_qty, b_qty, tot in prepared_lines:
        db.add(
            SiteDPRLine(
                dpr_id=entry.id,
                line_date=eff_date,
                size=sz,
                shift=sh,
                a_type_qty=a_qty,
                b_type_qty=b_qty,
                total_qty=tot,
            )
        )

    _audit(db, "DPR", entry.id, "UPDATE", f"Updated Monthly DPR for {calendar.month_name[sel_month]} {sel_year}", current_user)
    db.commit()
    return {"id": entry.id, "detail": "DPR updated successfully."}


@router.delete("/dpr/{dpr_id}")
def delete_dpr_entry(
    dpr_id: int,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, _, _, _, can_del = _get_user_scope(current_user, db)
    if not is_admin and not can_del:
        raise HTTPException(status_code=403, detail="You do not have permission to delete DPR records.")

    entry = db.get(SiteDPREntry, dpr_id)
    if not entry or entry.is_deleted:
        raise HTTPException(status_code=404, detail="DPR entry not found.")
    _check_project_station_access(current_user, db, entry.project_id, entry.station_id)

    entry.is_deleted = True
    entry.updated_by = current_user.name
    _audit(db, "DPR", entry.id, "DELETE", f"Deleted DPR for {entry.dpr_date}", current_user)
    db.commit()
    return {"detail": "DPR deleted."}


def _build_monthly_dpr_data(
    db: Session,
    current_user: User,
    month: int,
    year: int,
    client_id: Optional[int],
    project_id: Optional[int],
    station_id: Optional[int],
    equipment_id: Optional[int],
) -> dict:
    days_in_month = calendar.monthrange(year, month)[1]
    start_d = date(year, month, 1)
    end_d = date(year, month, days_in_month)

    q = db.query(SiteDPREntry).filter(
        SiteDPREntry.is_deleted == False,
        ((SiteDPREntry.dpr_month == month) & (SiteDPREntry.dpr_year == year))
        | ((SiteDPREntry.dpr_month.is_(None)) & (SiteDPREntry.dpr_date >= start_d) & (SiteDPREntry.dpr_date <= end_d)),
    )
    q = _apply_scope_filter(q, SiteDPREntry, current_user, db)
    if client_id:
        q = q.filter(SiteDPREntry.client_id == client_id)
    if project_id:
        q = q.filter(SiteDPREntry.project_id == project_id)
    if station_id:
        q = q.filter(SiteDPREntry.station_id == station_id)
    if equipment_id:
        q = q.filter(SiteDPREntry.equipment_id == equipment_id)

    entries = q.all()
    sizes = _get_dpr_sizes(db)

    # Initialize daily rows 1..days_in_month
    rows = []
    col_totals = {
        sz: {"day_a": 0.0, "day_b": 0.0, "night_a": 0.0, "night_b": 0.0, "total": 0.0}
        for sz in sizes
    }
    daily_lookup = {}
    for d in range(1, days_in_month + 1):
        dt = date(year, month, d)
        row = {
            "day": d,
            "date": dt.strftime("%d-%m-%Y"),
            "iso_date": dt.isoformat(),
            "sizes": {sz: {"day_a": 0.0, "day_b": 0.0, "night_a": 0.0, "night_b": 0.0} for sz in sizes},
            "row_total": 0.0,
        }
        daily_lookup[d] = row
        rows.append(row)

    a_type_total = 0.0
    b_type_total = 0.0
    day_shift_total = 0.0
    night_shift_total = 0.0
    overall_total = 0.0

    for e in entries:
        for ln in e.lines:
            eff_date = ln.line_date or e.dpr_date
            if eff_date.month != month or eff_date.year != year:
                continue
            d = eff_date.day
            row = daily_lookup[d]
            if ln.size not in row["sizes"]:
                continue
            if ln.shift == "Day":
                row["sizes"][ln.size]["day_a"] += ln.a_type_qty
                row["sizes"][ln.size]["day_b"] += ln.b_type_qty
                col_totals[ln.size]["day_a"] += ln.a_type_qty
                col_totals[ln.size]["day_b"] += ln.b_type_qty
                day_shift_total += ln.total_qty
            else:
                row["sizes"][ln.size]["night_a"] += ln.a_type_qty
                row["sizes"][ln.size]["night_b"] += ln.b_type_qty
                col_totals[ln.size]["night_a"] += ln.a_type_qty
                col_totals[ln.size]["night_b"] += ln.b_type_qty
                night_shift_total += ln.total_qty

            col_totals[ln.size]["total"] += ln.total_qty
            row["row_total"] += ln.total_qty
            a_type_total += ln.a_type_qty
            b_type_total += ln.b_type_qty
            overall_total += ln.total_qty

    client_name = db.get(Client, client_id).name if client_id and db.get(Client, client_id) else "All Clients"
    project_name = db.get(Project, project_id).name if project_id and db.get(Project, project_id) else "All Projects"
    station_name = db.get(SiteStation, station_id).name if station_id and db.get(SiteStation, station_id) else "All Stations"
    equipment_name = db.get(SiteEquipment, equipment_id).name if equipment_id and db.get(SiteEquipment, equipment_id) else "All Equipment"

    return {
        "meta": {
            "client_name": client_name,
            "project_name": project_name,
            "station_name": station_name,
            "equipment_name": equipment_name,
            "month": month,
            "year": year,
            "month_label": f"{calendar.month_name[month]} {year}",
            "days_in_month": days_in_month,
        },
        "sizes": sizes,
        "rows": rows,
        "summary": {
            "column_totals": col_totals,
            "a_type_total": round(a_type_total, 2),
            "b_type_total": round(b_type_total, 2),
            "day_shift_total": round(day_shift_total, 2),
            "night_shift_total": round(night_shift_total, 2),
            "size_wise_totals": {sz: round(col_totals[sz]["total"], 2) for sz in sizes},
            "overall_monthly_total": round(overall_total, 2),
        },
    }


@router.get("/dpr/monthly-report")
def get_monthly_dpr_report(
    month: int = Query(..., ge=1, le=12),
    year: int = Query(..., ge=2000, le=2100),
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    equipment_id: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    return _build_monthly_dpr_data(db, current_user, month, year, client_id, project_id, station_id, equipment_id)


@router.get("/dpr/monthly-report/excel")
def export_monthly_dpr_excel(
    month: int = Query(..., ge=1, le=12),
    year: int = Query(..., ge=2000, le=2100),
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    equipment_id: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    report = _build_monthly_dpr_data(db, current_user, month, year, client_id, project_id, station_id, equipment_id)
    meta = report["meta"]
    summary = report["summary"]
    sizes = report["sizes"]

    wb = Workbook()
    ws = wb.active
    ws.title = f"DPR {calendar.month_abbr[month]} {year}"

    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="1E293B")
    sub_fill = PatternFill("solid", fgColor="334155")
    accent_fill = PatternFill("solid", fgColor="EFF6FF")
    total_fill = PatternFill("solid", fgColor="E2E8F0")
    white_font = Font(bold=True, color="FFFFFF", size=10)
    bold_font = Font(bold=True, color="0F172A", size=10)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    total_cols = 1 + len(sizes) * 4 + 1  # DATE + sizes*4 + TOTAL

    # Company Header with Logo
    from app.routers.store_group_stock_report import _RawImage, _load_company_logo_bytes
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=total_cols)
    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18
    ws.row_dimensions[3].height = 18

    c_comp = ws.cell(1, 1, "RE-BAR COUPLERS INDIA PRIVATE LIMITED")
    c_comp.font = Font(bold=True, size=14, color="C00000")
    c_comp.alignment = center

    c_iso = ws.cell(2, 1, "(An ISO 9001-14001-45001 certified Company)")
    c_iso.font = Font(bold=True, size=10, color="334155")
    c_iso.alignment = center

    c_addr = ws.cell(3, 1, "10 A & B, 23, Industrial Area at Village Nangal Jarialan Distt. Una -Himachal Pradesh-177212 INDIA")
    c_addr.font = Font(bold=True, size=9.5, color="0F172A")
    c_addr.alignment = center

    hdr_bottom = Border(bottom=Side(border_style="medium", color="0F172A"))
    for c_i in range(1, total_cols + 1):
        ws.cell(3, c_i).border = hdr_bottom

    logo_bytes = _load_company_logo_bytes()
    if logo_bytes:
        try:
            img = _RawImage(logo_bytes, img_format="png", display_width=115, display_height=56)
            img.anchor = "A1"
            ws.add_image(img)
        except Exception:
            pass

    # Title (Row 4)
    ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=total_cols)
    ws.row_dimensions[4].height = 22
    ws.cell(4, 1, f"DAILY PRODUCTION REPORT (DPR) — {meta['month_label'].upper()}").font = Font(bold=True, size=12, color="0F172A")
    ws.cell(4, 1).alignment = center

    # Meta row (Row 5)
    ws.cell(5, 1, "Client:").font = bold_font
    ws.merge_cells(start_row=5, start_column=2, end_row=5, end_column=5)
    ws.cell(5, 2, meta["client_name"])

    ws.cell(5, 6, "Project:").font = bold_font
    ws.merge_cells(start_row=5, start_column=7, end_row=5, end_column=11)
    ws.cell(5, 7, meta["project_name"])

    ws.cell(5, 12, "Station:").font = bold_font
    ws.merge_cells(start_row=5, start_column=13, end_row=5, end_column=16)
    ws.cell(5, 13, meta["station_name"])

    ws.cell(5, 17, "Equipment:").font = bold_font
    ws.merge_cells(start_row=5, start_column=18, end_row=5, end_column=22)
    ws.cell(5, 18, meta["equipment_name"])

    # Table Header Row 7 (Sizes) & Row 8 (Shift - Type)
    ws.merge_cells(start_row=7, start_column=1, end_row=8, end_column=1)
    c_date = ws.cell(7, 1, "DATE")
    c_date.fill = header_fill
    c_date.font = white_font
    c_date.alignment = center

    col_idx = 2
    for sz in sizes:
        ws.merge_cells(start_row=7, start_column=col_idx, end_row=7, end_column=col_idx + 3)
        c_sz = ws.cell(7, col_idx, sz)
        c_sz.fill = header_fill
        c_sz.font = white_font
        c_sz.alignment = center

        sub_headers = ["Day Shift - A Type", "Day Shift - B Type", "Night Shift - A Type", "Night Shift - B Type"]
        for offset, sh in enumerate(sub_headers):
            sc = ws.cell(8, col_idx + offset, sh)
            sc.fill = sub_fill
            sc.font = Font(bold=True, color="FFFFFF", size=9)
            sc.alignment = center
            sc.border = border
        col_idx += 4

    ws.merge_cells(start_row=7, start_column=col_idx, end_row=8, end_column=col_idx)
    c_tot = ws.cell(7, col_idx, "TOTAL")
    c_tot.fill = header_fill
    c_tot.font = white_font
    c_tot.alignment = center

    for r_idx in (7, 8):
        for c_idx in range(1, total_cols + 1):
            ws.cell(r_idx, c_idx).border = border

    # Data rows
    curr_row = 9
    for r in report["rows"]:
        c0 = ws.cell(curr_row, 1, r["date"])
        c0.alignment = center
        c0.border = border
        c_i = 2
        for sz in sizes:
            vals = r["sizes"][sz]
            for k in ("day_a", "day_b", "night_a", "night_b"):
                cell = ws.cell(curr_row, c_i, vals[k] if vals[k] else 0)
                cell.alignment = center
                cell.border = border
                c_i += 1
        ct = ws.cell(curr_row, c_i, r["row_total"])
        ct.font = bold_font
        ct.fill = accent_fill
        ct.alignment = center
        ct.border = border
        curr_row += 1

    # Column totals row
    ws.cell(curr_row, 1, "TOTAL").font = bold_font
    ws.cell(curr_row, 1).fill = total_fill
    ws.cell(curr_row, 1).alignment = center
    ws.cell(curr_row, 1).border = border
    c_i = 2
    for sz in sizes:
        ct_sz = summary["column_totals"][sz]
        for k in ("day_a", "day_b", "night_a", "night_b"):
            cell = ws.cell(curr_row, c_i, round(ct_sz[k], 2))
            cell.font = bold_font
            cell.fill = total_fill
            cell.alignment = center
            cell.border = border
            c_i += 1
    ov = ws.cell(curr_row, c_i, summary["overall_monthly_total"])
    ov.font = bold_font
    ov.fill = total_fill
    ov.alignment = center
    ov.border = border

    # Summary Block
    curr_row += 2
    summary_rows = [
        ("A Type Total", summary["a_type_total"]),
        ("B Type Total", summary["b_type_total"]),
        ("Day Shift Total", summary["day_shift_total"]),
        ("Night Shift Total", summary["night_shift_total"]),
        ("Overall Monthly Production Total", summary["overall_monthly_total"]),
    ]
    for label, val in summary_rows:
        ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=3)
        ws.cell(curr_row, 1, label).font = bold_font
        ws.cell(curr_row, 4, val).font = bold_font
        curr_row += 1

    curr_row += 1
    ws.cell(curr_row, 1, "Size-wise Total").font = bold_font
    for idx, sz in enumerate(sizes, start=2):
        ws.cell(curr_row, idx, f"{sz}: {summary['size_wise_totals'][sz]}").font = bold_font

    ws.column_dimensions["A"].width = 14
    for i in range(2, total_cols + 1):
        ws.column_dimensions[get_column_letter(i)].width = 12

    filename = f"Monthly_DPR_{calendar.month_abbr[month]}_{year}.xlsx"
    return make_excel_response(wb, filename)


# ─────────────────────────────────────────────────────────────────────────────
# 3. CONSUMABLE MANAGEMENT
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/materials")
def list_materials(
    status_filter: Optional[str] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    q = db.query(SiteMaterialMaster).filter(SiteMaterialMaster.is_deleted == False)
    if status_filter:
        q = q.filter(SiteMaterialMaster.status == status_filter)
    rows = q.order_by(SiteMaterialMaster.material_name).all()
    return [
        {
            "id": m.id,
            "material_name": m.material_name,
            "material_code": m.material_code,
            "category": m.category,
            "unit": m.unit,
            "min_stock_level": m.min_stock_level,
            "description": m.description,
            "status": m.status,
            "created_by": m.created_by,
            "created_at": m.created_at,
            "updated_by": m.updated_by,
            "updated_at": m.updated_at,
        }
        for m in rows
    ]


@router.post("/materials", status_code=status.HTTP_201_CREATED)
def create_material(
    payload: MaterialPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    dup = db.query(SiteMaterialMaster).filter(
        SiteMaterialMaster.material_code == payload.material_code.strip(),
        SiteMaterialMaster.is_deleted == False,
    ).first()
    if dup:
        raise HTTPException(status_code=400, detail="Material code already exists.")
    mat = SiteMaterialMaster(
        material_name=payload.material_name.strip(),
        material_code=payload.material_code.strip(),
        category=payload.category.strip(),
        unit=payload.unit.strip(),
        min_stock_level=payload.min_stock_level,
        description=payload.description,
        status=payload.status,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(mat)
    db.commit()
    db.refresh(mat)
    _audit(db, "MaterialMaster", mat.id, "CREATE", f"Created material {mat.material_name} ({mat.material_code})", current_user)
    db.commit()
    return {"id": mat.id, "material_name": mat.material_name}


@router.put("/materials/{material_id}")
def update_material(
    material_id: int,
    payload: MaterialPayload,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    mat = db.get(SiteMaterialMaster, material_id)
    if not mat or mat.is_deleted:
        raise HTTPException(status_code=404, detail="Material not found.")
    dup = db.query(SiteMaterialMaster).filter(
        SiteMaterialMaster.id != material_id,
        SiteMaterialMaster.material_code == payload.material_code.strip(),
        SiteMaterialMaster.is_deleted == False,
    ).first()
    if dup:
        raise HTTPException(status_code=400, detail="Another material with this code already exists.")
    mat.material_name = payload.material_name.strip()
    mat.material_code = payload.material_code.strip()
    mat.category = payload.category.strip()
    mat.unit = payload.unit.strip()
    mat.min_stock_level = payload.min_stock_level
    mat.description = payload.description
    mat.status = payload.status
    mat.updated_by = current_user.name
    _audit(db, "MaterialMaster", mat.id, "UPDATE", f"Updated material {mat.material_name} (status={mat.status})", current_user)
    db.commit()
    return {"id": mat.id, "status": mat.status}


@router.delete("/materials/{material_id}")
def delete_material(
    material_id: int,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    mat = db.get(SiteMaterialMaster, material_id)
    if not mat or mat.is_deleted:
        raise HTTPException(status_code=404, detail="Material not found.")
    mat.is_deleted = True
    mat.updated_by = current_user.name
    _audit(db, "MaterialMaster", mat.id, "DELETE", f"Deleted material {mat.material_name}", current_user)
    db.commit()
    return {"detail": "Material deleted."}


@router.post("/upload-bill")
async def upload_inward_bill(
    file: UploadFile = File(...),
    current_user: User = Depends(_require_site_access),
):
    content = await read_upload_bytes(file)
    url = save_upload_bytes(content, file.filename or "bill.pdf", subfolder="site_operation_bills")
    return {"file_url": url}


@router.get("/available-stock")
def get_available_stock(
    material_id: int,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    if project_id:
        _check_project_station_access(current_user, db, project_id, station_id)
    avail = _compute_available_stock(db, material_id, project_id=project_id, station_id=station_id)
    mat = db.get(SiteMaterialMaster, material_id)
    return {
        "material_id": material_id,
        "unit": mat.unit if mat else "",
        "available_stock": avail,
    }


# ── Material Inward ──

@router.get("/inwards")
def list_inwards(
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    material_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    q = db.query(SiteMaterialInward).filter(SiteMaterialInward.is_deleted == False)
    q = _apply_scope_filter(q, SiteMaterialInward, current_user, db)
    if client_id:
        q = q.filter(SiteMaterialInward.client_id == client_id)
    if project_id:
        q = q.filter(SiteMaterialInward.project_id == project_id)
    if station_id:
        q = q.filter(SiteMaterialInward.station_id == station_id)
    if material_id:
        q = q.filter(SiteMaterialInward.material_id == material_id)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(SiteMaterialInward.inward_date >= date(year, month, 1), SiteMaterialInward.inward_date <= date(year, month, dim))

    rows = q.order_by(SiteMaterialInward.inward_date.desc(), SiteMaterialInward.id.desc()).all()
    client_map = {c.id: c.name for c in db.query(Client).all()}
    proj_map = {p.id: p.name for p in db.query(Project).all()}
    st_map = {s.id: s.name for s in db.query(SiteStation).all()}
    mat_map = {m.id: m.material_name for m in db.query(SiteMaterialMaster).all()}
    return [
        {
            "id": r.id,
            "client_id": r.client_id,
            "client_name": client_map.get(r.client_id, ""),
            "project_id": r.project_id,
            "project_name": proj_map.get(r.project_id, ""),
            "station_id": r.station_id,
            "station_name": st_map.get(r.station_id, ""),
            "inward_date": r.inward_date.isoformat(),
            "material_id": r.material_id,
            "material_name": mat_map.get(r.material_id, ""),
            "quantity_received": r.quantity_received,
            "unit": r.unit,
            "supplier_name": r.supplier_name,
            "invoice_challan_no": r.invoice_challan_no,
            "bill_file_url": r.bill_file_url,
            "remarks": r.remarks,
            "created_by": r.created_by,
            "created_at": r.created_at,
            "updated_by": r.updated_by,
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


@router.post("/inwards", status_code=status.HTTP_201_CREATED)
def create_inward(
    payload: InwardPayload,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    client_id = _resolve_or_create_client(db, payload.client_id, payload.client_name)
    project_id = _resolve_or_create_project(db, payload.project_id, payload.project_name, client_id)
    station_id = _resolve_or_create_station(db, payload.station_id, payload.station_name, project_id, current_user)
    material_id = _resolve_or_create_material(db, payload.material_id, payload.material_name, payload.unit, current_user)
    _check_project_station_access(current_user, db, project_id, station_id)
    row = SiteMaterialInward(
        client_id=client_id,
        project_id=project_id,
        station_id=station_id,
        inward_date=payload.inward_date,
        material_id=material_id,
        quantity_received=payload.quantity_received,
        unit=payload.unit,
        supplier_name=payload.supplier_name,
        invoice_challan_no=payload.invoice_challan_no,
        bill_file_url=payload.bill_file_url,
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(row)
    db.flush()
    _audit(db, "MaterialInward", row.id, "CREATE", f"Inward +{payload.quantity_received} {payload.unit} (material #{material_id})", current_user)
    db.commit()
    return {"id": row.id, "detail": "Material inward recorded."}


@router.delete("/inwards/{inward_id}")
def delete_inward(
    inward_id: int,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, _, _, _, can_del = _get_user_scope(current_user, db)
    if not is_admin and not can_del:
        raise HTTPException(status_code=403, detail="Delete permission required.")
    row = db.get(SiteMaterialInward, inward_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Inward record not found.")
    _check_project_station_access(current_user, db, row.project_id, row.station_id)
    row.is_deleted = True
    row.updated_by = current_user.name
    _audit(db, "MaterialInward", row.id, "DELETE", f"Deleted inward #{row.id}", current_user)
    db.commit()
    return {"detail": "Inward record deleted."}


# ── Material Issue ──

@router.get("/issues")
def list_issues(
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    material_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    q = db.query(SiteMaterialIssue).filter(SiteMaterialIssue.is_deleted == False)
    q = _apply_scope_filter(q, SiteMaterialIssue, current_user, db)
    if project_id:
        q = q.filter(SiteMaterialIssue.project_id == project_id)
    if station_id:
        q = q.filter(SiteMaterialIssue.station_id == station_id)
    if material_id:
        q = q.filter(SiteMaterialIssue.material_id == material_id)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(SiteMaterialIssue.issue_date >= date(year, month, 1), SiteMaterialIssue.issue_date <= date(year, month, dim))

    rows = q.order_by(SiteMaterialIssue.issue_date.desc(), SiteMaterialIssue.id.desc()).all()
    proj_map = {p.id: p.name for p in db.query(Project).all()}
    st_map = {s.id: s.name for s in db.query(SiteStation).all()}
    mat_map = {m.id: m.material_name for m in db.query(SiteMaterialMaster).all()}
    return [
        {
            "id": r.id,
            "issue_date": r.issue_date.isoformat(),
            "project_id": r.project_id,
            "project_name": proj_map.get(r.project_id, ""),
            "station_id": r.station_id,
            "station_name": st_map.get(r.station_id, ""),
            "material_id": r.material_id,
            "material_name": mat_map.get(r.material_id, ""),
            "issue_quantity": r.issue_quantity,
            "unit": r.unit,
            "issued_to": r.issued_to,
            "purpose": r.purpose,
            "shift": r.shift,
            "remarks": r.remarks,
            "created_by": r.created_by,
            "created_at": r.created_at,
            "updated_by": r.updated_by,
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


@router.post("/issues", status_code=status.HTTP_201_CREATED)
def create_issue(
    payload: IssuePayload,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    project_id = _resolve_or_create_project(db, payload.project_id, payload.project_name, None)
    station_id = _resolve_or_create_station(db, payload.station_id, payload.station_name, project_id, current_user)
    material_id = _resolve_or_create_material(db, payload.material_id, payload.material_name, payload.unit, current_user)
    _check_project_station_access(current_user, db, project_id, station_id)
    if payload.shift not in VALID_SHIFTS:
        raise HTTPException(status_code=422, detail="Shift must be Day or Night.")
    avail = _compute_available_stock(db, material_id, project_id=project_id, station_id=station_id)
    if payload.issue_quantity > avail:
        raise HTTPException(status_code=400, detail=f"Insufficient stock. Available: {avail} {payload.unit}.")

    row = SiteMaterialIssue(
        issue_date=payload.issue_date,
        project_id=project_id,
        station_id=station_id,
        material_id=material_id,
        issue_quantity=payload.issue_quantity,
        unit=payload.unit,
        issued_to=payload.issued_to.strip(),
        purpose=payload.purpose,
        shift=payload.shift,
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(row)
    db.flush()
    _audit(db, "MaterialIssue", row.id, "CREATE", f"Issued -{payload.issue_quantity} {payload.unit} to {payload.issued_to}", current_user)
    db.commit()
    return {"id": row.id, "detail": "Material issued successfully."}


@router.delete("/issues/{issue_id}")
def delete_issue(
    issue_id: int,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, _, _, _, can_del = _get_user_scope(current_user, db)
    if not is_admin and not can_del:
        raise HTTPException(status_code=403, detail="Delete permission required.")
    row = db.get(SiteMaterialIssue, issue_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Issue record not found.")
    _check_project_station_access(current_user, db, row.project_id, row.station_id)
    row.is_deleted = True
    row.updated_by = current_user.name
    _audit(db, "MaterialIssue", row.id, "DELETE", f"Deleted issue #{row.id}", current_user)
    db.commit()
    return {"detail": "Issue record deleted."}


# ── Material Consumption ──

@router.get("/consumptions")
def list_consumptions(
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    material_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    q = db.query(SiteMaterialConsumption).filter(SiteMaterialConsumption.is_deleted == False)
    q = _apply_scope_filter(q, SiteMaterialConsumption, current_user, db)
    if client_id:
        q = q.filter(SiteMaterialConsumption.client_id == client_id)
    if project_id:
        q = q.filter(SiteMaterialConsumption.project_id == project_id)
    if station_id:
        q = q.filter(SiteMaterialConsumption.station_id == station_id)
    if material_id:
        q = q.filter(SiteMaterialConsumption.material_id == material_id)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(SiteMaterialConsumption.consumption_date >= date(year, month, 1), SiteMaterialConsumption.consumption_date <= date(year, month, dim))

    rows = q.order_by(SiteMaterialConsumption.consumption_date.desc(), SiteMaterialConsumption.id.desc()).all()
    client_map = {c.id: c.name for c in db.query(Client).all()}
    proj_map = {p.id: p.name for p in db.query(Project).all()}
    st_map = {s.id: s.name for s in db.query(SiteStation).all()}
    eq_map = {e.id: e.name for e in db.query(SiteEquipment).all()}
    mat_map = {m.id: m.material_name for m in db.query(SiteMaterialMaster).all()}
    return [
        {
            "id": r.id,
            "consumption_date": r.consumption_date.isoformat(),
            "client_id": r.client_id,
            "client_name": client_map.get(r.client_id, ""),
            "project_id": r.project_id,
            "project_name": proj_map.get(r.project_id, ""),
            "station_id": r.station_id,
            "station_name": st_map.get(r.station_id, ""),
            "equipment_id": r.equipment_id,
            "equipment_name": eq_map.get(r.equipment_id, "-") if r.equipment_id else "-",
            "shift": r.shift,
            "material_id": r.material_id,
            "material_name": mat_map.get(r.material_id, ""),
            "issue_id": r.issue_id,
            "issued_quantity": r.issued_quantity,
            "actual_consumed_quantity": r.actual_consumed_quantity,
            "returned_quantity": r.returned_quantity,
            "wastage_quantity": r.wastage_quantity,
            "remarks": r.remarks,
            "created_by": r.created_by,
            "created_at": r.created_at,
            "updated_by": r.updated_by,
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


@router.post("/consumptions", status_code=status.HTTP_201_CREATED)
def create_consumption(
    payload: ConsumptionPayload,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    client_id = _resolve_or_create_client(db, payload.client_id, payload.client_name)
    project_id = _resolve_or_create_project(db, payload.project_id, payload.project_name, client_id)
    station_id = _resolve_or_create_station(db, payload.station_id, payload.station_name, project_id, current_user)
    equipment_id = None
    if payload.equipment_id or (payload.equipment_name and payload.equipment_name.strip()):
        equipment_id = _resolve_or_create_equipment(db, payload.equipment_id, payload.equipment_name, project_id, station_id, current_user)
    material_id = _resolve_or_create_material(db, payload.material_id, payload.material_name, "Nos", current_user)

    _check_project_station_access(current_user, db, project_id, station_id)
    if payload.shift not in VALID_SHIFTS:
        raise HTTPException(status_code=422, detail="Shift must be Day or Night.")
    reconciled = payload.actual_consumed_quantity + payload.returned_quantity + payload.wastage_quantity
    if payload.issued_quantity > 0 and reconciled > payload.issued_quantity + 1e-6:
        raise HTTPException(
            status_code=400,
            detail="Consumed + Returned + Wastage cannot exceed Issued Quantity.",
        )

    row = SiteMaterialConsumption(
        consumption_date=payload.consumption_date,
        client_id=client_id,
        project_id=project_id,
        station_id=station_id,
        equipment_id=equipment_id,
        shift=payload.shift,
        material_id=material_id,
        issue_id=payload.issue_id,
        issued_quantity=payload.issued_quantity,
        actual_consumed_quantity=payload.actual_consumed_quantity,
        returned_quantity=payload.returned_quantity,
        wastage_quantity=payload.wastage_quantity,
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(row)
    db.flush()
    _audit(
        db,
        "MaterialConsumption",
        row.id,
        "CREATE",
        f"Consumed {payload.actual_consumed_quantity}, Returned {payload.returned_quantity}, Wastage {payload.wastage_quantity}",
        current_user,
    )
    db.commit()
    return {"id": row.id, "detail": "Consumption recorded and stock reconciled."}


@router.delete("/consumptions/{consumption_id}")
def delete_consumption(
    consumption_id: int,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    is_admin, _, _, _, can_del = _get_user_scope(current_user, db)
    if not is_admin and not can_del:
        raise HTTPException(status_code=403, detail="Delete permission required.")
    row = db.get(SiteMaterialConsumption, consumption_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Consumption record not found.")
    _check_project_station_access(current_user, db, row.project_id, row.station_id)
    row.is_deleted = True
    row.updated_by = current_user.name
    _audit(db, "MaterialConsumption", row.id, "DELETE", f"Deleted consumption #{row.id}", current_user)
    db.commit()
    return {"detail": "Consumption record deleted."}


# ── Material Stock Report ──

@router.get("/stock-report")
def get_material_stock_report(
    project_id: Optional[int] = None,
    station_id: Optional[int] = None,
    material_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    today = date.today()
    sel_month = month or today.month
    sel_year = year or today.year
    dim = calendar.monthrange(sel_year, sel_month)[1]
    m_start = date(sel_year, sel_month, 1)
    m_end = date(sel_year, sel_month, dim)

    if project_id:
        _check_project_station_access(current_user, db, project_id, station_id)

    mat_q = db.query(SiteMaterialMaster).filter(SiteMaterialMaster.is_deleted == False)
    if material_id:
        mat_q = mat_q.filter(SiteMaterialMaster.id == material_id)
    materials = mat_q.order_by(SiteMaterialMaster.material_name).all()

    report_rows = []
    for idx, mat in enumerate(materials, start=1):
        # Opening stock before m_start
        open_inw = db.query(func.coalesce(func.sum(SiteMaterialInward.quantity_received), 0.0)).filter(
            SiteMaterialInward.is_deleted == False,
            SiteMaterialInward.material_id == mat.id,
            SiteMaterialInward.inward_date < m_start,
        )
        open_iss = db.query(func.coalesce(func.sum(SiteMaterialIssue.issue_quantity), 0.0)).filter(
            SiteMaterialIssue.is_deleted == False,
            SiteMaterialIssue.material_id == mat.id,
            SiteMaterialIssue.issue_date < m_start,
        )
        open_ret = db.query(func.coalesce(func.sum(SiteMaterialConsumption.returned_quantity), 0.0)).filter(
            SiteMaterialConsumption.is_deleted == False,
            SiteMaterialConsumption.material_id == mat.id,
            SiteMaterialConsumption.consumption_date < m_start,
        )

        # Period transactions (m_start .. m_end)
        cur_inw = db.query(func.coalesce(func.sum(SiteMaterialInward.quantity_received), 0.0)).filter(
            SiteMaterialInward.is_deleted == False,
            SiteMaterialInward.material_id == mat.id,
            SiteMaterialInward.inward_date >= m_start,
            SiteMaterialInward.inward_date <= m_end,
        )
        cur_iss = db.query(func.coalesce(func.sum(SiteMaterialIssue.issue_quantity), 0.0)).filter(
            SiteMaterialIssue.is_deleted == False,
            SiteMaterialIssue.material_id == mat.id,
            SiteMaterialIssue.issue_date >= m_start,
            SiteMaterialIssue.issue_date <= m_end,
        )
        cur_con = db.query(func.coalesce(func.sum(SiteMaterialConsumption.actual_consumed_quantity), 0.0)).filter(
            SiteMaterialConsumption.is_deleted == False,
            SiteMaterialConsumption.material_id == mat.id,
            SiteMaterialConsumption.consumption_date >= m_start,
            SiteMaterialConsumption.consumption_date <= m_end,
        )
        cur_ret = db.query(func.coalesce(func.sum(SiteMaterialConsumption.returned_quantity), 0.0)).filter(
            SiteMaterialConsumption.is_deleted == False,
            SiteMaterialConsumption.material_id == mat.id,
            SiteMaterialConsumption.consumption_date >= m_start,
            SiteMaterialConsumption.consumption_date <= m_end,
        )
        cur_was = db.query(func.coalesce(func.sum(SiteMaterialConsumption.wastage_quantity), 0.0)).filter(
            SiteMaterialConsumption.is_deleted == False,
            SiteMaterialConsumption.material_id == mat.id,
            SiteMaterialConsumption.consumption_date >= m_start,
            SiteMaterialConsumption.consumption_date <= m_end,
        )

        if project_id:
            open_inw = open_inw.filter(SiteMaterialInward.project_id == project_id)
            open_iss = open_iss.filter(SiteMaterialIssue.project_id == project_id)
            open_ret = open_ret.filter(SiteMaterialConsumption.project_id == project_id)
            cur_inw = cur_inw.filter(SiteMaterialInward.project_id == project_id)
            cur_iss = cur_iss.filter(SiteMaterialIssue.project_id == project_id)
            cur_con = cur_con.filter(SiteMaterialConsumption.project_id == project_id)
            cur_ret = cur_ret.filter(SiteMaterialConsumption.project_id == project_id)
            cur_was = cur_was.filter(SiteMaterialConsumption.project_id == project_id)
        if station_id:
            open_inw = open_inw.filter(SiteMaterialInward.station_id == station_id)
            open_iss = open_iss.filter(SiteMaterialIssue.station_id == station_id)
            open_ret = open_ret.filter(SiteMaterialConsumption.station_id == station_id)
            cur_inw = cur_inw.filter(SiteMaterialInward.station_id == station_id)
            cur_iss = cur_iss.filter(SiteMaterialIssue.station_id == station_id)
            cur_con = cur_con.filter(SiteMaterialConsumption.station_id == station_id)
            cur_ret = cur_ret.filter(SiteMaterialConsumption.station_id == station_id)
            cur_was = cur_was.filter(SiteMaterialConsumption.station_id == station_id)

        opening = round(float(open_inw.scalar() or 0) - float(open_iss.scalar() or 0) + float(open_ret.scalar() or 0), 2)
        received = round(float(cur_inw.scalar() or 0), 2)
        issued = round(float(cur_iss.scalar() or 0), 2)
        consumed = round(float(cur_con.scalar() or 0), 2)
        returned = round(float(cur_ret.scalar() or 0), 2)
        wastage = round(float(cur_was.scalar() or 0), 2)
        available = round(opening + received - issued + returned, 2)

        report_rows.append({
            "s_no": idx,
            "material_id": mat.id,
            "material_name": mat.material_name,
            "material_code": mat.material_code,
            "category": mat.category,
            "unit": mat.unit,
            "min_stock_level": mat.min_stock_level,
            "opening_stock": opening,
            "received_qty": received,
            "issued_qty": issued,
            "consumed_qty": consumed,
            "returned_qty": returned,
            "wastage_qty": wastage,
            "available_stock": available,
            "is_low_stock": available < mat.min_stock_level,
            "status": mat.status,
        })

    return {
        "month": sel_month,
        "year": sel_year,
        "month_label": f"{calendar.month_name[sel_month]} {sel_year}",
        "rows": report_rows,
    }


@router.get("/audit-logs")
def get_audit_logs(
    limit: int = 100,
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    rows = db.query(SiteAuditLog).order_by(SiteAuditLog.performed_at.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "entity_type": r.entity_type,
            "entity_id": r.entity_id,
            "action": r.action,
            "details": r.details,
            "performed_by": r.performed_by,
            "performed_at": r.performed_at,
        }
        for r in rows
    ]
