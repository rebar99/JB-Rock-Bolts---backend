import re
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session, joinedload
from typing import Optional
from datetime import datetime
from app.database import get_db
from app.models.models import Record, PurchaseOrder, Sale, SaleItem, POLineItem, SaleDispatch, WorkOrder, CreditNote
from app.schemas.reports import (
    ReportOut, ReportRow, FulfillmentReportOut, FulfillmentReportRow,
    PendingPOReportOut, PendingPORow, POFulfillmentSummaryOut, DispatchHistoryRow,
    OverviewReportOut, OverviewSummary, OverviewRow, OverviewProductSummary, OverviewSizeBreakdown,
    ProductPendingOut, ProductPendingSummary, ProductPendingRow, ClientPendingDetail, POPendingDetail,
)
from app.schemas.purchase_order import PurchaseOrderOut
from app.routers.upload_helpers import (
    read_upload_bytes, parse_import_file, make_excel_response, style_header_row,
)
from app.utils.helpers import (
    compute_sale_taxable_and_gst, compute_sale_grand_total, compute_line_taxable_and_gst,
    parse_item_type_and_size, normalize_client_name, normalize_project_name,
    dedupe_names_by_normalized_key,
)

router = APIRouter(prefix="/api/reports", tags=["Reports"])


# ── Overview Report (live product-wise pending dashboard) ────────────────────

@router.get("/overview", response_model=OverviewReportOut)
def get_overview_report(db: Session = Depends(get_db)):
    """Live snapshot of Ordered/Dispatched/Pending quantity across every
    Purchase Order and Work Order line item. Product Type and Dia/Pipe Size
    are not stored columns anywhere — they're derived on the fly from the
    free-typed item name via parse_item_type_and_size(), so a brand-new
    product name automatically gets its own group with no code change.

    No caching, no stored aggregate: every number here is summed straight
    from POLineItem.quantity/delivered_quantity and WOLineItem.quantity/
    completed_quantity on every request — the same live columns the PO/WO
    Report tabs already read — so this always reflects the current DB state.
    """
    pos = db.query(PurchaseOrder).options(joinedload(PurchaseOrder.line_items)).filter(PurchaseOrder.is_deleted == False).all()
    wos = db.query(WorkOrder).options(joinedload(WorkOrder.line_items)).filter(WorkOrder.is_deleted == False).all()

    rows: list[OverviewRow] = []

    for po in pos:
        for li in po.line_items:
            ordered = round(float(li.quantity or 0), 10)
            dispatched = round(float(li.delivered_quantity or 0), 10)
            pending = round(max(0.0, ordered - dispatched), 10)
            product_type, size, size_label = parse_item_type_and_size(li.item)
            rows.append(OverviewRow(
                source="PO",
                order_no=po.po_number,
                client_name=po.client_name,
                client_key=normalize_client_name(po.client_name) or (po.client_name or ""),
                project=po.project,
                product_type=product_type,
                item=li.item,
                uom=li.uom or "Nos",
                ordered_qty=ordered,
                dispatched_qty=dispatched,
                pending_qty=pending,
                size=size,
                size_label=size_label,
            ))

    for wo in wos:
        for li in wo.line_items:
            ordered = round(float(li.quantity or 0), 10)
            dispatched = round(float(li.completed_quantity or 0), 10)
            pending = round(max(0.0, ordered - dispatched), 10)
            product_type, size, size_label = parse_item_type_and_size(li.item)
            rows.append(OverviewRow(
                source="WO",
                order_no=wo.wo_number,
                client_name=wo.client_name,
                client_key=normalize_client_name(wo.client_name) or (wo.client_name or ""),
                project=wo.project,
                product_type=product_type,
                item=li.item,
                uom=li.uom or "Nos",
                ordered_qty=ordered,
                dispatched_qty=dispatched,
                pending_qty=pending,
                size=size,
                size_label=size_label,
            ))

    # Dynamic per-product-type summary — drives the Expand-1 size/dia
    # breakdown, grouped purely by whatever product_type strings were
    # derived above, so a new product automatically gets its own group
    # with no code change.
    product_totals: dict = {}
    size_totals: dict = {}  # (product_type, size) -> {..., "size_label": ...}
    for r in rows:
        pt = product_totals.setdefault(r.product_type, {"ordered": 0.0, "dispatched": 0.0, "pending": 0.0})
        pt["ordered"] += r.ordered_qty
        pt["dispatched"] += r.dispatched_qty
        pt["pending"] += r.pending_qty

    for po in pos:
        for li in po.line_items:
            product_type, size, size_label = parse_item_type_and_size(li.item)
            if size is None:
                continue
            ordered = round(float(li.quantity or 0), 10)
            dispatched = round(float(li.delivered_quantity or 0), 10)
            k = (product_type, size)
            st = size_totals.setdefault(k, {"ordered": 0.0, "dispatched": 0.0, "size_label": size_label})
            st["ordered"] += ordered
            st["dispatched"] += dispatched
    for wo in wos:
        for li in wo.line_items:
            product_type, size, size_label = parse_item_type_and_size(li.item)
            if size is None:
                continue
            ordered = round(float(li.quantity or 0), 10)
            dispatched = round(float(li.completed_quantity or 0), 10)
            k = (product_type, size)
            st = size_totals.setdefault(k, {"ordered": 0.0, "dispatched": 0.0, "size_label": size_label})
            st["ordered"] += ordered
            st["dispatched"] += dispatched

    def _size_sort_key(size: str):
        m = re.search(r"(\d+(?:\.\d+)?)", size)
        return float(m.group(1)) if m else 0.0

    products: list[OverviewProductSummary] = []
    for product_type, totals in sorted(product_totals.items(), key=lambda kv: kv[0]):
        breakdown = []
        for (pt, size), st in size_totals.items():
            if pt != product_type:
                continue
            ord_q = round(st["ordered"], 10)
            disp_q = round(st["dispatched"], 10)
            breakdown.append(OverviewSizeBreakdown(
                size=size,
                size_label=st["size_label"],
                ordered_qty=ord_q,
                dispatched_qty=disp_q,
                pending_qty=round(max(0.0, ord_q - disp_q), 10),
            ))
        breakdown.sort(key=lambda b: _size_sort_key(b.size))
        products.append(OverviewProductSummary(
            product_type=product_type,
            ordered_qty=round(totals["ordered"], 10),
            dispatched_qty=round(totals["dispatched"], 10),
            pending_qty=round(max(0.0, totals["pending"]), 10),
            size_breakdown=breakdown,
        ))

    total_clients = len({
        n for n in (normalize_client_name(po.client_name) for po in pos) if n
    } | {
        n for n in (normalize_client_name(wo.client_name) for wo in wos) if n
    })
    total_active_pos = sum(1 for po in pos if not po.short_closed and po.delivery_status != "Delivered")
    total_active_wos = sum(1 for wo in wos if wo.status not in ("Completed", "Closed", "Cancelled"))

    summary = OverviewSummary(
        total_ordered_qty=round(sum(r.ordered_qty for r in rows), 10),
        total_dispatched_qty=round(sum(r.dispatched_qty for r in rows), 10),
        total_pending_qty=round(sum(r.pending_qty for r in rows), 10),
        total_clients=total_clients,
        total_active_pos=total_active_pos,
        total_active_wos=total_active_wos,
        products=products,
    )

    rows.sort(key=lambda r: (r.client_name or "", r.product_type or "", r.item or ""))

    # Distinct project names per client, deduped the same way the PO/WO
    # project dropdown is (so "2952 Kochi Elevated Metro" and a jammed
    # "2952KochiElevatedMetro" typo collapse into one) — drives the
    # click-a-project step in the Overview client expand when a client has
    # 2+ projects on record. Split by PO vs WO (not one combined dict) so
    # the Work Order Overview never lists a project that only ever showed
    # up on that client's Purchase Orders, and vice versa.
    def _client_projects_for(source: str) -> dict:
        raw: dict = {}
        for r in rows:
            if r.source == source and r.project and r.project.strip():
                raw.setdefault(r.client_key, []).append(r.project.strip())
        return {
            client_key: dedupe_names_by_normalized_key(names, normalize_project_name)
            for client_key, names in raw.items()
        }

    client_projects = {
        "PO": _client_projects_for("PO"),
        "WO": _client_projects_for("WO"),
    }

    return OverviewReportOut(
        generated_at=datetime.utcnow(),
        summary=summary,
        rows=rows,
        client_projects=client_projects,
    )


# ── Product-wise Pending Analysis Report ─────────────────────────────────────

@router.get("/product-pending", response_model=ProductPendingOut)
def get_product_pending_report(
    client: str = Query("all"),
    project: str = Query("all"),
    product: str = Query("all"),
    po_status: str = Query("Pending"),
    db: Session = Depends(get_db)
):
    from app.models.models import ItemMasterItem
    from app.utils.helpers import parse_item_type_and_size, dedupe_names_by_normalized_key, normalize_project_name
    
    master_items_query = db.query(ItemMasterItem.name).all()
    master_names = sorted([m[0] for m in master_items_query if m[0]], key=len, reverse=True)
    
    def get_category_for_report(item_text):
        item_lower = (item_text or "").strip().lower()
        for name in master_names:
            if item_lower.startswith(name.lower()):
                return name
        keyword_map = {
            "micro piling": "JB 15 Micro pilling Tubes",
            "micro pilling": "JB 15 Micro pilling Tubes",
            "dcp anchor": "JB 10 DCP Anchors",
            "anchor bolt": "JB 10 DCP Anchors",
            "dome nut": "JB 10 DCP Anchors",
            "doom nut": "JB 10 DCP Anchors",
            "casing pipe": "JB 15 MS Casing Pipe",
            "ms pipe": "JB 15 MS Casing Pipe",
            "seamless carbon steel pipe": "JB 15 MS Casing Pipe",
            "umbrella pipe": "JB 15 Umbrella Pipe/PipeRoofing",
            "pipe roofing": "JB 15 Umbrella Pipe/PipeRoofing",
            "bearing plate": "JB 16 Bearing Plates",
            "soil nail": "JB 16 Slope Protection",
            "wiremesh": "JB 17 Galvanised Wiremesh",
            "wire mesh": "JB 17 Galvanised Wiremesh",
            "coupler": "JB 19 REBAR COUPLERS",
            "sda": "JB 17 Fully Threaded Bar",
            "button bit": "JB 17 Fully Threaded Bar",
            "bits": "JB 17 Fully Threaded Bar",
        }
        for keyword, mapped_name in keyword_map.items():
            if keyword in item_lower:
                return mapped_name
        return "Uncategorized"
        
    # Delivered payment follows the value saved on actual Sales invoices,
    # rather than the PO's original rate. Thus an intentionally zero-rated
    # invoice remains zero here too. Sale items are linked to PO line items,
    # so multiple invoices for one PO line are summed exactly once.
    invoiced_value_by_line_id = {}
    invoice_items = (
        db.query(SaleItem.line_item_id, SaleItem.quantity, SaleItem.unit_price)
        .join(Sale, Sale.id == SaleItem.sale_id)
        .filter(
            Sale.is_deleted == False,
            SaleItem.line_item_id.isnot(None),
        )
        .all()
    )
    for line_item_id, quantity, unit_price in invoice_items:
        invoiced_value_by_line_id[line_item_id] = (
            invoiced_value_by_line_id.get(line_item_id, 0.0)
            + float(quantity or 0) * float(unit_price or 0)
        )

    pos = db.query(PurchaseOrder).options(joinedload(PurchaseOrder.line_items)).filter(PurchaseOrder.is_deleted == False).all()

    raw_items = []
    distinct_clients = set()
    distinct_products = set()
    client_projects_map = {}

    for po in pos:
        po_out = PurchaseOrderOut.model_validate(po)
        is_active = True
        if po_status == "Pending":
            is_active = not po.short_closed and (po_out.delivered_quantity < po_out.total_quantity)
        elif po_status == "Completed":
            is_active = po.short_closed or (po_out.delivered_quantity >= po_out.total_quantity)
        
        if not is_active:
            continue
            
        po_date_str = po.po_date.strftime("%d-%m-%Y") if po.po_date else None
        
        for li in po.line_items:
            ordered = round(float(li.quantity or 0), 10)
            dispatched = round(float(li.delivered_quantity or 0), 10)
            
            if po.short_closed:
                pending = 0.0
            else:
                pending = round(ordered - dispatched, 10)
                
            rate = round(float(li.unit_price or 0), 10)
            pending_value = round(pending * rate, 10)
            delivered_value = round(invoiced_value_by_line_id.get(li.id, 0.0), 10)
            
            # Filter items based on active status
            if po_status == "Pending" and pending <= 0:
                continue
            if po_status == "Completed" and pending > 0:
                continue
                
            raw_item = li.item.strip() if li.item else "Uncategorized"
            base_cat = get_category_for_report(raw_item)
            _, size_val, _ = parse_item_type_and_size(raw_item)
            
            product_label = raw_item
                
            client_key = normalize_client_name(po.client_name) or (po.client_name or "")
            project_name = (po.project or "").strip()
            
            if po.client_name:
                distinct_clients.add(po.client_name)
                if project_name:
                    client_projects_map.setdefault(po.client_name, set()).add(project_name)
            distinct_products.add(product_label)
            
            if client != "all" and normalize_client_name(po.client_name) != normalize_client_name(client):
                continue
            if project != "all" and normalize_project_name(project_name) != normalize_project_name(project):
                continue
            if product != "all" and product_label.lower() != product.lower():
                continue

                
            raw_items.append({
                "product_label": product_label,
                "category": base_cat,
                "client_name": po.client_name,
                "client_key": client_key,
                "po_number": po.po_number,
                "po_date": po_date_str,
                "project_name": po.project,
                "ordered_qty": ordered,
                "dispatched_qty": dispatched,
                "pending_qty": pending,
                "rate": rate,
                "delivered_value": delivered_value,
                "pending_value": pending_value
            })

    products_map = {}
    for item in raw_items:
        pl = item["product_label"]
        ck = item["client_key"]
        cn = item["client_name"]
        
        p_entry = products_map.setdefault(pl, {
            "product_label": pl,
            "category": item["category"],
            "total_ordered_qty": 0.0,
            "total_dispatched_qty": 0.0,
            "pending_qty": 0.0,
            "delivered_value": 0.0,
            "pending_value": 0.0,
            "clients": {}
        })
        
        p_entry["total_ordered_qty"] += item["ordered_qty"]
        p_entry["total_dispatched_qty"] += item["dispatched_qty"]
        p_entry["pending_qty"] += item["pending_qty"]
        p_entry["delivered_value"] += item["delivered_value"]
        p_entry["pending_value"] += item["pending_value"]
        
        c_entry = p_entry["clients"].setdefault(ck, {
            "client_name": cn,
            "client_key": ck,
            "total_ordered_qty": 0.0,
            "total_dispatched_qty": 0.0,
            "pending_qty": 0.0,
            "delivered_value": 0.0,
            "pending_value": 0.0,
            "pos_dict": {}
        })
        
        c_entry["total_ordered_qty"] += item["ordered_qty"]
        c_entry["total_dispatched_qty"] += item["dispatched_qty"]
        c_entry["pending_qty"] += item["pending_qty"]
        c_entry["delivered_value"] += item["delivered_value"]
        c_entry["pending_value"] += item["pending_value"]
        
        pon = item["po_number"]
        po_entry = c_entry["pos_dict"].setdefault(pon, {
            "po_number": pon,
            "po_date": item["po_date"],
            "project_name": item["project_name"],
            "ordered_qty": 0.0,
            "dispatched_qty": 0.0,
            "pending_qty": 0.0,
            "delivered_value": 0.0,
            "pending_value": 0.0,
            "rates": []
        })
        
        po_entry["ordered_qty"] += item["ordered_qty"]
        po_entry["dispatched_qty"] += item["dispatched_qty"]
        po_entry["pending_qty"] += item["pending_qty"]
        po_entry["delivered_value"] += item["delivered_value"]
        po_entry["pending_value"] += item["pending_value"]
        po_entry["rates"].append(item["rate"])

    products_list = []
    total_pending_qty = 0.0
    total_pending_value = 0.0
    total_delivered_value = 0.0
    active_client_keys = set()
    active_products = set()
    
    for pl, p_data in products_map.items():
        clients_list = []
        for ck, c_data in p_data["clients"].items():
            c_data["total_ordered_qty"] = round(c_data["total_ordered_qty"], 10)
            c_data["total_dispatched_qty"] = round(c_data["total_dispatched_qty"], 10)
            c_data["pending_qty"] = round(c_data["pending_qty"], 10)
            c_data["delivered_value"] = round(c_data["delivered_value"], 2)
            c_data["pending_value"] = round(c_data["pending_value"], 2)
            
            pos_list = []
            for pon, po_row in c_data["pos_dict"].items():
                po_row["ordered_qty"] = round(po_row["ordered_qty"], 10)
                po_row["dispatched_qty"] = round(po_row["dispatched_qty"], 10)
                po_row["pending_qty"] = round(po_row["pending_qty"], 10)
                po_row["delivered_value"] = round(po_row["delivered_value"], 2)
                po_row["pending_value"] = round(po_row["pending_value"], 2)
                
                # Calculate weighted average rate
                rates = po_row["rates"]
                pending_qty = po_row["pending_qty"]
                pending_value = po_row["pending_value"]
                
                if pending_qty > 0:
                    rate = pending_value / pending_qty
                elif len(rates) > 0:
                    rate = sum(rates) / len(rates)
                else:
                    rate = 0.0
                
                po_row["rate"] = round(rate, 2)
                del po_row["rates"]
                pos_list.append(po_row)
                
            c_data["pos"] = pos_list
            del c_data["pos_dict"]
            clients_list.append(c_data)
            
            if po_status == "Pending" and c_data["pending_qty"] > 0:
                active_client_keys.add(ck)
            elif po_status != "Pending" and c_data["total_ordered_qty"] > 0:
                active_client_keys.add(ck)
                
        p_data["clients"] = clients_list
        p_data["client_count"] = len(clients_list)
        p_data["total_ordered_qty"] = round(p_data["total_ordered_qty"], 10)
        p_data["total_dispatched_qty"] = round(p_data["total_dispatched_qty"], 10)
        p_data["pending_qty"] = round(p_data["pending_qty"], 10)
        p_data["delivered_value"] = round(p_data["delivered_value"], 2)
        p_data["pending_value"] = round(p_data["pending_value"], 2)
        
        products_list.append(p_data)
        
        if po_status == "Pending" and p_data["pending_qty"] > 0:
            active_products.add(pl)
        elif po_status != "Pending" and p_data["total_ordered_qty"] > 0:
            active_products.add(pl)
            
        total_pending_qty += p_data["pending_qty"]
        total_pending_value += p_data["pending_value"]
        total_delivered_value += p_data["delivered_value"]

    client_names_sorted = sorted(list(distinct_clients), key=lambda x: x.lower())
    product_labels_sorted = sorted(list(distinct_products), key=lambda x: x.lower())
    
    summary = ProductPendingSummary(
        total_pending_qty=round(total_pending_qty, 10),
        total_pending_value=round(total_pending_value, 2),
        total_delivered_value=round(total_delivered_value, 2),
        total_products=len(active_products),
        total_clients=len(active_client_keys)
    )
    
    products_list.sort(key=lambda x: x["product_label"].lower())
    
    # Process client_projects_map to deduplicate projects
    client_projects = {
        client_name: dedupe_names_by_normalized_key(list(projects), normalize_project_name)
        for client_name, projects in client_projects_map.items()
    }

    return ProductPendingOut(
        summary=summary,
        products=products_list,
        client_names=client_names_sorted,
        product_labels=product_labels_sorted,
        client_projects=client_projects
    )


@router.get("/product-pending/export")
def export_product_pending_report(
    client: str = Query("all"),
    project: str = Query("all"),
    product: str = Query("all"),
    po_status: str = Query("Pending"),
    db: Session = Depends(get_db)
):
    data = get_product_pending_report(client=client, project=project, product=product, po_status=po_status, db=db)
    
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)  # drop the default empty sheet
    
    # Sheet 1: Product Summary
    ws1 = wb.create_sheet("Product Summary")
    headers1 = ["Product / Diameter", "Total Ordered Qty", "Total Dispatched Qty", "Pending Qty", "Delivered Payment (Without GST) (₹)", "Pending Value (Without GST) (₹)", "Clients Count"]
    ws1.append(headers1)
    style_header_row(ws1, len(headers1))
    for p in data.products:
        ws1.append([p.product_label, p.total_ordered_qty, p.total_dispatched_qty, p.pending_qty, p.delivered_value, p.pending_value, p.client_count])
    # Add a Total row
    ws1.append([])
    ws1.append(["TOTAL", 
                sum(p.total_ordered_qty for p in data.products),
                sum(p.total_dispatched_qty for p in data.products),
                sum(p.pending_qty for p in data.products),
                sum(p.delivered_value for p in data.products),
                sum(p.pending_value for p in data.products),
                ""])
                
    # Sheet 2: Client Details
    ws2 = wb.create_sheet("Client Details")
    headers2 = ["Product / Diameter", "Client Name", "Total Ordered Qty", "Total Dispatched Qty", "Pending Qty", "Delivered Payment (Without GST) (₹)", "Pending Value (Without GST) (₹)"]
    ws2.append(headers2)
    style_header_row(ws2, len(headers2))
    for p in data.products:
        for c in p.clients:
            ws2.append([p.product_label, c.client_name, c.total_ordered_qty, c.total_dispatched_qty, c.pending_qty, c.delivered_value, c.pending_value])
            
    # Sheet 3: PO Details
    ws3 = wb.create_sheet("PO Details")
    headers3 = ["Product / Diameter", "Client Name", "PO No", "PO Date", "Total Ordered Qty", "Dispatched Qty", "Pending Qty", "Rate (₹)", "Delivered Payment (Without GST) (₹)", "Pending Value (Without GST) (₹)"]
    ws3.append(headers3)
    style_header_row(ws3, len(headers3))
    for p in data.products:
        for c in p.clients:
            for po in c.pos:
                ws3.append([p.product_label, c.client_name, po.po_number, po.po_date or "—", po.ordered_qty, po.dispatched_qty, po.pending_qty, po.rate, po.delivered_value, po.pending_value])
                
    return make_excel_response(wb, f"product-wise-pending-analysis-{po_status.lower()}.xlsx")


# ── Sales Filter Options ───────────────────────────────────────────────────────

@router.get("/sales-filter-options")
def get_sales_filter_options(db: Session = Depends(get_db)):
    """Return distinct client names, item categories and projects for the PO Sales tab dropdowns."""
    from app.models.models import Sale, ItemMasterItem
    from app.utils.helpers import normalize_client_name, dedupe_names_by_normalized_key, normalize_project_name

    clients = (
        db.query(Sale.client_name)
        .filter(Sale.is_deleted == False, Sale.client_name.isnot(None), Sale.client_name != "")
        .all()
    )
    # ItemMasterItem has no is_deleted column — query all names directly
    products = (
        db.query(ItemMasterItem.name)
        .filter(ItemMasterItem.name.isnot(None))
        .order_by(ItemMasterItem.name)
        .all()
    )
    projects = (
        db.query(Sale.project)
        .filter(Sale.is_deleted == False, Sale.project.isnot(None), Sale.project != "")
        .all()
    )
    return {
        "clients": dedupe_names_by_normalized_key([r[0] for r in clients if r[0]], normalize_client_name),
        "products": [r[0] for r in products if r[0]],
        "projects": dedupe_names_by_normalized_key([r[0] for r in projects if r[0]], normalize_project_name),
    }


# ── Sales Report ──────────────────────────────────────────────────────────────

def _build_client_filter(column, client_param: Optional[str]):
    if not client_param or client_param.lower() == "all":
        return None
    names = [c.strip() for c in client_param.split("||") if c.strip()]
    if not names:
        return None
    from sqlalchemy import or_
    return or_(*[column.ilike(f"%{name}%") for name in names])


@router.get("", response_model=ReportOut)
def get_report(
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    product: Optional[str] = None,
    client: Optional[str] = None,
    project: Optional[str] = None,
    limit: int = 1000,
    db: Session = Depends(get_db),
):
    q = db.query(Sale).filter(Sale.is_deleted == False)
    if from_date:
        q = q.filter(Sale.created_at >= from_date)
    if to_date:
        from datetime import time
        to_date_end = datetime.combine(to_date.date(), time(23, 59, 59))
        q = q.filter(Sale.created_at <= to_date_end)
    if product:
        from app.models.models import SaleItem
        q = q.filter(Sale.items.any(SaleItem.item.ilike(f"%{product}%")))
    client_cond = _build_client_filter(Sale.client_name, client)
    if client_cond is not None:
        q = q.filter(client_cond)
    if project and project.lower() != "all":
        q = q.filter(Sale.project.ilike(f"%{project}%"))

    sales = q.options(
        joinedload(Sale.items),
        joinedload(Sale.purchase_order),
    ).order_by(Sale.created_at.desc()).limit(limit).all()

    # Belt-and-suspenders: guarantee every Sale contributes to the report
    # exactly once, regardless of how the query above is written.
    seen_ids = set()
    deduped_sales = []
    for s in sales:
        if s.id not in seen_ids:
            seen_ids.add(s.id)
            deduped_sales.append(s)
    sales = deduped_sales

    # total_revenue is accumulated below from the exact same row_price values
    # that populate `rows` — no separate SQL SUM query. That guarantees the
    # "Filtered Revenue" summary card (which reads this field) can never
    # disagree with the table footer (which sums rows.price on the frontend):
    # they are, byte-for-byte, sums of the same numbers.
    # Pre-fetch active CN totals per sale_id so each invoice row shows its
    # net amount (invoice amount minus credit notes issued against it).
    sale_ids = [s.id for s in sales]
    inv_to_sale_id = {
        (s.invoice_number or "").strip().lower(): s.id
        for s in sales
        if (s.invoice_number or "").strip()
    }
    cn_by_sale: dict[int, float] = {}
    cn_qty_by_sale: dict[int, float] = {}
    cn_nums_by_sale: dict[int, list[str]] = {}
    matched_unlinked_cn_ids: set[int] = set()
    if sale_ids:
        from sqlalchemy import or_ as _or, func as _func
        inv_keys = list(inv_to_sale_id.keys())
        cn_filter = [CreditNote.sale_id.in_(sale_ids)]
        if inv_keys:
            cn_filter.append(
                (CreditNote.sale_id.is_(None))
                & (_func.lower(_func.trim(CreditNote.invoice_number)).in_(inv_keys))
            )
        cn_records = (
            db.query(CreditNote)
            .options(joinedload(CreditNote.items))
            .filter(
                _or(*cn_filter),
                CreditNote.sale_type == "PO",
                CreditNote.is_deleted == False,
                CreditNote.status != "Cancelled",
            )
            .order_by(CreditNote.id.asc())
            .all()
        )
        for cn in cn_records:
            sid = cn.sale_id
            if not sid and cn.invoice_number:
                sid = inv_to_sale_id.get(cn.invoice_number.strip().lower())
                if sid:
                    matched_unlinked_cn_ids.add(cn.id)
            if not sid:
                continue
            cn_by_sale[sid] = cn_by_sale.get(sid, 0.0) + float(cn.total_amount or 0)
            cn_qty_by_sale[sid] = cn_qty_by_sale.get(sid, 0.0) + sum(
                abs(float(it.credit_qty or 0)) for it in (cn.items or [])
            )
            if cn.cn_number:
                cn_nums_by_sale.setdefault(sid, []).append(cn.cn_number)

    rows = []
    total_revenue = 0
    for s in sales:
        po = s.purchase_order
        dispatched_qty = round(sum(item.quantity for item in s.items), 10)
        credited_qty = round(cn_qty_by_sale.get(s.id, 0.0), 10)
        remaining_qty = round(max(0.0, dispatched_qty - credited_qty), 10)
        total_qty = round(float(po.total_qty if po else 0), 10)
        pending_qty = round(float(po.pending_quantity if po else 0), 10)

        # Fresh, independent GST calculation for this Sales record only:
        # Taxable Amount and GST Amount are derived straight from this sale's
        # own line items (quantity x unit_price, and x gst_rate/100) + any freight GST —
        # never from the stored Sale.subtotal/gst_amount aggregate columns. Grand
        # Total is then derived from these same numbers (+ freight), the
        # same formula used everywhere else Grand Total is shown, so the
        # Sales Report can never disagree with the Sales page over GST.
        taxable_amount, item_gst = compute_sale_taxable_and_gst(s.items)
        freight_gst = float(getattr(s, 'freight_gst_amount', 0.0) or 0.0)
        discounting_charges = float(getattr(s, 'discounting_charges', 0.0) or 0.0)
        discounting_gst = float(getattr(s, 'discounting_gst_amount', 0.0) or 0.0)
        total_gst = round(item_gst + freight_gst + discounting_gst, 2)
        gross_price = compute_sale_grand_total(taxable_amount, total_gst, float(s.freight or 0), discounting_charges)

        # Net price = invoice amount minus any active credit notes against it
        cn_amount = cn_by_sale.get(s.id, 0.0)
        row_price = max(0.0, gross_price - cn_amount)
        total_revenue += row_price

        rows.append(ReportRow(
            id=s.id,
            date=s.invoice_date.strftime("%d-%m-%Y") if getattr(s, 'invoice_date', None) else (s.created_at.strftime("%d-%m-%Y") if s.created_at else ""),
            client_name=s.client_name,
            product=s.items_display,
            location=s.project or "—",
            po_id=po.id if po else getattr(s, 'po_id', None),
            po_number=s.po_number,
            invoice_number=s.invoice_number,
            e_way_bill_no=s.e_way_bill_no,
            invoice_url=s.invoice_url,
            e_way_bill_url=s.e_way_bill_url,
            delivery_challan_url=s.delivery_challan_url,
            price=row_price,
            subtotal=taxable_amount,
            gst_amount=total_gst,
            freight=float(s.freight or 0),
            discounting_charges=discounting_charges,
            original_amount=gross_price,
            credit_note_amount=cn_amount,
            credit_note_numbers=", ".join(cn_nums_by_sale.get(s.id, [])) or None,
            payment_status=s.payment_status.value if hasattr(s.payment_status, 'value') else str(s.payment_status),
            delivery_status="Dispatched",
            payment_note=s.payment_note,
            dispatched_qty=dispatched_qty,
            credited_qty=credited_qty,
            remaining_qty=remaining_qty,
            total_qty=total_qty,
            pending_qty=pending_qty,
            uom=po.uom if po else "Nos",
        ))

    # total_revenue is now accumulated per-row (net of CN) — no separate
    # CN subtraction needed; the per-row deduction above covers all linked CNs.
    # Manual/unlinked CNs (no sale_id) are still subtracted below so the
    # summary total remains accurate for CNs entered against old invoices.
    cn_q = db.query(CreditNote).filter(
        CreditNote.sale_type == "PO", CreditNote.is_deleted == False,
        CreditNote.status != "Cancelled",
        CreditNote.sale_id.is_(None),  # only manual/unlinked CNs
    )
    if from_date:
        cn_q = cn_q.filter(CreditNote.cn_date >= from_date.date())
    if to_date:
        cn_q = cn_q.filter(CreditNote.cn_date <= to_date.date())
    cn_client_cond = _build_client_filter(CreditNote.client_name, client)
    if cn_client_cond is not None:
        cn_q = cn_q.filter(cn_client_cond)
    total_revenue -= sum(
        float(cn.total_amount or 0)
        for cn in cn_q.all()
        if cn.id not in matched_unlinked_cn_ids
    )

    record_count = len(sales)
    avg_order_value = total_revenue / record_count if record_count else 0

    return ReportOut(
        rows=rows,
        total_revenue=round(total_revenue, 2),
        record_count=record_count,
        avg_order_value=round(avg_order_value, 2),
    )


# ── Fulfillment Report ────────────────────────────────────────────────────────

@router.get("/fulfillment", response_model=FulfillmentReportOut)
def get_fulfillment_report(
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    client: Optional[str] = None,
    db: Session = Depends(get_db),
):
    q = db.query(PurchaseOrder).options(joinedload(PurchaseOrder.line_items)).filter(PurchaseOrder.is_deleted == False)
    if from_date:
        q = q.filter(PurchaseOrder.created_at >= from_date)
    if to_date:
        from datetime import time
        to_date_end = datetime.combine(to_date.date(), time(23, 59, 59))
        q = q.filter(PurchaseOrder.created_at <= to_date_end)
    if client and client.lower() != "all":
        q = q.filter(PurchaseOrder.client_name.ilike(f"%{client}%"))

    orders = q.order_by(PurchaseOrder.created_at.desc()).all()

    # Required/Delivered/Pending here are read from PurchaseOrderOut — the
    # exact same schema GET /api/purchase-orders uses to populate the
    # Purchase Orders table. This isn't "the same formula re-implemented":
    # it's the same computed_field code path, so there is no second place
    # these numbers could be calculated differently or drift out of sync.
    # Each PO is validated into PurchaseOrderOut exactly once (one row per
    # PurchaseOrder here, no JOIN to Sales/SaleItem that could duplicate it),
    # and PurchaseOrderOut.pending_quantity is itself total_quantity minus
    # delivered_quantity, so Required = Delivered + Pending holds for every
    # row — and therefore for the footer sums too.
    rows = []
    for o in orders:
        po_out = PurchaseOrderOut.model_validate(o)
        rows.append(FulfillmentReportRow(
            id=o.id,
            po_number=o.po_number,
            date=o.created_at.strftime("%d-%m-%Y") if o.created_at else "—",
            client_name=o.client_name,
            project=o.project or "—",
            item=o.items_display,
            total_required=po_out.total_quantity,
            delivered=po_out.delivered_quantity,
            pending=po_out.pending_quantity,
            uom=po_out.uom,
            remark=o.remark,
        ))

    return FulfillmentReportOut(rows=rows)


# ── Pending POs Report ────────────────────────────────────────────────────────

@router.get("/pending-pos", response_model=PendingPOReportOut)
def get_pending_pos_report(db: Session = Depends(get_db)):
    from app.models.models import DeliveryStatus

    all_pos = (
        db.query(PurchaseOrder)
        .options(
            joinedload(PurchaseOrder.line_items),
            joinedload(PurchaseOrder.sales).joinedload(Sale.items),
        )
        .order_by(PurchaseOrder.created_at.desc())
        .all()
    )
    pending_orders = [o for o in all_pos if o.delivery_status != DeliveryStatus.DELIVERED]

    rows = []
    total_subtotal = total_gst = total_value = total_pending_value = total_delivered_payment = 0

    for o in pending_orders:
        t_sub = float(o.subtotal or 0)
        t_gst = float(o.gst_amount or 0)
        t_total = float(o.grand_total or 0)

        total_subtotal += t_sub
        total_gst += t_gst
        total_value += t_total

        # Use line items for full precision (stored total_quantity Float may be rounded)
        if o.line_items:
            t_qty = sum(round(float(li.quantity or 0), 10) for li in o.line_items)
            d_qty = sum(round(float(li.delivered_quantity or 0), 10) for li in o.line_items)
        else:
            t_qty = float(o.total_qty or 0)
            d_qty = float(o.delivered_qty or 0)

        # Delivered payment = sum of actual invoiced amounts against this PO,
        # each Sale calculated fresh via the same shared helpers as the Sales
        # Report/Dashboard — never the stored Sale.subtotal/gst_amount/
        # grand_total columns, which are only a snapshot from sale creation.
        delivered_sub = delivered_gst_amt = delivered_payment = 0.0
        invoice_numbers = set()
        for s in o.sales:
            if getattr(s, 'is_deleted', False):
                continue
            if s.invoice_number:
                invoice_numbers.add(s.invoice_number.strip())
            for d in s.dispatches:
                if d.invoice_number:
                    invoice_numbers.add(d.invoice_number.strip())
                    
            s_taxable, s_item_gst = compute_sale_taxable_and_gst(s.items)
            s_freight_gst = float(getattr(s, 'freight_gst_amount', 0.0) or 0.0)
            s_disc_charges = float(getattr(s, 'discounting_charges', 0.0) or 0.0)
            s_disc_gst = float(getattr(s, 'discounting_gst_amount', 0.0) or 0.0)
            s_gst = round(s_item_gst + s_freight_gst + s_disc_gst, 2)
            delivered_sub += s_taxable
            delivered_gst_amt += s_gst
            delivered_payment += compute_sale_grand_total(s_taxable, s_gst, float(s.freight or 0), s_disc_charges)
            
        invoice_str = ", ".join(sorted(invoice_numbers)) if invoice_numbers else "—"

        # Subtract active Credit Note amounts so delivered_payment reflects
        # the net amount after credit notes issued against this PO's sales.
        po_sale_ids = [s.id for s in o.sales if not getattr(s, 'is_deleted', False)]
        if po_sale_ids:
            from sqlalchemy import func as _func
            cn_total = (
                db.query(_func.sum(CreditNote.total_amount))
                .filter(
                    CreditNote.sale_id.in_(po_sale_ids),
                    CreditNote.sale_type == "PO",
                    CreditNote.is_deleted == False,
                    CreditNote.status != "Cancelled",
                )
                .scalar() or 0
            )
            delivered_payment = max(0.0, delivered_payment - float(cn_total))
            delivered_sub = max(0.0, delivered_sub - float(cn_total))

        p_sub = max(0, t_sub - delivered_sub)
        p_gst = max(0, t_gst - delivered_gst_amt)
        p_total = max(0, t_total - delivered_payment)

        pending_qty = max(0, t_qty - d_qty)
        # Fallback: if pending qty exists but pending payment = 0 (PO price missing/wrong),
        # estimate from the per-unit rate of actual invoices
        if p_total == 0 and pending_qty > 0 and d_qty > 0 and delivered_payment > 0:
            invoice_rate = delivered_payment / d_qty
            p_total = round(invoice_rate * pending_qty, 2)

        total_pending_value += p_total
        total_delivered_payment += delivered_payment

        rows.append(PendingPORow(
            id=o.id,
            po_number=o.po_number,
            client_name=o.client_name,
            project=o.project or "—",
            invoice_number=invoice_str,
            item=o.items_display,
            subtotal=round(t_sub, 2),
            gst_amount=round(t_gst, 2),
            total_value=round(t_total, 2),
            pending_subtotal=round(p_sub, 2),
            pending_gst=round(p_gst, 2),
            pending_total=round(p_total, 2),
            delivered_payment=round(delivered_payment, 2),
            status=o.delivery_status,
            date=o.created_at.strftime("%d-%m-%Y") if o.created_at else "—",
            uom=o.uom or "Nos",
            total_qty=round(t_qty, 3),
            delivered_qty=round(d_qty, 3),
            pending_qty=round(pending_qty, 3),
            remark=o.remark,
        ))

    return PendingPOReportOut(
        rows=rows,
        total_subtotal=round(total_subtotal, 2),
        total_gst=round(total_gst, 2),
        total_value=round(total_value, 2),
        total_pending_value=round(total_pending_value, 2),
        total_delivered_payment=round(total_delivered_payment, 2),
        count=len(rows)
    )


# ── PO Fulfillment Summary (Reports → PO Fulfillment drill-down) ──────────────

@router.get("/po-fulfillment-summary/{po_id}", response_model=POFulfillmentSummaryOut)
def get_po_fulfillment_summary(po_id: int, db: Session = Depends(get_db)):
    po = (
        db.query(PurchaseOrder)
        .options(
            joinedload(PurchaseOrder.sales).joinedload(Sale.items),
            joinedload(PurchaseOrder.sales).joinedload(Sale.dispatches).joinedload(SaleDispatch.items),
        )
        .filter(PurchaseOrder.id == po_id)
        .first()
    )
    if not po:
        raise HTTPException(status_code=404, detail="Purchase order not found.")

    po_out = PurchaseOrderOut.model_validate(po)

    # Dispatch history: one row per ITEM per actual dispatch EVENT — a
    # dispatch covering two items (e.g. one measured in Meter, one in Nos)
    # shows as two rows here, each with its own item/qty/uom, instead of one
    # row with a combined quantity that silently mixes units together. An
    # invoice dispatched twice (same day or different days) via "Dispatch
    # More" likewise shows each event's items separately, tagged with that
    # event's own date. `total_dispatches`/`last_dispatch_date` count
    # dispatch EVENTS, not item-rows. Sales/dispatches recorded before
    # per-item tracking existed fall back to an aggregate row (or, for the
    # untracked remainder, a per-item-name estimate) — amounts for these
    # fallback rows are computed fresh from the sale's own line items (never
    # the stored Sale.grand_total snapshot column), the same shared helpers
    # used by the Sales Report and Pending POs Report, so this panel can
    # never disagree with those.
    dated_rows = []  # (event_timestamp, DispatchHistoryRow)
    payment_received = 0.0
    event_count = 0
    event_dates = []

    for s in po.sales:
        if getattr(s, 'is_deleted', False):
            continue
        s_taxable, s_item_gst = compute_sale_taxable_and_gst(s.items)
        s_freight_gst = float(getattr(s, 'freight_gst_amount', 0.0) or 0.0)
        s_disc_charges = float(getattr(s, 'discounting_charges', 0.0) or 0.0)
        s_disc_gst = float(getattr(s, 'discounting_gst_amount', 0.0) or 0.0)
        s_gst = round(s_item_gst + s_freight_gst + s_disc_gst, 2)
        invoice_amount = compute_sale_grand_total(s_taxable, s_gst, float(s.freight or 0), s_disc_charges)

        payment_status = s.payment_status.value if hasattr(s.payment_status, "value") else str(s.payment_status)
        if payment_status == "Paid":
            payment_received += invoice_amount

        # The sale's CURRENT invoiced items are the source of truth for how
        # much of each item name this sale actually represents. Dispatch
        # events are an append-only log (each "Dispatch More" adds rows) that
        # never shrinks on its own when an item is later edited/reduced on
        # the invoice, so per-item dispatch quantity below is capped against
        # this budget — keyed case-insensitively since item names are
        # free-typed and casing isn't always consistent between dispatch
        # events (e.g. "Couplers" vs "couplers").
        def _key(name):
            return (name or "").strip().lower()

        item_qty_by_name = {}
        item_uom_by_name = {}
        item_value_by_name = {}
        item_display_name = {}
        for it in s.items:
            k = _key(it.item)
            item_qty_by_name[k] = item_qty_by_name.get(k, 0) + float(it.quantity)
            item_uom_by_name[k] = it.uom
            item_display_name.setdefault(k, it.item)
            it_taxable, it_gst = compute_line_taxable_and_gst(it.quantity, float(it.unit_price), float(it.gst_rate))
            item_value_by_name[k] = item_value_by_name.get(k, 0) + it_taxable + it_gst

        # How much of each item name is already accounted for by a recorded
        # dispatch event that has per-item detail, plus how much total
        # quantity is tracked by dispatches that *don't* (legacy aggregate
        # events, whose item composition is unknown) — both feed the
        # remainder pass below so it never double-counts quantity that an
        # aggregate-only dispatch already covered.
        tracked_qty_by_item = {}
        aggregate_only_tracked_qty = 0.0

        for d in s.dispatches:
            event_date = d.dispatched_at or datetime.min
            event_invoice = s.invoice_number  # Always use sale's invoice_number for consistency
            event_had_visible_row = False

            if d.items:
                # Merge same item+UOM lines *within this one dispatch event*
                # first (e.g. two SaleDispatchItem rows for "Couplers"/Nos
                # recorded in the same dispatch) so this event contributes a
                # single quantity per item — never a second, separate event
                # date for what was actually one dispatch.
                merged_items = {}
                merged_order = []
                for di in d.items:
                    mkey = (di.item, di.uom)
                    if mkey not in merged_items:
                        merged_items[mkey] = {"item": di.item, "uom": di.uom, "quantity": 0.0, "amount": 0.0}
                        merged_order.append(mkey)
                    merged_items[mkey]["quantity"] += float(di.quantity)
                    merged_items[mkey]["amount"] += float(di.amount)

                for mkey in merged_order:
                    mi = merged_items[mkey]
                    k = _key(mi["item"])
                    already = tracked_qty_by_item.get(k, 0)
                    remaining_budget = max(0.0, item_qty_by_name.get(k, 0) - already)
                    if remaining_budget <= 0:
                        # This item's quantity was fully removed/edited out of
                        # the invoice since this dispatch was recorded — drop
                        # the now-phantom row instead of showing quantity that
                        # no longer exists on the invoice.
                        continue
                    shown_qty = min(mi["quantity"], remaining_budget)
                    ratio = shown_qty / mi["quantity"] if mi["quantity"] else 0
                    tracked_qty_by_item[k] = already + shown_qty
                    event_had_visible_row = True
                    dated_rows.append((event_date, DispatchHistoryRow(
                        date=s.invoice_date.strftime("%d-%m-%Y") if getattr(s, 'invoice_date', None) else (event_date.strftime("%d-%m-%Y") if d.dispatched_at else "-"),
                        invoice_number=event_invoice,
                        item=mi["item"],
                        dispatch_qty=round(shown_qty, 10),
                        uom=mi["uom"],
                        amount=round(mi["amount"] * ratio, 2),
                        sale_id=s.id,
                        dispatch_id=d.id,
                    )))
            else:
                # Dispatch event recorded before per-item tracking existed —
                # only an aggregate qty/uom is available for it.
                aggregate_only_tracked_qty += float(d.quantity)
                event_had_visible_row = True
                dated_rows.append((event_date, DispatchHistoryRow(
                    date=s.invoice_date.strftime("%d-%m-%Y") if getattr(s, 'invoice_date', None) else (event_date.strftime("%d-%m-%Y") if d.dispatched_at else "-"),
                    invoice_number=event_invoice,
                    item=None,
                    dispatch_qty=round(float(d.quantity), 10),
                    uom=d.uom,
                    amount=round(float(d.amount), 2),
                    sale_id=s.id,
                    dispatch_id=d.id,
                )))

            # Only count this as one of "Total Dispatches" if it actually
            # left a visible row — a dispatch whose entire item quantity has
            # since been edited/removed out of the invoice (all rows dropped
            # above) shouldn't still be counted as a live dispatch event.
            if event_had_visible_row:
                event_count += 1
                event_dates.append(event_date)

        # Untracked remainder — per item name, so mixed-uom items are never
        # summed together. Covers legacy invoices with no SaleDispatch rows
        # at all, and legacy dispatch events recorded before per-item
        # tracking; without this the untracked quantity would silently
        # vanish from the history instead of showing as its own entry.
        remaining_after_known = {
            k: max(0.0, qty - tracked_qty_by_item.get(k, 0))
            for k, qty in item_qty_by_name.items()
        }
        pool = sum(remaining_after_known.values())
        scale = max(0.0, pool - aggregate_only_tracked_qty) / pool if pool > 0 else 1.0

        had_remainder = False
        for k, remaining_qty in remaining_after_known.items():
            remainder_qty = round(remaining_qty * scale, 10)
            if remainder_qty <= 0:
                continue
            had_remainder = True
            total_qty = item_qty_by_name[k]
            ratio = remainder_qty / total_qty if total_qty else 0
            dated_rows.append((s.created_at or datetime.min, DispatchHistoryRow(
                date=s.invoice_date.strftime("%d-%m-%Y") if getattr(s, 'invoice_date', None) else (s.created_at.strftime("%d-%m-%Y") if s.created_at else "-"),
                invoice_number=s.invoice_number,
                item=item_display_name[k],
                dispatch_qty=remainder_qty,
                uom=item_uom_by_name[k],
                amount=round(item_value_by_name[k] * ratio, 2),
            )))

        if had_remainder or not s.dispatches:
            event_count += 1
            event_dates.append(s.created_at or datetime.min)

    dated_rows.sort(key=lambda pair: pair[0])
    dispatch_rows = [row for _, row in dated_rows]
    last_dispatch_date = max(event_dates) if event_dates else None

    pending_payment = max(0.0, po_out.grand_total - payment_received)

    if po.short_closed:
        delivery_status = "Short Closed"
    elif po_out.delivered_quantity <= 0:
        delivery_status = "Pending"
    elif po_out.delivered_quantity >= po_out.total_quantity:
        delivery_status = "Completed"
    else:
        delivery_status = "Partial"

    return POFulfillmentSummaryOut(
        po_id=po.id,
        po_number=po.po_number,
        client_name=po.client_name,
        project=po.project,
        po_date=po.po_date.strftime("%d-%m-%Y") if po.po_date else None,
        po_quantity=round(po_out.total_quantity, 10),
        delivered_quantity=round(po_out.delivered_quantity, 10),
        pending_quantity=po_out.pending_quantity,
        uom=po_out.uom,
        subtotal=round(po_out.subtotal, 2),
        gst_amount=round(po_out.gst_amount, 2),
        grand_total=round(po_out.grand_total, 2),
        dispatch_history=dispatch_rows,
        total_dispatches=event_count,
        last_dispatch_date=last_dispatch_date.strftime("%d-%m-%Y") if last_dispatch_date else None,
        payment_received=round(payment_received, 2),
        pending_payment=round(pending_payment, 2),
        delivery_status=delivery_status,
    )


# ── Combined multi-sheet export ───────────────────────────────────────────────

@router.get("/export-combined")
def export_combined_report(
    sheets: str = Query("fulfillment,sales,pending-pos", description="Comma-separated: fulfillment, sales, pending-pos"),
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    client: Optional[str] = None,
    product: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Export one or more report sections into a single Excel workbook (one sheet per section)."""
    from openpyxl import Workbook

    requested = [s.strip() for s in sheets.split(",") if s.strip()]
    if not requested:
        raise HTTPException(status_code=400, detail="No sheet types specified")

    wb = Workbook()
    wb.remove(wb.active)  # drop the default empty sheet

    if "completed" in requested:
        ws = wb.create_sheet("Completed PO")
        headers = ["Date", "Client Name", "Project", "PO Number", "Items",
                   "PO Quantity", "Delivered", "UOM"]
        ws.append(headers)
        style_header_row(ws, len(headers))
        data = get_fulfillment_report(from_date=from_date, to_date=to_date, client=client, db=db)
        for r in data.rows:
            if r.pending > 0.0001:
                continue
            ws.append([r.date, r.client_name, r.project, r.po_number, r.item,
                       r.total_required, r.delivered, r.uom])

    if "sales" in requested:
        ws = wb.create_sheet("Sales Report")
        headers = ["Date", "Client Name", "Project / Location", "Items",
                   "Invoice No", "PO No", "E-Way Bill No",
                   "Total Qty", "Dispatched Qty", "Pending Qty", "UOM",
                   "Grand Total (₹)", "Payment Status"]
        ws.append(headers)
        style_header_row(ws, len(headers))
        data = get_report(from_date=from_date, to_date=to_date, product=product, client=client, db=db)
        for r in data.rows:
            ws.append([r.date, r.client_name, r.location, r.product,
                       r.invoice_number or "—", r.po_number or "—", r.e_way_bill_no or "—",
                       r.total_qty, r.dispatched_qty, r.pending_qty, r.uom,
                       r.price, r.payment_status])
        ws.append([])
        ws.append(["", "", "", "", "", "", "Total Revenue:", data.total_revenue])
        ws.append(["", "", "", "", "", "", "Record Count:", data.record_count])
        ws.append(["", "", "", "", "", "", "Avg Order Value:", data.avg_order_value])

    if "pending-pos" in requested:
        ws = wb.create_sheet("Pending POs")
        headers = ["Date", "PO Number", "Client Name", "Project", "Items",
                   "Value (Excl. GST) ₹", "GST Amount ₹", "Total Value ₹",
                   "Delivered Payment ₹", "Pending Total ₹", "Status"]
        ws.append(headers)
        style_header_row(ws, len(headers))
        data = get_pending_pos_report(db=db)
        for r in data.rows:
            ws.append([r.date, r.po_number, r.client_name, r.project, r.item,
                       r.subtotal, r.gst_amount, r.total_value,
                       r.delivered_payment, r.pending_total,
                       str(r.status.value if hasattr(r.status, "value") else r.status)])
        ws.append([])
        ws.append(["", "", "", "", "Totals:",
                   data.total_subtotal, data.total_gst, data.total_value,
                   data.total_delivered_payment, data.total_pending_value])

    if not wb.sheetnames:
        raise HTTPException(status_code=400, detail="No valid sheet types in request")

    sheet_tag = "-".join(s[:3] for s in requested)
    return make_excel_response(wb, f"reports-combined-{sheet_tag}.xlsx")


# ── Combined multi-sheet import ───────────────────────────────────────────────

@router.post("/import-combined")
async def import_combined_report_data(
    file: UploadFile = File(...),
    on_conflict: str = Query("skip", description="skip | update"),
    created_by: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Import a combined report Excel file.

    Detects sheets by name and routes each to the appropriate importer:
      "PO Fulfillment Report" (or legacy "Fulfillment Report") → Purchase Orders
      "Pending POs"                                            → Purchase Orders
      "Sales Report"                                            → Sales Invoices
    """
    from openpyxl import load_workbook
    from io import BytesIO
    from openpyxl import Workbook as _WB
    from app.routers.purchase_orders import import_purchase_orders
    from app.routers.sales import import_sales

    content = await read_upload_bytes(file)
    try:
        wb = load_workbook(BytesIO(content), data_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Cannot read Excel file: {exc}")

    SHEET_ROUTES = {
        "Fulfillment Report": "purchase-orders",
        "PO Fulfillment Report": "purchase-orders",
        "Completed PO": "purchase-orders",
        "Pending POs": "purchase-orders",
        "Sales Report": "sales",
    }

    class _FakeUpload:
        def __init__(self, data: bytes, name: str):
            self._data = data
            self.filename = name

        async def read(self) -> bytes:
            return self._data

    found = [s for s in wb.sheetnames if s in SHEET_ROUTES]
    if not found:
        raise HTTPException(
            status_code=400,
            detail=(f"No recognizable sheets found. Got: {wb.sheetnames}. "
                    f"Expected one or more of: {list(SHEET_ROUTES.keys())}"),
        )

    results: dict = {}
    for sheet_name in found:
        # Re-package just this sheet into its own mini workbook
        mini_wb = _WB()
        mini_ws = mini_wb.active
        mini_ws.title = sheet_name
        for row in wb[sheet_name].iter_rows(values_only=True):
            mini_ws.append(list(row))
        buf = BytesIO()
        mini_wb.save(buf)

        fake = _FakeUpload(buf.getvalue(), f"{sheet_name}.xlsx")
        if SHEET_ROUTES[sheet_name] == "sales":
            result = await import_sales(file=fake, on_conflict=on_conflict, created_by=created_by, db=db)
        else:
            result = await import_purchase_orders(file=fake, on_conflict=on_conflict, created_by=created_by, db=db)
        results[sheet_name] = result

    all_errors = [f"[{sn}] {e}" for sn, r in results.items() for e in (r.get("errors") or [])]
    return {
        "sheets": results,
        "created": sum(r.get("created", 0) for r in results.values()),
        "updated": sum(r.get("updated", 0) for r in results.values()),
        "skipped": sum(r.get("skipped", 0) for r in results.values()),
        "errors": all_errors,
    }


# ── Single-sheet Excel export ──────────────────────────────────────────────────

@router.get("/export")
def export_report(
    report_type: str = Query("fulfillment", description="fulfillment | sales | pending-pos"),
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    client: Optional[str] = None,
    product: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Export a report section to Excel (.xlsx)."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active

    if report_type == "sales":
        ws.title = "Sales Report"
        headers = [
            "Date", "Client Name", "Project / Location", "Items",
            "Invoice No", "PO No", "E-Way Bill No",
            "Total Qty", "Dispatched Qty", "Pending Qty", "UOM",
            "Grand Total (₹)", "Payment Status",
        ]
        ws.append(headers)
        style_header_row(ws, len(headers))

        data = get_report(from_date=from_date, to_date=to_date, product=product, client=client, db=db)
        for r in data.rows:
            ws.append([
                r.date, r.client_name, r.location, r.product,
                r.invoice_number or "—", r.po_number or "—", r.e_way_bill_no or "—",
                r.total_qty, r.dispatched_qty, r.pending_qty, r.uom,
                r.price, r.payment_status,
            ])

        ws.append([])
        ws.append(["", "", "", "", "", "", "Total Revenue:", data.total_revenue])
        ws.append(["", "", "", "", "", "", "Record Count:", data.record_count])
        ws.append(["", "", "", "", "", "", "Avg Order Value:", data.avg_order_value])

        filename = "sales-report.xlsx"

    elif report_type == "pending-pos":
        ws.title = "Pending POs"
        headers = [
            "Date", "PO Number", "Client Name", "Project", "Items",
            "Value (Excl. GST) ₹", "GST Amount ₹", "Total Value ₹",
            "Delivered Payment ₹", "Pending Total ₹", "Status",
        ]
        ws.append(headers)
        style_header_row(ws, len(headers))

        data = get_pending_pos_report(db=db)
        for r in data.rows:
            ws.append([
                r.date, r.po_number, r.client_name, r.project, r.item,
                r.subtotal, r.gst_amount, r.total_value,
                r.delivered_payment, r.pending_total,
                str(r.status.value if hasattr(r.status, "value") else r.status),
            ])

        ws.append([])
        ws.append(["", "", "", "", "Totals:", data.total_subtotal, data.total_gst, data.total_value,
                   data.total_delivered_payment, data.total_pending_value])

        filename = "pending-pos-report.xlsx"

    else:  # fulfillment (default)
        ws.title = "PO Fulfillment Report"
        headers = [
            "Date", "Client Name", "Project", "PO Number", "Items",
            "PO Quantity", "Delivered", "Pending", "UOM",
        ]
        ws.append(headers)
        style_header_row(ws, len(headers))

        data = get_fulfillment_report(from_date=from_date, to_date=to_date, client=client, db=db)
        for r in data.rows:
            ws.append([
                r.date, r.client_name, r.project, r.po_number, r.item,
                r.total_required, r.delivered, r.pending, r.uom,
            ])

        filename = "fulfillment-report.xlsx"

    return make_excel_response(wb, filename)


# ── Excel import (delegates to PO / Sales import logic) ──────────────────────

@router.post("/import")
async def import_report_data(
    file: UploadFile = File(...),
    report_type: str = Query("fulfillment", description="fulfillment | sales | pending-pos"),
    on_conflict: str = Query("skip", description="skip | update"),
    created_by: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Import report data from an Excel or CSV file.

    • fulfillment / pending-pos → creates / updates Purchase Orders
    • sales                     → creates / updates Sales Invoices
    """
    from app.routers.purchase_orders import import_purchase_orders
    from app.routers.sales import import_sales

    # Re-wrap the already-consumed file bytes into a fake UploadFile-compatible object
    content = await read_upload_bytes(file)

    class _FakeUpload:
        def __init__(self, data: bytes, name: str):
            self._data = data
            self.filename = name

        async def read(self) -> bytes:
            return self._data

    fake = _FakeUpload(content, file.filename)

    if report_type == "sales":
        return await import_sales(file=fake, on_conflict=on_conflict, created_by=created_by, db=db)
    else:
        return await import_purchase_orders(file=fake, on_conflict=on_conflict, created_by=created_by, db=db)
