"""Coupler Stock Management (Semi Finished & Final Finished) Router."""
from datetime import date
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import (
    ProdAuditLog,
    ProdCouplerStockTx,
    ProdDispatch,
    ProdMachine,
    ProdProductSize,
    ProdStageStock,
    ProdStageStockLedger,
    User,
)
from app.routers.upload_helpers import make_excel_response
from app.utils.auth import get_current_user

router = APIRouter(prefix="/api/production/coupler-stock", tags=["Coupler Stock Management"])

SEMI_STAGE = "punching_pending"
FINAL_STAGE = "finished_goods"


def _actor(user: User) -> str:
    return getattr(user, "name", None) or getattr(user, "email", None) or "User"


def _audit(db: Session, entity_id: Optional[int], action: str, user: User, old_v=None, new_v=None, reason: Optional[str] = None) -> None:
    db.add(
        ProdAuditLog(
            entity_type="ProdCouplerStockTx",
            entity_id=entity_id,
            action=action,
            old_values_json=json.dumps(old_v, default=str) if old_v is not None else None,
            new_values_json=json.dumps(new_v, default=str) if new_v is not None else None,
            reason=reason,
            performed_by=_actor(user),
        )
    )


def _get_or_create_stage(db: Session, size_id: int, coupler_size: str, stage: str) -> ProdStageStock:
    row = (
        db.query(ProdStageStock)
        .filter(ProdStageStock.product_size_id == size_id, ProdStageStock.stage == stage)
        .first()
    )
    if not row:
        row = ProdStageStock(
            product_size_id=size_id,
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


def _adjust_stage(
    db: Session,
    size_id: int,
    coupler_size: str,
    stage: str,
    user: User,
    tx_type: str,
    *,
    received_delta: float = 0.0,
    processed_delta: float = 0.0,
    pending_delta: float = 0.0,
    ref_type: str = "CouplerStockTx",
    ref_id: Optional[int] = None,
    machine_id: Optional[int] = None,
    remarks: str = "",
) -> ProdStageStock:
    row = _get_or_create_stage(db, size_id, coupler_size, stage)
    new_pending = round(float(row.pending_qty or 0.0) + pending_delta, 4)
    if new_pending < -1e-6:
        label = "Semi Finished" if stage == SEMI_STAGE else "Final Finished"
        raise HTTPException(
            status_code=422,
            detail=f"Insufficient {label} stock for {coupler_size}. Available: {round(float(row.pending_qty or 0.0), 2)} Nos.",
        )
    row.received_qty = max(0.0, round(float(row.received_qty or 0.0) + received_delta, 4))
    row.processed_qty = max(0.0, round(float(row.processed_qty or 0.0) + processed_delta, 4))
    row.pending_qty = max(0.0, new_pending)
    row.closing_qty = row.pending_qty
    db.add(
        ProdStageStockLedger(
            product_size_id=size_id,
            coupler_size=coupler_size,
            stage=stage,
            tx_type=tx_type,
            qty_change=round(pending_delta, 4),
            balance_after=row.pending_qty,
            reference_type=ref_type,
            reference_id=ref_id,
            machine_id=machine_id,
            remarks=remarks,
            created_by=_actor(user),
        )
    )
    return row


def _tx_deltas(tx_type: str, qty: float, issue_qty: float, final_qty: float, rejected_qty: float) -> tuple[float, float, float, float]:
    """Return (sf_received_delta, sf_pending_delta, ff_received_delta, ff_pending_delta)."""
    if tx_type in ("SF_OPENING", "CNC_PRODUCTION"):
        return qty, qty, 0.0, 0.0
    if tx_type == "PUNCHING_TRANSFER":
        sf_delta = round(-issue_qty + rejected_qty, 4)
        return rejected_qty, sf_delta, final_qty, final_qty
    if tx_type == "FF_OPENING":
        return 0.0, 0.0, qty, qty
    if tx_type == "DISPATCH":
        return 0.0, 0.0, 0.0, -qty
    return 0.0, 0.0, 0.0, 0.0


def _apply_tx_to_stock(db: Session, tx: ProdCouplerStockTx, user: User, reverse: bool = False) -> None:
    sign = -1.0 if reverse else 1.0
    sf_rec, sf_pend, ff_rec, ff_pend = _tx_deltas(
        tx.tx_type, float(tx.quantity or 0), float(tx.issue_qty or 0), float(tx.final_qty or 0), float(tx.rejected_qty or 0)
    )
    action_tag = "REVERSE" if reverse else tx.tx_type
    if abs(sf_pend) > 1e-6 or abs(sf_rec) > 1e-6:
        _adjust_stage(
            db,
            tx.product_size_id,
            tx.coupler_size,
            SEMI_STAGE,
            user,
            "OUT" if (sf_pend * sign) < 0 else "IN",
            received_delta=sf_rec * sign,
            processed_delta=(float(tx.issue_qty or 0) * sign) if tx.tx_type == "PUNCHING_TRANSFER" else 0.0,
            pending_delta=sf_pend * sign,
            ref_id=tx.id,
            machine_id=tx.machine_id,
            remarks=f"[{tx.tx_date.isoformat()}] {action_tag}: {tx.remarks or ''}".strip(),
        )
    if abs(ff_pend) > 1e-6 or abs(ff_rec) > 1e-6:
        _adjust_stage(
            db,
            tx.product_size_id,
            tx.coupler_size,
            FINAL_STAGE,
            user,
            "OUT" if (ff_pend * sign) < 0 else "IN",
            received_delta=ff_rec * sign,
            processed_delta=(float(tx.quantity or 0) * sign) if tx.tx_type == "DISPATCH" else 0.0,
            pending_delta=ff_pend * sign,
            ref_id=tx.id,
            remarks=f"[{tx.tx_date.isoformat()}] {action_tag}: {tx.remarks or ''}".strip(),
        )


def _serialize_tx(tx: ProdCouplerStockTx) -> dict:
    return {
        "id": tx.id,
        "tx_date": str(tx.tx_date),
        "tx_type": tx.tx_type,
        "product_size_id": tx.product_size_id,
        "coupler_size": tx.coupler_size,
        "quantity": float(tx.quantity or 0),
        "issue_qty": float(tx.issue_qty or 0),
        "final_qty": float(tx.final_qty or 0),
        "rejected_qty": float(tx.rejected_qty or 0),
        "unit": tx.unit or "Nos",
        "machine_id": tx.machine_id,
        "machine_name": tx.machine_name or "",
        "customer_name": tx.customer_name or "",
        "challan_number": tx.challan_number or "",
        "vehicle_number": tx.vehicle_number or "",
        "dispatch_id": tx.dispatch_id,
        "remarks": tx.remarks or "",
        "created_by": tx.created_by,
        "created_at": str(tx.created_at) if tx.created_at else None,
    }


class OpeningStockPayload(BaseModel):
    tx_date: date
    product_size_id: int
    quantity: float
    unit: str = "Nos"
    remarks: Optional[str] = None


class CNCProductionPayload(BaseModel):
    tx_date: date
    product_size_id: int
    quantity: float
    machine_id: int
    remarks: Optional[str] = None


class PunchingTransferPayload(BaseModel):
    tx_date: date
    product_size_id: int
    issue_qty: float
    final_qty: float
    rejected_qty: float = 0.0
    remarks: Optional[str] = None


class CouplerStockDispatchPayload(BaseModel):
    dispatch_date: date
    product_size_id: int
    dispatch_qty: float
    customer_name: str
    customer_po_number: Optional[str] = None
    challan_number: Optional[str] = None
    vehicle_number: Optional[str] = None
    transporter_name: Optional[str] = None
    remarks: Optional[str] = None


@router.get("/overview")
def get_coupler_stock_overview(
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    product_size_id: Optional[int] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sizes = (
        db.query(ProdProductSize)
        .filter(ProdProductSize.is_active.is_(True))
        .order_by(ProdProductSize.coupler_size.asc(), ProdProductSize.id.asc())
        .all()
    )
    sf_rows = {r.product_size_id: r for r in db.query(ProdStageStock).filter(ProdStageStock.stage == SEMI_STAGE).all()}
    ff_rows = {r.product_size_id: r for r in db.query(ProdStageStock).filter(ProdStageStock.stage == FINAL_STAGE).all()}

    tx_q = db.query(ProdCouplerStockTx)
    if product_size_id:
        tx_q = tx_q.filter(ProdCouplerStockTx.product_size_id == product_size_id)
    all_txs = tx_q.order_by(ProdCouplerStockTx.tx_date.asc(), ProdCouplerStockTx.id.asc()).all()

    today = date.today()
    todays_cnc = round(sum(float(t.quantity or 0) for t in all_txs if t.tx_type == "CNC_PRODUCTION" and t.tx_date == today), 2)
    todays_punching = round(sum(float(t.final_qty or 0) for t in all_txs if t.tx_type == "PUNCHING_TRANSFER" and t.tx_date == today), 2)
    total_rejected = round(sum(float(t.rejected_qty or 0) for t in all_txs if t.tx_type == "PUNCHING_TRANSFER"), 2)
    total_dispatched = round(sum(float(t.quantity or 0) for t in all_txs if t.tx_type == "DISPATCH"), 2)

    # All-time running balances per size so table Available Stock always matches Ledger Closing Balance
    sf_all_bal: dict[int, float] = {}
    ff_all_bal: dict[int, float] = {}
    # Item-wise breakdown across Semi Finished & Final Finished (respecting optional date filter)
    item_tx_stats: dict[int, dict[str, float]] = {}
    for t in all_txs:
        if t.tx_type in ("SF_OPENING", "CNC_PRODUCTION"):
            sf_all_bal[t.product_size_id] = sf_all_bal.get(t.product_size_id, 0.0) + float(t.quantity or 0)
        elif t.tx_type == "PUNCHING_TRANSFER":
            sf_all_bal[t.product_size_id] = sf_all_bal.get(t.product_size_id, 0.0) - float(t.issue_qty or 0) + float(t.rejected_qty or 0)
            ff_all_bal[t.product_size_id] = ff_all_bal.get(t.product_size_id, 0.0) + float(t.final_qty or 0)
        elif t.tx_type == "FF_OPENING":
            ff_all_bal[t.product_size_id] = ff_all_bal.get(t.product_size_id, 0.0) + float(t.quantity or 0)
        elif t.tx_type == "DISPATCH":
            ff_all_bal[t.product_size_id] = ff_all_bal.get(t.product_size_id, 0.0) - float(t.quantity or 0)

        if from_date and t.tx_date < from_date:
            continue
        if to_date and t.tx_date > to_date:
            continue
        st = item_tx_stats.setdefault(
            t.product_size_id,
            {"sf_opening": 0.0, "cnc_prod": 0.0, "punch_issue": 0.0, "ff_opening": 0.0, "punch_completed": 0.0, "rejected_ret": 0.0, "dispatched": 0.0},
        )
        if t.tx_type == "SF_OPENING":
            st["sf_opening"] += float(t.quantity or 0)
        elif t.tx_type == "CNC_PRODUCTION":
            st["cnc_prod"] += float(t.quantity or 0)
        elif t.tx_type == "PUNCHING_TRANSFER":
            st["punch_issue"] += float(t.issue_qty or 0)
            st["punch_completed"] += float(t.final_qty or 0)
            st["rejected_ret"] += float(t.rejected_qty or 0)
        elif t.tx_type == "FF_OPENING":
            st["ff_opening"] += float(t.quantity or 0)
        elif t.tx_type == "DISPATCH":
            st["dispatched"] += float(t.quantity or 0)

    items = []
    for sz in sizes:
        sf_avail = round(max(0.0, sf_all_bal.get(sz.id, 0.0)), 2)
        ff_avail = round(max(0.0, ff_all_bal.get(sz.id, 0.0)), 2)
        st = item_tx_stats.get(sz.id, {})
        items.append({
            "product_size_id": sz.id,
            "coupler_size": sz.coupler_size,
            "product_category": sz.product_category,
            "sf_opening": round(st.get("sf_opening", 0.0), 2),
            "cnc_production": round(st.get("cnc_prod", 0.0), 2),
            "punching_issue": round(st.get("punch_issue", 0.0), 2),
            "rejected_returned": round(st.get("rejected_ret", 0.0), 2),
            "sf_available": sf_avail,
            "ff_opening": round(st.get("ff_opening", 0.0), 2),
            "punching_completed": round(st.get("punch_completed", 0.0), 2),
            "dispatched": round(st.get("dispatched", 0.0), 2),
            "ff_available": ff_avail,
        })

    total_sf = round(sum(i["sf_available"] for i in items), 2)
    total_ff = round(sum(i["ff_available"] for i in items), 2)

    filtered_txs = [
        _serialize_tx(t)
        for t in reversed(all_txs)
        if (not from_date or t.tx_date >= from_date) and (not to_date or t.tx_date <= to_date)
    ]

    return {
        "kpis": {
            "total_semi_finished": total_sf,
            "total_final_finished": total_ff,
            "todays_cnc_production": todays_cnc,
            "todays_punching": todays_punching,
            "total_dispatched": total_dispatched,
            "rejected_returned": total_rejected,
        },
        "items": items,
        "transactions": filtered_txs,
    }


@router.post("/semi-finished/opening")
def add_sf_opening_stock(payload: OpeningStockPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.quantity <= 0:
        raise HTTPException(status_code=422, detail="Opening quantity must be positive.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")
    dup = (
        db.query(ProdCouplerStockTx)
        .filter(
            ProdCouplerStockTx.tx_type == "SF_OPENING",
            ProdCouplerStockTx.tx_date == payload.tx_date,
            ProdCouplerStockTx.product_size_id == sz.id,
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail=f"Semi Finished Opening Stock for {sz.coupler_size} on {payload.tx_date} already exists.")

    tx = ProdCouplerStockTx(
        tx_date=payload.tx_date,
        tx_type="SF_OPENING",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        quantity=float(payload.quantity),
        unit=payload.unit or "Nos",
        remarks=(payload.remarks or "").strip() or "Semi Finished Opening Stock",
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(tx)
    db.flush()
    _apply_tx_to_stock(db, tx, user, reverse=False)
    _audit(db, tx.id, "CREATE_SF_OPENING", user, new_v=payload.model_dump())
    db.commit()
    return _serialize_tx(tx)


@router.post("/semi-finished/cnc-production")
def add_cnc_production(payload: CNCProductionPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.quantity <= 0:
        raise HTTPException(status_code=422, detail="Production quantity must be positive.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")
    mach = db.get(ProdMachine, payload.machine_id)
    if not mach:
        raise HTTPException(status_code=404, detail="Machine not found.")

    dup = (
        db.query(ProdCouplerStockTx)
        .filter(
            ProdCouplerStockTx.tx_type == "CNC_PRODUCTION",
            ProdCouplerStockTx.tx_date == payload.tx_date,
            ProdCouplerStockTx.product_size_id == sz.id,
            ProdCouplerStockTx.machine_id == mach.id,
            ProdCouplerStockTx.quantity == payload.quantity,
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail="Duplicate CNC production entry detected.")

    tx = ProdCouplerStockTx(
        tx_date=payload.tx_date,
        tx_type="CNC_PRODUCTION",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        quantity=float(payload.quantity),
        unit="Nos",
        machine_id=mach.id,
        machine_name=mach.machine_name,
        remarks=(payload.remarks or "").strip() or None,
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(tx)
    db.flush()
    _apply_tx_to_stock(db, tx, user, reverse=False)
    _audit(db, tx.id, "CREATE_CNC_PRODUCTION", user, new_v=payload.model_dump())
    db.commit()
    return _serialize_tx(tx)


@router.post("/punching-transfer")
def add_punching_transfer(payload: PunchingTransferPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.issue_qty <= 0 or payload.final_qty < 0 or payload.rejected_qty < 0:
        raise HTTPException(status_code=422, detail="Issue quantity must be > 0 and Final/Rejected quantities cannot be negative.")
    if abs((payload.final_qty + payload.rejected_qty) - payload.issue_qty) > 1e-4:
        raise HTTPException(status_code=422, detail="Issue Quantity must equal Final Finished Quantity + Rejected / Returned Quantity.")

    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")

    dup = (
        db.query(ProdCouplerStockTx)
        .filter(
            ProdCouplerStockTx.tx_type == "PUNCHING_TRANSFER",
            ProdCouplerStockTx.tx_date == payload.tx_date,
            ProdCouplerStockTx.product_size_id == sz.id,
            ProdCouplerStockTx.issue_qty == payload.issue_qty,
            ProdCouplerStockTx.final_qty == payload.final_qty,
            ProdCouplerStockTx.rejected_qty == payload.rejected_qty,
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail="Duplicate punching entry detected.")

    sf_row = _get_or_create_stage(db, sz.id, sz.coupler_size, SEMI_STAGE)
    avail_sf = float(sf_row.pending_qty or 0.0)
    if payload.issue_qty > avail_sf + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Punching issue ({payload.issue_qty} Nos) exceeds available Semi Finished Stock ({avail_sf} Nos).",
        )

    tx = ProdCouplerStockTx(
        tx_date=payload.tx_date,
        tx_type="PUNCHING_TRANSFER",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        quantity=float(payload.final_qty),
        issue_qty=float(payload.issue_qty),
        final_qty=float(payload.final_qty),
        rejected_qty=float(payload.rejected_qty),
        unit="Nos",
        remarks=(payload.remarks or "").strip() or None,
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(tx)
    db.flush()
    _apply_tx_to_stock(db, tx, user, reverse=False)
    _audit(db, tx.id, "CREATE_PUNCHING_TRANSFER", user, new_v=payload.model_dump())
    db.commit()
    return _serialize_tx(tx)


@router.post("/final-finished/opening")
def add_ff_opening_stock(payload: OpeningStockPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.quantity <= 0:
        raise HTTPException(status_code=422, detail="Opening quantity must be positive.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")
    dup = (
        db.query(ProdCouplerStockTx)
        .filter(
            ProdCouplerStockTx.tx_type == "FF_OPENING",
            ProdCouplerStockTx.tx_date == payload.tx_date,
            ProdCouplerStockTx.product_size_id == sz.id,
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail=f"Final Finished Opening Stock for {sz.coupler_size} on {payload.tx_date} already exists.")

    tx = ProdCouplerStockTx(
        tx_date=payload.tx_date,
        tx_type="FF_OPENING",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        quantity=float(payload.quantity),
        unit=payload.unit or "Nos",
        remarks=(payload.remarks or "").strip() or "Final Finished Opening Stock",
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(tx)
    db.flush()
    _apply_tx_to_stock(db, tx, user, reverse=False)
    _audit(db, tx.id, "CREATE_FF_OPENING", user, new_v=payload.model_dump())
    db.commit()
    return _serialize_tx(tx)


@router.post("/final-finished/dispatch")
def add_ff_dispatch(payload: CouplerStockDispatchPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.dispatch_qty <= 0:
        raise HTTPException(status_code=422, detail="Dispatch quantity must be positive.")
    if not (payload.customer_name or "").strip():
        raise HTTPException(status_code=422, detail="Customer / Project is required.")
    sz = db.get(ProdProductSize, payload.product_size_id)
    if not sz:
        raise HTTPException(status_code=404, detail="Product size not found.")

    # Compute exact Final Finished available stock from ProdCouplerStockTx
    size_txs = db.query(ProdCouplerStockTx).filter(ProdCouplerStockTx.product_size_id == sz.id).all()
    avail = 0.0
    for t in size_txs:
        if t.tx_type == "FF_OPENING":
            avail += float(t.quantity or 0)
        elif t.tx_type == "PUNCHING_TRANSFER":
            avail += float(t.final_qty or 0)
        elif t.tx_type == "DISPATCH":
            avail -= float(t.quantity or 0)
    avail = round(max(0.0, avail), 4)
    if payload.dispatch_qty > avail + 1e-6:
        raise HTTPException(
            status_code=422,
            detail=f"Dispatch quantity ({payload.dispatch_qty} Nos) exceeds available Final Finished Stock ({avail} Nos).",
        )

    remaining = max(0.0, round(avail - payload.dispatch_qty, 4))
    disp = ProdDispatch(
        dispatch_date=payload.dispatch_date,
        customer_name=payload.customer_name.strip(),
        customer_po_number=(payload.customer_po_number or "").strip() or None,
        product_name=sz.product_name or "Rebar Coupler",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        dispatch_qty=float(payload.dispatch_qty),
        pending_qty=remaining,
        vehicle_number=(payload.vehicle_number or "").strip() or None,
        transporter_name=(payload.transporter_name or "").strip() or None,
        challan_number=(payload.challan_number or "").strip() or None,
        remarks=(payload.remarks or "").strip() or None,
        created_by=_actor(user),
    )
    db.add(disp)
    db.flush()

    tx = ProdCouplerStockTx(
        tx_date=payload.dispatch_date,
        tx_type="DISPATCH",
        product_size_id=sz.id,
        coupler_size=sz.coupler_size,
        quantity=float(payload.dispatch_qty),
        unit="Nos",
        customer_name=disp.customer_name,
        challan_number=disp.challan_number,
        vehicle_number=disp.vehicle_number,
        dispatch_id=disp.id,
        remarks=disp.remarks,
        created_by=_actor(user),
        updated_by=_actor(user),
    )
    db.add(tx)
    db.flush()
    _apply_tx_to_stock(db, tx, user, reverse=False)
    _audit(db, tx.id, "CREATE_DISPATCH", user, new_v=payload.model_dump())
    db.commit()
    return _serialize_tx(tx)


@router.put("/transactions/{tx_id}")
def update_coupler_stock_tx(
    tx_id: int,
    payload: dict,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tx = db.get(ProdCouplerStockTx, tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found.")

    old_snapshot = _serialize_tx(tx)
    old_sf_rec, old_sf_pend, old_ff_rec, old_ff_pend = _tx_deltas(
        tx.tx_type, float(tx.quantity or 0), float(tx.issue_qty or 0), float(tx.final_qty or 0), float(tx.rejected_qty or 0)
    )
    old_sf_proc = float(tx.issue_qty or 0) if tx.tx_type == "PUNCHING_TRANSFER" else 0.0
    old_ff_proc = float(tx.quantity or 0) if tx.tx_type == "DISPATCH" else 0.0

    if "tx_date" in payload and payload["tx_date"]:
        tx.tx_date = date.fromisoformat(str(payload["tx_date"]))
    if "remarks" in payload:
        tx.remarks = (payload.get("remarks") or "").strip() or None

    if tx.tx_type in ("SF_OPENING", "FF_OPENING", "CNC_PRODUCTION"):
        qty = float(payload.get("quantity", tx.quantity))
        if qty <= 0:
            raise HTTPException(status_code=422, detail="Quantity must be positive.")
        tx.quantity = qty
        if tx.tx_type == "CNC_PRODUCTION" and payload.get("machine_id"):
            mach = db.get(ProdMachine, int(payload["machine_id"]))
            if not mach:
                raise HTTPException(status_code=404, detail="Machine not found.")
            tx.machine_id = mach.id
            tx.machine_name = mach.machine_name
    elif tx.tx_type == "PUNCHING_TRANSFER":
        issue_qty = float(payload.get("issue_qty", tx.issue_qty))
        final_qty = float(payload.get("final_qty", tx.final_qty))
        rejected_qty = float(payload.get("rejected_qty", tx.rejected_qty))
        if issue_qty <= 0 or final_qty < 0 or rejected_qty < 0:
            raise HTTPException(status_code=422, detail="Invalid quantities.")
        if abs((final_qty + rejected_qty) - issue_qty) > 1e-4:
            raise HTTPException(status_code=422, detail="Issue Quantity must equal Final Finished + Rejected / Returned.")
        tx.issue_qty = issue_qty
        tx.final_qty = final_qty
        tx.rejected_qty = rejected_qty
        tx.quantity = final_qty
    elif tx.tx_type == "DISPATCH":
        qty = float(payload.get("dispatch_qty", payload.get("quantity", tx.quantity)))
        if qty <= 0:
            raise HTTPException(status_code=422, detail="Dispatch quantity must be positive.")
        tx.quantity = qty
        tx.customer_name = (payload.get("customer_name") or tx.customer_name or "").strip()
        tx.challan_number = (payload.get("challan_number") or "").strip() or None
        tx.vehicle_number = (payload.get("vehicle_number") or "").strip() or None
        if tx.dispatch_id:
            disp = db.get(ProdDispatch, tx.dispatch_id)
            if disp:
                disp.dispatch_date = tx.tx_date
                disp.dispatch_qty = qty
                disp.customer_name = tx.customer_name
                disp.challan_number = tx.challan_number
                disp.vehicle_number = tx.vehicle_number
                disp.remarks = tx.remarks

    new_sf_rec, new_sf_pend, new_ff_rec, new_ff_pend = _tx_deltas(
        tx.tx_type, float(tx.quantity or 0), float(tx.issue_qty or 0), float(tx.final_qty or 0), float(tx.rejected_qty or 0)
    )
    new_sf_proc = float(tx.issue_qty or 0) if tx.tx_type == "PUNCHING_TRANSFER" else 0.0
    new_ff_proc = float(tx.quantity or 0) if tx.tx_type == "DISPATCH" else 0.0

    sf_rec_diff = round(new_sf_rec - old_sf_rec, 4)
    sf_proc_diff = round(new_sf_proc - old_sf_proc, 4)
    sf_pend_diff = round(new_sf_pend - old_sf_pend, 4)
    ff_rec_diff = round(new_ff_rec - old_ff_rec, 4)
    ff_proc_diff = round(new_ff_proc - old_ff_proc, 4)
    ff_pend_diff = round(new_ff_pend - old_ff_pend, 4)

    # Apply net delta so editing/increasing an Opening Stock or CNC entry succeeds even if part of it was already issued.
    if abs(sf_pend_diff) > 1e-6 or abs(sf_rec_diff) > 1e-6 or abs(sf_proc_diff) > 1e-6:
        _adjust_stage(
            db,
            tx.product_size_id,
            tx.coupler_size,
            SEMI_STAGE,
            user,
            "OUT" if sf_pend_diff < 0 else "IN",
            received_delta=sf_rec_diff,
            processed_delta=sf_proc_diff,
            pending_delta=sf_pend_diff,
            ref_id=tx.id,
            machine_id=tx.machine_id,
            remarks=f"[{tx.tx_date.isoformat()}] UPDATE_{tx.tx_type}: {tx.remarks or ''}".strip(),
        )
    if abs(ff_pend_diff) > 1e-6 or abs(ff_rec_diff) > 1e-6 or abs(ff_proc_diff) > 1e-6:
        _adjust_stage(
            db,
            tx.product_size_id,
            tx.coupler_size,
            FINAL_STAGE,
            user,
            "OUT" if ff_pend_diff < 0 else "IN",
            received_delta=ff_rec_diff,
            processed_delta=ff_proc_diff,
            pending_delta=ff_pend_diff,
            ref_id=tx.id,
            remarks=f"[{tx.tx_date.isoformat()}] UPDATE_{tx.tx_type}: {tx.remarks or ''}".strip(),
        )

    tx.updated_by = _actor(user)
    _audit(db, tx.id, "UPDATE_TX", user, old_v=old_snapshot, new_v=_serialize_tx(tx))
    db.commit()
    return _serialize_tx(tx)


@router.delete("/transactions/{tx_id}")
def delete_coupler_stock_tx(tx_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tx = db.get(ProdCouplerStockTx, tx_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found.")

    old_snapshot = _serialize_tx(tx)
    _apply_tx_to_stock(db, tx, user, reverse=True)
    if tx.dispatch_id:
        disp = db.get(ProdDispatch, tx.dispatch_id)
        if disp:
            db.delete(disp)
    _audit(db, tx.id, "DELETE_TX", user, old_v=old_snapshot)
    db.delete(tx)
    db.commit()
    return {"ok": True, "message": "Transaction deleted and stock recalculated."}


def _build_ledger_rows(
    db: Session,
    from_date: Optional[date],
    to_date: Optional[date],
    product_size_id: Optional[int],
) -> list[dict]:
    q = db.query(ProdCouplerStockTx)
    if product_size_id:
        q = q.filter(ProdCouplerStockTx.product_size_id == product_size_id)
    txs = q.order_by(ProdCouplerStockTx.tx_date.asc(), ProdCouplerStockTx.id.asc()).all()

    sf_bal: dict[int, float] = {}
    ff_bal: dict[int, float] = {}
    out = []
    for t in txs:
        sid = t.product_size_id
        sf_b = sf_bal.get(sid, 0.0)
        ff_b = ff_bal.get(sid, 0.0)

        opening_sf = float(t.quantity or 0) if t.tx_type == "SF_OPENING" else 0.0
        opening_ff = float(t.quantity or 0) if t.tx_type == "FF_OPENING" else 0.0
        cnc_prod = float(t.quantity or 0) if t.tx_type == "CNC_PRODUCTION" else 0.0
        punch_issue = float(t.issue_qty or 0) if t.tx_type == "PUNCHING_TRANSFER" else 0.0
        punch_done = float(t.final_qty or 0) if t.tx_type == "PUNCHING_TRANSFER" else 0.0
        rej_ret = float(t.rejected_qty or 0) if t.tx_type == "PUNCHING_TRANSFER" else 0.0
        dispatch = float(t.quantity or 0) if t.tx_type == "DISPATCH" else 0.0

        sf_b = round(sf_b + opening_sf + cnc_prod - punch_issue + rej_ret, 2)
        ff_b = round(ff_b + opening_ff + punch_done - dispatch, 2)
        sf_bal[sid] = sf_b
        ff_bal[sid] = ff_b

        if from_date and t.tx_date < from_date:
            continue
        if to_date and t.tx_date > to_date:
            continue

        out.append({
            "id": t.id,
            "tx_date": str(t.tx_date),
            "tx_type": t.tx_type,
            "product_size_id": sid,
            "coupler_size": t.coupler_size,
            "opening_stock": round(opening_sf + opening_ff, 2),
            "cnc_production": round(cnc_prod, 2),
            "punching_issue": round(punch_issue, 2),
            "punching_completed": round(punch_done, 2),
            "rejected_returned": round(rej_ret, 2),
            "dispatch": round(dispatch, 2),
            "sf_closing_balance": sf_b,
            "ff_closing_balance": ff_b,
            "machine_name": t.machine_name or "",
            "customer_name": t.customer_name or "",
            "challan_number": t.challan_number or "",
            "vehicle_number": t.vehicle_number or "",
            "remarks": t.remarks or "",
        })
    return out


@router.get("/ledger")
def get_coupler_stock_ledger(
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    product_size_id: Optional[int] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return _build_ledger_rows(db, from_date, to_date, product_size_id)


@router.get("/ledger/excel")
def export_coupler_stock_ledger_excel(
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    product_size_id: Optional[int] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = _build_ledger_rows(db, from_date, to_date, product_size_id)
    wb = Workbook()
    ws = wb.active
    ws.title = "Coupler Stock Ledger"

    headers = [
        "Date", "Item / Size", "Type", "Opening Stock", "CNC Production",
        "Punching Issue", "Punching Completed", "Rejected / Returned",
        "Dispatch", "Semi Finished Balance", "Final Finished Balance", "Remarks",
    ]
    ws.append(headers)
    hdr_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    hdr_font = Font(color="FFFFFF", bold=True, size=10)
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = hdr_fill
        c.font = hdr_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    for r in rows:
        ws.append([
            r["tx_date"],
            r["coupler_size"],
            r["tx_type"],
            r["opening_stock"],
            r["cnc_production"],
            r["punching_issue"],
            r["punching_completed"],
            r["rejected_returned"],
            r["dispatch"],
            r["sf_closing_balance"],
            r["ff_closing_balance"],
            r["remarks"],
        ])

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(headers)):
        for cell in row:
            cell.border = border
            cell.alignment = Alignment(horizontal="center" if cell.column <= 11 else "left", vertical="center")

    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = 18

    return make_excel_response(wb, "coupler_stock_ledger.xlsx")
