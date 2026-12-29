from datetime import date, datetime
import json
from pathlib import Path
import re
import struct
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import text
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models.models import (
    StorePOItemMasterItem,
    StorePurchaseItem,
    StorePurchaseStockTransaction,
    StoreReportSignatory,
    User,
)
from app.routers.store_purchase import store_admin, store_user
from app.routers.store_report_signatures import (
    build_verification_status,
    ensure_default_signatories,
    load_signature_bytes_and_meta,
    signature_to_data_uri,
)
from app.routers.upload_helpers import make_excel_response, read_upload_bytes, save_upload_bytes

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


def _ensure_daily_config_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS store_daily_report_config (
                id INT PRIMARY KEY,
                config_json LONGTEXT NOT NULL,
                updated_by VARCHAR(255) NULL,
                updated_at VARCHAR(64) NULL
            )
            """
        )
    )
    db.commit()


def _load_daily_config(db: Session) -> dict:
    _ensure_daily_config_table(db)
    row = db.execute(
        text("SELECT config_json, updated_by, updated_at FROM store_daily_report_config WHERE id = 1")
    ).fetchone()
    if not row:
        return {
            "selected_groups": {},
            "item_levels": {},
            "item_stock_types": {},
            "daily_signatures": ["Stores Officer", "QC Engineer", "Factory Manager"],
            "daily_signature_images": {},
            "daily_signature_mode": "signature",
            "updated_by": None,
            "updated_at": None,
        }
    try:
        parsed = json.loads(row[0] or "{}")
    except Exception:
        parsed = {}
    selected = parsed.get("selected_groups") if isinstance(parsed, dict) else {}
    if not isinstance(selected, dict):
        selected = {}
    item_levels = parsed.get("item_levels") if isinstance(parsed, dict) else {}
    if not isinstance(item_levels, dict):
        item_levels = {}
    raw_stock_types = parsed.get("item_stock_types") if isinstance(parsed, dict) else {}
    item_stock_types = {}
    if isinstance(raw_stock_types, dict):
        for k, v in raw_stock_types.items():
            k_clean = str(k or "").strip()
            if k_clean:
                item_stock_types[k_clean] = "non_stock" if str(v or "").strip().lower() == "non_stock" else "stock"
    daily_signatures = parsed.get("daily_signatures") if isinstance(parsed, dict) else None
    if not isinstance(daily_signatures, list):
        daily_signatures = ["Stores Officer", "QC Engineer", "Factory Manager"]
    daily_sig_images = parsed.get("daily_signature_images") if isinstance(parsed, dict) else {}
    if not isinstance(daily_sig_images, dict):
        daily_sig_images = {}
    cleaned_sig_images = {
        str(k).strip().lower(): str(v).strip()
        for k, v in daily_sig_images.items()
        if str(k).strip() and str(v).strip()
    }
    raw_sig_mode = str(parsed.get("daily_signature_mode") or "").strip().lower() if isinstance(parsed, dict) else ""
    daily_signature_mode = "name_only" if raw_sig_mode == "name_only" else "signature"
    return {
        "selected_groups": selected,
        "item_levels": item_levels,
        "item_stock_types": item_stock_types,
        "daily_signatures": [str(s).strip() for s in daily_signatures if str(s).strip()],
        "daily_signature_images": cleaned_sig_images,
        "daily_signature_mode": daily_signature_mode,
        "updated_by": row[1],
        "updated_at": row[2],
    }


def _daily_allowed_map(db: Session) -> dict[str, set[str]]:
    cfg = _load_daily_config(db)
    selected = cfg.get("selected_groups") or {}
    allowed: dict[str, set[str]] = {}
    for g_name, items in selected.items():
        if not isinstance(g_name, str) or not isinstance(items, list):
            continue
        cleaned_items = {str(it).strip().lower() for it in items if str(it).strip()}
        if cleaned_items:
            allowed[g_name.strip().lower()] = cleaned_items
    return allowed


class DailyWiseConfigPayload(BaseModel):
    selected_groups: Optional[dict[str, list[str]]] = None
    item_levels: Optional[dict[str, dict]] = None
    item_stock_types: Optional[dict[str, str]] = None
    daily_signatures: Optional[list[str]] = None
    daily_signature_mode: Optional[str] = None


def _build_daily_signatories_for_report(db: Session, cfg: dict) -> list[dict]:
    selected_desigs = cfg.get("daily_signatures")
    if selected_desigs is None:
        selected_desigs = ["Stores Officer", "QC Engineer", "Factory Manager"]
    if not selected_desigs:
        return []
    daily_images = cfg.get("daily_signature_images") or {}
    sig_mode = "name_only" if str(cfg.get("daily_signature_mode") or "").strip().lower() == "name_only" else "signature"
    ensure_default_signatories(db)
    db_sigs = (
        db.query(StoreReportSignatory)
        .filter(StoreReportSignatory.is_active.is_(True))
        .all()
    )
    by_desig = {(s.designation or "").strip().lower(): s for s in db_sigs if s.designation}
    result = []
    for idx, desig in enumerate(selected_desigs, start=1):
        d_clean = str(desig or "").strip()
        if not d_clean:
            continue
        matched = by_desig.get(d_clean.lower())
        raw_sig_url = daily_images.get(d_clean.lower()) or (matched.signature_url if matched else None)
        sig_url = None if sig_mode == "name_only" else raw_sig_url
        result.append(
            {
                "id": matched.id if matched else -idx,
                "designation": d_clean,
                "employee_name": matched.employee_name if matched else "",
                "display_mode": sig_mode,
                "is_verified": bool(sig_url),
                "signature_url": sig_url,
                "signature_data_uri": signature_to_data_uri(sig_url) if sig_url else None,
            }
        )
    return result


class DailyVerifyPayload(BaseModel):
    report_date: str


def _ensure_daily_verify_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS store_daily_report_verification (
                id INT AUTO_INCREMENT PRIMARY KEY,
                report_date VARCHAR(10) NOT NULL,
                user_id INT NOT NULL,
                user_name VARCHAR(255) NULL,
                designation VARCHAR(255) NULL,
                verified_at DATETIME NOT NULL,
                UNIQUE KEY uq_daily_verify_date_user (report_date, user_id)
            )
            """
        )
    )
    db.commit()


def _validate_report_date(val: str) -> str:
    s = str(val or "").strip()[:10]
    try:
        date.fromisoformat(s)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid report_date. Expected YYYY-MM-DD.")
    return s


def build_daily_verification_status(db: Session, report_date: str, current_user: Optional[User] = None) -> dict:
    r_date = _validate_report_date(report_date)
    ensure_default_signatories(db)
    _ensure_daily_verify_table(db)

    signatories = (
        db.query(StoreReportSignatory)
        .filter(StoreReportSignatory.is_active.is_(True))
        .order_by(StoreReportSignatory.sequence.asc(), StoreReportSignatory.id.asc())
        .all()
    )
    rows = db.execute(
        text(
            "SELECT user_id, user_name, designation, verified_at FROM store_daily_report_verification WHERE report_date = :rdate"
        ),
        {"rdate": r_date},
    ).fetchall()
    verify_by_user = {r[0]: {"user_name": r[1], "designation": r[2], "verified_at": r[3]} for r in rows}

    current_user_id = current_user.id if current_user else None
    is_current_user_signatory = False
    current_user_verified = False
    sig_payload = []

    for sig in signatories:
        v = verify_by_user.get(sig.user_id) if sig.user_id is not None else None
        is_verified = v is not None
        if current_user_id is not None and sig.user_id is not None and sig.user_id == current_user_id and sig.is_active:
            is_current_user_signatory = True
            current_user_verified = is_verified
        v_at = v["verified_at"] if v else None
        sig_payload.append(
            {
                "id": sig.id,
                "user_id": sig.user_id,
                "employee_name": sig.employee_name,
                "designation": sig.designation,
                "sequence": sig.sequence,
                "is_active": sig.is_active,
                "is_verified": is_verified,
                "verified_at": v_at.isoformat() if hasattr(v_at, "isoformat") else (str(v_at) if v_at else None),
                "verified_by_name": v["user_name"] if v else None,
                "signature_url": sig.signature_url if is_verified else None,
                "signature_data_uri": signature_to_data_uri(sig.signature_url) if (is_verified and sig.signature_url) else None,
            }
        )

    can_verify = False
    verify_lock_reason = None
    if current_user is None:
        verify_lock_reason = "Login required to verify."
    elif not is_current_user_signatory:
        verify_lock_reason = "Only configured active signatories can verify this report."
    elif current_user_verified:
        verify_lock_reason = f"You have already verified the Daily Wise Report for {r_date}."
    else:
        can_verify = True

    return {
        "month_key": r_date,
        "report_date": r_date,
        "signatories": sig_payload,
        "can_verify": can_verify,
        "current_user_verified": current_user_verified,
        "verify_lock_reason": verify_lock_reason,
    }


def build_group_wise_stock_data(
    db: Session,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    group_filter: Optional[str] = None,
    allowed_items_by_group: Optional[dict[str, set[str]]] = None,
    item_levels_map: Optional[dict[str, dict]] = None,
    item_stock_types_map: Optional[dict[str, str]] = None,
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
        g_key = g.lower()
        if allowed_items_by_group is not None:
            allowed_set = allowed_items_by_group.get(g_key)
            if not allowed_set:
                continue
            item_label = ((it.stock_item or "").strip() or g).lower()
            if item_label not in allowed_set:
                continue
        items_by_group.setdefault(g_key, []).append(it)

    if allowed_items_by_group is not None:
        available_groups = [g for g in available_groups if g.lower() in allowed_items_by_group]

    target_group_names = (
        [selected_group_display]
        if selected_group_norm and selected_group_norm in canonical_groups and (allowed_items_by_group is None or selected_group_norm in allowed_items_by_group)
        else ([selected_group_display] if (selected_group_display and allowed_items_by_group is None) else available_groups)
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

            item_name_clean = (item.stock_item or "").strip() or g_name
            level_entry = None
            if item_levels_map:
                level_entry = (
                    item_levels_map.get(str(item.id))
                    or item_levels_map.get(f"{g_key}::{item_name_clean.lower()}")
                )
            min_lvl = _clean_num(float(level_entry.get("min_level") or 0)) if isinstance(level_entry, dict) else 0.0
            max_lvl = _clean_num(float(level_entry.get("max_level") or 0)) if isinstance(level_entry, dict) else 0.0
            qty_to_buy = _clean_num(float(level_entry.get("qty_to_buy") or 0)) if isinstance(level_entry, dict) else 0.0

            stock_type_raw = None
            if item_stock_types_map:
                stock_type_raw = (
                    item_stock_types_map.get(str(item.id))
                    or item_stock_types_map.get(f"{g_key}::{item_name_clean.lower()}")
                )
            stock_type = "non_stock" if str(stock_type_raw or "").strip().lower() == "non_stock" else "stock"

            item_rows.append(
                {
                    "sr_no": item_idx,
                    "id": item.id,
                    "item_name": item_name_clean,
                    "uom": uom_label,
                    "stock_type": stock_type,
                    "opening_quantity": opening_qty,
                    "inward_quantity": inward_qty,
                    "total_quantity": total_qty,
                    "issue_quantity": issue_qty,
                    "closing_quantity": closing_qty,
                    "min_level": min_lvl,
                    "max_level": max_lvl,
                    "qty_to_buy": qty_to_buy,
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


@router.get("/reports/daily-wise-config")
def get_daily_wise_config(
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    cfg = _load_daily_config(db)
    ensure_default_signatories(db)
    db_sigs = (
        db.query(StoreReportSignatory)
        .filter(StoreReportSignatory.is_active.is_(True))
        .order_by(StoreReportSignatory.sequence.asc(), StoreReportSignatory.id.asc())
        .all()
    )
    cfg["available_signatories"] = [
        {
            "id": s.id,
            "designation": s.designation,
            "employee_name": s.employee_name,
            "has_signature": bool(s.signature_url),
            "signature_url": s.signature_url,
            "signature_data_uri": signature_to_data_uri(s.signature_url) if s.signature_url else None,
        }
        for s in db_sigs
        if s.designation
    ]
    daily_images = cfg.get("daily_signature_images") or {}
    cfg["daily_signature_previews"] = {
        k: {
            "signature_url": v,
            "signature_data_uri": signature_to_data_uri(v),
        }
        for k, v in daily_images.items()
        if v
    }
    return cfg


def _save_daily_config_row(
    db: Session,
    user: User,
    selected_groups: dict,
    item_levels: dict,
    daily_signatures: list[str],
    daily_signature_images: dict[str, str],
    item_stock_types: Optional[dict[str, str]] = None,
    daily_signature_mode: str = "signature",
) -> tuple[str, str]:
    now_iso = datetime.utcnow().isoformat()
    updater = getattr(user, "name", None) or getattr(user, "email", None) or "Admin"
    config_str = json.dumps({
        "selected_groups": selected_groups,
        "item_levels": item_levels,
        "item_stock_types": item_stock_types or {},
        "daily_signatures": daily_signatures,
        "daily_signature_images": daily_signature_images,
        "daily_signature_mode": "name_only" if str(daily_signature_mode or "").strip().lower() == "name_only" else "signature",
    })
    existing = db.execute(text("SELECT id FROM store_daily_report_config WHERE id = 1")).fetchone()
    if existing:
        db.execute(
            text(
                "UPDATE store_daily_report_config SET config_json = :cfg, updated_by = :uby, updated_at = :uat WHERE id = 1"
            ),
            {"cfg": config_str, "uby": updater, "uat": now_iso},
        )
    else:
        db.execute(
            text(
                "INSERT INTO store_daily_report_config (id, config_json, updated_by, updated_at) VALUES (1, :cfg, :uby, :uat)"
            ),
            {"cfg": config_str, "uby": updater, "uat": now_iso},
        )
    db.commit()
    return updater, now_iso


@router.put("/reports/daily-wise-config")
def update_daily_wise_config(
    payload: DailyWiseConfigPayload,
    user: User = Depends(store_admin),
    db: Session = Depends(get_db),
):
    current_cfg = _load_daily_config(db)

    if payload.selected_groups is not None:
        cleaned_groups: dict[str, list[str]] = {}
        for g_name, items in payload.selected_groups.items():
            g_clean = str(g_name or "").strip()
            if not g_clean or not isinstance(items, list):
                continue
            unique_items = []
            seen = set()
            for it in items:
                it_clean = str(it or "").strip()
                if it_clean and it_clean.lower() not in seen:
                    seen.add(it_clean.lower())
                    unique_items.append(it_clean)
            if unique_items:
                cleaned_groups[g_clean] = unique_items
    else:
        cleaned_groups = current_cfg.get("selected_groups") or {}

    if payload.item_levels is not None:
        cleaned_levels: dict[str, dict] = {}
        for key, val in payload.item_levels.items():
            k_clean = str(key or "").strip()
            if not k_clean or not isinstance(val, dict):
                continue
            try:
                mn = round(float(val.get("min_level") or 0), 4)
            except Exception:
                mn = 0.0
            try:
                mx = round(float(val.get("max_level") or 0), 4)
            except Exception:
                mx = 0.0
            try:
                qtb = round(float(val.get("qty_to_buy") or 0), 4)
            except Exception:
                qtb = 0.0
            if mn > 0 or mx > 0 or qtb > 0:
                cleaned_levels[k_clean] = {
                    "min_level": max(0.0, mn),
                    "max_level": max(0.0, mx),
                    "qty_to_buy": max(0.0, qtb),
                }
    else:
        cleaned_levels = current_cfg.get("item_levels") or {}

    if payload.item_stock_types is not None:
        cleaned_stock_types: dict[str, str] = {}
        for key, val in payload.item_stock_types.items():
            k_clean = str(key or "").strip()
            if not k_clean:
                continue
            cleaned_stock_types[k_clean] = "non_stock" if str(val or "").strip().lower() == "non_stock" else "stock"
    else:
        cleaned_stock_types = current_cfg.get("item_stock_types") or {}

    if payload.daily_signatures is not None:
        if not getattr(user, "is_super_admin", False):
            raise HTTPException(status_code=403, detail="Only Super Admin can configure Daily Wise Report signatures.")
        cleaned_sigs = []
        seen_sigs = set()
        for s in payload.daily_signatures:
            s_clean = str(s or "").strip()
            if s_clean and s_clean.lower() not in seen_sigs:
                seen_sigs.add(s_clean.lower())
                cleaned_sigs.append(s_clean)
    else:
        cleaned_sigs = current_cfg.get("daily_signatures")
        if cleaned_sigs is None:
            cleaned_sigs = ["Stores Officer", "QC Engineer", "Factory Manager"]

    if payload.daily_signature_mode is not None:
        if not getattr(user, "is_super_admin", False):
            raise HTTPException(status_code=403, detail="Only Super Admin can configure Daily Wise Report signature mode.")
        daily_signature_mode = "name_only" if str(payload.daily_signature_mode or "").strip().lower() == "name_only" else "signature"
    else:
        daily_signature_mode = current_cfg.get("daily_signature_mode") or "signature"

    daily_signature_images = current_cfg.get("daily_signature_images") or {}
    updater, now_iso = _save_daily_config_row(
        db,
        user,
        cleaned_groups,
        cleaned_levels,
        cleaned_sigs,
        daily_signature_images,
        cleaned_stock_types,
        daily_signature_mode,
    )
    return {
        "selected_groups": cleaned_groups,
        "item_levels": cleaned_levels,
        "item_stock_types": cleaned_stock_types,
        "daily_signatures": cleaned_sigs,
        "daily_signature_images": daily_signature_images,
        "daily_signature_mode": daily_signature_mode,
        "updated_by": updater,
        "updated_at": now_iso,
    }


@router.post("/reports/daily-wise-config/signature")
async def upload_daily_wise_signature(
    designation: str = Form(...),
    file: UploadFile = File(...),
    user: User = Depends(store_admin),
    db: Session = Depends(get_db),
):
    if not getattr(user, "is_super_admin", False):
        raise HTTPException(status_code=403, detail="Only Super Admin can upload Daily Wise Report signatures.")
    d_clean = str(designation or "").strip()
    if not d_clean:
        raise HTTPException(status_code=422, detail="Designation is required.")

    content_bytes = await read_upload_bytes(file)
    file_url = save_upload_bytes(content_bytes, file.filename, "store-report-signatures")

    current_cfg = _load_daily_config(db)
    daily_signature_images = dict(current_cfg.get("daily_signature_images") or {})
    daily_signature_images[d_clean.lower()] = file_url

    _save_daily_config_row(
        db,
        user,
        current_cfg.get("selected_groups") or {},
        current_cfg.get("item_levels") or {},
        current_cfg.get("daily_signatures") if current_cfg.get("daily_signatures") is not None else ["Stores Officer", "QC Engineer", "Factory Manager"],
        daily_signature_images,
        current_cfg.get("item_stock_types") or {},
        current_cfg.get("daily_signature_mode") or "signature",
    )
    return {
        "designation": d_clean,
        "signature_url": file_url,
        "signature_data_uri": signature_to_data_uri(file_url),
    }


@router.delete("/reports/daily-wise-config/signature")
def delete_daily_wise_signature(
    designation: str = Query(...),
    user: User = Depends(store_admin),
    db: Session = Depends(get_db),
):
    if not getattr(user, "is_super_admin", False):
        raise HTTPException(status_code=403, detail="Only Super Admin can remove Daily Wise Report signatures.")
    d_clean = str(designation or "").strip().lower()
    if not d_clean:
        raise HTTPException(status_code=422, detail="Designation is required.")

    current_cfg = _load_daily_config(db)
    daily_signature_images = dict(current_cfg.get("daily_signature_images") or {})
    daily_signature_images.pop(d_clean, None)

    _save_daily_config_row(
        db,
        user,
        current_cfg.get("selected_groups") or {},
        current_cfg.get("item_levels") or {},
        current_cfg.get("daily_signatures") if current_cfg.get("daily_signatures") is not None else ["Stores Officer", "QC Engineer", "Factory Manager"],
        daily_signature_images,
        current_cfg.get("item_stock_types") or {},
        current_cfg.get("daily_signature_mode") or "signature",
    )
    return {"designation": designation.strip(), "removed": True}


@router.post("/reports/daily-wise-verify")
def verify_daily_wise_report(
    payload: DailyVerifyPayload,
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    r_date = _validate_report_date(payload.report_date)
    _ensure_daily_verify_table(db)

    sig = (
        db.query(StoreReportSignatory)
        .filter(
            StoreReportSignatory.user_id == user.id,
            StoreReportSignatory.is_active.is_(True),
        )
        .first()
    )
    if not sig:
        raise HTTPException(
            status_code=403,
            detail="You are not configured as an active signatory for this report.",
        )

    existing = db.execute(
        text(
            "SELECT id FROM store_daily_report_verification WHERE report_date = :rdate AND user_id = :uid"
        ),
        {"rdate": r_date, "uid": user.id},
    ).fetchone()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"You have already verified the Daily Wise Report for {r_date}.",
        )

    user_name = getattr(user, "name", None) or getattr(user, "email", None) or sig.employee_name or "User"
    db.execute(
        text(
            """
            INSERT INTO store_daily_report_verification (report_date, user_id, user_name, designation, verified_at)
            VALUES (:rdate, :uid, :uname, :desig, :vat)
            """
        ),
        {
            "rdate": r_date,
            "uid": user.id,
            "uname": user_name,
            "desig": sig.designation,
            "vat": datetime.utcnow(),
        },
    )
    db.commit()
    return build_daily_verification_status(db, report_date=r_date, current_user=user)


@router.get("/reports/group-wise-stock")
def get_group_wise_stock_report(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    group: Optional[str] = Query(default=None),
    daily_only: bool = Query(default=False),
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    cfg = _load_daily_config(db) if daily_only else None
    allowed = _daily_allowed_map(db) if daily_only else None
    levels_map = (cfg.get("item_levels") or {}) if cfg else None
    stock_types_map = (cfg.get("item_stock_types") or {}) if cfg else None
    data = build_group_wise_stock_data(
        db,
        date_from=date_from,
        date_to=date_to,
        group_filter=group,
        allowed_items_by_group=allowed,
        item_levels_map=levels_map,
        item_stock_types_map=stock_types_map,
    )
    if daily_only:
        data["verification"] = {
            "signatories": _build_daily_signatories_for_report(db, cfg),
        }
    else:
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

        mid_col = (start_col + end_col) // 2
        mid_letter = get_column_letter(mid_col)

        # Embed signature image ONLY if verified for this period, centered over the designation
        if sig.get("is_verified") and sig.get("signature_url"):
            url = sig["signature_url"]
            if url not in sig_cache:
                sig_cache[url] = load_signature_bytes_and_meta(url)
            loaded = sig_cache[url]
            if loaded:
                raw_bytes, w, h, fmt = loaded
                try:
                    xl_img = _RawImage(raw_bytes, img_format=fmt, src_w=w, src_h=h, display_width=110, display_height=38)
                    xl_img.anchor = f"{mid_letter}{img_row}"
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
    daily_only: bool = Query(default=False),
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    cfg = _load_daily_config(db) if daily_only else None
    allowed = _daily_allowed_map(db) if daily_only else None
    levels_map = (cfg.get("item_levels") or {}) if cfg else None
    stock_types_map = (cfg.get("item_stock_types") or {}) if cfg else None
    data = build_group_wise_stock_data(
        db,
        date_from=date_from,
        date_to=date_to,
        group_filter=group,
        allowed_items_by_group=allowed,
        item_levels_map=levels_map,
        item_stock_types_map=stock_types_map,
    )
    # Re-validate verification status fresh from DB at export time
    if daily_only:
        signatories = _build_daily_signatories_for_report(db, cfg)
    else:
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

    # ── Daily Wise Report: Single Unified Sheet for All Selected Items ──
    if daily_only:
        dws = wb.active
        dws.title = _safe_sheet_title("Daily Wise Report", used_titles)
        dws.views.sheetView[0].showGridLines = True

        _apply_sheet_header(
            dws,
            logo_bytes,
            title="Daily Wise Stock Report",
            date_label=date_label,
            max_col=15,
            title_font=title_font,
            meta_font=meta_font,
        )

        daily_headers = [
            "Sr. No.",
            "Item Name",
            "U/M",
            "Opening Quantity",
            "Inward Quantity",
            "Total Quantity",
            "Issue Quantity",
            "Closing Quantity",
            "Min Level",
            "Max Level",
            "Reorder Qty",
            "Rate",
            "Closing Stock Amount",
            "Location",
            "REQUIRED FOR",
        ]
        dws.append(daily_headers)
        dhdr = dws.max_row
        for col_idx in range(1, 16):
            c = dws.cell(row=dhdr, column=col_idx)
            c.fill = header_fill
            c.font = header_font
            c.border = border
            c.alignment = Alignment(
                horizontal="center" if col_idx in (1, 3) else ("right" if 4 <= col_idx <= 13 else "left"),
                vertical="center",
                wrap_text=True,
            )

        stock_items = []
        non_stock_items = []
        for g in data["groups"]:
            for it in g["items"]:
                if it.get("stock_type") == "non_stock":
                    non_stock_items.append(it)
                else:
                    stock_items.append(it)

        section_fill_stock = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
        section_fill_non_stock = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
        section_font_stock = Font(bold=True, color="92400E", size=10)
        section_font_non_stock = Font(bold=True, color="92400E", size=10)

        sr_counter = 0
        for section_label, section_items, sec_fill, sec_font in [
            ("Stock Item", stock_items, section_fill_stock, section_font_stock),
            ("Non Stock Item", non_stock_items, section_fill_non_stock, section_font_non_stock),
        ]:
            if not section_items:
                continue
            dws.append(["", f"{section_label} ({len(section_items)})"] + [""] * 13)
            sec_row = dws.max_row
            dws.merge_cells(start_row=sec_row, start_column=2, end_row=sec_row, end_column=15)
            for col_idx in range(1, 16):
                sc = dws.cell(row=sec_row, column=col_idx)
                sc.fill = sec_fill
                sc.font = sec_font
                sc.border = border
                if col_idx == 2:
                    sc.alignment = Alignment(horizontal="left", vertical="center")
            dws.row_dimensions[sec_row].height = 20

            for it in section_items:
                sr_counter += 1
                dws.append([
                    sr_counter,
                    it["item_name"],
                    it["uom"],
                    it["opening_quantity"],
                    it["inward_quantity"],
                    it["total_quantity"],
                    it["issue_quantity"],
                    it["closing_quantity"],
                    it.get("min_level", 0),
                    it.get("max_level", 0),
                    it.get("qty_to_buy", 0),
                    it["rate"],
                    it["closing_stock_amount"],
                    it["location"],
                    it["required_for"],
                ])
                r = dws.max_row
                for col_idx in range(1, 16):
                    c = dws.cell(row=r, column=col_idx)
                    c.border = border
                    if col_idx in (1, 3):
                        c.alignment = Alignment(horizontal="center", vertical="center")
                    elif 4 <= col_idx <= 11:
                        c.number_format = qty_fmt
                        c.alignment = Alignment(horizontal="right", vertical="center")
                    elif col_idx in (12, 13):
                        c.number_format = currency_fmt
                        c.alignment = Alignment(horizontal="right", vertical="center")

        if sr_counter == 0:
            dws.append(["No items selected for Daily Wise Report."] + [""] * 14)
            dws.merge_cells(start_row=dws.max_row, start_column=1, end_row=dws.max_row, end_column=15)
            dws.cell(row=dws.max_row, column=1).alignment = Alignment(horizontal="center", vertical="center")
        else:
            dws.append([
                "",
                "Total Closing Stock Amount",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                "—",
                totals["closing_value"],
                "",
                "",
            ])
            tr = dws.max_row
            for col_idx in range(1, 16):
                c = dws.cell(row=tr, column=col_idx)
                c.fill = total_fill
                c.font = bold_font
                c.border = border
                if col_idx == 13:
                    c.number_format = currency_fmt
                    c.alignment = Alignment(horizontal="right", vertical="center")
                elif 3 <= col_idx <= 12:
                    c.alignment = Alignment(horizontal="center", vertical="center")

        _append_signature_block_excel(dws, signatories, max_col=15, sig_cache=sig_cache)
        dws.page_setup.orientation = dws.ORIENTATION_LANDSCAPE
        dws.page_setup.paperSize = dws.PAPERSIZE_A4
        dws.sheet_properties.pageSetUpPr.fitToPage = True
        dws.page_setup.fitToWidth = 1
        dws.page_setup.fitToHeight = 0
        dws.freeze_panes = f"A{dhdr + 1}"
        daily_widths = [8, 28, 9, 13, 13, 13, 13, 13, 11, 11, 12, 12, 17, 15, 17]
        for i, w in enumerate(daily_widths, start=1):
            dws.column_dimensions[get_column_letter(i)].width = w

        filename = f"daily-wise-report-{data['date_from']}-to-{data['date_to']}.xlsx"
        return make_excel_response(wb, filename)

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
