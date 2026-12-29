from datetime import datetime, timedelta
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.models import User
from app.routers.store_purchase import store_user

router = APIRouter(prefix="/api/store-purchase/inventory-verify", tags=["Inventory Verification"])

DEFAULT_RENEW_DAYS = 7


def _now_ist() -> datetime:
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


def _fmt_iso(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    if isinstance(dt, str):
        return dt
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _ensure_tables(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS store_inventory_verify_config (
                id INT PRIMARY KEY,
                verifier_user_ids_json LONGTEXT NOT NULL,
                renew_days INT NOT NULL DEFAULT 7,
                updated_by VARCHAR(255) NULL,
                updated_at VARCHAR(64) NULL
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS store_inventory_verify_log (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT NOT NULL,
                user_name VARCHAR(255) NULL,
                user_email VARCHAR(255) NULL,
                remarks TEXT NULL,
                verified_at DATETIME NOT NULL,
                expires_at DATETIME NOT NULL,
                cycle_days INT NOT NULL DEFAULT 7
            )
            """
        )
    )
    db.commit()


def _load_config(db: Session) -> dict:
    _ensure_tables(db)
    row = db.execute(
        text(
            "SELECT verifier_user_ids_json, renew_days, updated_by, updated_at FROM store_inventory_verify_config WHERE id = 1"
        )
    ).fetchone()
    if not row:
        return {
            "verifier_user_ids": [],
            "renew_days": DEFAULT_RENEW_DAYS,
            "updated_by": None,
            "updated_at": None,
        }
    try:
        ids = json.loads(row[0] or "[]")
        if not isinstance(ids, list):
            ids = []
    except Exception:
        ids = []
    cleaned_ids = []
    seen = set()
    for x in ids:
        try:
            uid = int(x)
            if uid not in seen:
                seen.add(uid)
                cleaned_ids.append(uid)
        except Exception:
            continue
    renew_days = int(row[1] or DEFAULT_RENEW_DAYS)
    if renew_days < 1:
        renew_days = DEFAULT_RENEW_DAYS
    return {
        "verifier_user_ids": cleaned_ids,
        "renew_days": renew_days,
        "updated_by": row[2],
        "updated_at": row[3],
    }


def _build_status_payload(db: Session, current_user: User) -> dict:
    cfg = _load_config(db)
    now_ist = _now_ist()
    verifier_ids = cfg["verifier_user_ids"]
    renew_days = cfg["renew_days"]

    # Active users list for Super Admin selector
    all_users = db.query(User).order_by(User.name.asc(), User.email.asc()).all()
    user_map = {u.id: u for u in all_users}

    # Fetch verification history (most recent first)
    log_rows = db.execute(
        text(
            """
            SELECT id, user_id, user_name, user_email, remarks, verified_at, expires_at, cycle_days
            FROM store_inventory_verify_log
            ORDER BY verified_at DESC, id DESC
            LIMIT 250
            """
        )
    ).fetchall()

    latest_by_user: dict[int, dict] = {}
    history = []
    for r in log_rows:
        log_id, uid, uname, uemail, remarks, v_at, exp_at, c_days = r
        is_active = bool(exp_at and exp_at > now_ist)
        days_left = 0
        if is_active and exp_at:
            secs_left = (exp_at - now_ist).total_seconds()
            days_left = max(0, int((secs_left + 86399) // 86400))
        entry = {
            "id": log_id,
            "user_id": uid,
            "user_name": uname or (user_map[uid].name if uid in user_map else f"User #{uid}"),
            "user_email": uemail or (user_map[uid].email if uid in user_map else ""),
            "remarks": remarks or "",
            "verified_at": _fmt_iso(v_at),
            "expires_at": _fmt_iso(exp_at),
            "cycle_days": int(c_days or renew_days),
            "status": "Active" if is_active else "Expired",
            "is_active": is_active,
            "days_remaining": days_left,
        }
        history.append(entry)
        if uid not in latest_by_user:
            latest_by_user[uid] = entry

    verifiers = []
    verified_count = 0
    soonest_expiry: Optional[datetime] = None
    latest_verified: Optional[datetime] = None

    for uid in verifier_ids:
        u = user_map.get(uid)
        latest = latest_by_user.get(uid)
        is_ver = bool(latest and latest["is_active"])
        if is_ver:
            verified_count += 1
            try:
                exp_dt = datetime.fromisoformat(latest["expires_at"])
                if soonest_expiry is None or exp_dt < soonest_expiry:
                    soonest_expiry = exp_dt
            except Exception:
                pass
            try:
                v_dt = datetime.fromisoformat(latest["verified_at"])
                if latest_verified is None or v_dt > latest_verified:
                    latest_verified = v_dt
            except Exception:
                pass
        verifiers.append(
            {
                "id": uid,
                "name": (u.name if u else None) or (latest["user_name"] if latest else f"User #{uid}"),
                "email": (u.email if u else None) or (latest["user_email"] if latest else ""),
                "is_verified": is_ver,
                "verified_at": latest["verified_at"] if latest else None,
                "expires_at": latest["expires_at"] if latest else None,
                "days_remaining": latest["days_remaining"] if is_ver else 0,
                "last_remarks": latest["remarks"] if latest else "",
            }
        )

    cur_latest = latest_by_user.get(current_user.id)
    cur_is_auth = current_user.id in verifier_ids
    cur_is_verified = bool(cur_latest and cur_latest["is_active"])
    total_verifiers = len(verifier_ids)
    all_verified = total_verifiers > 0 and verified_count == total_verifiers

    available_users = [
        {
            "id": u.id,
            "name": u.name or u.email or f"User #{u.id}",
            "email": u.email or "",
            "role": getattr(u, "role", "") or ("Super Admin" if getattr(u, "is_super_admin", False) else "User"),
        }
        for u in all_users
    ]

    return {
        "renew_days": renew_days,
        "updated_by": cfg["updated_by"],
        "updated_at": cfg["updated_at"],
        "verifier_user_ids": verifier_ids,
        "verifiers": verifiers,
        "total_verifiers": total_verifiers,
        "verified_count": verified_count,
        "all_verified": all_verified,
        "latest_verified_at": _fmt_iso(latest_verified),
        "next_renew_at": _fmt_iso(soonest_expiry),
        "current_user": {
            "id": current_user.id,
            "name": current_user.name or current_user.email,
            "email": current_user.email,
            "is_super_admin": bool(getattr(current_user, "is_super_admin", False)),
            "is_authorized_verifier": cur_is_auth,
            "is_verified": cur_is_verified,
            "verified_at": cur_latest["verified_at"] if cur_latest else None,
            "expires_at": cur_latest["expires_at"] if cur_latest else None,
            "days_remaining": cur_latest["days_remaining"] if cur_is_verified else 0,
        },
        "history": history,
        "available_users": available_users,
    }


class VerifyConfigPayload(BaseModel):
    verifier_user_ids: list[int]
    renew_days: int = DEFAULT_RENEW_DAYS


class VerifyActionPayload(BaseModel):
    remarks: Optional[str] = None


@router.get("/status")
def get_inventory_verify_status(
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    return _build_status_payload(db, user)


@router.put("/config")
def update_inventory_verify_config(
    payload: VerifyConfigPayload,
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    if not getattr(user, "is_super_admin", False):
        raise HTTPException(status_code=403, detail="Only Super Admin can configure inventory verifiers.")
    _ensure_tables(db)
    seen = set()
    cleaned_ids = []
    for raw_id in payload.verifier_user_ids or []:
        try:
            uid = int(raw_id)
            if uid > 0 and uid not in seen:
                seen.add(uid)
                cleaned_ids.append(uid)
        except Exception:
            continue
    renew_days = max(1, min(365, int(payload.renew_days or DEFAULT_RENEW_DAYS)))
    now_iso = _fmt_iso(_now_ist())
    updater = getattr(user, "name", None) or getattr(user, "email", None) or "Super Admin"
    ids_json = json.dumps(cleaned_ids)

    existing = db.execute(text("SELECT id FROM store_inventory_verify_config WHERE id = 1")).fetchone()
    if existing:
        db.execute(
            text(
                """
                UPDATE store_inventory_verify_config
                SET verifier_user_ids_json = :ids, renew_days = :rd, updated_by = :uby, updated_at = :uat
                WHERE id = 1
                """
            ),
            {"ids": ids_json, "rd": renew_days, "uby": updater, "uat": now_iso},
        )
    else:
        db.execute(
            text(
                """
                INSERT INTO store_inventory_verify_config (id, verifier_user_ids_json, renew_days, updated_by, updated_at)
                VALUES (1, :ids, :rd, :uby, :uat)
                """
            ),
            {"ids": ids_json, "rd": renew_days, "uby": updater, "uat": now_iso},
        )
    db.commit()
    return _build_status_payload(db, user)


@router.post("/verify")
def submit_inventory_verification(
    payload: VerifyActionPayload,
    user: User = Depends(store_user),
    db: Session = Depends(get_db),
):
    cfg = _load_config(db)
    verifier_ids = cfg["verifier_user_ids"]
    if user.id not in verifier_ids:
        raise HTTPException(
            status_code=403,
            detail="You are not authorized to verify Inventory. Ask Super Admin to add your ID in Verify Settings.",
        )
    renew_days = cfg["renew_days"]
    now_ist = _now_ist()
    expires_at = now_ist + timedelta(days=renew_days)
    remarks = (payload.remarks or "").strip() or None
    uname = getattr(user, "name", None) or getattr(user, "email", None) or f"User #{user.id}"
    uemail = getattr(user, "email", None) or ""

    db.execute(
        text(
            """
            INSERT INTO store_inventory_verify_log (user_id, user_name, user_email, remarks, verified_at, expires_at, cycle_days)
            VALUES (:uid, :uname, :uemail, :rem, :vat, :exp, :cd)
            """
        ),
        {
            "uid": user.id,
            "uname": uname,
            "uemail": uemail,
            "rem": remarks,
            "vat": now_ist,
            "exp": expires_at,
            "cd": renew_days,
        },
    )
    db.commit()
    return _build_status_payload(db, user)
