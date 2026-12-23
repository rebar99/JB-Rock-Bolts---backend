import calendar
import json
from datetime import date, datetime
from io import BytesIO
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import Project, User
from app.models.site_operation_models import (
    ChaserCategory,
    ChaserDeliverySite,
    ChaserDispatch,
    ChaserReceived,
    ChaserSize,
    ChaserTransfer,
    SiteAuditLog,
    SiteStation,
)
from app.routers.upload_helpers import make_excel_response
from app.utils.auth import application_role, get_current_user, require_application_access

router = APIRouter(prefix="/api/site-operation/chaser", tags=["Site Operation Chaser Consumables"])

BASE_SIZE_KEYS = ["16mm", "20mm", "25mm", "32mm", "40mm"]
DEFAULT_SIZES = [
    {"key": "16mm", "received_label": "2.5/16mm", "dispatch_label": "2.5mm", "sort_order": 1},
    {"key": "20mm", "received_label": "3.0/20mm", "dispatch_label": "3.0mm", "sort_order": 2},
    {"key": "25mm", "received_label": "3.5/25mm", "dispatch_label": "3.5mm", "sort_order": 3},
    {"key": "32mm", "received_label": "4.0/32mm", "dispatch_label": "4.0mm", "sort_order": 4},
    {"key": "40mm", "received_label": "4.5/36,40mm", "dispatch_label": "4.5mm", "sort_order": 5},
]

DEFAULT_CATEGORIES = [
    {"name": "JB Engg Chasers", "default_makes": "JB Engg,JBEC", "has_transfer": False, "sort_order": 1},
    {"name": "GOLD Chasers", "default_makes": "GOLD,Gold Chasers", "has_transfer": False, "sort_order": 2},
    {"name": "Landies Chasers IND", "default_makes": "Landies,Landies IND", "has_transfer": True, "sort_order": 3},
]


def _require_site_access(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    return require_application_access(current_user, db, "site_operation", admin=False)


def _require_site_admin(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    return require_application_access(current_user, db, "site_operation", admin=True)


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


def _ensure_default_sizes(db: Session) -> List[ChaserSize]:
    rows = db.query(ChaserSize).order_by(ChaserSize.sort_order, ChaserSize.id).all()
    if not rows:
        for s in DEFAULT_SIZES:
            db.add(ChaserSize(key=s["key"], received_label=s["received_label"], dispatch_label=s["dispatch_label"], sort_order=s["sort_order"], created_by="System"))
        db.commit()
        rows = db.query(ChaserSize).order_by(ChaserSize.sort_order, ChaserSize.id).all()
    return rows


def _ensure_default_categories(db: Session):
    existing = db.query(ChaserCategory).filter(ChaserCategory.is_deleted == False).count()
    if existing == 0:
        for item in DEFAULT_CATEGORIES:
            db.add(
                ChaserCategory(
                    name=item["name"],
                    default_makes=item["default_makes"],
                    has_transfer=item["has_transfer"],
                    sort_order=item["sort_order"],
                    status="Active",
                    created_by="System",
                    updated_by="System",
                )
            )
        db.commit()


def _row_qtys_dict(r, size_keys: List[str]) -> Dict[str, float]:
    extra = {}
    if getattr(r, "extra_qtys_json", None):
        try:
            extra = json.loads(r.extra_qtys_json) or {}
        except Exception:
            extra = {}
    d = {
        "16mm": float(r.qty_16mm or 0),
        "20mm": float(r.qty_20mm or 0),
        "25mm": float(r.qty_25mm or 0),
        "32mm": float(r.qty_32mm or 0),
        "40mm": float(r.qty_40mm or 0),
    }
    for k in size_keys:
        if k not in d:
            d[k] = float(extra.get(k, 0) or 0)
    return d


def _sum_sizes(rows, size_keys: List[str]) -> Dict[str, float]:
    out = {k: 0.0 for k in size_keys}
    out["total"] = 0.0
    for r in rows:
        qd = _row_qtys_dict(r, size_keys)
        for k in size_keys:
            out[k] += float(qd.get(k, 0) or 0)
        out["total"] += float(r.total_qty or 0)
    return {k: round(v, 2) for k, v in out.items()}


def _compute_category_balance(
    db: Session,
    category_id: int,
    size_keys: Optional[List[str]] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    exclude_dispatch_id: Optional[int] = None,
    exclude_transfer_id: Optional[int] = None,
) -> dict:
    if size_keys is None:
        size_keys = [s.key for s in _ensure_default_sizes(db)]

    rec_q = db.query(ChaserReceived).filter(ChaserReceived.is_deleted == False, ChaserReceived.category_id == category_id)
    dis_q = db.query(ChaserDispatch).filter(ChaserDispatch.is_deleted == False, ChaserDispatch.category_id == category_id)
    tin_q = db.query(ChaserTransfer).filter(
        ChaserTransfer.is_deleted == False,
        ChaserTransfer.category_id == category_id,
        ChaserTransfer.transfer_type == "IN",
    )
    tout_q = db.query(ChaserTransfer).filter(
        ChaserTransfer.is_deleted == False,
        ChaserTransfer.category_id == category_id,
        ChaserTransfer.transfer_type == "OUT",
    )

    if exclude_dispatch_id:
        dis_q = dis_q.filter(ChaserDispatch.id != exclude_dispatch_id)
    if exclude_transfer_id:
        tin_q = tin_q.filter(ChaserTransfer.id != exclude_transfer_id)
        tout_q = tout_q.filter(ChaserTransfer.id != exclude_transfer_id)

    if start_date:
        rec_q = rec_q.filter(ChaserReceived.received_date >= start_date)
        dis_q = dis_q.filter(ChaserDispatch.dispatch_date >= start_date)
        tin_q = tin_q.filter(ChaserTransfer.transfer_date >= start_date)
        tout_q = tout_q.filter(ChaserTransfer.transfer_date >= start_date)
    if end_date:
        rec_q = rec_q.filter(ChaserReceived.received_date <= end_date)
        dis_q = dis_q.filter(ChaserDispatch.dispatch_date <= end_date)
        tin_q = tin_q.filter(ChaserTransfer.transfer_date <= end_date)
        tout_q = tout_q.filter(ChaserTransfer.transfer_date <= end_date)

    rec = _sum_sizes(rec_q.all(), size_keys)
    dis = _sum_sizes(dis_q.all(), size_keys)
    tin = _sum_sizes(tin_q.all(), size_keys)
    tout = _sum_sizes(tout_q.all(), size_keys)

    bal = {}
    for k in size_keys + ["total"]:
        bal[k] = round(rec[k] - dis[k] + tin[k] - tout[k], 2)

    return {
        "received": rec,
        "dispatch": dis,
        "transfer_in": tin,
        "transfer_out": tout,
        "balance": bal,
    }


def _extract_qtys(payload, size_keys: List[str]):
    q_map = {
        "16mm": float(payload.qty_16mm or 0),
        "20mm": float(payload.qty_20mm or 0),
        "25mm": float(payload.qty_25mm or 0),
        "32mm": float(payload.qty_32mm or 0),
        "40mm": float(payload.qty_40mm or 0),
    }
    extra = {}
    for k, v in (payload.qtys or {}).items():
        val = max(0.0, float(v or 0))
        if k in q_map:
            q_map[k] = val
        else:
            extra[k] = val
    tot = round(sum(q_map.values()) + sum(extra.values()), 2)
    full_map = {**q_map, **extra}
    for k in size_keys:
        full_map.setdefault(k, 0.0)
    return q_map, extra, tot, full_map


def _validate_stock_available(db: Session, category_id: int, full_qtys: dict, size_keys: List[str], exclude_dispatch_id=None, exclude_transfer_id=None):
    stats = _compute_category_balance(
        db,
        category_id,
        size_keys=size_keys,
        exclude_dispatch_id=exclude_dispatch_id,
        exclude_transfer_id=exclude_transfer_id,
    )
    bal = stats["balance"]
    for sz in size_keys:
        req = float(full_qtys.get(sz, 0) or 0)
        if req > bal.get(sz, 0.0) + 1e-6:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {sz}. Available: {bal.get(sz, 0)}, Requested: {req}",
            )


# ─────────────────────────────────────────────────────────────────────────────
# Schemas
# ─────────────────────────────────────────────────────────────────────────────

class SizePayload(BaseModel):
    key: str
    received_label: Optional[str] = None
    dispatch_label: Optional[str] = None


class CategoryPayload(BaseModel):
    name: str
    default_makes: Optional[str] = ""
    has_transfer: bool = True
    status: str = "Active"


class DeliverySitePayload(BaseModel):
    name: str


class ReceivedPayload(BaseModel):
    category_id: int
    received_date: date
    received_from: str
    qty_16mm: float = Field(default=0.0, ge=0)
    qty_20mm: float = Field(default=0.0, ge=0)
    qty_25mm: float = Field(default=0.0, ge=0)
    qty_32mm: float = Field(default=0.0, ge=0)
    qty_40mm: float = Field(default=0.0, ge=0)
    qtys: Optional[Dict[str, float]] = None
    remarks: Optional[str] = None


class DispatchPayload(BaseModel):
    category_id: int
    dispatch_date: date
    make: str
    qty_16mm: float = Field(default=0.0, ge=0)
    qty_20mm: float = Field(default=0.0, ge=0)
    qty_25mm: float = Field(default=0.0, ge=0)
    qty_32mm: float = Field(default=0.0, ge=0)
    qty_40mm: float = Field(default=0.0, ge=0)
    qtys: Optional[Dict[str, float]] = None
    delivery_site: str
    remarks: Optional[str] = None


class TransferPayload(BaseModel):
    category_id: int
    transfer_date: date
    transfer_type: str = "OUT"
    from_location: str
    to_location: str
    qty_16mm: float = Field(default=0.0, ge=0)
    qty_20mm: float = Field(default=0.0, ge=0)
    qty_25mm: float = Field(default=0.0, ge=0)
    qty_32mm: float = Field(default=0.0, ge=0)
    qty_40mm: float = Field(default=0.0, ge=0)
    qtys: Optional[Dict[str, float]] = None
    remarks: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────────────
# Sizes Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/sizes")
def list_chaser_sizes(current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    rows = _ensure_default_sizes(db)
    return [
        {
            "id": s.id,
            "key": s.key,
            "received_label": s.received_label,
            "dispatch_label": s.dispatch_label,
        }
        for s in rows
    ]


@router.post("/sizes", status_code=status.HTTP_201_CREATED)
def add_chaser_size(payload: SizePayload, current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    _ensure_default_sizes(db)
    key = payload.key.strip()
    if not key:
        raise HTTPException(status_code=422, detail="Size name is required.")
    dup = db.query(ChaserSize).filter(func.lower(func.trim(ChaserSize.key)) == key.lower()).first()
    if dup:
        raise HTTPException(status_code=400, detail=f"Size '{dup.key}' already exists.")
    max_order = db.query(func.coalesce(func.max(ChaserSize.sort_order), 0)).scalar() or 0
    row = ChaserSize(
        key=key,
        received_label=(payload.received_label or key).strip(),
        dispatch_label=(payload.dispatch_label or key).strip(),
        sort_order=max_order + 1,
        created_by=current_user.name,
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "key": row.key}


@router.delete("/sizes/{size_key}")
def delete_chaser_size(size_key: str, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    row = db.query(ChaserSize).filter(func.lower(func.trim(ChaserSize.key)) == size_key.strip().lower()).first()
    if not row:
        raise HTTPException(status_code=404, detail="Size not found.")
    db.delete(row)
    db.commit()
    return {"detail": f"Size '{size_key}' removed."}


# ─────────────────────────────────────────────────────────────────────────────
# Categories & Delivery Sites
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/categories")
def list_categories(current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    _ensure_default_categories(db)
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    cats = db.query(ChaserCategory).filter(ChaserCategory.is_deleted == False).order_by(ChaserCategory.sort_order, ChaserCategory.id).all()
    out = []
    for c in cats:
        stats = _compute_category_balance(db, c.id, size_keys=size_keys)
        makes = [m.strip() for m in (c.default_makes or "").split(",") if m.strip()]
        out.append({
            "id": c.id,
            "name": c.name,
            "default_makes": c.default_makes or "",
            "makes_list": makes,
            "has_transfer": c.has_transfer,
            "status": c.status,
            "balance": stats["balance"],
            "received": stats["received"],
            "dispatch": stats["dispatch"],
            "transfer_in": stats["transfer_in"],
            "transfer_out": stats["transfer_out"],
        })
    return out


@router.post("/categories", status_code=status.HTTP_201_CREATED)
def create_category(payload: CategoryPayload, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Category name is required.")
    dup = db.query(ChaserCategory).filter(func.lower(func.trim(ChaserCategory.name)) == name.lower(), ChaserCategory.is_deleted == False).first()
    if dup:
        raise HTTPException(status_code=400, detail="Category already exists.")
    max_order = db.query(func.coalesce(func.max(ChaserCategory.sort_order), 0)).scalar() or 0
    cat = ChaserCategory(
        name=name,
        default_makes=(payload.default_makes or "").strip(),
        has_transfer=payload.has_transfer,
        sort_order=max_order + 1,
        status=payload.status,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(cat)
    db.flush()
    _audit(db, "ChaserCategory", cat.id, "CREATE", f"Created chaser category {cat.name}", current_user)
    db.commit()
    return {"id": cat.id, "name": cat.name}


@router.put("/categories/{cat_id}")
def update_category(cat_id: int, payload: CategoryPayload, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    cat = db.get(ChaserCategory, cat_id)
    if not cat or cat.is_deleted:
        raise HTTPException(status_code=404, detail="Category not found.")
    cat.name = payload.name.strip()
    cat.default_makes = (payload.default_makes or "").strip()
    cat.has_transfer = payload.has_transfer
    cat.status = payload.status
    cat.updated_by = current_user.name
    _audit(db, "ChaserCategory", cat.id, "UPDATE", f"Updated category {cat.name}", current_user)
    db.commit()
    return {"id": cat.id, "name": cat.name}


@router.delete("/categories/{cat_id}")
def delete_category(cat_id: int, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    cat = db.get(ChaserCategory, cat_id)
    if not cat or cat.is_deleted:
        raise HTTPException(status_code=404, detail="Category not found.")
    cat.is_deleted = True
    cat.updated_by = current_user.name
    _audit(db, "ChaserCategory", cat.id, "DELETE", f"Deleted category {cat.name}", current_user)
    db.commit()
    return {"detail": f"Category '{cat.name}' deleted."}


@router.get("/delivery-sites")
def list_delivery_sites(current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    sites = {s.name for s in db.query(ChaserDeliverySite).filter(ChaserDeliverySite.status == "Active").all()}
    for (pname,) in db.query(Project.name).all():
        if pname:
            sites.add(pname)
    for (sname,) in db.query(SiteStation.name).filter(SiteStation.is_deleted == False).all():
        if sname:
            sites.add(sname)
    return sorted(sites)


@router.post("/delivery-sites", status_code=status.HTTP_201_CREATED)
def add_delivery_site(payload: DeliverySitePayload, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Delivery site name is required.")
    existing = db.query(ChaserDeliverySite).filter(func.lower(func.trim(ChaserDeliverySite.name)) == name.lower()).first()
    if existing:
        return {"id": existing.id, "name": existing.name}
    site = ChaserDeliverySite(name=name, created_by=current_user.name)
    db.add(site)
    db.commit()
    return {"id": site.id, "name": site.name}


# ─────────────────────────────────────────────────────────────────────────────
# Received Details
# ─────────────────────────────────────────────────────────────────────────────

def _serialize_received(r: ChaserReceived, cat_map: dict, size_keys: List[str]) -> dict:
    return {
        "id": r.id,
        "category_id": r.category_id,
        "category_name": cat_map.get(r.category_id, ""),
        "received_date": r.received_date.isoformat(),
        "received_from": r.received_from,
        "qty_16mm": r.qty_16mm,
        "qty_20mm": r.qty_20mm,
        "qty_25mm": r.qty_25mm,
        "qty_32mm": r.qty_32mm,
        "qty_40mm": r.qty_40mm,
        "qtys": _row_qtys_dict(r, size_keys),
        "total_qty": r.total_qty,
        "remarks": r.remarks,
        "created_by": r.created_by,
        "created_at": r.created_at,
        "updated_by": r.updated_by,
        "updated_at": r.updated_at,
    }


@router.get("/received")
def list_received(
    category_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q = db.query(ChaserReceived).filter(ChaserReceived.is_deleted == False)
    if category_id:
        q = q.filter(ChaserReceived.category_id == category_id)
    if start_date:
        q = q.filter(ChaserReceived.received_date >= start_date)
    if end_date:
        q = q.filter(ChaserReceived.received_date <= end_date)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(ChaserReceived.received_date >= date(year, month, 1), ChaserReceived.received_date <= date(year, month, dim))
    elif year and not start_date and not end_date:
        q = q.filter(ChaserReceived.received_date >= date(year, 1, 1), ChaserReceived.received_date <= date(year, 12, 31))

    rows = q.order_by(ChaserReceived.received_date.desc(), ChaserReceived.id.desc()).all()
    cat_map = {c.id: c.name for c in db.query(ChaserCategory).all()}
    return [_serialize_received(r, cat_map, size_keys) for r in rows]


@router.post("/received", status_code=status.HTTP_201_CREATED)
def create_received(payload: ReceivedPayload, current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q_map, extra, tot, _ = _extract_qtys(payload, size_keys)
    if tot <= 0:
        raise HTTPException(status_code=422, detail="At least one size quantity must be greater than 0.")
    row = ChaserReceived(
        category_id=payload.category_id,
        received_date=payload.received_date,
        received_from=payload.received_from.strip(),
        qty_16mm=q_map["16mm"],
        qty_20mm=q_map["20mm"],
        qty_25mm=q_map["25mm"],
        qty_32mm=q_map["32mm"],
        qty_40mm=q_map["40mm"],
        extra_qtys_json=json.dumps(extra) if extra else None,
        total_qty=tot,
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(row)
    db.flush()
    _audit(db, "ChaserReceived", row.id, "CREATE", f"Received {tot} from {row.received_from} (cat #{row.category_id})", current_user)
    db.commit()
    return {"id": row.id, "detail": "Received entry saved."}


@router.put("/received/{rec_id}")
def update_received(rec_id: int, payload: ReceivedPayload, current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    row = db.get(ChaserReceived, rec_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Received entry not found.")
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q_map, extra, tot, _ = _extract_qtys(payload, size_keys)
    if tot <= 0:
        raise HTTPException(status_code=422, detail="Total quantity must be > 0.")
    row.category_id = payload.category_id
    row.received_date = payload.received_date
    row.received_from = payload.received_from.strip()
    row.qty_16mm = q_map["16mm"]
    row.qty_20mm = q_map["20mm"]
    row.qty_25mm = q_map["25mm"]
    row.qty_32mm = q_map["32mm"]
    row.qty_40mm = q_map["40mm"]
    row.extra_qtys_json = json.dumps(extra) if extra else None
    row.total_qty = tot
    row.remarks = payload.remarks
    row.updated_by = current_user.name
    _audit(db, "ChaserReceived", row.id, "UPDATE", f"Updated received #{row.id}", current_user)
    db.commit()
    return {"id": row.id, "detail": "Received entry updated."}


@router.delete("/received/{rec_id}")
def delete_received(rec_id: int, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    row = db.get(ChaserReceived, rec_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Received entry not found.")
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    row.is_deleted = True
    row.updated_by = current_user.name
    bal = _compute_category_balance(db, row.category_id, size_keys=size_keys)["balance"]
    for sz in size_keys:
        if bal.get(sz, 0) < -1e-6:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"Cannot delete: would cause negative balance for {sz} ({bal[sz]}).")
    _audit(db, "ChaserReceived", row.id, "DELETE", f"Deleted received #{row.id} ({row.total_qty})", current_user)
    db.commit()
    return {"detail": "Received entry deleted."}


# ─────────────────────────────────────────────────────────────────────────────
# Dispatch Details
# ─────────────────────────────────────────────────────────────────────────────

def _serialize_dispatch(r: ChaserDispatch, cat_map: dict, size_keys: List[str]) -> dict:
    return {
        "id": r.id,
        "category_id": r.category_id,
        "category_name": cat_map.get(r.category_id, ""),
        "dispatch_date": r.dispatch_date.isoformat(),
        "make": r.make,
        "qty_16mm": r.qty_16mm,
        "qty_20mm": r.qty_20mm,
        "qty_25mm": r.qty_25mm,
        "qty_32mm": r.qty_32mm,
        "qty_40mm": r.qty_40mm,
        "qtys": _row_qtys_dict(r, size_keys),
        "total_qty": r.total_qty,
        "delivery_site": r.delivery_site,
        "remarks": r.remarks,
        "created_by": r.created_by,
        "created_at": r.created_at,
        "updated_by": r.updated_by,
        "updated_at": r.updated_at,
    }


@router.get("/dispatch")
def list_dispatch(
    category_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q = db.query(ChaserDispatch).filter(ChaserDispatch.is_deleted == False)
    if category_id:
        q = q.filter(ChaserDispatch.category_id == category_id)
    if start_date:
        q = q.filter(ChaserDispatch.dispatch_date >= start_date)
    if end_date:
        q = q.filter(ChaserDispatch.dispatch_date <= end_date)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(ChaserDispatch.dispatch_date >= date(year, month, 1), ChaserDispatch.dispatch_date <= date(year, month, dim))
    elif year and not start_date and not end_date:
        q = q.filter(ChaserDispatch.dispatch_date >= date(year, 1, 1), ChaserDispatch.dispatch_date <= date(year, 12, 31))

    rows = q.order_by(ChaserDispatch.dispatch_date.desc(), ChaserDispatch.id.desc()).all()
    cat_map = {c.id: c.name for c in db.query(ChaserCategory).all()}
    return [_serialize_dispatch(r, cat_map, size_keys) for r in rows]


@router.post("/dispatch", status_code=status.HTTP_201_CREATED)
def create_dispatch(payload: DispatchPayload, current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q_map, extra, tot, full_map = _extract_qtys(payload, size_keys)
    if tot <= 0:
        raise HTTPException(status_code=422, detail="At least one size quantity must be greater than 0.")
    _validate_stock_available(db, payload.category_id, full_map, size_keys)
    row = ChaserDispatch(
        category_id=payload.category_id,
        dispatch_date=payload.dispatch_date,
        make=payload.make.strip(),
        qty_16mm=q_map["16mm"],
        qty_20mm=q_map["20mm"],
        qty_25mm=q_map["25mm"],
        qty_32mm=q_map["32mm"],
        qty_40mm=q_map["40mm"],
        extra_qtys_json=json.dumps(extra) if extra else None,
        total_qty=tot,
        delivery_site=payload.delivery_site.strip(),
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(row)
    db.flush()
    _audit(db, "ChaserDispatch", row.id, "CREATE", f"Dispatched {tot} to {row.delivery_site} (cat #{row.category_id})", current_user)
    db.commit()
    return {"id": row.id, "detail": "Dispatch saved successfully."}


@router.put("/dispatch/{dis_id}")
def update_dispatch(dis_id: int, payload: DispatchPayload, current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    row = db.get(ChaserDispatch, dis_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Dispatch entry not found.")
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q_map, extra, tot, full_map = _extract_qtys(payload, size_keys)
    if tot <= 0:
        raise HTTPException(status_code=422, detail="Total quantity must be > 0.")
    _validate_stock_available(db, payload.category_id, full_map, size_keys, exclude_dispatch_id=dis_id)
    row.category_id = payload.category_id
    row.dispatch_date = payload.dispatch_date
    row.make = payload.make.strip()
    row.qty_16mm = q_map["16mm"]
    row.qty_20mm = q_map["20mm"]
    row.qty_25mm = q_map["25mm"]
    row.qty_32mm = q_map["32mm"]
    row.qty_40mm = q_map["40mm"]
    row.extra_qtys_json = json.dumps(extra) if extra else None
    row.total_qty = tot
    row.delivery_site = payload.delivery_site.strip()
    row.remarks = payload.remarks
    row.updated_by = current_user.name
    _audit(db, "ChaserDispatch", row.id, "UPDATE", f"Updated dispatch #{row.id}", current_user)
    db.commit()
    return {"id": row.id, "detail": "Dispatch updated."}


@router.delete("/dispatch/{dis_id}")
def delete_dispatch(dis_id: int, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    row = db.get(ChaserDispatch, dis_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Dispatch entry not found.")
    row.is_deleted = True
    row.updated_by = current_user.name
    _audit(db, "ChaserDispatch", row.id, "DELETE", f"Deleted dispatch #{row.id} ({row.total_qty})", current_user)
    db.commit()
    return {"detail": "Dispatch entry deleted."}


# ─────────────────────────────────────────────────────────────────────────────
# Stock Transfer
# ─────────────────────────────────────────────────────────────────────────────

def _serialize_transfer(r: ChaserTransfer, cat_map: dict, size_keys: List[str]) -> dict:
    return {
        "id": r.id,
        "category_id": r.category_id,
        "category_name": cat_map.get(r.category_id, ""),
        "transfer_date": r.transfer_date.isoformat(),
        "transfer_type": r.transfer_type,
        "from_location": r.from_location,
        "to_location": r.to_location,
        "qty_16mm": r.qty_16mm,
        "qty_20mm": r.qty_20mm,
        "qty_25mm": r.qty_25mm,
        "qty_32mm": r.qty_32mm,
        "qty_40mm": r.qty_40mm,
        "qtys": _row_qtys_dict(r, size_keys),
        "total_qty": r.total_qty,
        "remarks": r.remarks,
        "created_by": r.created_by,
        "created_at": r.created_at,
        "updated_by": r.updated_by,
        "updated_at": r.updated_at,
    }


@router.get("/transfers")
def list_transfers(
    category_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q = db.query(ChaserTransfer).filter(ChaserTransfer.is_deleted == False)
    if category_id:
        q = q.filter(ChaserTransfer.category_id == category_id)
    if start_date:
        q = q.filter(ChaserTransfer.transfer_date >= start_date)
    if end_date:
        q = q.filter(ChaserTransfer.transfer_date <= end_date)
    if month and year:
        dim = calendar.monthrange(year, month)[1]
        q = q.filter(ChaserTransfer.transfer_date >= date(year, month, 1), ChaserTransfer.transfer_date <= date(year, month, dim))
    elif year and not start_date and not end_date:
        q = q.filter(ChaserTransfer.transfer_date >= date(year, 1, 1), ChaserTransfer.transfer_date <= date(year, 12, 31))

    rows = q.order_by(ChaserTransfer.transfer_date.desc(), ChaserTransfer.id.desc()).all()
    cat_map = {c.id: c.name for c in db.query(ChaserCategory).all()}
    return [_serialize_transfer(r, cat_map, size_keys) for r in rows]


@router.post("/transfers", status_code=status.HTTP_201_CREATED)
def create_transfer(payload: TransferPayload, current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    t_type = (payload.transfer_type or "OUT").upper()
    if t_type not in ("IN", "OUT"):
        raise HTTPException(status_code=422, detail="transfer_type must be IN or OUT.")
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    q_map, extra, tot, full_map = _extract_qtys(payload, size_keys)
    if tot <= 0:
        raise HTTPException(status_code=422, detail="At least one size quantity must be greater than 0.")
    if t_type == "OUT":
        _validate_stock_available(db, payload.category_id, full_map, size_keys)
    row = ChaserTransfer(
        category_id=payload.category_id,
        transfer_date=payload.transfer_date,
        transfer_type=t_type,
        from_location=payload.from_location.strip(),
        to_location=payload.to_location.strip(),
        qty_16mm=q_map["16mm"],
        qty_20mm=q_map["20mm"],
        qty_25mm=q_map["25mm"],
        qty_32mm=q_map["32mm"],
        qty_40mm=q_map["40mm"],
        extra_qtys_json=json.dumps(extra) if extra else None,
        total_qty=tot,
        remarks=payload.remarks,
        created_by=current_user.name,
        updated_by=current_user.name,
    )
    db.add(row)
    db.flush()
    _audit(db, "ChaserTransfer", row.id, "CREATE", f"Transfer {t_type} {tot}: {row.from_location} -> {row.to_location}", current_user)
    db.commit()
    return {"id": row.id, "detail": "Stock transfer recorded."}


@router.delete("/transfers/{tr_id}")
def delete_transfer(tr_id: int, current_user: User = Depends(_require_site_admin), db: Session = Depends(get_db)):
    row = db.get(ChaserTransfer, tr_id)
    if not row or row.is_deleted:
        raise HTTPException(status_code=404, detail="Transfer record not found.")
    size_keys = [s.key for s in _ensure_default_sizes(db)]
    row.is_deleted = True
    row.updated_by = current_user.name
    bal = _compute_category_balance(db, row.category_id, size_keys=size_keys)["balance"]
    for sz in size_keys:
        if bal.get(sz, 0) < -1e-6:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"Cannot delete: would cause negative balance for {sz}.")
    _audit(db, "ChaserTransfer", row.id, "DELETE", f"Deleted transfer #{row.id}", current_user)
    db.commit()
    return {"detail": "Transfer deleted."}


# ─────────────────────────────────────────────────────────────────────────────
# Balance Stock
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/balance-stock")
def get_balance_stock(current_user: User = Depends(_require_site_access), db: Session = Depends(get_db)):
    _ensure_default_categories(db)
    sizes = _ensure_default_sizes(db)
    size_keys = [s.key for s in sizes]
    cats = db.query(ChaserCategory).filter(ChaserCategory.is_deleted == False, ChaserCategory.status == "Active").order_by(ChaserCategory.sort_order, ChaserCategory.id).all()
    rows = []
    grand = {k: 0.0 for k in size_keys + ["total"]}
    for c in cats:
        stats = _compute_category_balance(db, c.id, size_keys=size_keys)
        b = stats["balance"]
        for k in size_keys + ["total"]:
            grand[k] = round(grand[k] + b.get(k, 0.0), 2)
        rows.append({
            "category_id": c.id,
            "category_name": c.name,
            "qtys": {k: b.get(k, 0.0) for k in size_keys},
            "total_stock": b["total"],
        })
    return {"sizes": size_keys, "rows": rows, "grand_total": grand}


# ─────────────────────────────────────────────────────────────────────────────
# Monthly / Yearly / Financial Year Report & Excel Export
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_period(month: Optional[int], year: Optional[int], fy: Optional[str], start_date: Optional[date], end_date: Optional[date]):
    today = date.today()
    if start_date and end_date:
        return start_date, end_date, f"{start_date.strftime('%d-%m-%Y')} to {end_date.strftime('%d-%m-%Y')}"
    if fy:
        parts = fy.split("-")
        y1 = int(parts[0])
        y2 = int(parts[1]) if len(parts) > 1 else y1 + 1
        return date(y1, 4, 1), date(y2, 3, 31), f"FY {y1}-{y2}"
    sel_year = year or today.year
    if month:
        dim = calendar.monthrange(sel_year, month)[1]
        return date(sel_year, month, 1), date(sel_year, month, dim), f"{calendar.month_name[month]} {sel_year}"
    return date(sel_year, 1, 1), date(sel_year, 12, 31), f"Year {sel_year}"


def _build_chaser_report_data(
    db: Session,
    category_id: Optional[int],
    month: Optional[int],
    year: Optional[int],
    fy: Optional[str],
    start_date: Optional[date],
    end_date: Optional[date],
) -> dict:
    _ensure_default_categories(db)
    sizes = _ensure_default_sizes(db)
    size_keys = [s.key for s in sizes]
    p_start, p_end, period_label = _resolve_period(month, year, fy, start_date, end_date)
    prev_day = date.fromordinal(p_start.toordinal() - 1)

    cats = db.query(ChaserCategory).filter(ChaserCategory.is_deleted == False)
    if category_id:
        cats = cats.filter(ChaserCategory.id == category_id)
    cats = cats.order_by(ChaserCategory.sort_order, ChaserCategory.id).all()
    cat_map = {c.id: c.name for c in cats}

    sections = []
    for c in cats:
        opening_stats = _compute_category_balance(db, c.id, size_keys=size_keys, end_date=prev_day)
        opening = opening_stats["balance"]

        rec_rows = (
            db.query(ChaserReceived)
            .filter(ChaserReceived.is_deleted == False, ChaserReceived.category_id == c.id, ChaserReceived.received_date >= p_start, ChaserReceived.received_date <= p_end)
            .order_by(ChaserReceived.received_date.asc(), ChaserReceived.id.asc())
            .all()
        )
        dis_rows = (
            db.query(ChaserDispatch)
            .filter(ChaserDispatch.is_deleted == False, ChaserDispatch.category_id == c.id, ChaserDispatch.dispatch_date >= p_start, ChaserDispatch.dispatch_date <= p_end)
            .order_by(ChaserDispatch.dispatch_date.asc(), ChaserDispatch.id.asc())
            .all()
        )
        tr_rows = (
            db.query(ChaserTransfer)
            .filter(ChaserTransfer.is_deleted == False, ChaserTransfer.category_id == c.id, ChaserTransfer.transfer_date >= p_start, ChaserTransfer.transfer_date <= p_end)
            .order_by(ChaserTransfer.transfer_date.asc(), ChaserTransfer.id.asc())
            .all()
        )

        rec_tot = _sum_sizes(rec_rows, size_keys)
        dis_tot = _sum_sizes(dis_rows, size_keys)
        tin_tot = _sum_sizes([t for t in tr_rows if t.transfer_type == "IN"], size_keys)
        tout_tot = _sum_sizes([t for t in tr_rows if t.transfer_type == "OUT"], size_keys)

        closing = {k: round(opening.get(k, 0) + rec_tot.get(k, 0) - dis_tot.get(k, 0) + tin_tot.get(k, 0) - tout_tot.get(k, 0), 2) for k in size_keys + ["total"]}

        # Build date-by-date DPR-style grid for the period (1..N days)
        rec_by_day: Dict[date, Dict[str, float]] = {}
        for r in rec_rows:
            qd = _row_qtys_dict(r, size_keys)
            bucket = rec_by_day.setdefault(r.received_date, {k: 0.0 for k in size_keys})
            for k in size_keys:
                bucket[k] += float(qd.get(k, 0) or 0)

        dis_by_day: Dict[date, Dict[str, float]] = {}
        for d in dis_rows:
            qd = _row_qtys_dict(d, size_keys)
            bucket = dis_by_day.setdefault(d.dispatch_date, {k: 0.0 for k in size_keys})
            for k in size_keys:
                bucket[k] += float(qd.get(k, 0) or 0)

        trf_by_day: Dict[date, Dict[str, float]] = {}
        for t in tr_rows:
            qd = _row_qtys_dict(t, size_keys)
            sign = 1.0 if t.transfer_type == "IN" else -1.0
            bucket = trf_by_day.setdefault(t.transfer_date, {k: 0.0 for k in size_keys})
            for k in size_keys:
                bucket[k] += sign * float(qd.get(k, 0) or 0)

        running = {k: float(opening.get(k, 0) or 0) for k in size_keys}
        daily_rows = []
        total_days = (p_end - p_start).days + 1
        for offset in range(total_days):
            cur_dt = date.fromordinal(p_start.toordinal() + offset)
            sz_map = {}
            day_bal_total = 0.0
            for k in size_keys:
                r_v = round(rec_by_day.get(cur_dt, {}).get(k, 0.0), 2)
                d_v = round(dis_by_day.get(cur_dt, {}).get(k, 0.0), 2)
                t_v = round(trf_by_day.get(cur_dt, {}).get(k, 0.0), 2)
                running[k] = round(running[k] + r_v - d_v + t_v, 2)
                sz_map[k] = {"rec": r_v, "dis": d_v, "trf": t_v, "bal": running[k]}
                day_bal_total += running[k]
            daily_rows.append({
                "date": cur_dt.strftime("%d-%m-%Y"),
                "iso_date": cur_dt.isoformat(),
                "sizes": sz_map,
                "row_total": round(day_bal_total, 2),
            })

        sections.append({
            "category_id": c.id,
            "category_name": c.name,
            "has_transfer": c.has_transfer,
            "opening_stock": opening,
            "daily_rows": daily_rows,
            "received_details": [_serialize_received(r, cat_map, size_keys) for r in rec_rows],
            "dispatch_details": [_serialize_dispatch(r, cat_map, size_keys) for r in dis_rows],
            "transfer_details": [_serialize_transfer(r, cat_map, size_keys) for r in tr_rows],
            "total_received": rec_tot,
            "total_dispatch": dis_tot,
            "transfer_in": tin_tot,
            "transfer_out": tout_tot,
            "closing_balance": closing,
        })

    return {
        "period_label": period_label,
        "start_date": p_start.isoformat(),
        "end_date": p_end.isoformat(),
        "sizes": [{"key": s.key, "received_label": s.received_label, "dispatch_label": s.dispatch_label} for s in sizes],
        "sections": sections,
    }


@router.get("/monthly-report")
def get_chaser_monthly_report(
    category_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    fy: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    return _build_chaser_report_data(db, category_id, month, year, fy, start_date, end_date)


@router.get("/monthly-report/excel")
def export_chaser_monthly_excel(
    category_id: Optional[int] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    fy: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: User = Depends(_require_site_access),
    db: Session = Depends(get_db),
):
    report = _build_chaser_report_data(db, category_id, month, year, fy, start_date, end_date)
    sizes = report["sizes"]
    size_keys = [s["key"] for s in sizes]
    n_sizes = len(sizes)
    total_cols = 1 + n_sizes * 4 + 1  # DATE + 4 per size (Rec, Dis, Trf, Bal) + TOTAL
    end_col_letter = get_column_letter(total_cols)

    wb = Workbook()
    default_ws = wb.active

    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="1E293B")
    sub_fill = PatternFill("solid", fgColor="334155")
    accent_fill = PatternFill("solid", fgColor="EFF6FF")
    total_fill = PatternFill("solid", fgColor="E2E8F0")
    white_font = Font(bold=True, color="FFFFFF", size=10)
    bold_font = Font(bold=True, color="0F172A", size=10)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    from app.routers.store_group_stock_report import _RawImage, _load_company_logo_bytes
    logo_bytes = _load_company_logo_bytes()

    for sec in report["sections"]:
        ws = wb.create_sheet(title=sec["category_name"][:31])

        ws.merge_cells(f"A1:{end_col_letter}1")
        ws.merge_cells(f"A2:{end_col_letter}2")
        ws.merge_cells(f"A3:{end_col_letter}3")
        ws.row_dimensions[1].height = 24
        ws.row_dimensions[2].height = 18
        ws.row_dimensions[3].height = 18
        ws.cell(1, 1, "RE-BAR COUPLERS INDIA PRIVATE LIMITED").font = Font(bold=True, size=14, color="C00000")
        ws.cell(1, 1).alignment = center
        ws.cell(2, 1, "(An ISO 9001-14001-45001 certified Company)").font = Font(bold=True, size=10, color="334155")
        ws.cell(2, 1).alignment = center
        ws.cell(3, 1, "10 A & B, 23, Industrial Area at Village Nangal Jarialan Distt. Una -Himachal Pradesh-177212 INDIA").font = bold_font
        ws.cell(3, 1).alignment = center
        if logo_bytes:
            try:
                img = _RawImage(logo_bytes, img_format="png", display_width=110, display_height=54)
                img.anchor = "A1"
                ws.add_image(img)
            except Exception:
                pass

        ws.merge_cells(f"A4:{end_col_letter}4")
        ws.cell(4, 1, f"CONSUMABLE MONTHLY REPORT — {sec['category_name'].upper()} ({report['period_label'].upper()})").font = Font(bold=True, size=12, color="0F172A")
        ws.cell(4, 1).alignment = center

        # Header Row 6 (Sizes) & Row 7 (Rec, Dis, Trf, Bal)
        ws.merge_cells(start_row=6, start_column=1, end_row=7, end_column=1)
        c_date = ws.cell(6, 1, "DATE")
        c_date.fill = hdr_fill
        c_date.font = white_font
        c_date.alignment = center

        col_idx = 2
        for s in sizes:
            ws.merge_cells(start_row=6, start_column=col_idx, end_row=6, end_column=col_idx + 3)
            c_sz = ws.cell(6, col_idx, s["key"])
            c_sz.fill = hdr_fill
            c_sz.font = white_font
            c_sz.alignment = center
            for offset, lbl in enumerate(["Rec", "Dis", "Trf", "Bal"]):
                sc = ws.cell(7, col_idx + offset, lbl)
                sc.fill = sub_fill
                sc.font = Font(bold=True, color="FFFFFF", size=9)
                sc.alignment = center
                sc.border = border
            col_idx += 4

        ws.merge_cells(start_row=6, start_column=col_idx, end_row=7, end_column=col_idx)
        c_tot = ws.cell(6, col_idx, "TOTAL BAL")
        c_tot.fill = hdr_fill
        c_tot.font = white_font
        c_tot.alignment = center

        for r_i in (6, 7):
            for c_i in range(1, total_cols + 1):
                ws.cell(r_i, c_i).border = border

        curr_row = 8
        for dr in sec["daily_rows"]:
            c0 = ws.cell(curr_row, 1, dr["date"])
            c0.alignment = center
            c0.border = border
            c_i = 2
            for k in size_keys:
                vals = dr["sizes"][k]
                for field in ("rec", "dis", "trf", "bal"):
                    cell = ws.cell(curr_row, c_i, vals[field])
                    cell.alignment = center
                    cell.border = border
                    c_i += 1
            ct = ws.cell(curr_row, c_i, dr["row_total"])
            ct.font = bold_font
            ct.fill = accent_fill
            ct.alignment = center
            ct.border = border
            curr_row += 1

        # TOTAL row
        ws.cell(curr_row, 1, "TOTAL").font = bold_font
        ws.cell(curr_row, 1).fill = total_fill
        ws.cell(curr_row, 1).alignment = center
        ws.cell(curr_row, 1).border = border
        c_i = 2
        for k in size_keys:
            net_trf = round(sec["transfer_in"].get(k, 0) - sec["transfer_out"].get(k, 0), 2)
            for val in (sec["total_received"].get(k, 0), sec["total_dispatch"].get(k, 0), net_trf, sec["closing_balance"].get(k, 0)):
                cell = ws.cell(curr_row, c_i, val)
                cell.font = bold_font
                cell.fill = total_fill
                cell.alignment = center
                cell.border = border
                c_i += 1
        ov = ws.cell(curr_row, c_i, sec["closing_balance"]["total"])
        ov.font = bold_font
        ov.fill = total_fill
        ov.alignment = center
        ov.border = border

        ws.column_dimensions["A"].width = 14
        for i in range(2, total_cols + 1):
            ws.column_dimensions[get_column_letter(i)].width = 9

    if len(wb.sheetnames) > 1:
        wb.remove(default_ws)

    return make_excel_response(wb, f"Consumable_Monthly_Report_{report['period_label'].replace(' ', '_')}.xlsx")


# ─────────────────────────────────────────────────────────────────────────────
# Excel Import
# ─────────────────────────────────────────────────────────────────────────────

def _parse_excel_date(val) -> Optional[date]:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        s = val.strip()
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
    return None


def _num(val) -> float:
    try:
        if val is None or isinstance(val, str) and not val.strip():
            return 0.0
        return max(0.0, float(val))
    except (ValueError, TypeError):
        return 0.0


@router.post("/import-excel")
async def import_chaser_excel(
    file: UploadFile = File(...),
    current_user: User = Depends(_require_site_admin),
    db: Session = Depends(get_db),
):
    _ensure_default_categories(db)
    content = await file.read()
    try:
        wb = load_workbook(BytesIO(content), data_only=True)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid Excel file: {e}")

    imported = {"received": 0, "dispatch": 0, "transfer": 0}
    cats = {c.name.lower(): c for c in db.query(ChaserCategory).filter(ChaserCategory.is_deleted == False).all()}

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        sname_l = sheet_name.strip().lower()
        cat = cats.get(sname_l)
        if not cat:
            for k, c in cats.items():
                if k.split()[0] in sname_l or sname_l.split()[0] in k:
                    cat = c
                    break
        if not cat:
            cat = ChaserCategory(name=sheet_name.strip(), has_transfer=True, status="Active", created_by=current_user.name, updated_by=current_user.name)
            db.add(cat)
            db.flush()
            cats[cat.name.lower()] = cat

        mode = None
        for row in ws.iter_rows(values_only=True):
            row_strs = [str(x).strip().lower() if x is not None else "" for x in row]
            joined = " ".join(row_strs)
            if "received date" in joined or ("received" in joined and "from" in joined):
                mode = "received"
                continue
            if "dispatch date" in joined or ("make" in joined and "delivery" in joined):
                mode = "dispatch"
                continue
            if "sided to sided" in joined or ("transfer" in joined and "location" in joined):
                mode = "transfer"
                continue
            if "total received" in joined or "total dispatch" in joined or "balance stock" in joined:
                mode = None
                continue

            if not mode or not any(row):
                continue

            dt = _parse_excel_date(row[0])
            if not dt:
                continue

            q16, q20, q25, q32, q40 = _num(row[2]), _num(row[3]), _num(row[4]), _num(row[5]), _num(row[6])
            tot = round(q16 + q20 + q25 + q32 + q40, 2)
            if tot <= 0:
                continue

            if mode == "received":
                r_from = str(row[1] or "Unknown").strip()
                remarks = str(row[8] or "").strip() if len(row) > 8 else ""
                db.add(
                    ChaserReceived(
                        category_id=cat.id, received_date=dt, received_from=r_from,
                        qty_16mm=q16, qty_20mm=q20, qty_25mm=q25, qty_32mm=q32, qty_40mm=q40,
                        total_qty=tot, remarks=remarks or None,
                        created_by=current_user.name, updated_by=current_user.name,
                    )
                )
                imported["received"] += 1
            elif mode == "dispatch":
                make = str(row[1] or cat.name).strip()
                site = str(row[8] or "Site").strip() if len(row) > 8 else "Site"
                db.add(
                    ChaserDispatch(
                        category_id=cat.id, dispatch_date=dt, make=make,
                        qty_16mm=q16, qty_20mm=q20, qty_25mm=q25, qty_32mm=q32, qty_40mm=q40,
                        total_qty=tot, delivery_site=site,
                        created_by=current_user.name, updated_by=current_user.name,
                    )
                )
                imported["dispatch"] += 1
            elif mode == "transfer":
                loc = str(row[1] or "Sided").strip()
                db.add(
                    ChaserTransfer(
                        category_id=cat.id, transfer_date=dt, transfer_type="OUT",
                        from_location="Siliguri", to_location=loc,
                        qty_16mm=q16, qty_20mm=q20, qty_25mm=q25, qty_32mm=q32, qty_40mm=q40,
                        total_qty=tot,
                        created_by=current_user.name, updated_by=current_user.name,
                    )
                )
                imported["transfer"] += 1

    _audit(db, "ChaserImport", 0, "CREATE", f"Imported Excel: {imported}", current_user)
    db.commit()
    return {"detail": "Excel imported successfully.", "imported": imported}
