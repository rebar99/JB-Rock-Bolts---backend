from collections import defaultdict
from datetime import date, datetime
import re
from typing import Optional

from fastapi import APIRouter, Depends, Query
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models.models import (
    StorePOItemMasterItem,
    StorePurchaseItem,
    StorePurchaseMaterialReceipt,
    StorePurchaseOrder,
    User,
)
from app.routers.store_purchase import store_user
from app.routers.upload_helpers import make_excel_response

router = APIRouter(
    prefix="/api/store-purchase/reports/item-price-analysis",
    tags=["Item Purchase Price Analysis"],
)

_CANCELLED_STATUSES = {"cancelled", "canceled", "rejected", "deleted"}
_MEASUREMENT_RE = re.compile(
    r"^[\d\s.*xX×/\-+,()°]+(\s*(mm|cm|m|inch|in|kg|g|l|ltr|nos|set|pc|pcs|mtr|ft|deg|rpm|bar|kw|hp|ml|lt))?$",
    re.IGNORECASE,
)


def _norm(text: Optional[str]) -> str:
    if not text:
        return ""
    s = str(text).lower().replace(",", ", ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _strip_group_prefix(desc: str, group_names_sorted: list[str]) -> str:
    raw = str(desc or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    for g in group_names_sorted:
        gl = g.lower()
        if low.startswith(gl + " "):
            rest = raw[len(g):].lstrip(" -/:").strip()
            if rest and not _MEASUREMENT_RE.match(rest):
                return rest
    return raw


def _norm_uom(uom: Optional[str]) -> str:
    s = str(uom or "").strip()
    return s if s else "Nos"


def _uom_key(uom: Optional[str]) -> str:
    return _norm_uom(uom).lower()


def _parse_iso_date(val: Optional[str]) -> Optional[date]:
    if not val:
        return None
    s = str(val).strip()[:10]
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def _fmt_date(d: Optional[date]) -> Optional[str]:
    if not d:
        return None
    if isinstance(d, datetime):
        return d.date().isoformat()
    return d.isoformat()


def _clean_float(val: float, digits: int = 2) -> float:
    return round(float(val or 0.0), digits)


def _build_analysis_data(
    db: Session,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    group_filter: Optional[str] = None,
    vendor_filter: Optional[str] = None,
    search: Optional[str] = None,
) -> dict:
    d_from = _parse_iso_date(date_from)
    d_to = _parse_iso_date(date_to)
    g_filter = (group_filter or "").strip().lower()
    v_filter = (vendor_filter or "").strip().lower()
    q_filter = (search or "").strip().lower()

    # Load master group names to strip prefixes cleanly when matching
    master_rows = db.query(StorePOItemMasterItem.name).all()
    master_group_names = sorted(
        {str(r[0]).strip() for r in master_rows if r and r[0] and str(r[0]).strip()},
        key=len,
        reverse=True,
    )

    # Load Inventory items
    inv_items = (
        db.query(StorePurchaseItem)
        .order_by(StorePurchaseItem.name.asc(), StorePurchaseItem.stock_item.asc(), StorePurchaseItem.id.asc())
        .all()
    )

    # Build lookup index for inventory items
    inv_by_id: dict[int, StorePurchaseItem] = {}
    inv_by_clean_name: dict[str, list[StorePurchaseItem]] = defaultdict(list)
    inv_by_full_name: dict[str, list[StorePurchaseItem]] = defaultdict(list)
    inv_group_names = set(master_group_names)

    for it in inv_items:
        inv_by_id[it.id] = it
        grp = (it.name or "").strip()
        if grp:
            inv_group_names.add(grp)
        item_label = (it.stock_item or "").strip() or grp
        n_clean = _norm(item_label)
        n_full = _norm(f"{grp} {item_label}".strip())
        if n_clean:
            inv_by_clean_name[n_clean].append(it)
        if n_full:
            inv_by_full_name[n_full].append(it)

    all_group_names_sorted = sorted(inv_group_names, key=len, reverse=True)

    # Helper to resolve which inventory item a purchase line belongs to
    def resolve_inventory_item(inventory_item_id: Optional[int], desc: str) -> Optional[StorePurchaseItem]:
        if inventory_item_id and inventory_item_id in inv_by_id:
            return inv_by_id[inventory_item_id]
        raw_desc = (desc or "").strip()
        if not raw_desc:
            return None
        n_raw = _norm(raw_desc)
        if n_raw in inv_by_clean_name:
            return inv_by_clean_name[n_raw][0]
        if n_raw in inv_by_full_name:
            return inv_by_full_name[n_raw][0]
        stripped = _strip_group_prefix(raw_desc, all_group_names_sorted)
        n_stripped = _norm(stripped)
        if n_stripped and n_stripped in inv_by_clean_name:
            return inv_by_clean_name[n_stripped][0]
        if n_stripped and n_stripped in inv_by_full_name:
            return inv_by_full_name[n_stripped][0]
        return None

    # Fetch active Purchase Orders
    po_rows = (
        db.query(StorePurchaseOrder)
        .options(
            selectinload(StorePurchaseOrder.details),
            selectinload(StorePurchaseOrder.line_items),
        )
        .filter(StorePurchaseOrder.is_deleted.is_(False))
        .all()
    )
    active_po_map: dict[int, StorePurchaseOrder] = {}
    cancelled_po_ids: set[int] = set()
    for po in po_rows:
        st = (po.status or "").strip().lower()
        if st in _CANCELLED_STATUSES:
            cancelled_po_ids.add(po.id)
        else:
            active_po_map[po.id] = po

    # Fetch active Material Receipts
    receipts = (
        db.query(StorePurchaseMaterialReceipt)
        .options(selectinload(StorePurchaseMaterialReceipt.lines))
        .filter(StorePurchaseMaterialReceipt.is_deleted.is_(False))
        .all()
    )

    # Track (order_id, normalized_item_key) that already have actual Material Receipts
    # so we give Material Receipts priority and avoid duplicating PO lines.
    receipt_covered_po_items: set[tuple[int, int]] = set()
    item_records: dict[int, list[dict]] = defaultdict(list)
    all_vendors_set: set[str] = set()

    for rc in receipts:
        if rc.order_id and rc.order_id in cancelled_po_ids:
            continue
        po = active_po_map.get(rc.order_id) if rc.order_id else None
        po_number = po.order_number if po else (rc.cash_purchase_number or "Cash Purchase")
        vendor_name = (rc.vendor_name or (po.supplier if po else "") or "Unknown Vendor").strip()
        p_date = rc.invoice_date or (rc.created_at.date() if rc.created_at else None)
        invoice_no = (rc.invoice_number or "").strip() or "—"

        for line in rc.lines or []:
            qty = float(line.received_quantity or 0.0)
            rate = float(line.unit_rate or 0.0)
            if qty <= 0 or rate <= 0:
                continue
            inv_item = resolve_inventory_item(line.inventory_item_id, line.item_description)
            if not inv_item:
                continue

            if rc.order_id:
                receipt_covered_po_items.add((rc.order_id, inv_item.id))

            gst_rate = float(line.gst_rate or 0.0)
            gst_amt = float(line.gst_amount or 0.0)
            base_amt = float(line.amount if (line.amount or 0) > 0 else round(qty * rate, 2))
            if gst_amt <= 0 and gst_rate > 0:
                gst_amt = round(base_amt * gst_rate / 100.0, 2)
            gst_status = f"GST Excluded ({gst_rate:g}%)" if gst_rate > 0 else "No GST / 0%"

            all_vendors_set.add(vendor_name)
            item_records[inv_item.id].append(
                {
                    "record_id": f"rc-{rc.id}-{line.id}",
                    "source": "Material Received",
                    "item_name": (inv_item.stock_item or inv_item.name or "").strip(),
                    "group_name": (inv_item.name or "Uncategorized").strip(),
                    "vendor_name": vendor_name,
                    "purchase_date": _fmt_date(p_date),
                    "_sort_date": p_date or date.min,
                    "_sort_id": line.id or 0,
                    "po_number": po_number,
                    "invoice_number": invoice_no,
                    "quantity": _clean_float(qty, 3),
                    "uom": _norm_uom(line.uom or inv_item.uom),
                    "unit_rate": _clean_float(rate, 2),
                    "gst_rate": _clean_float(gst_rate, 2),
                    "gst_amount": _clean_float(gst_amt, 2),
                    "gst_status": gst_status,
                    "line_amount": _clean_float(base_amt, 2),
                    "total_with_gst": _clean_float(base_amt + gst_amt, 2),
                }
            )

    # Fallback: add PO lines for PO+item combos that have NO Material Receipt yet
    for po in active_po_map.values():
        po_date = None
        if po.details and po.details.po_date:
            po_date = po.details.po_date
        elif po.created_at:
            po_date = po.created_at.date()
        vendor_name = (po.supplier or "Unknown Vendor").strip()

        for line in po.line_items or []:
            qty = float(line.quantity or 0.0)
            rate = float(line.unit_rate or 0.0)
            if qty <= 0 or rate <= 0:
                continue
            inv_item = resolve_inventory_item(None, line.item_description)
            if not inv_item:
                continue
            if (po.id, inv_item.id) in receipt_covered_po_items:
                continue

            gst_rate = float(line.gst_rate or 0.0)
            gst_amt = float(line.gst_amount or 0.0)
            base_amt = float(line.amount if (line.amount or 0) > 0 else round(qty * rate, 2))
            if gst_amt <= 0 and gst_rate > 0:
                gst_amt = round(base_amt * gst_rate / 100.0, 2)
            gst_status = f"GST Excluded ({gst_rate:g}%)" if gst_rate > 0 else "No GST / 0%"

            all_vendors_set.add(vendor_name)
            item_records[inv_item.id].append(
                {
                    "record_id": f"po-{po.id}-{line.id}",
                    "source": "Purchase Order",
                    "item_name": (inv_item.stock_item or inv_item.name or "").strip(),
                    "group_name": (inv_item.name or "Uncategorized").strip(),
                    "vendor_name": vendor_name,
                    "purchase_date": _fmt_date(po_date),
                    "_sort_date": po_date or date.min,
                    "_sort_id": line.id or 0,
                    "po_number": po.order_number,
                    "invoice_number": "—",
                    "quantity": _clean_float(qty, 3),
                    "uom": _norm_uom(line.uom or inv_item.uom),
                    "unit_rate": _clean_float(rate, 2),
                    "gst_rate": _clean_float(gst_rate, 2),
                    "gst_amount": _clean_float(gst_amt, 2),
                    "gst_status": gst_status,
                    "line_amount": _clean_float(base_amt, 2),
                    "total_with_gst": _clean_float(base_amt + gst_amt, 2),
                }
            )

    def _public_record(r: dict) -> dict:
        return {k: v for k, v in r.items() if not k.startswith("_")}

    groups_map: dict[str, list[dict]] = defaultdict(list)
    items_with_history = 0
    items_without_history = 0
    total_records_count = 0

    for inv_item in inv_items:
        grp_name = (inv_item.name or "Uncategorized").strip()
        item_name = (inv_item.stock_item or "").strip() or grp_name
        primary_uom = _norm_uom(inv_item.uom)
        primary_uom_k = _uom_key(primary_uom)

        if g_filter and g_filter != "all" and grp_name.lower() != g_filter:
            continue

        all_recs = item_records.get(inv_item.id, [])
        # Separate same-UOM records to strictly obey Rule 5 (never compare different UOM prices directly)
        same_uom_all = [r for r in all_recs if _uom_key(r["uom"]) == primary_uom_k]
        # Fallback if all purchase records used a consistent different UOM than inventory
        if not same_uom_all and all_recs:
            primary_uom = all_recs[0]["uom"]
            primary_uom_k = _uom_key(primary_uom)
            same_uom_all = [r for r in all_recs if _uom_key(r["uom"]) == primary_uom_k]

        other_uom_all = sorted(
            [r for r in all_recs if _uom_key(r["uom"]) != primary_uom_k],
            key=lambda x: (x["_sort_date"], x["_sort_id"]),
            reverse=True,
        )
        other_uom_count = len(other_uom_all)

        # Complete history sorted newest-first for overall Min/Max/Latest (Rule 1)
        all_sorted_desc = sorted(
            same_uom_all,
            key=lambda x: (x["_sort_date"], x["_sort_id"]),
            reverse=True,
        )

        # Date & vendor filtered history for display, vendor comparison & search matching
        filtered_recs = []
        for r in all_sorted_desc:
            if d_from and r["_sort_date"] < d_from:
                continue
            if d_to and r["_sort_date"] > d_to:
                continue
            if v_filter and v_filter != "all" and r["vendor_name"].lower() != v_filter:
                continue
            filtered_recs.append(r)

        if v_filter and v_filter != "all" and not filtered_recs:
            continue

        if q_filter:
            vendor_blob = " ".join(r["vendor_name"] for r in all_sorted_desc)
            po_blob = " ".join(r["po_number"] for r in all_sorted_desc)
            haystack = f"{grp_name} {item_name} {primary_uom} {vendor_blob} {po_blob}".lower()
            if q_filter not in haystack:
                continue

        has_history = len(all_sorted_desc) > 0
        if has_history:
            items_with_history += 1
        else:
            items_without_history += 1

        # Overall Min/Max strictly from complete history (Rule 1)
        min_rec_obj = min(all_sorted_desc, key=lambda x: (x["unit_rate"], -x["_sort_date"].toordinal())) if all_sorted_desc else None
        max_rec_obj = max(all_sorted_desc, key=lambda x: (x["unit_rate"], x["_sort_date"].toordinal())) if all_sorted_desc else None

        # Latest/Avg/Vendor comparison from filtered records when date/vendor filter active,
        # otherwise from full history.
        active_recs = filtered_recs if (d_from or d_to or (v_filter and v_filter != "all")) else all_sorted_desc
        total_records_count += len(active_recs)

        latest_rec_obj = active_recs[0] if active_recs else None
        total_qty = sum(r["quantity"] for r in active_recs)
        total_val = sum(r["line_amount"] for r in active_recs)
        avg_price = _clean_float(total_val / total_qty, 2) if total_qty > 0 else None

        # Vendor-wise comparison
        v_buckets: dict[str, list[dict]] = defaultdict(list)
        for r in active_recs:
            v_buckets[r["vendor_name"]].append(r)

        vendor_comparison = []
        for v_name, v_list in v_buckets.items():
            v_sorted = sorted(v_list, key=lambda x: (x["_sort_date"], x["_sort_id"]), reverse=True)
            v_qty = sum(x["quantity"] for x in v_sorted)
            v_val = sum(x["line_amount"] for x in v_sorted)
            vendor_comparison.append(
                {
                    "vendor_name": v_name,
                    "min_price": _clean_float(min(x["unit_rate"] for x in v_sorted), 2),
                    "max_price": _clean_float(max(x["unit_rate"] for x in v_sorted), 2),
                    "latest_price": _clean_float(v_sorted[0]["unit_rate"], 2),
                    "avg_price": _clean_float(v_val / v_qty, 2) if v_qty > 0 else 0.0,
                    "total_purchase_qty": _clean_float(v_qty, 3),
                    "total_purchase_value": _clean_float(v_val, 2),
                    "purchase_count": len(v_sorted),
                    "uom": primary_uom,
                }
            )
        vendor_comparison.sort(key=lambda x: x["min_price"])

        groups_map[grp_name].append(
            {
                "id": inv_item.id,
                "group_name": grp_name,
                "item_name": item_name,
                "uom": primary_uom,
                "has_history": has_history,
                "has_filtered_history": len(active_recs) > 0,
                "other_uom_records_count": other_uom_count,
                "other_uom_records": [_public_record(r) for r in other_uom_all],
                "min_price": min_rec_obj["unit_rate"] if min_rec_obj else None,
                "max_price": max_rec_obj["unit_rate"] if max_rec_obj else None,
                "avg_price": avg_price,
                "latest_price": latest_rec_obj["unit_rate"] if latest_rec_obj else None,
                "last_vendor": latest_rec_obj["vendor_name"] if latest_rec_obj else None,
                "last_purchase_date": latest_rec_obj["purchase_date"] if latest_rec_obj else None,
                "total_purchase_qty": _clean_float(total_qty, 3),
                "total_purchase_value": _clean_float(total_val, 2),
                "record_count": len(active_recs),
                "min_record": _public_record(min_rec_obj) if min_rec_obj else None,
                "max_record": _public_record(max_rec_obj) if max_rec_obj else None,
                "latest_record": _public_record(latest_rec_obj) if latest_rec_obj else None,
                "history": [_public_record(r) for r in active_recs],
                "vendor_comparison": vendor_comparison,
            }
        )

    groups_out = []
    for grp_name in sorted(groups_map.keys(), key=lambda s: s.lower()):
        g_items = groups_map[grp_name]
        with_hist = [x for x in g_items if x["has_history"]]
        g_min = min((x["min_price"] for x in with_hist if x["min_price"] is not None), default=None)
        g_max = max((x["max_price"] for x in with_hist if x["max_price"] is not None), default=None)
        groups_out.append(
            {
                "group_name": grp_name,
                "total_items": len(g_items),
                "items_with_history": len(with_hist),
                "min_price": g_min,
                "max_price": g_max,
                "items": g_items,
            }
        )

    all_available_groups = sorted({(it.name or "Uncategorized").strip() for it in inv_items if (it.name or "").strip()}, key=lambda s: s.lower())
    all_available_vendors = sorted(all_vendors_set, key=lambda s: s.lower())

    return {
        "filters": {
            "date_from": date_from or "",
            "date_to": date_to or "",
            "group": group_filter or "all",
            "vendor": vendor_filter or "all",
            "search": search or "",
        },
        "summary": {
            "total_groups": len(groups_out),
            "total_items": sum(g["total_items"] for g in groups_out),
            "items_with_history": items_with_history,
            "items_without_history": items_without_history,
            "total_records": total_records_count,
        },
        "available_groups": all_available_groups,
        "available_vendors": all_available_vendors,
        "groups": groups_out,
    }


@router.get("")
def get_item_price_analysis(
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    group: Optional[str] = Query(None),
    vendor: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    _: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    return _build_analysis_data(db, date_from, date_to, group, vendor, search)


@router.get("/export/excel")
def export_item_price_analysis_excel(
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    group: Optional[str] = Query(None),
    vendor: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    _: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    data = _build_analysis_data(db, date_from, date_to, group, vendor, search)
    wb = Workbook()

    header_fill = PatternFill("solid", fgColor="0F172A")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    group_fill = PatternFill("solid", fgColor="E2E8F0")
    group_font = Font(color="0F172A", bold=True, size=10)
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Sheet 1: Group Summary
    ws1 = wb.active
    ws1.title = "Group Summary"
    ws1.append(["Item Purchase Price Analysis — Group Wise Summary"])
    ws1["A1"].font = Font(bold=True, size=14, color="0F172A")
    ws1.append([
        f"Date Range: {date_from or 'All'} to {date_to or 'All'} | "
        f"Group: {group or 'All'} | Vendor: {vendor or 'All'} | Search: {search or 'None'}"
    ])
    ws1.append([])

    headers1 = ["S.No.", "Group Name", "Total Items", "Items w/ History", "Min Price (INR)", "Max Price (INR)"]
    ws1.append(headers1)
    for col_idx in range(1, len(headers1) + 1):
        c = ws1.cell(row=4, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    for idx, g in enumerate(data["groups"], start=1):
        row = [
            idx,
            g["group_name"],
            g["total_items"],
            g["items_with_history"],
            g["min_price"] if g["min_price"] is not None else "No Purchase History",
            g["max_price"] if g["max_price"] is not None else "No Purchase History",
        ]
        ws1.append(row)
        r_idx = ws1.max_row
        for c_idx in range(1, len(headers1) + 1):
            ws1.cell(row=r_idx, column=c_idx).border = border

    widths1 = [8, 36, 14, 18, 20, 20]
    for i, w in enumerate(widths1, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    # Sheet 2: Item-wise Details
    ws2 = wb.create_sheet("Item Wise Analysis")
    headers2 = [
        "S.No.",
        "Group Name",
        "Item Name",
        "UOM",
        "Min Price (INR)",
        "Max Price (INR)",
        "Average Price (INR)",
        "Latest Price (INR)",
        "Last Vendor",
        "Last Purchase Date",
        "Total Purchase Qty",
        "Records",
    ]
    ws2.append(headers2)
    for col_idx in range(1, len(headers2) + 1):
        c = ws2.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    sr = 0
    for g in data["groups"]:
        ws2.append([f"GROUP: {g['group_name']} ({g['total_items']} items)"])
        grp_row = ws2.max_row
        ws2.merge_cells(start_row=grp_row, start_column=1, end_row=grp_row, end_column=len(headers2))
        gc = ws2.cell(row=grp_row, column=1)
        gc.fill = group_fill
        gc.font = group_font
        for it in g["items"]:
            sr += 1
            no_hist = not it["has_history"]
            ws2.append([
                sr,
                it["group_name"],
                it["item_name"],
                it["uom"],
                "No Purchase History" if no_hist else it["min_price"],
                "No Purchase History" if no_hist else it["max_price"],
                "No Purchase History" if it["avg_price"] is None else it["avg_price"],
                "No Purchase History" if it["latest_price"] is None else it["latest_price"],
                it["last_vendor"] or "—",
                it["last_purchase_date"] or "—",
                it["total_purchase_qty"],
                it["record_count"],
            ])
            r_idx = ws2.max_row
            for c_idx in range(1, len(headers2) + 1):
                ws2.cell(row=r_idx, column=c_idx).border = border

    widths2 = [8, 26, 36, 10, 18, 18, 18, 18, 26, 18, 16, 10]
    for i, w in enumerate(widths2, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w

    filename = f"Item_Purchase_Price_Analysis_{date.today().isoformat()}.xlsx"
    return make_excel_response(wb, filename)
