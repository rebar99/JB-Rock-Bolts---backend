from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.exc import IntegrityError
from typing import List, Optional
from datetime import datetime, timedelta

from app.database import get_db
from app.models.models import CreditNote, CreditNoteItem, Sale, WorkOrderSale, SaleItem, WorkOrderSaleItem, POLineItem, WOLineItem, PurchaseOrder, WorkOrder
from app.schemas.credit_note import CreditNoteCreate, CreditNoteUpdate, CreditNoteOut, AlreadyCreditedItem
from app.utils.helpers import generate_credit_note_number, log_activity, recalc_po_delivered_quantities, recalc_wo_completed_quantities
from app.routers.upload_helpers import delete_uploaded_file
from app.utils.auth import require_admin_for_write
from app.models.models import User

router = APIRouter(prefix="/api/credit-notes", tags=["Credit Notes"])


def _load_cn(cn_id: int, db: Session) -> CreditNote:
    cn = (
        db.query(CreditNote)
        .options(joinedload(CreditNote.items))
        .filter(CreditNote.id == cn_id, CreditNote.is_deleted == False)
        .first()
    )
    if not cn:
        raise HTTPException(status_code=404, detail="Credit Note not found")
    return cn


def _find_source_sale(
    db: Session,
    sale_type: str,
    sale_id: Optional[int],
    wo_sale_id: Optional[int],
    invoice_number: Optional[str],
):
    stype = (sale_type or "").upper()
    source_sale = None
    if stype == "PO" and sale_id:
        source_sale = (
            db.query(Sale)
            .options(joinedload(Sale.items))
            .filter(Sale.id == sale_id, Sale.is_deleted == False)
            .first()
        )
    elif stype == "WO" and wo_sale_id:
        source_sale = (
            db.query(WorkOrderSale)
            .options(joinedload(WorkOrderSale.items))
            .filter(WorkOrderSale.id == wo_sale_id, WorkOrderSale.is_deleted == False)
            .first()
        )
    if (sale_id or wo_sale_id) and not source_sale:
        raise HTTPException(status_code=404, detail="Selected invoice was not found")

    if not source_sale and (invoice_number or "").strip():
        inv_norm = invoice_number.strip().lower()
        if stype == "PO":
            source_sale = (
                db.query(Sale)
                .options(joinedload(Sale.items))
                .filter(func.lower(func.trim(Sale.invoice_number)) == inv_norm, Sale.is_deleted == False)
                .first()
            )
        elif stype == "WO":
            source_sale = (
                db.query(WorkOrderSale)
                .options(joinedload(WorkOrderSale.items))
                .filter(func.lower(func.trim(WorkOrderSale.invoice_number)) == inv_norm, WorkOrderSale.is_deleted == False)
                .first()
            )
    return source_sale


def _get_already_credited_map(
    db: Session,
    sale_type: str,
    sale_id: Optional[int],
    wo_sale_id: Optional[int],
    exclude_cn_id: Optional[int] = None,
) -> dict[str, float]:
    q = db.query(CreditNote).options(joinedload(CreditNote.items)).filter(
        CreditNote.is_deleted == False,
        CreditNote.status != "Cancelled",
    )
    if sale_type.upper() == "PO" and sale_id:
        q = q.filter(CreditNote.sale_id == sale_id)
    elif sale_type.upper() == "WO" and wo_sale_id:
        q = q.filter(CreditNote.wo_sale_id == wo_sale_id)
    else:
        return {}

    if exclude_cn_id is not None:
        q = q.filter(CreditNote.id != exclude_cn_id)

    totals: dict[str, float] = {}
    for existing_cn in q.all():
        for it in existing_cn.items:
            key = (it.item or "").strip().lower()
            totals[key] = totals.get(key, 0.0) + abs(float(it.credit_qty or 0))
    return totals


def _validate_cn_quantities(
    db: Session,
    source_sale,
    sale_type: str,
    payload_items,
    exclude_cn_id: Optional[int] = None,
) -> dict[str, float]:
    """Validate that requested credit quantities do not exceed remaining invoice quantities.
    Returns orig_qty_map (normalized item name -> original invoice qty).
    """
    if not source_sale:
        return {}

    orig_qty_map: dict[str, float] = {}
    for s_it in getattr(source_sale, "items", []) or []:
        key = (s_it.item or "").strip().lower()
        orig_qty_map[key] = orig_qty_map.get(key, 0.0) + float(s_it.quantity or 0)

    sale_id = source_sale.id if sale_type.upper() == "PO" else None
    wo_sale_id = source_sale.id if sale_type.upper() == "WO" else None
    already_map = _get_already_credited_map(db, sale_type, sale_id, wo_sale_id, exclude_cn_id=exclude_cn_id)

    # Check if the entire invoice is already fully credited
    if orig_qty_map and all(
        round(max(0.0, orig_qty_map[k] - already_map.get(k, 0.0)), 6) <= 0
        for k in orig_qty_map
    ):
        raise HTTPException(
            status_code=400,
            detail="This invoice has already been fully credited (Remaining Qty: 0). Duplicate Credit Note is not allowed.",
        )

    running_map = dict(already_map)
    for it in payload_items:
        req_qty = abs(float(it.credit_qty or 0))
        if req_qty <= 0:
            continue
        key = (it.item or "").strip().lower()
        if key in orig_qty_map:
            orig_qty = orig_qty_map[key]
            already = running_map.get(key, 0.0)
            remaining = round(max(0.0, orig_qty - already), 6)
            if remaining <= 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Item '{it.item}' has already been fully credited (Remaining Qty: 0). Duplicate Credit Note is not allowed.",
                )
            if req_qty > remaining + 1e-6:
                raise HTTPException(
                    status_code=400,
                    detail=f"Credit Qty ({req_qty}) for '{it.item}' exceeds Remaining Qty ({remaining}).",
                )
            running_map[key] = already + req_qty

    return orig_qty_map


def _recalc_source_order(db: Session, source_sale, sale_type: str) -> None:
    """Recalculate PO delivered_quantity or WO completed_quantity from Sales minus active Credit Notes.
    Never modifies original ordered quantity on PO/WO line items.
    """
    if not source_sale:
        return
    stype = (sale_type or "").upper()
    if stype == "PO" and getattr(source_sale, "po_id", None):
        po = db.query(PurchaseOrder).options(joinedload(PurchaseOrder.line_items)).filter(PurchaseOrder.id == source_sale.po_id).first()
        if po:
            recalc_po_delivered_quantities(db, po)
    elif stype == "WO" and getattr(source_sale, "wo_id", None):
        wo = db.query(WorkOrder).options(joinedload(WorkOrder.line_items)).filter(WorkOrder.id == source_sale.wo_id).first()
        if wo:
            recalc_wo_completed_quantities(db, wo)


# ── List ─────────────────────────────────────────────────────────────────────

@router.get("", response_model=List[CreditNoteOut])
def list_credit_notes(
    sale_type: Optional[str] = None,
    sale_id: Optional[int] = None,
    wo_sale_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    q = (
        db.query(CreditNote)
        .options(joinedload(CreditNote.items))
        .filter(CreditNote.is_deleted == False)
    )
    if sale_type:
        q = q.filter(CreditNote.sale_type == sale_type.upper())
    if sale_id:
        q = q.filter(CreditNote.sale_id == sale_id)
    if wo_sale_id:
        q = q.filter(CreditNote.wo_sale_id == wo_sale_id)
    records = q.all()
    import re
    def natural_sort_key(cn):
        s = cn.cn_number or ""
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s)]
    records.sort(key=natural_sort_key)
    return records


@router.get("/next-number")
def get_next_credit_note_number(
    sale_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    return {"next_cn_number": generate_credit_note_number(db, sale_type)}


# ── Already-credited qty per item for a PO sale ──────────────────────────────

@router.get("/already-credited/sale/{sale_id}", response_model=List[AlreadyCreditedItem])
def already_credited_for_sale(sale_id: int, db: Session = Depends(get_db)):
    """Sum of credit_qty already issued for each item on a PO Sale."""
    cns = (
        db.query(CreditNote)
        .options(joinedload(CreditNote.items))
        .filter(
            CreditNote.sale_id == sale_id,
            CreditNote.is_deleted == False,
            CreditNote.status != "Cancelled",
        )
        .all()
    )
    totals: dict[str, float] = {}
    for cn in cns:
        for it in cn.items:
            # Stored quantities are signed financial adjustments; the UI's
            # "already credited" / remaining-quantity aid needs magnitude.
            totals[it.item] = totals.get(it.item, 0.0) + abs(float(it.credit_qty or 0))
    return [AlreadyCreditedItem(item=k, already_credited_qty=v) for k, v in totals.items()]


@router.get("/already-credited/wo-sale/{wo_sale_id}", response_model=List[AlreadyCreditedItem])
def already_credited_for_wo_sale(wo_sale_id: int, db: Session = Depends(get_db)):
    """Sum of credit_qty already issued for each item on a WO Sale."""
    cns = (
        db.query(CreditNote)
        .options(joinedload(CreditNote.items))
        .filter(
            CreditNote.wo_sale_id == wo_sale_id,
            CreditNote.is_deleted == False,
            CreditNote.status != "Cancelled",
        )
        .all()
    )
    totals: dict[str, float] = {}
    for cn in cns:
        for it in cn.items:
            totals[it.item] = totals.get(it.item, 0.0) + abs(float(it.credit_qty or 0))
    return [AlreadyCreditedItem(item=k, already_credited_qty=v) for k, v in totals.items()]


# ── Get single ───────────────────────────────────────────────────────────────

@router.get("/{cn_id}", response_model=CreditNoteOut)
def get_credit_note(cn_id: int, db: Session = Depends(get_db)):
    return _load_cn(cn_id, db)


# ── Create ───────────────────────────────────────────────────────────────────

@router.post("", response_model=CreditNoteOut)
def create_credit_note(
    payload: CreditNoteCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_for_write),
):
    stype = payload.sale_type.upper()
    if stype not in ("PO", "WO"):
        raise HTTPException(status_code=400, detail="sale_type must be PO or WO")
    # sale_id/wo_sale_id are deliberately optional: historical invoices may
    # not exist in the app and are entered manually.
    if not (payload.client_name or "").strip():
        raise HTTPException(status_code=400, detail="client_name is required")

    source_sale = _find_source_sale(
        db,
        stype,
        payload.sale_id,
        payload.wo_sale_id,
        payload.invoice_number,
    )
    if source_sale:
        if stype == "PO" and not payload.sale_id:
            payload.sale_id = source_sale.id
        elif stype == "WO" and not payload.wo_sale_id:
            payload.wo_sale_id = source_sale.id

    # Validate remaining quantities on linked invoice (blocks full/over-crediting)
    orig_qty_map = _validate_cn_quantities(db, source_sale, stype, payload.items)

    invoice_number = source_sale.invoice_number if source_sale else payload.invoice_number
    invoice_date = getattr(source_sale, "invoice_date", None) if source_sale else payload.invoice_date
    po_number = (getattr(source_sale, "po_number", None) or getattr(source_sale, "wo_number", None)) if source_sale else payload.po_number
    client_name = source_sale.client_name if source_sale else payload.client_name
    project = getattr(source_sale, "project", None) if source_sale else payload.project

    cn_number = (payload.cn_number or "").strip() or generate_credit_note_number(db, stype)
    if db.query(CreditNote.id).filter(
        CreditNote.cn_number == cn_number,
        CreditNote.sale_type == stype,
        CreditNote.is_deleted == False,
    ).first():
        raise HTTPException(status_code=400, detail="Credit Note Number already exists for this type")

    cn = CreditNote(
        cn_number=cn_number,
        cn_date=payload.cn_date,
        sale_type=stype,
        sale_id=payload.sale_id,
        wo_sale_id=payload.wo_sale_id,
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        po_number=po_number,
        client_name=client_name,
        project=project,
        reason=payload.reason,
        taxable_amount=0,
        gst_amount=0,
        total_amount=0,
        status="Issued",
        created_by=payload.created_by,
    )
    db.add(cn)
    db.flush()  # get cn.id inside the same transaction

    taxable_amount = gst_amount = total_amount = 0.0
    for it in payload.items:
        # All quantities in Credit Notes are treated as positive returns/adjustments
        quantity = abs(float(it.credit_qty or 0))
        subtotal = quantity * float(it.unit_price or 0)
        item_gst = subtotal * float(it.gst_rate or 0) / 100
        item_total = subtotal + item_gst
        taxable_amount += subtotal
        gst_amount += item_gst
        total_amount += item_total

        key = (it.item or "").strip().lower()
        orig_qty = float(it.original_qty or 0) or orig_qty_map.get(key, 0.0)

        db.add(CreditNoteItem(
            credit_note_id=cn.id,
            item=it.item,
            uom=it.uom,
            original_qty=orig_qty,
            credit_qty=quantity,
            unit_price=it.unit_price,
            gst_rate=it.gst_rate,
            subtotal=subtotal,
            gst_amount=item_gst,
            total_amount=item_total,
        ))
    cn.taxable_amount = taxable_amount
    cn.gst_amount = gst_amount
    cn.total_amount = total_amount
    db.flush()

    # ── Recalculate PO/WO delivered/completed quantities in same transaction ─
    # Original PO/WO ordered quantity is NEVER modified; only delivered/completed
    # quantity is recalculated as (total Sales - total active Credit Notes),
    # which automatically restores pending/available quantity without drift.
    _recalc_source_order(db, source_sale, stype)

    try:
        db.commit()
        db.refresh(cn)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail=f"Credit Note Number '{cn_number}' already exists for this type"
        )

    # ── Automatically delete uploaded files for the credited invoice ──────
    if source_sale:
        inv_file = source_sale.invoice_url
        eway_file = source_sale.e_way_bill_url

        # Delete physical files from disk if present
        if inv_file:
            delete_uploaded_file(inv_file)
        if eway_file:
            delete_uploaded_file(eway_file)

        # Clear file references from database for this specific invoice
        source_sale.invoice_url = None
        source_sale.e_way_bill_url = None
        db.commit()

        log_activity(
            db,
            action="Invoice Files Deleted",
            entity_type="CreditNote",
            entity_id=cn.id,
            entity_name=cn_number,
            details=f"Invoice and E-Way bill files automatically deleted for invoice {source_sale.invoice_number} after Credit Note {cn_number} generation.",
            user=payload.created_by or current_user.name,
        )

    log_activity(
        db,
        action="Credit Note Created",
        entity_type="CreditNote",
        entity_id=cn.id,
        entity_name=cn_number,
        details=f"Reason: {cn.reason} | Amount: {cn.total_amount}",
        user=payload.created_by or current_user.name,
    )
    return _load_cn(cn.id, db)



# ── Update (Admin) ────────────────────────────────────────────────────────────

@router.put("/{cn_id}", response_model=CreditNoteOut)
def update_credit_note(
    cn_id: int,
    payload: CreditNoteUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_for_write),
):
    cn = _load_cn(cn_id, db)
    clean_cn_no = cn.cn_number
    if payload.cn_number is not None:
        clean_cn_no = (payload.cn_number or "").strip()
        if clean_cn_no and clean_cn_no != cn.cn_number:
            existing = (
                db.query(CreditNote.id)
                .filter(
                    CreditNote.cn_number == clean_cn_no,
                    CreditNote.sale_type == cn.sale_type,
                    CreditNote.id != cn_id,
                    CreditNote.is_deleted == False,
                )
                .first()
            )
            if existing:
                raise HTTPException(status_code=400, detail="Credit Note Number already exists for this type")
            cn.cn_number = clean_cn_no
    if payload.cn_date is not None:
        cn.cn_date = payload.cn_date
    if payload.reason is not None:
        cn.reason = payload.reason
    if payload.taxable_amount is not None:
        cn.taxable_amount = payload.taxable_amount
    if payload.gst_amount is not None:
        cn.gst_amount = payload.gst_amount
    if payload.total_amount is not None:
        cn.total_amount = payload.total_amount
    if payload.status is not None:
        cn.status = payload.status
    if payload.updated_by is not None:
        cn.updated_by = payload.updated_by
    for field in ("sale_id", "wo_sale_id", "invoice_number", "invoice_date", "po_number", "client_name", "project"):
        value = getattr(payload, field)
        if value is not None:
            if field == "client_name" and not str(value).strip():
                continue
            setattr(cn, field, value)

    if not (cn.client_name or "").strip():
        if cn.sale_type == "PO" and cn.sale_id:
            s = db.query(Sale).filter(Sale.id == cn.sale_id).first()
            if s and s.client_name:
                cn.client_name = s.client_name
        elif cn.sale_type == "WO" and cn.wo_sale_id:
            ws = db.query(WorkOrderSale).filter(WorkOrderSale.id == cn.wo_sale_id).first()
            if ws and ws.client_name:
                cn.client_name = ws.client_name

    if payload.items is not None:
        source_sale = _find_source_sale(
            db,
            cn.sale_type,
            cn.sale_id,
            cn.wo_sale_id,
            cn.invoice_number,
        )
        if source_sale:
            if cn.sale_type == "PO" and not cn.sale_id:
                cn.sale_id = source_sale.id
            elif cn.sale_type == "WO" and not cn.wo_sale_id:
                cn.wo_sale_id = source_sale.id

        orig_qty_map = _validate_cn_quantities(
            db, source_sale, cn.sale_type, payload.items, exclude_cn_id=cn_id
        )

        # Replace all items
        db.query(CreditNoteItem).filter(CreditNoteItem.credit_note_id == cn_id).delete()
        taxable_amount = gst_amount = total_amount = 0.0
        for it in payload.items:
            quantity = abs(float(it.credit_qty or 0))
            subtotal = quantity * float(it.unit_price or 0)
            item_gst = subtotal * float(it.gst_rate or 0) / 100
            item_total = subtotal + item_gst
            taxable_amount += subtotal
            gst_amount += item_gst
            total_amount += item_total

            key = (it.item or "").strip().lower()
            orig_qty = float(it.original_qty or 0) or orig_qty_map.get(key, 0.0)

            db.add(CreditNoteItem(
                credit_note_id=cn_id,
                item=it.item,
                uom=it.uom,
                original_qty=orig_qty,
                credit_qty=quantity,
                unit_price=it.unit_price,
                gst_rate=it.gst_rate,
                subtotal=subtotal,
                gst_amount=item_gst,
                total_amount=item_total,
            ))
        cn.taxable_amount = taxable_amount
        cn.gst_amount = gst_amount
        cn.total_amount = total_amount
        db.flush()
        _recalc_source_order(db, source_sale, cn.sale_type)
    elif payload.status is not None:
        source_sale = _find_source_sale(
            db, cn.sale_type, cn.sale_id, cn.wo_sale_id, cn.invoice_number
        )
        db.flush()
        _recalc_source_order(db, source_sale, cn.sale_type)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail=f"Credit Note Number '{clean_cn_no}' already exists for this type"
        )

        log_activity(
        db,
        action="Credit Note Updated",
        entity_type="CreditNote",
        entity_id=cn.id,
        entity_name=clean_cn_no,
        details=f"Updated Credit Note {clean_cn_no}. Amount: {cn.total_amount}",
        user=current_user.name,
    )
    return _load_cn(cn_id, db)




# ── Cancel / Soft-delete (Admin) ─────────────────────────────────────────────

@router.delete("/{cn_id}")
def cancel_credit_note(
    cn_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_for_write),
):
    cn = _load_cn(cn_id, db)

    source_sale = None
    if cn.sale_type == "PO" and cn.sale_id:
        source_sale = db.query(Sale).filter(Sale.id == cn.sale_id).first()
    elif cn.sale_type == "WO" and cn.wo_sale_id:
        source_sale = db.query(WorkOrderSale).filter(WorkOrderSale.id == cn.wo_sale_id).first()

    was_active = cn.status != "Cancelled"

    cn.is_deleted = True
    cn.deleted_at = datetime.utcnow()
    cn.deleted_by = current_user.name or current_user.email
    cn.permanent_delete_at = cn.deleted_at + timedelta(hours=24)
    cn.status = "Cancelled"
    db.flush()

    # ── Recalculate PO/WO delivered/completed quantities in same transaction ─
    # Cancelled/deleted Credit Notes are excluded from recalc, so the
    # previously credited quantity is automatically restored to delivered_quantity.
    if source_sale and was_active:
        _recalc_source_order(db, source_sale, cn.sale_type)

    db.commit()

    log_activity(
        db,
        action="Credit Note Cancelled",
        entity_type="CreditNote",
        entity_id=cn.id,
        entity_name=cn.cn_number,
        details=f"Cancelled Credit Note {cn.cn_number} and moved to Recently Deleted.",
        user=current_user.name,
    )
    return {"detail": f"Credit Note {cn.cn_number} moved to Recently Deleted"}

