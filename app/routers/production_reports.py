from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import (
    ProdEntry,
    ProdMachineDowntime,
    ProdPacking,
    ProdPlan,
    ProdQualityInspection,
    ProdRawMaterialBatch,
    ProdRejection,
    ProdStageStock,
    User,
)
from app.routers.upload_helpers import make_excel_response
from app.utils.auth import get_current_user

router = APIRouter(prefix="/api/production/reports", tags=["Production Reports"])


def _apply_entry_filters(
    q,
    date_from: Optional[date],
    date_to: Optional[date],
    machine_id: Optional[int],
    employee_id: Optional[int],
    shift_id: Optional[int],
    product_size_id: Optional[int],
    production_type: Optional[str],
    customer_name: Optional[str],
    po_number: Optional[str],
):
    if date_from:
        q = q.filter(ProdEntry.production_date >= date_from)
    if date_to:
        q = q.filter(ProdEntry.production_date <= date_to)
    if machine_id:
        q = q.filter(ProdEntry.machine_id == machine_id)
    if employee_id:
        q = q.filter(
            (ProdEntry.operator_id == employee_id)
            | (ProdEntry.helper_id == employee_id)
            | (ProdEntry.incharge_id == employee_id)
        )
    if shift_id:
        q = q.filter(ProdEntry.shift_id == shift_id)
    if product_size_id:
        q = q.filter(ProdEntry.product_size_id == product_size_id)
    if production_type:
        q = q.filter(ProdEntry.production_type == production_type)
    if customer_name:
        q = q.filter(ProdEntry.customer_name.ilike(f"%{customer_name.strip()}%"))
    if po_number:
        q = q.filter(ProdEntry.po_number.ilike(f"%{po_number.strip()}%"))
    return q


def build_production_report(
    report_type: str,
    db: Session,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    machine_id: Optional[int] = None,
    employee_id: Optional[int] = None,
    shift_id: Optional[int] = None,
    product_size_id: Optional[int] = None,
    production_type: Optional[str] = None,
    customer_name: Optional[str] = None,
    po_number: Optional[str] = None,
) -> dict[str, Any]:
    rt = report_type.strip().lower()

    if rt == "daily":
        entries = _apply_entry_filters(
            db.query(ProdEntry), date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
        ).order_by(ProdEntry.production_date.desc(), ProdEntry.id.desc()).all()
        return {
            "title": "Daily Production Report",
            "columns": ["Date", "Entry No", "Stage", "Machine", "Shift", "Size", "Type", "PO No", "Processed", "Accepted", "Rejected", "Wastage (KG)", "Operator"],
            "rows": [
                [
                    str(e.production_date), e.entry_number, e.stage.upper(), e.machine_name, e.shift_name,
                    e.coupler_size, e.production_type, e.po_number or "—", e.processed_qty, e.accepted_qty,
                    e.rejected_qty, e.wastage_kg, e.operator_name or "—",
                ]
                for e in entries
            ],
        }

    if rt == "machine":
        entries = _apply_entry_filters(
            db.query(ProdEntry), date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
        ).all()
        agg: dict[str, dict] = {}
        for e in entries:
            b = agg.setdefault(e.machine_name, {"machine": e.machine_name, "entries": 0, "processed": 0.0, "accepted": 0.0, "rejected": 0.0, "wastage": 0.0})
            b["entries"] += 1
            b["processed"] += float(e.processed_qty or 0)
            b["accepted"] += float(e.accepted_qty or 0)
            b["rejected"] += float(e.rejected_qty or 0)
            b["wastage"] += float(e.wastage_kg or 0)
        return {
            "title": "Machine-wise Production Report",
            "columns": ["Machine Name", "Total Entries", "Processed Qty", "Accepted Qty", "Rejected Qty", "Wastage (KG)"],
            "rows": [[v["machine"], v["entries"], v["processed"], v["accepted"], v["rejected"], v["wastage"]] for v in agg.values()],
        }

    if rt == "employee":
        entries = _apply_entry_filters(
            db.query(ProdEntry), date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
        ).all()
        agg: dict[str, dict] = {}
        for e in entries:
            emp = e.operator_name or "Unassigned"
            b = agg.setdefault(emp, {"emp": emp, "entries": 0, "processed": 0.0, "accepted": 0.0, "rejected": 0.0})
            b["entries"] += 1
            b["processed"] += float(e.processed_qty or 0)
            b["accepted"] += float(e.accepted_qty or 0)
            b["rejected"] += float(e.rejected_qty or 0)
        return {
            "title": "Employee-wise Production Report",
            "columns": ["Employee Name", "Total Entries", "Processed Qty", "Accepted Qty", "Rejected Qty"],
            "rows": [[v["emp"], v["entries"], v["processed"], v["accepted"], v["rejected"]] for v in agg.values()],
        }

    if rt == "shift":
        entries = _apply_entry_filters(
            db.query(ProdEntry), date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
        ).all()
        agg: dict[str, dict] = {}
        for e in entries:
            b = agg.setdefault(e.shift_name, {"shift": e.shift_name, "entries": 0, "processed": 0.0, "accepted": 0.0, "rejected": 0.0})
            b["entries"] += 1
            b["processed"] += float(e.processed_qty or 0)
            b["accepted"] += float(e.accepted_qty or 0)
            b["rejected"] += float(e.rejected_qty or 0)
        return {
            "title": "Shift-wise Production Report",
            "columns": ["Shift Name", "Total Entries", "Processed Qty", "Accepted Qty", "Rejected Qty"],
            "rows": [[v["shift"], v["entries"], v["processed"], v["accepted"], v["rejected"]] for v in agg.values()],
        }

    if rt == "size":
        entries = _apply_entry_filters(
            db.query(ProdEntry), date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
        ).all()
        agg: dict[str, dict] = {}
        for e in entries:
            b = agg.setdefault(e.coupler_size, {"size": e.coupler_size, "cutting": 0.0, "drilling": 0.0, "cnc": 0.0, "punching": 0.0, "rejected": 0.0})
            b[e.stage] = b.get(e.stage, 0.0) + float(e.accepted_qty or 0)
            b["rejected"] += float(e.rejected_qty or 0)
        return {
            "title": "Size-wise Production Report",
            "columns": ["Coupler Size", "Cutting Accepted", "Drilling Accepted", "CNC Accepted", "Punching Accepted", "Total Rejected"],
            "rows": [[v["size"], v["cutting"], v["drilling"], v["cnc"], v["punching"], v["rejected"]] for v in agg.values()],
        }

    if rt == "customer_order":
        q = db.query(ProdPlan).filter(ProdPlan.production_type == "customer_order")
        if product_size_id:
            q = q.filter(ProdPlan.product_size_id == product_size_id)
        if customer_name:
            q = q.filter(ProdPlan.customer_name.ilike(f"%{customer_name.strip()}%"))
        if po_number:
            q = q.filter(ProdPlan.po_number.ilike(f"%{po_number.strip()}%"))
        plans = q.order_by(ProdPlan.id.desc()).all()
        return {
            "title": "Customer Order-wise Production Report",
            "columns": ["Plan No", "Customer Name", "PO Number", "Product", "Size", "Required Qty", "Produced Qty", "Packed Qty", "Pending Qty", "Delivery Date", "Status"],
            "rows": [
                [
                    p.plan_number, p.customer_name or "—", p.po_number or "—", p.product_name, p.coupler_size,
                    p.target_quantity, p.produced_quantity, p.packed_quantity,
                    max(0.0, float(p.target_quantity or 0) - float(p.packed_quantity or 0)),
                    str(p.delivery_date) if p.delivery_date else "—", p.status,
                ]
                for p in plans
            ],
        }

    if rt == "stock":
        q = db.query(ProdStageStock)
        if product_size_id:
            q = q.filter(ProdStageStock.product_size_id == product_size_id)
        rows = q.order_by(ProdStageStock.coupler_size, ProdStageStock.stage).all()
        return {
            "title": "Stock-wise Production Report",
            "columns": ["Coupler Size", "Stage", "Opening Qty", "Received Qty", "Processed Qty", "Accepted Qty", "Rejected Qty", "Pending / Closing Qty"],
            "rows": [
                [r.coupler_size, r.stage, r.opening_qty, r.received_qty, r.processed_qty, r.accepted_qty, r.rejected_qty, r.pending_qty]
                for r in rows
            ],
        }

    if rt == "raw_material":
        q = db.query(ProdRawMaterialBatch)
        if date_from:
            q = q.filter(ProdRawMaterialBatch.received_date >= date_from)
        if date_to:
            q = q.filter(ProdRawMaterialBatch.received_date <= date_to)
        batches = q.order_by(ProdRawMaterialBatch.received_date.desc()).all()
        return {
            "title": "Raw Material Consumption Report",
            "columns": ["Batch No", "Material", "Grade", "Dia", "Received Date", "Total (Nos)", "Total (KG)", "Consumed (Nos)", "Consumed (KG)", "Wastage (KG)", "Available (Nos)", "Available (KG)", "Status"],
            "rows": [
                [
                    b.batch_number, b.material_name, b.material_grade or "—", b.rod_diameter, str(b.received_date),
                    b.total_rods_nos, b.total_weight_kg, b.consumed_rods_nos, b.consumed_weight_kg,
                    b.wastage_kg, b.available_rods_nos, b.available_weight_kg, b.status,
                ]
                for b in batches
            ],
        }

    if rt == "rejection":
        q = db.query(ProdRejection)
        if date_from:
            q = q.filter(ProdRejection.rejection_date >= date_from)
        if date_to:
            q = q.filter(ProdRejection.rejection_date <= date_to)
        if machine_id:
            q = q.filter(ProdRejection.machine_id == machine_id)
        if product_size_id:
            q = q.filter(ProdRejection.product_size_id == product_size_id)
        rows = q.order_by(ProdRejection.rejection_date.desc()).all()
        return {
            "title": "Rejection Report",
            "columns": ["Date", "Stage", "Machine", "Size", "Batch No", "Rejected Qty", "Defect Reason", "Employee", "Shift", "Rework Status"],
            "rows": [
                [str(r.rejection_date), r.stage, r.machine_name or "—", r.coupler_size, r.batch_number or "—", r.rejected_qty, r.defect_reason, r.employee_name or "—", r.shift_name or "—", r.rework_status]
                for r in rows
            ],
        }

    if rt == "wastage":
        entries = _apply_entry_filters(
            db.query(ProdEntry).filter(ProdEntry.wastage_kg > 0),
            date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number,
        ).order_by(ProdEntry.production_date.desc()).all()
        return {
            "title": "Wastage Report",
            "columns": ["Date", "Entry No", "Machine", "Shift", "Size", "Batch No", "Rod Weight (KG)", "Wastage (KG)", "Operator"],
            "rows": [
                [str(e.production_date), e.entry_number, e.machine_name, e.shift_name, e.coupler_size, e.batch_number or "—", e.rod_weight_kg, e.wastage_kg, e.operator_name or "—"]
                for e in entries
            ],
        }

    if rt == "quality":
        q = db.query(ProdQualityInspection)
        if date_from:
            q = q.filter(ProdQualityInspection.inspection_date >= date_from)
        if date_to:
            q = q.filter(ProdQualityInspection.inspection_date <= date_to)
        if machine_id:
            q = q.filter(ProdQualityInspection.machine_id == machine_id)
        if shift_id:
            q = q.filter(ProdQualityInspection.shift_id == shift_id)
        if product_size_id:
            q = q.filter(ProdQualityInspection.product_size_id == product_size_id)
        rows = q.order_by(ProdQualityInspection.inspection_date.desc()).all()
        return {
            "title": "Quality Inspection Report",
            "columns": ["Date", "Inspection No", "Shift", "Size", "Machine", "Received", "Accepted", "Rejected", "Defect Type", "Actual Size", "Required Size", "Inspector"],
            "rows": [
                [str(r.inspection_date), r.inspection_number, r.shift_name, r.coupler_size, r.machine_name or "—", r.received_qty, r.accepted_qty, r.rejected_qty, r.defect_type or "—", r.actual_size or "—", r.required_size or "—", r.inspector_name or "—"]
                for r in rows
            ],
        }

    if rt == "packing":
        q = db.query(ProdPacking)
        if date_from:
            q = q.filter(ProdPacking.packing_date >= date_from)
        if date_to:
            q = q.filter(ProdPacking.packing_date <= date_to)
        if product_size_id:
            q = q.filter(ProdPacking.product_size_id == product_size_id)
        if production_type:
            q = q.filter(ProdPacking.production_type == production_type)
        if customer_name:
            q = q.filter(ProdPacking.customer_name.ilike(f"%{customer_name.strip()}%"))
        if po_number:
            q = q.filter(ProdPacking.po_number.ilike(f"%{po_number.strip()}%"))
        rows = q.order_by(ProdPacking.packing_date.desc()).all()
        return {
            "title": "Packing Report",
            "columns": ["Date", "Packing No", "Type", "Customer", "PO No", "Product", "Size", "Packed Qty", "Rejected Qty", "Boxes", "Pcs/Box", "Packing Type", "Employee"],
            "rows": [
                [str(p.packing_date), p.packing_number, p.production_type, p.customer_name or "—", p.po_number or "—", p.product_name, p.coupler_size, p.packed_qty, p.rejected_qty, p.box_quantity, p.pieces_per_box, p.packing_type, p.employee_name or "—"]
                for p in rows
            ],
        }

    if rt == "downtime":
        q = db.query(ProdMachineDowntime)
        if date_from:
            q = q.filter(ProdMachineDowntime.downtime_date >= date_from)
        if date_to:
            q = q.filter(ProdMachineDowntime.downtime_date <= date_to)
        if machine_id:
            q = q.filter(ProdMachineDowntime.machine_id == machine_id)
        if shift_id:
            q = q.filter(ProdMachineDowntime.shift_id == shift_id)
        rows = q.order_by(ProdMachineDowntime.downtime_date.desc()).all()
        return {
            "title": "Machine Downtime Report",
            "columns": ["Date", "Machine", "Shift", "Start Time", "End Time", "Downtime (Min)", "Reason", "Maintenance Work", "Responsible Person"],
            "rows": [
                [str(d.downtime_date), d.machine_name, d.shift_name or "—", d.start_time, d.end_time, d.total_downtime_minutes, d.breakdown_reason, d.maintenance_work or "—", d.responsible_person or "—"]
                for d in rows
            ],
        }

    if rt == "finished_goods":
        q = db.query(ProdStageStock).filter(ProdStageStock.stage == "finished_goods")
        if product_size_id:
            q = q.filter(ProdStageStock.product_size_id == product_size_id)
        rows = q.order_by(ProdStageStock.coupler_size).all()
        return {
            "title": "Finished Goods Report",
            "columns": ["Coupler Size", "Total Received (Packed)", "Available Finished Goods Stock"],
            "rows": [[r.coupler_size, r.received_qty, r.pending_qty] for r in rows],
        }

    raise HTTPException(status_code=404, detail=f"Unknown report type '{report_type}'.")


@router.get("/{report_type}")
def get_production_report(
    report_type: str,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    machine_id: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    shift_id: Optional[int] = Query(default=None),
    product_size_id: Optional[int] = Query(default=None),
    production_type: Optional[str] = Query(default=None),
    customer_name: Optional[str] = Query(default=None),
    po_number: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return build_production_report(
        report_type, db, date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
    )


@router.get("/{report_type}/export/excel")
def export_production_report_excel(
    report_type: str,
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    machine_id: Optional[int] = Query(default=None),
    employee_id: Optional[int] = Query(default=None),
    shift_id: Optional[int] = Query(default=None),
    product_size_id: Optional[int] = Query(default=None),
    production_type: Optional[str] = Query(default=None),
    customer_name: Optional[str] = Query(default=None),
    po_number: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    report = build_production_report(
        report_type, db, date_from, date_to, machine_id, employee_id, shift_id, product_size_id, production_type, customer_name, po_number
    )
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

    return make_excel_response(wb, f"production_{report_type}_report.xlsx")
