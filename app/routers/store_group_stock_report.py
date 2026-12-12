from datetime import date, datetime
from pathlib import Path
import re
import struct
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models.models import (
    StorePOItemMasterItem,
    StorePurchaseItem,
    StorePurchaseStockTransaction,
    User,
)
from app.routers.store_purchase import store_user
from app.routers.store_report_signatures import build_verification_status, load_signature_bytes_and_meta
from app.routers.upload_helpers import make_excel_response

router = APIRouter(prefix="/api/store-purchase", tags=["Store Purchase Reports"])


def _applicable_rate(item: StorePurchaseItem, receipt_txs: list[StorePurchaseStockTransaction]) -> float:
    """Resolve the applicable stock rate for an inventory item without mutating DB state."""
    rate = float(item.rate or 0.0)
    if rate <= 0 and receipt_txs:
        tot_q = sum(float(tx.quantity or 0) for tx in receipt_txs)
        tot_a = sum(
            float(tx.amount if tx.amount is not None else round(float(tx.quantity or 0) * float(tx.rate or 0), 2))
            for tx in receipt_txs
        )
        if tot_q > 0 and tot_a > 0:
            rate = round(tot_a / tot_q, 2)
        else:
            sorted_txs = sorted(
                receipt_txs,
                key=lambda x: (x.transaction_date or date.min, x.id or 0),
                reverse=True,
            )
            for tx in sorted_txs:
                if (tx.rate or 0) > 0:
                    rate = round(float(tx.rate), 2)
                    break
    return round(rate, 2)


def _tx_value(tx: StorePurchaseStockTransaction, fallback_rate: float) -> float:
    qty = float(tx.quantity or 0)
    if tx.rate is not None and float(tx.rate) > 0:
        return round(qty * float(tx.rate), 2)
    if tx.amount is not None and float(tx.amount) > 0:
        return round(float(tx.amount), 2)
    return round(qty * fallback_rate, 2)


def _clean_num(val: float, digits: int = 4) -> float:
    rounded = round(float(val or 0), digits)
    return 0.0 if abs(rounded) < 1e-9 else rounded


def build_group_wise_stock_data(
    db: Session,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_filter: Optional[str] = None,
) -> dict:
    today = date.today()
    d_from = date_from or today.replace(day=1)
    d_to = date_to or today
    if d_from > d_to:
        raise HTTPException(status_code=422, detail="Date From cannot be after Date To.")

    # 1. Discover all Item Groups (including groups with 0 items in StorePurchaseItem)
    master_groups = [
        r[0].strip()
        for r in db.query(StorePOItemMasterItem.name)
        .filter(StorePOItemMasterItem.name.isnot(None))
        .all()
        if r[0] and r[0].strip()
    ]
    inv_items = (
        db.query(StorePurchaseItem)
        .options(selectinload(StorePurchaseItem.transactions))
        .order_by(StorePurchaseItem.name.asc(), StorePurchaseItem.stock_item.asc(), StorePurchaseItem.id.asc())
        .all()
    )

    canonical_groups: dict[str, str] = {}
    for g in master_groups:
        key = g.lower()
        if key not in canonical_groups:
            canonical_groups[key] = g

    for it in inv_items:
        g = (it.name or "").strip() or "Uncategorized"
        key = g.lower()
        if key not in canonical_groups:
            canonical_groups[key] = g

    available_groups = sorted(canonical_groups.values(), key=lambda x: x.lower())

    selected_group_norm = None
    selected_group_display = None
    if group_filter and group_filter.strip() and group_filter.strip().lower() not in ("all", "all groups"):
        selected_group_norm = group_filter.strip().lower()
        selected_group_display = canonical_groups.get(selected_group_norm, group_filter.strip())

    # Group inventory items by canonical group key
    items_by_group: dict[str, list[StorePurchaseItem]] = {k: [] for k in canonical_groups}
    for it in inv_items:
        g = (it.name or "").strip() or "Uncategorized"
        items_by_group.setdefault(g.lower(), []).append(it)

    target_group_names = (
        [selected_group_display]
        if selected_group_norm and selected_group_norm in canonical_groups
        else ([selected_group_display] if selected_group_display else available_groups)
    )

    groups_payload = []
    overall_opening_val = 0.0
    overall_inward_val = 0.0
    overall_issue_val = 0.0
    overall_closing_val = 0.0
    overall_items_count = 0

    for idx, g_name in enumerate(target_group_names, start=1):
        g_key = g_name.lower()
        g_items = items_by_group.get(g_key, [])

        group_opening_val = 0.0
        group_inward_val = 0.0
        group_issue_val = 0.0
        group_closing_val = 0.0
        uom_buckets: dict[str, dict] = {}
        item_rows = []

        for item_idx, item in enumerate(g_items, start=1):
            all_txs = list(item.transactions or [])
            receipt_txs = [tx for tx in all_txs if tx.transaction_type == "RECEIPT"]
            issue_txs = [tx for tx in all_txs if tx.transaction_type == "ISSUE"]

            applicable_rate = _applicable_rate(item, receipt_txs)

            # Account for any initial/untracked stock not represented by transaction rows
            tot_rec_tx_qty = sum(float(tx.quantity or 0) for tx in receipt_txs)
            tot_iss_tx_qty = sum(float(tx.quantity or 0) for tx in issue_txs)
            untracked_open_rec = max(0.0, round(float(item.total_received_quantity or 0) - tot_rec_tx_qty, 4))
            untracked_open_iss = max(0.0, round(float(item.issued_quantity or 0) - tot_iss_tx_qty, 4))

            prior_rec_qty = sum(
                float(tx.quantity or 0)
                for tx in receipt_txs
                if tx.transaction_date is None or tx.transaction_date < d_from
            )
            prior_iss_qty = sum(
                float(tx.quantity or 0)
                for tx in issue_txs
                if tx.transaction_date is None or tx.transaction_date < d_from
            )

            opening_qty = _clean_num((untracked_open_rec + prior_rec_qty) - (untracked_open_iss + prior_iss_qty))

            period_rec_txs = [
                tx for tx in receipt_txs
                if tx.transaction_date is not None and d_from <= tx.transaction_date <= d_to
            ]
            period_iss_txs = [
                tx for tx in issue_txs
                if tx.transaction_date is not None and d_from <= tx.transaction_date <= d_to
            ]

            inward_qty = _clean_num(sum(float(tx.quantity or 0) for tx in period_rec_txs))
            total_qty = _clean_num(opening_qty + inward_qty)
            issue_qty = _clean_num(sum(float(tx.quantity or 0) for tx in period_iss_txs))
            closing_qty = _clean_num(opening_qty + inward_qty - issue_qty)

            effective_rate = 0.0 if (opening_qty <= 0 and inward_qty <= 0 and closing_qty <= 0) else applicable_rate
            opening_val = round(opening_qty * effective_rate, 2)
            inward_val = round(sum(_tx_value(tx, effective_rate) for tx in period_rec_txs), 2)
            issue_val = round(sum(_tx_value(tx, effective_rate) for tx in period_iss_txs), 2)
            closing_amount = round(closing_qty * effective_rate, 2)

            group_opening_val = round(group_opening_val + opening_val, 2)
            group_inward_val = round(group_inward_val + inward_val, 2)
            group_issue_val = round(group_issue_val + issue_val, 2)
            group_closing_val = round(group_closing_val + closing_amount, 2)

            uom_label = (item.uom or "Nos").strip() or "Nos"
            bucket = uom_buckets.setdefault(
                uom_label,
                {"uom": uom_label, "opening_qty": 0.0, "inward_qty": 0.0, "total_qty": 0.0, "issue_qty": 0.0, "closing_qty": 0.0},
            )
            bucket["opening_qty"] = _clean_num(bucket["opening_qty"] + opening_qty)
            bucket["inward_qty"] = _clean_num(bucket["inward_qty"] + inward_qty)
            bucket["total_qty"] = _clean_num(bucket["total_qty"] + total_qty)
            bucket["issue_qty"] = _clean_num(bucket["issue_qty"] + issue_qty)
            bucket["closing_qty"] = _clean_num(bucket["closing_qty"] + closing_qty)

            item_rows.append(
                {
                    "sr_no": item_idx,
                    "id": item.id,
                    "item_name": (item.stock_item or "").strip() or g_name,
                    "uom": uom_label,
                    "opening_quantity": opening_qty,
                    "inward_quantity": inward_qty,
                    "total_quantity": total_qty,
                    "issue_quantity": issue_qty,
                    "closing_quantity": closing_qty,
                    "rate": effective_rate,
                    "closing_stock_amount": closing_amount,
                    "location": (item.location or "").strip() or "—",
                    "required_for": (item.required_for or "").strip() or "—",
                }
            )

        overall_opening_val = round(overall_opening_val + group_opening_val, 2)
        overall_inward_val = round(overall_inward_val + group_inward_val, 2)
        overall_issue_val = round(overall_issue_val + group_issue_val, 2)
        overall_closing_val = round(overall_closing_val + group_closing_val, 2)
        overall_items_count += len(item_rows)

        groups_payload.append(
            {
                "sr_no": idx,
                "group_name": g_name,
                "item_count": len(item_rows),
                "opening_value": group_opening_val,
                "inward_value": group_inward_val,
                "issue_value": group_issue_val,
                "closing_value": group_closing_val,
                "uom_summary": list(uom_buckets.values()),
                "items": item_rows,
            }
        )

    return {
        "date_from": d_from.isoformat(),
        "date_to": d_to.isoformat(),
        "selected_group": selected_group_display,
        "available_groups": available_groups,
        "overall_totals": {
            "total_groups": len(groups_payload),
            "total_items": overall_items_count,
            "opening_value": overall_opening_val,
            "inward_value": overall_inward_val,
            "issue_value": overall_issue_val,
            "closing_value": overall_closing_val,
        },
        "groups": groups_payload,
    }


@router.get("/reports/group-wise-stock")
def get_group_wise_stock_report(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    group: Optional[str] = Query(default=None),
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    data = build_group_wise_stock_data(db, date_from=date_from, date_to=date_to, group_filter=group)
    month_key = data["date_to"][:7]
    data["verification"] = build_verification_status(db, month_key=month_key, current_user=user)
    return data


class _RawImage(XLImage):
    """Minimal openpyxl Image wrapper for PNG/JPEG bytes that does not require Pillow."""

    def __init__(self, img_bytes: bytes, img_format: str = "png", src_w: int = 0, src_h: int = 0, display_width: int = 110, display_height: int = 48):
        self.ref = None
        self._img_bytes = img_bytes
        if (src_w <= 0 or src_h <= 0) and len(img_bytes) >= 24 and img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            src_w, src_h = struct.unpack(">II", img_bytes[16:24])
            img_format = "png"
        if src_w > 0 and src_h > 0:
            scale = min(display_width / max(src_w, 1), display_height / max(src_h, 1))
            self.width = max(1, int(round(src_w * scale)))
            self.height = max(1, int(round(src_h * scale)))
        else:
            self.width = display_width
            self.height = display_height
        self.format = (img_format or "png").lower()

    def _data(self):
        return self._img_bytes


def _append_signature_block_excel(ws, signatories: list[dict], max_col: int, sig_cache: dict):
    """Render horizontal signature blocks at the bottom of a summary or group sheet.

    ONLY verified signatories for the selected month have their signature image embedded.
    """
    if not signatories:
        return

    ws.append([])
    img_row = ws.max_row + 1
    name_row = img_row + 1

    ws.row_dimensions[img_row].height = 46
    ws.row_dimensions[name_row].height = 18

    n = len(signatories)
    span = max(1, max_col // n)
    top_line = Border(top=Side(style="thin", color="334155"))
    name_font = Font(bold=True, color="0F172A", size=10)

    for idx, sig in enumerate(signatories):
        start_col = 1 + idx * span
        if start_col > max_col:
            break
        end_col = max_col if idx == n - 1 else min(max_col, start_col + span - 1)
        start_letter = get_column_letter(start_col)
        end_letter = get_column_letter(end_col)

        if end_col > start_col:
            ws.merge_cells(f"{start_letter}{img_row}:{end_letter}{img_row}")
            ws.merge_cells(f"{start_letter}{name_row}:{end_letter}{name_row}")

        # Embed signature image ONLY if verified for this month
        if sig.get("is_verified") and sig.get("signature_url"):
            url = sig["signature_url"]
            if url not in sig_cache:
                sig_cache[url] = load_signature_bytes_and_meta(url)
            loaded = sig_cache[url]
            if loaded:
                raw_bytes, w, h, fmt = loaded
                try:
                    xl_img = _RawImage(raw_bytes, img_format=fmt, src_w=w, src_h=h, display_width=130, display_height=42)
                    xl_img.anchor = f"{start_letter}{img_row}"
                    ws.add_image(xl_img)
                except Exception:
                    pass

        for c_i in range(start_col, end_col + 1):
            ws.cell(row=name_row, column=c_i).border = top_line

        nc = ws.cell(row=name_row, column=start_col, value=sig.get("designation") or "")
        nc.font = name_font
        nc.alignment = Alignment(horizontal="center", vertical="center")


def _load_company_logo_bytes() -> Optional[bytes]:
    candidates = [
        Path(__file__).resolve().parent.parent / "assets" / "jbec-logo.png",
        Path(__file__).resolve().parents[3] / "JB-Rock-Bolts---frontend" / "src" / "assets" / "jbec-logo.png",
    ]
    for p in candidates:
        try:
            if p.is_file():
                return p.read_bytes()
        except Exception:
            continue
    return None


def _apply_sheet_header(ws, logo_bytes: Optional[bytes], title: str, date_label: str, max_col: int, title_font, meta_font):
    """Shared centered header with logo on left and date directly with title."""
    end_letter = get_column_letter(max_col)
    ws.merge_cells(f"A1:{end_letter}1")
    ws.merge_cells(f"A2:{end_letter}2")

    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 20
    ws.row_dimensions[3].height = 8

    title_cell = ws.cell(row=1, column=1, value=title)
    title_cell.font = title_font
    title_cell.alignment = Alignment(horizontal="center", vertical="center")

    date_cell = ws.cell(row=2, column=1, value=date_label)
    date_cell.font = meta_font
    date_cell.alignment = Alignment(horizontal="center", vertical="center")

    bottom_border = Border(bottom=Side(style="medium", color="0F172A"))
    for col_idx in range(1, max_col + 1):
        ws.cell(row=2, column=col_idx).border = bottom_border

    if logo_bytes:
        try:
            img = _RawImage(logo_bytes, img_format="png", display_width=106, display_height=46)
            img.anchor = "A1"
            ws.add_image(img)
        except Exception:
            pass

    ws.append([])  # row 3 spacer


def _safe_sheet_title(name: str, used: set[str]) -> str:
    cleaned = re.sub(r"[\\/*?:\[\]]", " ", name).strip() or "Group"
    base = cleaned[:28] if len(cleaned) > 31 else cleaned
    candidate = cleaned[:31]
    counter = 2
    while candidate.lower() in used:
        suffix = f" ({counter})"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        counter += 1
    used.add(candidate.lower())
    return candidate


@router.get("/reports/group-wise-stock/export/excel")
def export_group_wise_stock_excel(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    group: Optional[str] = Query(default=None),
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    data = build_group_wise_stock_data(db, date_from=date_from, date_to=date_to, group_filter=group)
    # Re-validate verification status fresh from DB at export time
    month_key = data["date_to"][:7]
    verification = build_verification_status(db, month_key=month_key, current_user=user)
    signatories = verification.get("signatories") or []
    sig_cache: dict = {}
    wb = Workbook()
    used_titles: set[str] = set()

    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    title_font = Font(bold=True, color="0F172A", size=14)
    meta_font = Font(color="475569", size=10)
    bold_font = Font(bold=True, color="0F172A", size=10)
    currency_fmt = '#,##0.00'
    qty_fmt = '#,##0.##'
    logo_bytes = _load_company_logo_bytes()
    date_label = f"Date: {data['date_from']} to {data['date_to']}"
    totals = data["overall_totals"]

    # ── Sheet 1: Group Wise Summary ──
    ws = wb.active
    ws.title = _safe_sheet_title("Group Wise Summary", used_titles)
    ws.views.sheetView[0].showGridLines = True

    _apply_sheet_header(
        ws,
        logo_bytes,
        title="Group Wise Stock Summary Report",
        date_label=date_label,
        max_col=6,
        title_font=title_font,
        meta_font=meta_font,
    )

    summary_headers = [
        "Sr. No.",
        "Item Group Name",
        "Opening Stock Value",
        "Inward Value",
        "Issue Value",
        "Closing Stock Value",
    ]
    ws.append(summary_headers)
    hdr_row = ws.max_row
    for col_idx in range(1, 7):
        c = ws.cell(row=hdr_row, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.border = border
        c.alignment = Alignment(horizontal="center" if col_idx == 1 else ("right" if col_idx >= 3 else "left"), vertical="center")

    for g in data["groups"]:
        ws.append([
            g["sr_no"],
            g["group_name"],
            g["opening_value"],
            g["inward_value"],
            g["issue_value"],
            g["closing_value"],
        ])
        r = ws.max_row
        for col_idx in range(1, 7):
            c = ws.cell(row=r, column=col_idx)
            c.border = border
            if col_idx == 1:
                c.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx >= 3:
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")

    ws.append([
        "",
        "Grand Total",
        totals["opening_value"],
        totals["inward_value"],
        totals["issue_value"],
        totals["closing_value"],
    ])
    tr = ws.max_row
    for col_idx in range(1, 7):
        c = ws.cell(row=tr, column=col_idx)
        c.fill = total_fill
        c.font = bold_font
        c.border = border
        if col_idx >= 3:
            c.number_format = currency_fmt
            c.alignment = Alignment(horizontal="right", vertical="center")

    _append_signature_block_excel(ws, signatories, max_col=6, sig_cache=sig_cache)

    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.freeze_panes = f"A{hdr_row + 1}"
    summary_widths = [10, 38, 22, 20, 20, 22]
    for i, w in enumerate(summary_widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ── Subsequent Sheets: One Separate Sheet per Group ──
    detail_headers = [
        "Sr. No.",
        "Item Name",
        "U/M",
        "Opening Quantity",
        "Inward Quantity",
        "Total Quantity",
        "Issue Quantity",
        "Closing Quantity",
        "Rate",
        "Closing Stock Amount",
        "Location",
        "REQUIRED FOR",
    ]
    detail_widths = [9, 32, 10, 16, 16, 16, 16, 16, 14, 20, 18, 22]

    for g in data["groups"]:
        gws = wb.create_sheet(title=_safe_sheet_title(g["group_name"], used_titles))
        _apply_sheet_header(
            gws,
            logo_bytes,
            title=f"Group Wise Item Details — {g['group_name']}",
            date_label=date_label,
            max_col=12,
            title_font=title_font,
            meta_font=meta_font,
        )

        gws.append(detail_headers)
        ghdr = gws.max_row
        for col_idx in range(1, 13):
            c = gws.cell(row=ghdr, column=col_idx)
            c.fill = header_fill
            c.font = header_font
            c.border = border
            c.alignment = Alignment(
                horizontal="center" if col_idx in (1, 3) else ("right" if 4 <= col_idx <= 10 else "left"),
                vertical="center",
            )

        if not g["items"]:
            gws.append(["", "No items in this group.", "", "", "", "", "", "", "", 0.0, "", ""])
            r = gws.max_row
            for col_idx in range(1, 13):
                gws.cell(row=r, column=col_idx).border = border
        else:
            for item in g["items"]:
                gws.append([
                    item["sr_no"],
                    item["item_name"],
                    item["uom"],
                    item["opening_quantity"],
                    item["inward_quantity"],
                    item["total_quantity"],
                    item["issue_quantity"],
                    item["closing_quantity"],
                    item["rate"],
                    item["closing_stock_amount"],
                    item["location"],
                    item["required_for"],
                ])
                r = gws.max_row
                for col_idx in range(1, 13):
                    c = gws.cell(row=r, column=col_idx)
                    c.border = border
                    if col_idx in (1, 3):
                        c.alignment = Alignment(horizontal="center", vertical="center")
                    elif 4 <= col_idx <= 8:
                        c.number_format = qty_fmt
                        c.alignment = Alignment(horizontal="right", vertical="center")
                    elif col_idx in (9, 10):
                        c.number_format = currency_fmt
                        c.alignment = Alignment(horizontal="right", vertical="center")

            # Group total row: never sum quantities across different U/Ms; sum Closing Stock Amount only
            gws.append([
                "",
                "Total Closing Stock Amount",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                g["closing_value"],
                "",
                "",
            ])
            tr = gws.max_row
            for col_idx in range(1, 13):
                c = gws.cell(row=tr, column=col_idx)
                c.fill = total_fill
                c.font = bold_font
                c.border = border
                if col_idx == 10:
                    c.number_format = currency_fmt
                    c.alignment = Alignment(horizontal="right", vertical="center")
                elif 3 <= col_idx <= 9:
                    c.alignment = Alignment(horizontal="center", vertical="center")

        _append_signature_block_excel(gws, signatories, max_col=12, sig_cache=sig_cache)

        gws.page_setup.orientation = gws.ORIENTATION_LANDSCAPE
        gws.page_setup.paperSize = gws.PAPERSIZE_A4
        gws.sheet_properties.pageSetUpPr.fitToPage = True
        gws.page_setup.fitToWidth = 1
        gws.page_setup.fitToHeight = 0
        gws.freeze_panes = f"A{ghdr + 1}"
        for i, w in enumerate(detail_widths, start=1):
            gws.column_dimensions[get_column_letter(i)].width = w

    filename = f"group-wise-stock-report-{data['date_from']}-to-{data['date_to']}.xlsx"
    return make_excel_response(wb, filename)
