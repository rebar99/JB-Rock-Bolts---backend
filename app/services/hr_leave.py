"""
Employee Leave Management Service (Paid Leave 'PL' & Casual Leave 'CCL').

Effective from 1 January 2027:
- Paid Leave (PL): 1.5 days/month on >= 20 eligible days, max 18/year, carries forward across years.
- Casual Leave (CCL): 1 day per 52 eligible days, max 7/year, expires 31 Dec (no carry forward).
- Existing 'CL' (Compensatory Leave), 'H', 'HD', etc. remain untouched.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import (
    HRAttendance,
    HREmployee,
    HREmployeeLeaveAccount,
    HRLeaveTransaction,
)

LEAVE_START_DATE = date(2026, 1, 1)
LEAVE_START_YEAR = 2026

PL_MONTHLY_CREDIT = 1.5
PL_ELIGIBLE_DAYS_PER_MONTH = 20.0
PL_MAX_ANNUAL_EARNING = 18.0

CCL_DAYS_PER_CREDIT = 52.0
CCL_MAX_ANNUAL_EARNING = 7.0

# Statuses that count toward eligible working/paid days for PL (20/month) & CCL (52/credit)
ELIGIBLE_FULL_STATUSES = {"P", "TR", "WO", "HOL", "CL", "HD", "HP"}
ELIGIBLE_HALF_STATUSES = {"H"}


def round_leave(val: float) -> float:
    return round(float(val or 0.0), 2)


def eligible_day_weight(status: str) -> float:
    if status in ELIGIBLE_FULL_STATUSES:
        return 1.0
    if status in ELIGIBLE_HALF_STATUSES:
        return 0.5
    return 0.0


def normalize_leave_type(status: Optional[str]) -> Optional[str]:
    if status in ("PL", "L", "HD", "HP"):
        return "PL"
    if status == "CCL":
        return "CCL"
    return None


def get_or_create_account(
    db: Session,
    employee_id: int,
    leave_type: str,
    calendar_year: int,
) -> HREmployeeLeaveAccount:
    acc = (
        db.query(HREmployeeLeaveAccount)
        .filter(
            HREmployeeLeaveAccount.employee_id == employee_id,
            HREmployeeLeaveAccount.leave_type == leave_type,
            HREmployeeLeaveAccount.calendar_year == calendar_year,
        )
        .first()
    )
    if not acc:
        acc = HREmployeeLeaveAccount(
            employee_id=employee_id,
            leave_type=leave_type,
            calendar_year=calendar_year,
            opening_balance=0.0,
            total_earned=0.0,
            total_used=0.0,
            adjustments=0.0,
            expired=0.0,
            encashed=0.0,
            closing_balance=0.0,
            eligible_days=0.0,
        )
        db.add(acc)
        db.flush()
    return acc


def recompute_account_from_ledger(
    db: Session,
    employee_id: int,
    leave_type: str,
    calendar_year: int,
    eligible_days: Optional[float] = None,
) -> HREmployeeLeaveAccount:
    """Recompute account summary & running balance_after from permanent HRLeaveTransaction rows."""
    acc = get_or_create_account(db, employee_id, leave_type, calendar_year)
    txs = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == employee_id,
            HRLeaveTransaction.leave_type == leave_type,
            HRLeaveTransaction.calendar_year == calendar_year,
        )
        .order_by(HRLeaveTransaction.transaction_date.asc(), HRLeaveTransaction.id.asc())
        .all()
    )

    opening = 0.0
    earned = 0.0
    used = 0.0
    reversals = 0.0
    adjustments = 0.0
    expired = 0.0
    encashed = 0.0
    running = 0.0

    for tx in txs:
        c = float(tx.credit_days or 0.0)
        d = float(tx.deduction_days or 0.0)
        running = round_leave(running + c - d)
        if tx.balance_after != running:
            tx.balance_after = running

        ttype = tx.transaction_type
        if ttype == "Carry Forward":
            opening = round_leave(opening + c - d)
        elif ttype == "Credit":
            earned = round_leave(earned + c)
        elif ttype == "Used":
            used = round_leave(used + d)
        elif ttype == "Reversal":
            reversals = round_leave(reversals + c)
        elif ttype == "Adjustment":
            adjustments = round_leave(adjustments + c - d)
        elif ttype == "Expiry":
            expired = round_leave(expired + d)
        elif ttype == "Encashment":
            encashed = round_leave(encashed + d)

    net_used = round_leave(max(0.0, used - reversals))
    closing = round_leave(opening + earned + adjustments - net_used - expired - encashed)

    acc.opening_balance = opening
    acc.total_earned = earned
    acc.total_used = net_used
    acc.adjustments = adjustments
    acc.expired = expired
    acc.encashed = encashed
    acc.closing_balance = closing
    if eligible_days is not None:
        acc.eligible_days = round_leave(eligible_days)
    db.flush()
    return acc


def _add_tx_if_absent(
    db: Session,
    *,
    employee_id: int,
    leave_type: str,
    calendar_year: int,
    transaction_type: str,
    transaction_date: date,
    credit_days: float = 0.0,
    deduction_days: float = 0.0,
    remarks: str = "",
    idempotency_key: Optional[str] = None,
    attendance_record_id: Optional[int] = None,
    created_by: str = "System",
) -> Optional[HRLeaveTransaction]:
    if idempotency_key:
        existing = (
            db.query(HRLeaveTransaction)
            .filter(HRLeaveTransaction.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            return None
    tx = HRLeaveTransaction(
        employee_id=employee_id,
        leave_type=leave_type,
        calendar_year=calendar_year,
        transaction_type=transaction_type,
        attendance_record_id=attendance_record_id,
        transaction_date=transaction_date,
        credit_days=round_leave(credit_days),
        deduction_days=round_leave(deduction_days),
        balance_after=0.0,
        remarks=remarks,
        idempotency_key=idempotency_key,
        created_by=created_by,
    )
    db.add(tx)
    db.flush()
    return tx


def sync_employee_leave_year(
    db: Session,
    employee_id: int,
    target_year: int,
    *,
    actor: str = "System",
    as_of_date: Optional[date] = None,
) -> dict[str, HREmployeeLeaveAccount]:
    """
    Idempotently sync PL & CCL accruals, PL carry-forward, and 31 Dec CCL expiry
    from 2027 up through target_year for one employee.
    Years < 2027 return empty/zero accounts without importing or calculating 2026 balances.
    """
    if target_year < LEAVE_START_YEAR:
        return {
            "PL": get_or_create_account(db, employee_id, "PL", target_year),
            "CCL": get_or_create_account(db, employee_id, "CCL", target_year),
        }

    emp = db.get(HREmployee, employee_id)
    if not emp:
        raise HTTPException(404, "Employee not found")

    today = as_of_date or date.today()
    doj = emp.date_of_joining

    pl_acc: Optional[HREmployeeLeaveAccount] = None
    ccl_acc: Optional[HREmployeeLeaveAccount] = None

    for yr in range(LEAVE_START_YEAR, target_year + 1):
        effective_start = date(yr, 1, 1)
        if doj and doj > effective_start:
            effective_start = doj

        att_rows = (
            db.query(HRAttendance)
            .filter(
                HRAttendance.employee_id == employee_id,
                HRAttendance.year == yr,
                HRAttendance.attendance_date >= effective_start,
                HRAttendance.attendance_date >= LEAVE_START_DATE,
            )
            .order_by(HRAttendance.attendance_date.asc())
            .all()
        )

        # ── 1. Paid Leave (PL) Carry Forward from yr - 1 ────────────────────
        if yr > LEAVE_START_YEAR and pl_acc is not None:
            cf_key = f"PL_CARRY_FORWARD:{employee_id}:{yr}"
            cf_tx = (
                db.query(HRLeaveTransaction)
                .filter(HRLeaveTransaction.idempotency_key == cf_key)
                .first()
            )
            prev_closing = max(0.0, round_leave(pl_acc.closing_balance))
            if cf_tx:
                if round_leave(cf_tx.credit_days) != prev_closing:
                    cf_tx.credit_days = prev_closing
                    cf_tx.remarks = f"Carry forward from {yr - 1} ({prev_closing:g} days)"
                    db.flush()
            elif prev_closing > 0:
                _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type="PL",
                    calendar_year=yr,
                    transaction_type="Carry Forward",
                    transaction_date=date(yr, 1, 1),
                    credit_days=prev_closing,
                    remarks=f"Carry forward from {yr - 1} ({prev_closing:g} days)",
                    idempotency_key=cf_key,
                    created_by=actor,
                )

        # ── 2. Paid Leave (PL) Monthly Earning (1.5/month on >= 20 days, max 18/yr) ──
        month_eligible: dict[int, float] = {}
        total_eligible_yr = 0.0
        milestone_dates: dict[int, date] = {}
        running_elig = 0.0

        for row in att_rows:
            w = eligible_day_weight(row.status)
            if w <= 0:
                continue
            month_eligible[row.month] = round_leave(month_eligible.get(row.month, 0.0) + w)
            prev_m = int(running_elig // CCL_DAYS_PER_CREDIT)
            running_elig = round_leave(running_elig + w)
            new_m = int(running_elig // CCL_DAYS_PER_CREDIT)
            if new_m > prev_m:
                for k in range(prev_m + 1, min(new_m, int(CCL_MAX_ANNUAL_EARNING)) + 1):
                    milestone_dates[k] = row.attendance_date
        total_eligible_yr = running_elig

        pl_acc = recompute_account_from_ledger(db, employee_id, "PL", yr, eligible_days=total_eligible_yr)
        current_pl_earned = float(pl_acc.total_earned or 0.0)

        for m in sorted(month_eligible.keys()):
            if month_eligible[m] < PL_ELIGIBLE_DAYS_PER_MONTH:
                continue
            if current_pl_earned >= PL_MAX_ANNUAL_EARNING:
                break
            key = f"PL_MONTHLY:{employee_id}:{yr}:{m:02d}"
            existing_tx = (
                db.query(HRLeaveTransaction)
                .filter(HRLeaveTransaction.idempotency_key == key)
                .first()
            )
            if existing_tx:
                continue
            credit = min(PL_MONTHLY_CREDIT, round_leave(PL_MAX_ANNUAL_EARNING - current_pl_earned))
            if credit <= 0:
                break
            last_day = date(yr, m, monthrange(yr, m)[1])
            _add_tx_if_absent(
                db,
                employee_id=employee_id,
                leave_type="PL",
                calendar_year=yr,
                transaction_type="Credit",
                transaction_date=last_day,
                credit_days=credit,
                remarks=f"Monthly Paid Leave credit for {last_day.strftime('%b %Y')} ({month_eligible[m]:g} eligible days)",
                idempotency_key=key,
                created_by=actor,
            )
            current_pl_earned = round_leave(current_pl_earned + credit)

        pl_acc = recompute_account_from_ledger(db, employee_id, "PL", yr, eligible_days=total_eligible_yr)

        # ── 3. Casual Leave (CCL) 52-day Earning (max 7/yr) ─────────────────
        ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=total_eligible_yr)
        current_ccl_earned = float(ccl_acc.total_earned or 0.0)
        milestones = min(int(CCL_MAX_ANNUAL_EARNING), int(total_eligible_yr // CCL_DAYS_PER_CREDIT))

        for k in range(1, milestones + 1):
            if current_ccl_earned >= CCL_MAX_ANNUAL_EARNING:
                break
            key = f"CCL_52DAY:{employee_id}:{yr}:{k}"
            existing_tx = (
                db.query(HRLeaveTransaction)
                .filter(HRLeaveTransaction.idempotency_key == key)
                .first()
            )
            if existing_tx:
                continue
            credit = min(1.0, round_leave(CCL_MAX_ANNUAL_EARNING - current_ccl_earned))
            if credit <= 0:
                break
            tx_date = milestone_dates.get(k, date(yr, 12, 31))
            _add_tx_if_absent(
                db,
                employee_id=employee_id,
                leave_type="CCL",
                calendar_year=yr,
                transaction_type="Credit",
                transaction_date=tx_date,
                credit_days=credit,
                remarks=f"Casual Leave credit #{k} on completing {k * int(CCL_DAYS_PER_CREDIT)} eligible days in {yr}",
                idempotency_key=key,
                created_by=actor,
            )
            current_ccl_earned = round_leave(current_ccl_earned + credit)

        ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=total_eligible_yr)

        # ── 3b. Backfill missing Used transactions for existing PL/CCL/HD attendance ──
        backfilled_pl = False
        backfilled_ccl = False
        for row in att_rows:
            if row.status not in ("PL", "L", "CCL", "HD", "HP"):
                continue
            ltype = normalize_leave_type(row.status)
            if not ltype:
                continue
            dur = 0.5 if row.status in ("HD", "HP") else float(row.leave_duration if row.leave_duration is not None else 1.0)
            if dur <= 0:
                continue
            used_cnt = (
                db.query(HRLeaveTransaction)
                .filter(
                    HRLeaveTransaction.employee_id == employee_id,
                    HRLeaveTransaction.calendar_year == yr,
                    HRLeaveTransaction.attendance_record_id == row.id,
                    HRLeaveTransaction.transaction_type == "Used",
                )
                .count()
            )
            rev_cnt = (
                db.query(HRLeaveTransaction)
                .filter(
                    HRLeaveTransaction.employee_id == employee_id,
                    HRLeaveTransaction.calendar_year == yr,
                    HRLeaveTransaction.attendance_record_id == row.id,
                    HRLeaveTransaction.transaction_type == "Reversal",
                )
                .count()
            )
            if used_cnt <= rev_cnt:
                added = _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type=ltype,
                    calendar_year=yr,
                    transaction_type="Used",
                    transaction_date=row.attendance_date,
                    deduction_days=dur,
                    attendance_record_id=row.id,
                    remarks=f"{'Half Day' if dur == 0.5 else 'Full Day'} {ltype} marked for {row.attendance_date.strftime('%d-%b-%Y')}",
                    idempotency_key=f"ATT_USE:{row.id}:{row.status}:{dur}:{used_cnt}",
                    created_by=actor,
                )
                if added:
                    if ltype == "PL":
                        backfilled_pl = True
                    else:
                        backfilled_ccl = True

        # ── 3c. Reconcile orphan/duplicate Used transactions against HRAttendance ──
        actual_by_type_date: dict[tuple[str, date], float] = {}
        for row in att_rows:
            if row.status not in ("PL", "L", "CCL", "HD", "HP"):
                continue
            ltype = normalize_leave_type(row.status)
            if not ltype:
                continue
            dur = 0.5 if row.status in ("HD", "HP") else float(row.leave_duration if row.leave_duration is not None else 1.0)
            if dur > 0:
                k = (ltype, row.attendance_date)
                actual_by_type_date[k] = round_leave(actual_by_type_date.get(k, 0.0) + dur)

        yr_use_rev_txs = (
            db.query(HRLeaveTransaction)
            .filter(
                HRLeaveTransaction.employee_id == employee_id,
                HRLeaveTransaction.calendar_year == yr,
                HRLeaveTransaction.transaction_type.in_(("Used", "Reversal")),
            )
            .all()
        )
        ledger_net_by_type_date: dict[tuple[str, date], float] = {}
        for tx in yr_use_rev_txs:
            if tx.transaction_type == "Used":
                is_att_linked = (
                    tx.attendance_record_id is not None
                    or (tx.idempotency_key or "").startswith("ATT_USE:")
                    or ("marked for" in (tx.remarks or ""))
                )
                if not is_att_linked:
                    continue
                k = (tx.leave_type, tx.transaction_date)
                ledger_net_by_type_date[k] = round_leave(
                    ledger_net_by_type_date.get(k, 0.0) + float(tx.deduction_days or 0.0)
                )
            elif tx.transaction_type == "Reversal":
                k = (tx.leave_type, tx.transaction_date)
                ledger_net_by_type_date[k] = round_leave(
                    ledger_net_by_type_date.get(k, 0.0) - float(tx.credit_days or 0.0)
                )

        for (ltype, tdate), ledger_amt in ledger_net_by_type_date.items():
            actual_amt = actual_by_type_date.get((ltype, tdate), 0.0)
            excess = round_leave(ledger_amt - actual_amt)
            if excess > 0:
                added = _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type=ltype,
                    calendar_year=yr,
                    transaction_type="Reversal",
                    transaction_date=tdate,
                    credit_days=excess,
                    remarks=f"Auto-reconciled {excess:g} {ltype} day(s) for {tdate.strftime('%d-%b-%Y')} (attendance updated/cleared)",
                    idempotency_key=f"AUTO_RECONCILE_REV:{employee_id}:{ltype}:{tdate.isoformat()}:{ledger_amt:g}->{actual_amt:g}",
                    created_by=actor,
                )
                if added:
                    if ltype == "PL":
                        backfilled_pl = True
                    else:
                        backfilled_ccl = True

        if backfilled_pl:
            pl_acc = recompute_account_from_ledger(db, employee_id, "PL", yr, eligible_days=total_eligible_yr)
        if backfilled_ccl:
            ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=total_eligible_yr)

        # ── 4. Year-End Casual Leave (CCL) Expiry on 31 Dec ─────────────────
        year_completed = (yr < target_year) or (today > date(yr, 12, 31))
        if year_completed:
            exp_key = f"CCL_EXPIRY:{employee_id}:{yr}"
            exp_tx = (
                db.query(HRLeaveTransaction)
                .filter(HRLeaveTransaction.idempotency_key == exp_key)
                .first()
            )
            if not exp_tx and ccl_acc.closing_balance > 0:
                unused = round_leave(ccl_acc.closing_balance)
                _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type="CCL",
                    calendar_year=yr,
                    transaction_type="Expiry",
                    transaction_date=date(yr, 12, 31),
                    deduction_days=unused,
                    remarks=f"Year-end Casual Leave expiry on 31 Dec {yr} ({unused:g} unused days expired)",
                    idempotency_key=exp_key,
                    created_by=actor,
                )
                ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=total_eligible_yr)

    return {"PL": pl_acc, "CCL": ccl_acc}


def reverse_attendance_leave_if_needed(
    db: Session,
    att_record: HRAttendance,
    *,
    actor: str = "System",
    reason: str = "attendance updated",
) -> None:
    """If an existing attendance record >= 2027-01-01 was PL or CCL, permanently log a Reversal."""
    if not att_record or att_record.attendance_date < LEAVE_START_DATE:
        return
    ltype = normalize_leave_type(att_record.status)
    if not ltype:
        return
    duration = 0.5 if att_record.status in ("HD", "HP") else float(att_record.leave_duration or 1.0)
    if duration <= 0:
        return

    _add_tx_if_absent(
        db,
        employee_id=att_record.employee_id,
        leave_type=ltype,
        calendar_year=att_record.attendance_date.year,
        transaction_type="Reversal",
        transaction_date=att_record.attendance_date,
        credit_days=duration,
        attendance_record_id=att_record.id,
        remarks=f"Restored {duration:g} {ltype} day(s) for {att_record.attendance_date.strftime('%d-%b-%Y')} ({reason})",
        created_by=actor,
    )
    recompute_account_from_ledger(db, att_record.employee_id, ltype, att_record.attendance_date.year)


def apply_attendance_leave_deduction(
    db: Session,
    att_record: HRAttendance,
    leave_duration: float,
    *,
    actor: str = "System",
) -> None:
    """Validate available balance and deduct PL or CCL for attendance_date >= 2027-01-01."""
    if att_record.attendance_date < LEAVE_START_DATE:
        return
    ltype = normalize_leave_type(att_record.status)
    if not ltype:
        return
    if leave_duration not in (0.5, 1.0):
        raise HTTPException(400, "Leave duration must be 1.0 (Full Day) or 0.5 (Half Day).")

    accounts = sync_employee_leave_year(db, att_record.employee_id, att_record.attendance_date.year, actor=actor)
    acc = accounts[ltype]
    available = round_leave(acc.closing_balance)

    if available <= 0:
        msg = "No Paid Leave Balance Available." if ltype == "PL" else "No Casual Leave Balance Available."
        raise HTTPException(400, msg)

    if available < leave_duration:
        label = "Paid Leave" if ltype == "PL" else "Casual Leave"
        raise HTTPException(
            400,
            f"Insufficient {label} balance ({available:g} available). Only Half Day (0.5) is allowed.",
        )

    used_cnt = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == att_record.employee_id,
            HRLeaveTransaction.calendar_year == att_record.attendance_date.year,
            HRLeaveTransaction.attendance_record_id == att_record.id,
            HRLeaveTransaction.transaction_type == "Used",
        )
        .count()
    )
    rev_cnt = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == att_record.employee_id,
            HRLeaveTransaction.calendar_year == att_record.attendance_date.year,
            HRLeaveTransaction.attendance_record_id == att_record.id,
            HRLeaveTransaction.transaction_type == "Reversal",
        )
        .count()
    )
    if used_cnt > rev_cnt:
        return

    _add_tx_if_absent(
        db,
        employee_id=att_record.employee_id,
        leave_type=ltype,
        calendar_year=att_record.attendance_date.year,
        transaction_type="Used",
        transaction_date=att_record.attendance_date,
        deduction_days=leave_duration,
        attendance_record_id=att_record.id,
        remarks=f"{'Half Day' if leave_duration == 0.5 else 'Full Day'} {ltype} marked for {att_record.attendance_date.strftime('%d-%b-%Y')}",
        created_by=actor,
    )
    updated_acc = recompute_account_from_ledger(db, att_record.employee_id, ltype, att_record.attendance_date.year)
    if updated_acc.closing_balance < 0:
        raise HTTPException(400, "Leave balance cannot become negative.")


def get_employee_leave_popup_info(
    db: Session,
    employee_id: int,
    target_year: int,
    target_month: int,
) -> dict:
    """Return live PL & CCL balances and eligibility info for the attendance marking popup."""
    accounts = sync_employee_leave_year(db, employee_id, target_year)
    pl_acc = accounts["PL"]
    ccl_acc = accounts["CCL"]

    # Current month earned PL
    m_key = f"PL_MONTHLY:{employee_id}:{target_year}:{target_month:02d}"
    m_tx = db.query(HRLeaveTransaction).filter(HRLeaveTransaction.idempotency_key == m_key).first()
    current_month_pl = float(m_tx.credit_days or 0.0) if m_tx else 0.0

    elig_days = float(ccl_acc.eligible_days or 0.0)
    ccl_earned = float(ccl_acc.total_earned or 0.0)
    if ccl_earned >= CCL_MAX_ANNUAL_EARNING:
        next_credit_remaining = 0.0
    else:
        rem = CCL_DAYS_PER_CREDIT - (elig_days % CCL_DAYS_PER_CREDIT)
        next_credit_remaining = round_leave(rem if rem > 0 else CCL_DAYS_PER_CREDIT)

    return {
        "employee_id": employee_id,
        "year": target_year,
        "month": target_month,
        "paid_leave": {
            "opening_balance": round_leave(pl_acc.opening_balance),
            "total_earned": round_leave(pl_acc.total_earned),
            "total_used": round_leave(pl_acc.total_used),
            "adjustments": round_leave(pl_acc.adjustments),
            "available_balance": round_leave(max(0.0, float(pl_acc.closing_balance or 0.0))),
            "current_month_earned": round_leave(current_month_pl),
        },
        "casual_leave": {
            "total_earned": round_leave(ccl_acc.total_earned),
            "total_used": round_leave(ccl_acc.total_used),
            "remaining_balance": round_leave(max(0.0, float(ccl_acc.closing_balance or 0.0))),
            "eligible_days_completed": round_leave(elig_days),
            "next_credit_remaining_days": next_credit_remaining,
            "annual_cap": CCL_MAX_ANNUAL_EARNING,
        },
    }
